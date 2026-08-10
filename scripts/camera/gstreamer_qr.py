import cv2
import numpy as np
import subprocess
import threading
import queue
import socket
import time
import signal
import sys
from pyapriltags import Detector

class TCPGStreamerCamera:
    def __init__(self, cam_id=1, width=640, height=480, ip_last_segment="163"):
        self.width = width
        self.height = height
        self.cam_id = cam_id
        self.ip_last_segment = ip_last_segment
        self.process = None
        self.frame_queue = queue.Queue(maxsize=2)
        self.running = False
        self.tcp_port = 5000 + cam_id  # Use different ports for different cameras

        self.camera_params = [320.0, 320.0, 320.0, 240.0]
        self.tag_size = 0.055
        self.tag_family = "tag36h11"

        self.at_detector = Detector(
            families=self.tag_family,
            nthreads=1,
            quad_decimate=1.0,
            quad_sigma=0.0,
            refine_edges=1,
            decode_sharpening=0.25,
            debug=0,
        )

    def get_gstreamer_command(self):
        """Generate GStreamer command using TCP"""
        udp_ports = [9201, 9202, 9203, 9204, 9205]
        port = udp_ports[self.cam_id - 1]

        cmd = [
            "gst-launch-1.0",
            f"udpsrc",
            f"address=192.168.123.{self.ip_last_segment}",
            f"port={port}",
            "!",
            "application/x-rtp,media=video,encoding-name=H264",
            "!",
            "rtph264depay",
            "!",
            "h264parse",
            "!",
            "avdec_h264",
            "!",
            "videoconvert",
            "!",
            "videoscale",
            "!",
            f"video/x-raw,width={self.width},height={self.height},format=BGR",
            "!",
            "tcpserversink",
            f"host=127.0.0.1",
            f"port={self.tcp_port}",
        ]

        return cmd

    def frame_reader(self):
        """Read frames from TCP socket"""
        frame_size = self.width * self.height * 3  # BGR = 3 bytes per pixel

        # Wait for GStreamer to start
        time.sleep(3)

        try:
            # Connect to GStreamer TCP server
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.connect(("127.0.0.1", self.tcp_port))
            sock.settimeout(1.0)  # 1 second timeout

            print(f"Connected to TCP port {self.tcp_port}")

            while self.running:
                try:
                    # Read exact frame size
                    raw_frame = b""
                    while len(raw_frame) < frame_size and self.running:
                        chunk = sock.recv(frame_size - len(raw_frame))
                        if not chunk:
                            print("Connection closed by GStreamer")
                            return
                        raw_frame += chunk

                    if len(raw_frame) != frame_size:
                        continue

                    # Convert to numpy array
                    frame = np.frombuffer(raw_frame, dtype=np.uint8)
                    frame = frame.reshape((self.height, self.width, 3))

                    # Apply camera-specific transformations
                    if self.cam_id == 1:
                        frame = cv2.flip(frame, -1)

                    # Add to queue (remove old frame if queue is full)
                    try:
                        self.frame_queue.put_nowait(frame)
                    except queue.Full:
                        try:
                            self.frame_queue.get_nowait()  # Remove old frame
                            self.frame_queue.put_nowait(frame)  # Add new frame
                        except queue.Empty:
                            pass

                except socket.timeout:
                    if self.running:
                        continue  # Timeout is normal, just retry
                except Exception as e:
                    if self.running:
                        print(f"Error reading frame: {e}")
                    break

            sock.close()

        except Exception as e:
            print(f"Error connecting to TCP: {e}")

    def detect_apriltags(self, bgr_image, visualize: bool = False) -> dict[int, dict]:
        """
        Detect AprilTags in BGR image and estimate their poses.

        @MRSS25: You can override this method to implement your own detection logic
        or use the raw images for other processing.

        Args:
            bgr_image: BGR image tensor from camera (H, W, 3)
            visualize: Whether to save visualization images to disk

        Returns:
            Dictionary of detected tags with poses in camera frame
            Format: {tag_id: {"pose": {"position": [x,y,z], "rotation_matrix": [[...]]},
                             "distance": float, "confidence": float}}
        """
        try:
            # make sure it is numpy
            image_np = bgr_image

            # Ensure image is in uint8 format
            if image_np.dtype != np.uint8:
                if image_np.max() <= 1.0:
                    image_np = (image_np * 255).astype(np.uint8)
                else:
                    image_np = image_np.astype(np.uint8)

            # Convert to grayscale for AprilTag detection (from BGR)
            if len(image_np.shape) == 3:
                gray = cv2.cvtColor(image_np, cv2.COLOR_BGR2GRAY)
            else:
                gray = image_np

            # Detect tags with pose estimation
            tags = self.at_detector.detect(
                gray, estimate_tag_pose=True, camera_params=self.camera_params, tag_size=self.tag_size
            )

            # --- Process detected tags
            detected_tags = {}

            for tag in tags:
                tag_id = tag.tag_id
                position = tag.pose_t.flatten()  # Translation vector [x, y, z]
                rotation_matrix = tag.pose_R  # 3x3 rotation matrix
                distance = np.linalg.norm(position)

                detected_tags[tag_id] = {
                    "corners": tag.corners.tolist(),
                    "center": tag.center.tolist(),
                    "pose": {
                        "position": position.tolist(),  # [x, y, z] in camera frame
                        "rotation_matrix": rotation_matrix.tolist(),
                    },
                    "distance": float(distance),
                    "confidence": float(tag.decision_margin),
                }

            # Save visualization if requested
            #if visualize:
            #    self._save_visualization_image(
            #        image_np, tags, f"tags_{'_'.join(map(str, sorted(detected_tags.keys())))}"
            #    )

            return tags, detected_tags

        except Exception as e:
            print(f"[ERROR] AprilTag detection failed: {e}")
            return None, None

    def save_visualization_image(self, bgr_image_np: np.ndarray, tags: list, detections):
        """Save visualization image with detected tags to disk.

        Args:
            bgr_image_np: Input BGR image from camera
            tags: List of detected AprilTag objects

        Returns:
            Visualization image with drawn tags (BGR format)
        """
        try:
            # Make a copy to avoid modifying original
            vis_image = bgr_image_np.copy()

            # Draw detected tags
            if tags:
                for tag in tags:
                    # Draw tag outline
                    corners = tag.corners.astype(int)
                    for idx in range(len(corners)):
                        cv2.line(vis_image, tuple(corners[idx - 1]), tuple(corners[idx]), (0, 255, 0), 2)

                    # Add tag ID text
                    center = tag.center.astype(int)
                    cv2.putText(
                        vis_image,
                        f"ID:{tag.tag_id}",
                        org=(center[0] - 20, center[1] - 10),
                        fontFace=cv2.FONT_HERSHEY_SIMPLEX,
                        fontScale=0.6,
                        color=(0, 0, 255),
                        thickness=2,
                    )

                    # Add distance text
                    distance = np.linalg.norm(tag.pose_t)
                    pos = detections[tag.tag_id]["pose"]["position"]

                    cv2.putText(
                        vis_image,
                        f"x:{pos[0]:.2f} y:{pos[1]:.2f} z:{pos[2]:.2f}",
                        org=(center[0] - 80, center[1] + 70),
                        fontFace=cv2.FONT_HERSHEY_SIMPLEX,
                        fontScale=0.5,
                        color=(255, 0, 0),
                        thickness=1,
                    )

                    cv2.putText(
                        vis_image,
                        f"{distance:.2f}m",
                        org=(center[0] - 40, center[1] + 30),
                        fontFace=cv2.FONT_HERSHEY_SIMPLEX,
                        fontScale=0.5,
                        color=(255, 0, 0),
                        thickness=1,
                    )

            return vis_image

        except Exception as e:
            print(f"[WARNING] Failed to save visualization: {e}")
            return bgr_image_np

    def start(self):
        """Start the camera stream"""
        cmd = self.get_gstreamer_command()
        print(f"Starting GStreamer: {' '.join(cmd)}")

        try:
            self.process = subprocess.Popen(cmd, stderr=subprocess.PIPE, bufsize=0)

            self.running = True

            # Start frame reading thread
            self.frame_thread = threading.Thread(target=self.frame_reader)
            self.frame_thread.daemon = True
            self.frame_thread.start()

            print(f"Camera started successfully on TCP port {self.tcp_port}!")
            return True

        except Exception as e:
            print(f"Error starting camera: {e}")
            return False

    def get_frame(self):
        """Get the latest frame"""
        try:
            frame = self.frame_queue.get_nowait()
            return True, frame
        except queue.Empty:
            return False, None

    def stop(self):
        """Stop the camera stream"""
        self.running = False

        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

        print("Camera stopped")

    def demo(self):
        """Demo function to display video"""
        if not self.start():
            print("Failed to start camera")
            return

        print("Press 'q' to quit")
        print("Waiting for frames... (this may take a few seconds)")

        # Setup signal handler for clean exit
        def signal_handler(sig, frame):
            print("\nStopping camera...")
            self.stop()
            cv2.destroyAllWindows()
            sys.exit(0)

        signal.signal(signal.SIGINT, signal_handler)

        try:
            frame_count = 0
            no_frame_count = 0

            while True:
                ret, frame = self.get_frame()

                if ret:
                    tags, detections = self.detect_apriltags(frame)  # Frame is BGR

                    vis_image = self.save_visualization_image(frame, tags, detections)
                    cv2.imshow(f"Camera {self.cam_id}", vis_image)
                    frame_count += 1
                    no_frame_count = 0

                    if frame_count % 30 == 0:  # Print every 30 frames
                        print(f"Frames received: {frame_count}")
                else:
                    no_frame_count += 1
                    if no_frame_count > 100:  # If no frames for a while
                        #print("No frames received for a while...")
                        no_frame_count = 0

                # Press 'q' to quit
                key = cv2.waitKey(30) & 0xFF  # Increased wait time
                if key == ord("q"):
                    break

        except KeyboardInterrupt:
            print("\nInterrupted by user")
        finally:
            self.stop()
            cv2.destroyAllWindows()


if __name__ == "__main__":
    print("=== TCP GStreamer Camera ===")

    # Test if gst-launch-1.0 is available
    try:
        result = subprocess.run(["gst-launch-1.0", "--version"], capture_output=True, text=True)
        print("GStreamer available ✅")
    except FileNotFoundError:
        print("GStreamer not found ❌")
        sys.exit(1)

    # Create and run camera
    cam = TCPGStreamerCamera(cam_id=1, width=640, height=480)
    cam.demo()
