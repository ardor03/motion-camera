# Motion Camera repository guide

## What this project does

Motion Camera turns an Android phone or another video source into a motion recorder.

The Linux computer does the important recording work:

1. It receives or reads video.
2. It keeps a short rolling history of video.
3. It checks a selected rectangle for movement.
4. It saves a clip with video from before and after the movement.
5. It records information about the saved clip in SQLite.

The phone has two jobs when the native Android app is used:

- capture the camera image;
- send short H.264 MP4 segments to Linux.

The saved clip contains the full camera frame. The selected rectangle only controls where motion is detected.

## The simplest mental model

```text
camera source
    |
    v
video segments + timestamps
    |
    v
motion detector -> EventClock -> clip exporter
                                  |
                                  +-> clips/YYYY-MM-DD/*.mp4
                                  +-> events.sqlite3
```

There are two ways for video to enter the Linux side:

| Source | Linux component | Direction of video |
| --- | --- | --- |
| Motion Camera Android app | `receiver.py` | Phone pushes segments to Linux over HTTP |
| RTSP camera app | `recorder.py` | Linux pulls the RTSP stream |
| HTTP(S) MJPEG camera app | `recorder.py` | Linux pulls MJPEG and converts it to H.264 |
| Local H.264 video file | `recorder.py` | Linux reads the file |

After the video reaches Linux, the detection and export ideas are shared. The native receiver directly uses the same `Detector`, `EventClock`, and `Archive` classes that the standalone recorder uses.

## Repository map

### Main Python programs

| File | Purpose |
| --- | --- |
| `launch.py` | Creates or reuses `.venv`, installs the pinned dependencies, and starts the browser control panel. |
| `control.py` | Stores desktop profiles, validates settings, starts/stops a backend process, and contains the Tkinter desktop UI. |
| `web_control.py` | Provides the browser version of the control panel. It uses the worker logic from `control.py`. |
| `recorder.py` | Reads a file or live RTSP/MJPEG source, creates one-second segments, detects motion, and exports clips. |
| `receiver.py` | Accepts H.264 segments from the Android app, handles pairing, detects motion, serves a receiver dashboard, and exports clips. |
| `events.py` | Decides when motion starts and ends, adds the 15-second context, and splits very long events into parts. |
| `gpu.py` | Provides the OpenCL motion detector used when GPU mode is selected. |
| `capture_state.py` | Marks active capture folders so an interrupted process does not accidentally delete recoverable footage. |
| `diagnostics.py` | Creates rotating component logs and reports failures and worker exits. |

### Android files

| File | Purpose |
| --- | --- |
| `android/src/MonitorActivity.java` | Main phone screen: receiver address, pairing code, preview, zone selection, and camera controls. |
| `android/src/CameraService.java` | Foreground service that owns Camera2, H.264 encoding, segment creation, retries, and uploads. |
| `android/src/Wire.java` | Small HTTP client for pairing, segment upload, and session ending. |
| `android/src/PreviewTarget.java` | Keeps the local camera preview surface alive while camera sessions change. |
| `android/src/CameraControls.java` | Applies supported contrast, focus, night-mode, and grayscale settings. |
| `android/build.py` | Builds the APK with the local Android SDK and signing key. |

### Tests and examples

| Path | What it covers |
| --- | --- |
| `tests/test_engine.py` | Capture command creation, processor selection, timestamps, motion timing, export, and recovery behavior. |
| `tests/test_recorder.py` | File-based recording and frame-accurate clip checks. |
| `tests/test_long_events.py` | Long events, overlapping parts, buffer limits, and abandoned-buffer cleanup. |
| `tests/test_phone.py` | Phone upload protocol and receiver-to-clip integration. |
| `tests/test_pairing.py` | Pairing code validation, expiry, reuse, and attempt limits. |
| `tests/test_reconnect.py` | Reconnecting live sources and preserving playable clips. |
| `tests/test_control.py` | Profile validation and desktop worker behavior. |
| `tests/test_receiver_ui.py` | Receiver dashboard and configuration endpoints. |
| `tests/test_preview.py` | Live preview file behavior. |
| `tests/emulator_check.py` | Installed Android APK check using an emulator. |
| `examples/zone-demo.mp4` | Small video fixture for trying the recorder without a phone. |

## How a normal run starts

The recommended command is:

```sh
python3.12 launch.py
```

`launch.py` checks for FFmpeg, creates `.venv` if needed, installs the requirements when their fingerprint changes, and starts `control.py --web`.

The browser panel normally listens on `127.0.0.1:8767`. The panel saves named profiles in:

```text
~/.config/motion-camera/settings.json
```

If `XDG_CONFIG_HOME` is an absolute path, that directory is used instead.

When the user clicks **Start**, the panel builds one of these backend commands:

