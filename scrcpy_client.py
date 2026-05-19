"""
scrcpy Python Client
====================
Connects to scrcpy-server running on an Android device via adb forward,
receives the H.264 video stream, decodes frames, saves screenshots every
5 seconds, and provides programmatic tap control.

Prerequisites:
    pip install numpy opencv-python av

Usage:
    1. Make sure your device is connected via USB and adb is available.
    2. Run: python scrcpy_client.py
    3. A window will show the mirrored screen. Press 'q' to quit.
    4. Screenshots are saved to ./screenshots/ every 5 seconds.
    5. Click on the OpenCV window to send a tap to the device.
"""

import socket
import struct
import subprocess
import threading
import time
import os
import sys
import random
import signal
import numpy as np

try:
    import cv2
except ImportError:
    print("ERROR: opencv-python is required. Install with: pip install opencv-python")
    sys.exit(1)

try:
    import av
except ImportError:
    print("ERROR: PyAV is required. Install with: pip install av")
    sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
# Constants matching scrcpy 4.0 protocol
# ─────────────────────────────────────────────────────────────────────────────

SCRCPY_VERSION = "4.0"
DEVICE_NAME_FIELD_LENGTH = 64

# Control message types (enum values from control_msg.h)
SC_CONTROL_MSG_TYPE_INJECT_KEYCODE       = 0
SC_CONTROL_MSG_TYPE_INJECT_TEXT          = 1
SC_CONTROL_MSG_TYPE_INJECT_TOUCH_EVENT   = 2
SC_CONTROL_MSG_TYPE_INJECT_SCROLL_EVENT  = 3
SC_CONTROL_MSG_TYPE_BACK_OR_SCREEN_ON    = 4

# Android MotionEvent actions
AMOTION_EVENT_ACTION_DOWN = 0
AMOTION_EVENT_ACTION_UP   = 1
AMOTION_EVENT_ACTION_MOVE = 2

# Android MotionEvent buttons
AMOTION_EVENT_BUTTON_PRIMARY = 1 << 0

# Pointer IDs
SC_POINTER_ID_GENERIC_FINGER = 0xFFFFFFFFFFFFFFFF - 1  # UINT64_C(-2)

# Codec IDs
CODEC_H264 = 0x68323634
CODEC_H265 = 0x68323635

SCREENSHOT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "screenshots")


# ─────────────────────────────────────────────────────────────────────────────
# Utility: float <-> fixed-point conversion matching scrcpy's sc_float_to_u16fp
# ─────────────────────────────────────────────────────────────────────────────

def float_to_u16fp(f: float) -> int:
    """Convert a float in [0.0, 1.0] to a u16 fixed-point value."""
    if f <= 0:
        return 0
    if f >= 1:
        return 0xFFFF
    return int(f * 0xFFFF)


# ─────────────────────────────────────────────────────────────────────────────
# ADB helpers
# ─────────────────────────────────────────────────────────────────────────────

def adb_run(args: list[str], check=True) -> subprocess.CompletedProcess:
    """Run an adb command and return the result."""
    cmd = ["adb"] + args
    print(f"  [ADB] {' '.join(cmd)}")
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def find_scrcpy_server_jar() -> str:
    """Find the scrcpy-server jar from the installed scrcpy package."""
    # Common install locations on Windows (winget)
    search_paths = [
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"),
        os.path.expandvars(r"%PROGRAMFILES%\scrcpy"),
        os.path.expandvars(r"%PROGRAMFILES(x86)%\scrcpy"),
    ]
    for base in search_paths:
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            for f in files:
                if f == "scrcpy-server" or f == "scrcpy-server.jar":
                    return os.path.join(root, f)
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Control message serialization (matching scrcpy 4.0 binary protocol exactly)
# ─────────────────────────────────────────────────────────────────────────────

