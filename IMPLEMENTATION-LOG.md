# Implementation log

## 5 December 2026

### 1. Reviewed the design

The architecture supports the requested workflow. Before implementing the recorder, clarified two timing rules.

- Two movements more than 15 seconds apart can create distinct events whose saved clips overlap. The buffer must retain shared footage after exporting the first clip.
- The first positive observation can land just before the quiet deadline and its confirming observation just after. Use the first observation to determine whether to extend the event.

The selected rectangle controls detection. Saved clips retain the full image. Startup and an early end of the stream can shorten either margin, so the index stores requested and actual bounds separately.

### 2. Built the recording worker

Implemented an FFmpeg segment writer, an OpenCV MOG2 detector, a timestamp-based event clock, MP4 export and SQLite indexing. Used FFmpeg in place of the proposed GStreamer for this milestone. Its segment list gives the recorder closed filenames and media timestamps, and allowed the same worker to be exercised with actual encoded files in this workspace. PyAV decodes those same segments for analysis.

The worker accepts normalized zone coordinates and either a file or an existing RTSP feed. It protects footage needed by an open event, checks exported duration and readability, and labels partial clips. FFmpeg and Python media dependencies used for verification were installed in the scratch directory.

### 3. Tested the timing and export path

The first media test exposed a path resolution issue when FFmpeg opened its concatenation manifest under a Windows directory containing a hash character. Changed export to run inside the session directory with relative filenames, then reran the suite.

| Check | Observed result |
|---|---|
| Four timing tests | Passed single-frame rejection, confirmation across the deadline, unconfirmed motion at the deadline and separate events with overlapping footage. |
| Three encoded-video tests | Passed outside-zone suppression, merged retriggers, overlapping clips and partial coverage at both ends of a short stream. Each exported frame matched its source frame. |
| Command-line run at 720p and 15 fps | A 45-second fixture included one movement on each side of the frame. Watching the right half produced one complete clip. Detected motion ran from 21.067 to 22.933 seconds. The saved MP4 covered 6.000 to 38.000 seconds. |

All seven automated tests and the separate command-line check ran on Windows. The media tests used generated H.264 video.

### 4. Remaining implementation and verification

1. Verify the worker against an authenticated MediaMTX feed on the target Linux machine, including timestamp gaps and disconnects.
2. Build the Android foreground camera publisher and preview rectangle. Confirm zone alignment on the received frame and test screen locking on the intended phone.
3. Add zone acknowledgment, reconnect behavior, recoverable event state, retention and free-space limits. Measure analysis backlog and storage use during long events.
4. Run the doorway acceptance test and the planned 24-hour unattended test on the deployment hardware.

### 5. Prepared the GitHub setup guide

Embedded two screenshots extracted from the synthetic input and the exported clip. Included the matching H.264 demo, Linux setup commands, an RTSP example and an SQLite result check. Replayed the bundled demo in a fresh output directory and confirmed one complete event from 6.00 to 38.00 seconds. All seven tests passed again on Windows.

### 6. Implemented the native phone-to-Linux workflow

Added a signed Android APK, Camera2 capture and foreground service, H.264 chunk writer, bounded retry queue, receiver-backed preview and touch zone selection. Added a paired single-camera Linux receiver with history buffering, zone acknowledgment, event indexing, idle timeout, discontinuity handling, disk reserve and interrupted-event recovery. The native path uses direct HTTP on a trusted LAN. The existing file and RTSP routes remain available.

Built for Android API 26+ with Android SDK 35 and verified APK v2/v3 signing. Ran eleven tests locally, including the real Java upload client over a socket, a rejected key, a dropped segment and a receiver restart. The test client received the preview and produced a frame-matched full recording from 6 to 38 seconds. Added a Linux/Android emulator hardware-path check and documented installation, pairing, recording and troubleshooting. Physical-phone testing and an overnight run require deployment hardware.

### 7. Tested the installed APK on 6 December 2026

The hosted Ubuntu runner passed all 11 recorder and transport tests and rebuilt the Android source. The first installed-app camera test reached the pairing form, then the emulator's H.264 encoder rejected its configuration. Version 1.1 now selects sizes and encoders advertised by the device and can fall back to 640 × 480 or buffered YUV input.

