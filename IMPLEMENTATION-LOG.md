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