- `receiver.py` for the native Android source;
- `recorder.py` for RTSP or HTTP(S) MJPEG.

Only one profile worker is run at a time by the control panel. The backend runs as a child process, and the panel reads its output to update the displayed state.

## Processor modes

The detector can run in three modes:

- `cpu`: OpenCV MOG2 background subtraction and contour area checks;
- `gpu`: OpenCL motion kernels; startup fails if a usable GPU cannot be initialized;
- `auto`: try OpenCL first and fall back to CPU if OpenCL is unavailable.

The detector analyzes a downscaled image at roughly eight samples per second. It uses only the selected zone for the motion decision. The exported video is not cropped.

For live RTSP and MJPEG sources, FFmpeg also normalizes the stream into timestamped, one-second H.264 segments. GPU mode prefers `h264_nvenc` when FFmpeg can initialize it, then falls back to `libx264`.

## Motion event behavior

The event timing is implemented in `events.py`:

- two consecutive positive observations are needed to confirm motion;
- an event asks for 15 seconds before the first confirmed motion;
- it asks for 15 seconds after the last confirmed motion;
- a new nearby observation extends the same event;
- sustained motion is divided into parts after about 60 seconds of motion, while keeping context around the handoff.

The available history controls the actual result. If the source starts late, disconnects, or has a timestamp gap, the clip may be shorter than the requested 15-second margin. The database stores both requested and actual bounds so this can be checked.

## Files created while recording

For an output folder such as `recordings/`, the important files are:

```text
recordings/
├── clips/YYYY-MM-DD/         completed MP4 files grouped by local date
├── events.sqlite3            saved-event index
├── logs/                     recorder, receiver, or supervisor logs
├── preview.jpg               live IP-camera preview, when enabled
├── settings.json             receiver processing and retention settings
├── .pairing-key              reusable native-phone credential
├── buffer/<session>/         temporary standalone-recorder segments
└── phone-buffer/<session>/   acknowledged Android segments
```

Standalone recorder sessions normally remove their temporary `buffer/<session>` directory when they finish cleanly. The native receiver keeps its acknowledged phone segments while a session or recoverable event needs them, then removes them after export.

The desktop profile file is separate from the recording folder. It can contain camera URL credentials, so it is stored in a user-only configuration directory. The `.pairing-key` is also sensitive and should not be shared. Completed clips are retained for seven days by default; configure the retention period in the control panel or set it to zero to disable automatic deletion. Retention uses the timestamp in the clip filename and does not remove temporary capture buffers.

## Important SQLite fields

`events.sqlite3` contains an `events` table with these useful fields:

| Field | Meaning |
| --- | --- |
| `first_motion` | First confirmed motion time on the capture timeline. |
| `last_motion` | Last confirmed motion time on the capture timeline. |
| `requested_start`, `requested_end` | Event time plus the requested context. |
| `actual_start`, `actual_end` | Bounds actually present in the exported clip. |
| `complete` | `1` when the requested range is covered; `0` when the clip is partial. |
| `clip` | Relative path such as `clips/2026-12-26/2026-12-26_14-30-05-123456.mp4`. |

The times are relative to the video session, not wall-clock timestamps.

## Useful commands

Run the standalone recorder against the included example:

```sh
python recorder.py examples/zone-demo.mp4 \
  --output demo-recordings \
  --zone 0.5 0 1 1 \
  --processor auto
```

Run the native receiver directly:

```sh
python receiver.py --output recordings --processor auto
```

Run the tests:

```sh
python -m unittest discover -s tests -v
```

Build the Android APK:

```sh
python android/build.py
```

Inspect recent saved events:

```sh
sqlite3 -header -column recordings/events.sqlite3 \
  'SELECT first_motion,last_motion,actual_start,actual_end,complete,clip FROM events ORDER BY rowid DESC LIMIT 5;'
```

## Where to look when something fails

Start with the log that matches the active path:

- `logs/recorder.log`: FFmpeg input, segment creation, reconnects, disk checks, and exports for file/RTSP/MJPEG sources;
- `logs/receiver.log`: pairing, uploads, sequence gaps, detector status, and native-phone exports;
- `logs/supervisor.log`: control-panel worker exit status and whether Stop was requested.

Then check `events.sqlite3` for requested versus actual clip bounds. A missing or short clip is often explained by a short history buffer, a camera disconnect, a zone change, or the disk reserve being reached.

For the native phone path, the most useful source files are `receiver.py` and `android/src/CameraService.java`. For an IP-camera path, start with `control.py`, `recorder.py`, and the relevant recorder log.

## Current verification boundary

The automated tests exercise generated media, real HTTP connections, pairing, reconnects, GPU detection where available, and an emulator-based Android path. The implementation log notes that physical-phone camera controls and long unattended deployment runs still need hardware verification.