With version 1.1, the emulator exhausted the available configurations without producing a keyframe. Updated the test to feed the known motion sequence into a Linux virtual webcam visible to Android. The acceptance check requires a receiver preview on the phone, a drawn zone and a decodable saved event with at least 15 seconds of video on both sides. [Android 1.1 test run](https://github.com/ardor03/motion-camera/actions/runs/47616867372)

The virtual webcam exposed a segment timing issue on the Android software encoder. Version 1.2 completed the phone-to-Linux preview round trip. The encoder then ran for over nine seconds without a new keyframe, preventing a complete recording. Version 1.3 explicitly requests sync frames, groups them into approximately one-second chunks, and uses independently encoded frames on the buffered fallback. [Android 1.2 test run](https://github.com/ardor03/motion-camera/actions/runs/47618707098)

### 8. Verified a complete Android-to-Linux recording

Fed a repeating, centered motion stimulus into the Android emulator's virtual webcam and sampled the incoming Linux buffer. The installed 1.3 APK paired with the receiver and displayed the returned preview. The test dragged a rectangle on the phone, applied it and verified the receiver's stored coordinates. Linux detected motion from 36.36 to 39.31 seconds and saved a full-frame MP4 from 21.18 to 54.86 seconds. The test decoded all 500 frames and checked at least 15 seconds of coverage on either side. The separate outside-zone replay and the other ten integration and recorder tests also passed. GitHub Actions archived the emulator screenshot and MP4. Physical-device and overnight tests remain open. [Run and logs](https://github.com/ardor03/motion-camera/actions/runs/47647230833) · [Evidence archive](https://github.com/ardor03/motion-camera/actions/runs/47647230833/artifacts/15986822493)

### 9. Version 2 implementation plan, 9 December 2026

Astra reviewed the capture, upload and recording paths. Smaller implementation workers took ownership of Android, Linux setup and pairing, and the processing engine.

| Problem | Design decision | Acceptance check |
| --- | --- | --- |
| Delayed display | Send Camera2 frames directly to a local preview alongside the encoder. Overlay the selection in encoded-frame coordinates. Keep the server JPEG as a fallback. | Verify live surface frames and a complete recording with the selected zone. |
| Camera settings | Apply contrast, manual focus, low-light and monochrome options through the camera capture request. Inspect capabilities per camera. | Keep unsupported controls disabled and check compatible capture paths. |
| Difficult pairing | Exchange a six-digit code for a reusable credential. Limit attempts and expire the code after ten minutes or one successful exchange. | Check wrong, expired, reused and valid codes plus legacy clients. |
| Backend configuration | Provide a desktop launcher with named profiles, storage selection, connection settings and start/stop controls. Run one camera per instance. | Save and reload profiles, validate inputs and verify the selected worker starts and stops. |
| Existing IP-camera apps | Let Linux pull an H.264 RTSP or multipart MJPEG stream from the phone. Share detection, timing and clip export with the native path. | Exercise stream ingestion and verify the stored clip. |
| GPU processing | Run motion analysis on an OpenCL GPU, expose the selected device, and fail visibly if strict GPU mode cannot initialize. | Run the motion fixture on a physical GPU, check outside-zone rejection and verify both 15-second margins. |

### 10. Implementation and verification, 10 December 2026

1. Built the Linux configuration window with private per-user profiles, a folder picker, source-specific settings, a zone diagram for IP cameras, processor selection and start/stop controls. Started the real receiver from the desktop UI, exchanged a six-digit PIN, regenerated it through a controlled restart and stopped the receiver cleanly.
2. Added a ten-minute, single-use pairing exchange with per-client and global attempt limits. Verified leading zeroes, expiry, reuse, concurrent exchanges and compatibility with existing phone credentials.
3. Added a local Android camera surface and a matching selection overlay alongside H.264 recording. Implemented capability-based focus, contrast, low-light and monochrome requests. Rebuilt version 2.0 from the final sources, checked v2/v3 signatures and verified that the published APK matched the local build.
4. Ran 27 local tests on Windows, including the desktop smoke check and the GPU fixture. OpenCL used an NVIDIA GeForce RTX 3050 Laptop GPU. Tested a missing runtime separately to verify strict GPU failure and Auto fallback.
5. Published the demo over RTSP/TCP on loopback with MediaMTX and pulled it through the GPU recorder. The exported clip decoded to 480 frames spanning 4.33 to 36.33 seconds for movement at 19.33 to 21.33 seconds.
6. Started the desktop worker against an HTTP multipart MJPEG test camera. GPU detection produced a 480-frame H.264 clip spanning 5.00 to 37.00 seconds for movement at 20.00 to 21.87 seconds. The short-stream test also verified partial export on stop.
7. Corrected a Linux test that rejected a valid movement at exactly the two-second warm-up boundary. The regression now inspects decoded video for the object's location at onset and verifies movement across frames. Added a virtual display to exercise the desktop UI in Ubuntu CI.
8. Verified all 27 tests locally. Ubuntu CI passed 26 tests, including the desktop check, and skipped the hardware GPU test. The separate installed-APK check verified PIN exchange, direct local preview, receiver acknowledgment and a selected zone. The 253 decoded frames covered 39.71 to 73.58 seconds, including 15.21 seconds before the first movement and 15.83 seconds after the last. The Android emulator used a synthetic webcam. Camera-specific controls and overnight use still need a physical phone. [Test run](https://github.com/ardor03/motion-camera/actions/runs/48472993603) · [Evidence archive](https://github.com/ardor03/motion-camera/actions/runs/48472993603/artifacts/16365834176)

## Stream stability and bounded buffering, 12 December 2026

1. Reproduced loss of an established IP-camera stream and a reconnect failure when FFmpeg encountered an existing preview JPEG. A real MJPEG server test drops two connections, rejects an intervening retry and checks that the recorder exports playable clips on both sides.
2. Added camera and encoder recovery to Android 2.1. Limited the upload queue to three segments and reduced allocations in the software encoder path. Verified the APK signature and the phone upload protocol.
3. Shared the IP-camera capture with the desktop preview. Released browser stream handlers after viewers disconnect, skipped unchanged JPEG reads and served saved clips in 64 KiB blocks.
4. Reduced idle history to approximately 16 seconds. A 175-second fixture with controlled motion observations produced three playable files with frame-by-frame matches. The retained segments covered at most 90 seconds during continuous motion. Recovery tests cover export retries and interrupted sessions. Cleanup preserves saved clips and buffers associated with a live process or recoverable footage.
5. Added rotating backend diagnostics, process exit reporting and instructions for both camera modes. Verified abnormal exit reporting and rotation to two backups. All 40 automated tests passed locally, including GPU detection.
6. The exact failure on the reported handset has no matching device log. The tests use synthetic media and real network connections. An overnight test on the handset is still needed.