def serialize_touch_event(action: int, x: int, y: int,
                          screen_width: int, screen_height: int,
                          pointer_id: int = SC_POINTER_ID_GENERIC_FINGER,
                          pressure: float = 1.0,
                          action_button: int = AMOTION_EVENT_BUTTON_PRIMARY,
                          buttons: int = AMOTION_EVENT_BUTTON_PRIMARY) -> bytes:
    """
    Serialize an INJECT_TOUCH_EVENT control message (32 bytes total).

    Layout (from test_control_msg_serialize.c):
        byte  0:     msg type (0x02)
        byte  1:     action (u8)
        bytes 2-9:   pointer_id (u64 big-endian)
        bytes 10-13: x (u32 big-endian)
        bytes 14-17: y (u32 big-endian)
        bytes 18-19: screen_width (u16 big-endian)
        bytes 20-21: screen_height (u16 big-endian)
        bytes 22-23: pressure (u16 fixed-point big-endian)
        bytes 24-27: action_button (u32 big-endian)
        bytes 28-31: buttons (u32 big-endian)
    """
    pressure_u16 = float_to_u16fp(pressure)
    return struct.pack(
        ">B B Q I I H H H I I",
        SC_CONTROL_MSG_TYPE_INJECT_TOUCH_EVENT,  # byte 0
        action,                                   # byte 1
        pointer_id,                               # bytes 2-9
        x,                                        # bytes 10-13
        y,                                        # bytes 14-17
        screen_width,                             # bytes 18-19
        screen_height,                            # bytes 20-21
        pressure_u16,                             # bytes 22-23
        action_button,                            # bytes 24-27
        buttons,                                  # bytes 28-31
    )


def serialize_back_or_screen_on(action: int = 0) -> bytes:
    """Serialize BACK_OR_SCREEN_ON (2 bytes)."""
    return struct.pack(">BB",
                       SC_CONTROL_MSG_TYPE_BACK_OR_SCREEN_ON,
                       action)


# ─────────────────────────────────────────────────────────────────────────────
# Socket helpers
# ─────────────────────────────────────────────────────────────────────────────

def recv_exactly(sock: socket.socket, n: int) -> bytes:
    """Receive exactly n bytes from the socket."""
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError(f"Connection closed (received {len(data)}/{n} bytes)")
        data += chunk
    return data


# ─────────────────────────────────────────────────────────────────────────────
# ScrcpyClient
# ─────────────────────────────────────────────────────────────────────────────

