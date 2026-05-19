# scrcpy Python Client — Setup Knowledge & Lessons Learned

## Overview

This document records the knowledge gained while building `scrcpy_client.py`, a Python script that connects to the scrcpy-server (v4.0) running on an Android device, receives the mirrored screen as decoded video frames, saves screenshots every 5 seconds, and sends programmatic tap/swipe events.

---

## Prerequisites

```
pip install numpy opencv-python av
```

- **numpy** — frame storage as arrays
- **opencv-python** — display window + screenshot saving
- **av (PyAV)** — H.264/H.265 decoding via ffmpeg bindings
- **scrcpy** installed (e.g. via `winget install Genymobile.scrcpy`) — provides the `scrcpy-server` jar
- **adb** available on PATH

---

## scrcpy 4.0 Protocol Summary

### Connection (Forward Tunnel Mode)

The Python client uses **forward mode** (`tunnel_forward=true`), meaning:

1. Client runs `adb forward tcp:27183 localabstract:scrcpy_<SCID>`
2. Server starts a `LocalServerSocket` on the device and listens
3. Client connects TCP sockets to `127.0.0.1:27183` (adb forwards to the device)

Socket connection order (with `audio=false`):

| Order | Socket  | Purpose |
|-------|---------|---------|
| 1st   | Video   | Receives H.264 video stream |
| 2nd   | Control | Sends touch/key events, receives clipboard |

### Data sent on the first socket (video)

| Step | Data | Size |
|------|------|------|
| 1 | Dummy byte (`0x00`) | 1 byte |
| 2 | Device name (null-padded UTF-8) | 64 bytes |

### Video stream format

After the device meta, the video socket sends:

1. **Codec ID** — 4 bytes big-endian (e.g. `0x68323634` = `"h264"`)
2. **Session packets** (12 bytes each, MSB of byte 0 = 1) — contain video width/height
3. **Media packets** (12-byte header + payload) — contain encoded frame data

```
Session packet (12 bytes):
  byte 0:    0x80 (session flag)
  bytes 1-3: padding
  bytes 4-7: video width  (u32 BE)
  bytes 8-11: video height (u32 BE)

Media packet header (12 bytes):
  bytes 0-7: PTS with flags (u64 BE)
    bit 63: media packet flag (0)
    bit 62: config packet flag
    bit 61: key frame flag
    bits 0-60: PTS value
  bytes 8-11: payload size (u32 BE)
  followed by: raw encoded bytes (payload size)
```

### Control message: Touch Event (32 bytes)

```
Byte layout (all big-endian):
  byte  0:     message type = 0x02
  byte  1:     action (0=DOWN, 1=UP, 2=MOVE)
  bytes 2-9:   pointer_id (u64)
  bytes 10-13: x position (u32)
  bytes 14-17: y position (u32)
  bytes 18-19: screen width (u16)
  bytes 20-21: screen height (u16)
  bytes 22-23: pressure (u16 fixed-point, 0xFFFF = 1.0)
  bytes 24-27: action_button (u32)
  bytes 28-31: buttons (u32)
```

Python serialization using `struct.pack`:
```python
struct.pack(
    ">B B Q I I H H H I I",
    0x02,          # msg type
    action,        # 0=DOWN, 1=UP, 2=MOVE
    pointer_id,    # 0xFFFFFFFFFFFFFFFE for generic finger
    x, y,          # pixel coordinates
    screen_w, screen_h,
    pressure_u16,  # int(pressure * 0xFFFF)
    action_button, # AMOTION_EVENT_BUTTON_PRIMARY = 1
    buttons,       # bitmask of held buttons
)
```

**Verified**: The Python output matches the scrcpy C test vector byte-for-byte (see `test_protocol.py`).

---

## Bug Encountered & Fix

### Symptom

The client would **hang indefinitely** after printing:

```
  Connecting video socket...
  Received dummy byte: 0x00
```

It was stuck trying to `recv()` the 64-byte device name.

### Root Cause

**Socket connection ordering was wrong.** The original code:

```python
# WRONG ORDER:
1. Connect video socket
2. Read dummy byte (1 byte)        ← OK, sent immediately on accept
3. Read device meta (64 bytes)     ← HANGS HERE
4. Connect control socket
```

The server's `DesktopConnection.open()` method accepts **all** sockets inside a single `LocalServerSocket` block **before returning**:

```java
// Server-side (DesktopConnection.java)
try (LocalServerSocket localServerSocket = new LocalServerSocket(socketName)) {
    if (video) {
        videoSocket = localServerSocket.accept();
        // sends dummy byte immediately
    }
    if (control) {
        controlSocket = localServerSocket.accept();  // ← BLOCKS until client connects
    }
}
// Only AFTER open() returns does sendDeviceMeta() get called
```

The `sendDeviceMeta()` call happens **after** `open()` returns, which only happens after **all** sockets are accepted. Since the client hadn't connected the control socket yet, the server was still waiting inside `open()`, and the 64-byte device name was never sent.

### Fix

Connect **all sockets first**, then read the device meta:

```python
# CORRECT ORDER:
1. Connect video socket
2. Read dummy byte (1 byte)        ← sent immediately on accept
3. Connect control socket          ← server can now finish open()
4. Read device meta (64 bytes)     ← NOW the server has sent it
```

```python
def _connect_sockets(self):
    # Video socket (first)
    self.video_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    self.video_socket.connect(("127.0.0.1", self.port))
    dummy = recv_exactly(self.video_socket, 1)  # dummy byte, OK

    # Control socket (second) — MUST connect before reading device meta!
    self.control_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    self.control_socket.connect(("127.0.0.1", self.port))

    # NOW read device meta (server sends it after all sockets are accepted)
    device_meta = recv_exactly(self.video_socket, DEVICE_NAME_FIELD_LENGTH)
```

### Key Insight

> In scrcpy's forward tunnel mode, the **dummy byte** is sent immediately when a socket is accepted, but the **device meta** is only sent after **all** sockets have been accepted. Any client implementation must connect all required sockets before attempting to read the device name.

---

## File Reference

| File | Purpose |
|------|---------|
| `scrcpy_client.py` | Main Python client — video receive, decode, screenshot, tap control |
| `test_protocol.py` | Byte-level verification against scrcpy C test vectors |
| `scrcpy_develop.md` | Official scrcpy developer documentation (protocol reference) |
| `scrcpy_setup.md` | This file — setup knowledge and lessons learned |

---

## Usage

### Standalone (interactive display + auto-screenshot)
```bash
python scrcpy_client.py
# Shows mirrored screen in OpenCV window
# Click to tap, press 'q' to quit
# Screenshots saved to ./screenshots/ every 5 seconds
```

### Programmatic (for DRL agent)
```python
from scrcpy_client import ScrcpyClient

client = ScrcpyClient(max_size=0)  # 0 = no downscale
client.start()

# Get current screen as numpy BGR array
frame = client.get_frame()  # shape: (H, W, 3)

# Tap at device pixel coordinates
client.tap(540, 1170)

# Swipe
client.swipe(540, 1500, 540, 500, duration_ms=300)

# Save screenshot
client.save_screenshot("my_screenshot.png")

client.stop()
```