class ScrcpyClient:
    """
    Connects to scrcpy-server on an Android device, receives the video stream,
    decodes H.264 frames, and provides touch control.
    """

    def __init__(self, max_size: int = 0, port: int = 27183):
        self.max_size = max_size
        self.port = port
        self.scid = random.randint(0, 0x7FFFFFFF)

        self.video_socket: socket.socket = None
        self.control_socket: socket.socket = None

        self.device_name: str = ""
        self.video_width: int = 0
        self.video_height: int = 0

        self.latest_frame: np.ndarray = None
        self.frame_lock = threading.Lock()

        self._running = False
        self._server_process: subprocess.Popen = None
        self._video_thread: threading.Thread = None

    # ── Connection ────────────────────────────────────────────────────────

    def _push_and_start_server(self):
        """Push scrcpy-server to the device and start it via adb shell."""
        jar_path = find_scrcpy_server_jar()
        if jar_path is None:
            print("ERROR: Cannot find scrcpy-server. Make sure scrcpy is installed.")
            sys.exit(1)
        print(f"  Found scrcpy-server at: {jar_path}")

        # Push the server jar to the device
        adb_run(["push", jar_path, "/data/local/tmp/scrcpy-server.jar"])

        # Set up forward tunnel
        socket_name = f"scrcpy_{self.scid:08x}"
        adb_run(["forward", f"tcp:{self.port}", f"localabstract:{socket_name}"])

        # Build server command line
        # We use tunnel_forward=true so the device listens and we connect.
        # We disable audio to simplify (only video + control).
        server_cmd = [
            "adb", "shell",
            f"CLASSPATH=/data/local/tmp/scrcpy-server.jar",
            "app_process", "/", "com.genymobile.scrcpy.Server",
            SCRCPY_VERSION,
            f"scid={self.scid:08x}",
            "log_level=info",
            "tunnel_forward=true",
            "audio=false",
            "video=true",
            "control=true",
            "send_device_meta=true",
            "send_frame_meta=true",
            "send_dummy_byte=true",
            "send_stream_meta=true",
        ]
        if self.max_size > 0:
            server_cmd.append(f"max_size={self.max_size}")

        print(f"  [ADB] {' '.join(server_cmd)}")
        self._server_process = subprocess.Popen(
            server_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # Give the server a moment to start listening
        time.sleep(1.5)

    def _connect_sockets(self):
        """
        Connect the video and control sockets.
        Order: video, then control (audio is disabled).

        IMPORTANT: The server's DesktopConnection.open() accepts ALL sockets
        inside a LocalServerSocket block before returning. sendDeviceMeta()
        is only called AFTER open() returns. So we must connect ALL sockets
        first, then read the device meta from the first socket.
        """
        # ── Video socket (first socket) ──────────────────────────────────
        print("  Connecting video socket...")
        self.video_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.video_socket.connect(("127.0.0.1", self.port))

        # Forward mode: first socket receives a dummy byte immediately on accept
        dummy = recv_exactly(self.video_socket, 1)
        print(f"  Received dummy byte: 0x{dummy[0]:02x}")

        # ── Control socket (second socket, since audio is disabled) ──────
        # Must connect BEFORE reading device meta, because the server waits
        # for all sockets to be accepted before sending device meta.
        print("  Connecting control socket...")
        self.control_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.control_socket.connect(("127.0.0.1", self.port))
        print("  Control socket connected.")

        # ── Now read device meta (sent after all sockets are accepted) ───
        device_meta = recv_exactly(self.video_socket, DEVICE_NAME_FIELD_LENGTH)
        self.device_name = device_meta.split(b"\x00")[0].decode("utf-8", errors="replace")
        print(f"  Device name: {self.device_name}")

    # ── Video stream parsing ──────────────────────────────────────────────

    def _read_video_stream(self):
        """
        Read the video stream from the video socket, decode H.264 with PyAV,
        and store the latest frame.
        """
        try:
            # 1) Read codec id (4 bytes, big-endian)
            codec_data = recv_exactly(self.video_socket, 4)
            codec_id = struct.unpack(">I", codec_data)[0]
            codec_name_bytes = struct.pack(">I", codec_id)
            codec_name = codec_name_bytes.replace(b"\x00", b"").decode("ascii", errors="replace")
            print(f"  Video codec: {codec_name} (0x{codec_id:08x})")

            if codec_id == CODEC_H264:
                decoder_name = "h264"
            elif codec_id == CODEC_H265:
                decoder_name = "hevc"
            else:
                print(f"  WARNING: Unknown codec 0x{codec_id:08x}, assuming H.264")
                decoder_name = "h264"

            # Create PyAV codec context for decoding
            codec = av.CodecContext.create(decoder_name, "r")

            while self._running:
                # 2) Read 12-byte header
                header = recv_exactly(self.video_socket, 12)

                # Check if this is a session packet (MSB of first byte = 1)
                if header[0] & 0x80:
                    # Session packet: 12 bytes
                    # bytes 0-3: flags (MSB=1 for session, LSB of byte 3 = client resized)
                    # bytes 4-7: video width (u32 big-endian)
                    # bytes 8-11: video height (u32 big-endian)
                    self.video_width = struct.unpack(">I", header[4:8])[0]
                    self.video_height = struct.unpack(">I", header[8:12])[0]
                    print(f"  Video session: {self.video_width}x{self.video_height}")
                    continue

                # Media packet header:
                # bytes 0-7: PTS with flags (MSB bits: 0=media, C=config, K=keyframe)
                # bytes 8-11: packet size (u32 big-endian)
                pts_with_flags = struct.unpack(">Q", header[0:8])[0]
                packet_size = struct.unpack(">I", header[8:12])[0]

                is_config = bool(pts_with_flags & (1 << 62))
                is_keyframe = bool(pts_with_flags & (1 << 61))
                pts = pts_with_flags & ((1 << 61) - 1)

                if packet_size == 0:
                    continue

                # 3) Read the raw packet payload
                raw_data = recv_exactly(self.video_socket, packet_size)

                # 4) Decode the packet
                try:
                    packet = av.Packet(raw_data)
                    packet.pts = pts
                    packet.dts = pts
                    if is_keyframe:
                        packet.is_keyframe = True

                    frames = codec.decode(packet)
                    for frame in frames:
                        # Convert to numpy BGR for OpenCV
                        img = frame.to_ndarray(format="bgr24")
                        with self.frame_lock:
                            self.latest_frame = img
                except av.error.InvalidDataError:
                    # Might happen on config packets or corrupt data
                    pass
                except Exception as e:
                    if self._running:
                        print(f"  Decode error: {e}")

        except ConnectionError as e:
            if self._running:
                print(f"  Video stream ended: {e}")
        except Exception as e:
            if self._running:
                print(f"  Video stream error: {e}")

    # ── Control ───────────────────────────────────────────────────────────

    def tap(self, x: int, y: int, duration_ms: int = 50):
        """
        Send a tap (touch down + touch up) at pixel coordinates (x, y)
        on the device screen.
        """
        if self.control_socket is None:
            print("  ERROR: Control socket not connected")
            return
        if self.video_width == 0 or self.video_height == 0:
            print("  ERROR: Video dimensions not yet known")
            return

        print(f"  TAP ({x}, {y}) on {self.video_width}x{self.video_height}")

        # ACTION_DOWN with finger pointer, pressure=1.0
        msg_down = serialize_touch_event(
            action=AMOTION_EVENT_ACTION_DOWN,
            x=x, y=y,
            screen_width=self.video_width,
            screen_height=self.video_height,
            pointer_id=SC_POINTER_ID_GENERIC_FINGER,
            pressure=1.0,
            action_button=AMOTION_EVENT_BUTTON_PRIMARY,
            buttons=AMOTION_EVENT_BUTTON_PRIMARY,
        )
        self.control_socket.sendall(msg_down)

        time.sleep(duration_ms / 1000.0)

        # ACTION_UP with pressure=0.0
        msg_up = serialize_touch_event(
            action=AMOTION_EVENT_ACTION_UP,
            x=x, y=y,
            screen_width=self.video_width,
            screen_height=self.video_height,
            pointer_id=SC_POINTER_ID_GENERIC_FINGER,
            pressure=0.0,
            action_button=AMOTION_EVENT_BUTTON_PRIMARY,
            buttons=0,
        )
        self.control_socket.sendall(msg_up)

    def swipe(self, x1: int, y1: int, x2: int, y2: int,
              duration_ms: int = 300, steps: int = 20):
        """
        Send a swipe gesture from (x1,y1) to (x2,y2).
        """
        if self.control_socket is None or self.video_width == 0:
            print("  ERROR: Not ready for swipe")
            return

        print(f"  SWIPE ({x1},{y1}) -> ({x2},{y2})")

        # ACTION_DOWN at start
        msg = serialize_touch_event(
            AMOTION_EVENT_ACTION_DOWN, x1, y1,
            self.video_width, self.video_height,
            pointer_id=SC_POINTER_ID_GENERIC_FINGER,
            pressure=1.0,
            action_button=AMOTION_EVENT_BUTTON_PRIMARY,
            buttons=AMOTION_EVENT_BUTTON_PRIMARY,
        )
        self.control_socket.sendall(msg)

        # Intermediate MOVE events
        delay = duration_ms / 1000.0 / steps
        for i in range(1, steps + 1):
            t = i / steps
            cx = int(x1 + (x2 - x1) * t)
            cy = int(y1 + (y2 - y1) * t)
            msg = serialize_touch_event(
                AMOTION_EVENT_ACTION_MOVE, cx, cy,
                self.video_width, self.video_height,
                pointer_id=SC_POINTER_ID_GENERIC_FINGER,
                pressure=1.0,
                action_button=0,
                buttons=AMOTION_EVENT_BUTTON_PRIMARY,
            )
            self.control_socket.sendall(msg)
            time.sleep(delay)

        # ACTION_UP at end
        msg = serialize_touch_event(
            AMOTION_EVENT_ACTION_UP, x2, y2,
            self.video_width, self.video_height,
            pointer_id=SC_POINTER_ID_GENERIC_FINGER,
            pressure=0.0,
            action_button=AMOTION_EVENT_BUTTON_PRIMARY,
            buttons=0,
        )
        self.control_socket.sendall(msg)

    # ── Screenshot ────────────────────────────────────────────────────────

    def get_frame(self) -> np.ndarray | None:
        """Get the latest decoded frame as a numpy BGR array, or None."""
        with self.frame_lock:
            if self.latest_frame is not None:
                return self.latest_frame.copy()
        return None

    def save_screenshot(self, path: str = None) -> str | None:
        """Save current frame to disk. Returns the file path or None."""
        frame = self.get_frame()
        if frame is None:
            return None
        if path is None:
            os.makedirs(SCREENSHOT_DIR, exist_ok=True)
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            path = os.path.join(SCREENSHOT_DIR, f"screen_{timestamp}.png")
        cv2.imwrite(path, frame)
        print(f"  Screenshot saved: {path}")
        return path

    # ── Main lifecycle ────────────────────────────────────────────────────

    def start(self):
        """Push server, connect, and start reading the video stream."""
        print("=" * 60)
        print("  scrcpy Python Client")
        print("=" * 60)

        self._running = True

        print("\n[1/3] Pushing server and starting...")
        self._push_and_start_server()

        print("\n[2/3] Connecting sockets...")
        self._connect_sockets()

        print("\n[3/3] Starting video stream reader...")
        self._video_thread = threading.Thread(target=self._read_video_stream, daemon=True)
        self._video_thread.start()

        print("\n  Ready! Waiting for first frame...\n")

    def stop(self):
        """Shutdown gracefully."""
        print("\n  Shutting down...")
        self._running = False

        if self.video_socket:
            try:
                self.video_socket.close()
            except Exception:
                pass
        if self.control_socket:
            try:
                self.control_socket.close()
            except Exception:
                pass

        if self._server_process:
            self._server_process.terminate()
            try:
                self._server_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._server_process.kill()

        # Remove the adb forward
        try:
            adb_run(["forward", "--remove", f"tcp:{self.port}"], check=False)
        except Exception:
            pass

        print("  Stopped.")

    def run_display_loop(self, screenshot_interval: float = 5.0):
        """
        Main loop: display frames in an OpenCV window, save screenshots
        every `screenshot_interval` seconds, and handle mouse clicks as taps.
        """
        window_name = f"scrcpy - {self.device_name}"
        cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)

        # Mouse callback for tap-on-click
        click_coords = {}

        def on_mouse(event, x, y, flags, param):
            if event == cv2.EVENT_LBUTTONDOWN:
                click_coords["x"] = x
                click_coords["y"] = y
                click_coords["action"] = "tap"

        cv2.setMouseCallback(window_name, on_mouse)

        last_screenshot_time = time.time()
        frame_count = 0

        print("  Controls:")
        print("    - Click on the window to tap on the device")
        print("    - Press 'q' to quit")
        print(f"    - Screenshots saved every {screenshot_interval}s to {SCREENSHOT_DIR}")
        print()

        try:
            while self._running:
                frame = self.get_frame()
                if frame is not None:
                    # Scale coordinates if window is resized
                    display_frame = frame.copy()
                    frame_h, frame_w = frame.shape[:2]

                    # Handle click events
                    if "action" in click_coords:
                        mx = click_coords.pop("x")
                        my = click_coords.pop("y")
                        click_coords.pop("action")

                        # Get the actual window size to compute coordinate mapping
                        # OpenCV mouse coords are relative to the displayed image,
                        # which cv2.imshow auto-fits. We need to map to device coords.
                        # Since we use WINDOW_NORMAL, the coords from the callback
                        # already correspond to the image pixel coords after resize.
                        # We need to map from displayed size to actual frame size.
                        try:
                            win_rect = cv2.getWindowImageRect(window_name)
                            win_w, win_h = win_rect[2], win_rect[3]
                            if win_w > 0 and win_h > 0:
                                dev_x = int(mx * frame_w / win_w)
                                dev_y = int(my * frame_h / win_h)
                            else:
                                dev_x, dev_y = mx, my
                        except Exception:
                            dev_x, dev_y = mx, my

                        # Clamp to valid range
                        dev_x = max(0, min(dev_x, self.video_width - 1))
                        dev_y = max(0, min(dev_y, self.video_height - 1))

                        # Send tap in a separate thread to avoid blocking
                        threading.Thread(
                            target=self.tap, args=(dev_x, dev_y), daemon=True
                        ).start()

                    cv2.imshow(window_name, display_frame)
                    frame_count += 1

                # Save screenshot periodically
                now = time.time()
                if now - last_screenshot_time >= screenshot_interval:
                    self.save_screenshot()
                    last_screenshot_time = now

                # Check for 'q' key
                key = cv2.waitKey(16) & 0xFF  # ~60fps
                if key == ord("q"):
                    break

        except KeyboardInterrupt:
            pass
        finally:
            cv2.destroyAllWindows()


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────────────

def main():
    client = ScrcpyClient(max_size=0)

    # Handle Ctrl+C gracefully
    def signal_handler(sig, frame):
        client.stop()
        sys.exit(0)
    signal.signal(signal.SIGINT, signal_handler)

    try:
        client.start()
        client.run_display_loop(screenshot_interval=5.0)
    finally:
        client.stop()


if __name__ == "__main__":
    main()
