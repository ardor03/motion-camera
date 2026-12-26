# Motion Camera code flow

This document follows the order in which the main functions run. It is meant as a map for reading the code.

## Entry points

There are four common entry points:

| Command or action | First important function | Result |
| --- | --- | --- |
| `python launch.py` | `launch.main()` | Creates the environment and starts the browser control panel. |
| `python control.py` | `control.main()` | Starts the Tkinter desktop control panel. |
| `python control.py --web` | `web_control.main()` | Starts the browser control panel. |
| `python recorder.py ...` | `recorder.main()` | Runs the standalone file/RTSP/MJPEG recorder. |
| `python receiver.py ...` | `receiver.main()` | Runs the Android receiver and receiver dashboard. |
| Android **Connect camera** | `MonitorActivity.begin()` | Starts `CameraService` on the phone. |

## Flow 1: launch and control panel

```text
launch.main
  -> check FFmpeg
  -> create/reuse .venv
  -> install requirements when fingerprint changes
  -> exec control.py --web
       -> web_control.main
       -> ControlManager
       -> ThreadingHTTPServer
```

`launch.main()` does not perform recording itself. It prepares the Python environment and replaces the launcher process with the browser control panel process.

`web_control.ControlManager` loads profiles through `control.load_settings()`. If the settings file is missing or invalid, it starts with a default profile and shows a notice.

The browser handler in `web_control.py` maps requests to manager actions:

| Request | Manager method | What it does |
| --- | --- | --- |
| `GET /` | `dashboard()` | Builds the setup and status page. |
| `GET /api/status` | `ControlManager.status()` | Returns current state as JSON. |
| `GET /preview.mjpg` | `Handler.preview_stream()` | Streams changes to the live JPEG preview. |
| `POST /save` | `save_form()` | Validates and stores the selected profile. |
| `POST /start` | `start()` | Builds and starts the selected backend. |
| `POST /stop` | `stop()` | Requests a clean backend stop. |
| `POST /new` | `add_profile()` | Adds a named profile. |
| `POST /delete` | `delete_selected()` | Removes the selected profile when allowed. |

The page polls `/api/status` every second. This keeps the browser UI simple: the backend writes normal status lines, and the manager translates those lines into state fields.

## Flow 2: starting a backend

```text
ControlManager.start
  -> save_form
  -> worker_command
       -> validate source, output, zone, processor, port/URL
       -> choose receiver.py or recorder.py
  -> Worker.__init__
       -> subprocess.Popen
       -> background Worker.read thread
```

For the native Android source, `worker_command()` returns a command for `receiver.py` with `--bind`, `--port`, output, motion area, reserve, processor, and stop-file arguments.

For RTSP/MJPEG, it returns a command for `recorder.py`, passes the URL through `MOTION_CAMERA_URL`, and enables `preview.jpg` for the browser preview.

`Worker.read()` consumes combined stdout/stderr. `control.event_from_output()` turns recognizable lines into events such as:

- pairing PIN issued;
- processor selected;
- camera connected or reconnecting;
- receiver status changed;
- backend error.

The Tkinter UI polls the worker directly. The browser UI uses `ControlManager.monitor()` to do the same work in a background thread.

## Flow 3: standalone recorder startup

```text
recorder.main
  -> validate CLI arguments
  -> diagnostics.start(output, "recorder")
  -> resolve FFmpeg
  -> record(...)
       -> resolve_processor
       -> capture_encoder
       -> capture_command
       -> record_session
```

`resolve_processor()` returns CPU immediately for `cpu`. For `auto` or `gpu`, it calls `gpu.runtime()` to build the OpenCL program. Strict GPU mode raises an error when this cannot be done; auto mode logs a warning and selects CPU.

`capture_encoder()` chooses the video encoder for live sources. `capture_command()` then builds the FFmpeg command that writes one-second MP4 files and emits a CSV segment list on stdout.

## Flow 4: recorder session loop

```text
record_session
  -> create buffer/<session>
  -> create CaptureState
  -> create/open events.sqlite3
  -> start FFmpeg subprocess
  -> start capture_rows thread
  -> repeat:
       read one CSV segment row
       build Segment
       Detector.observations(segment)
       EventClock.observe(time, moving)
       Archive.save(event) when an event closes
       CaptureState.preserve(active-event state)
       Archive.expire(old history)
  -> save any event still active
  -> stop and wait for FFmpeg
  -> remove session on a clean finish
```

The `capture_rows()` thread reads FFmpeg's stdout and puts rows into a bounded queue. The main session loop owns the media processing and event state.

If a live source stops producing segments for 15 seconds, the session treats it as stalled. `record()` catches `CameraInterrupted`, waits with an increasing delay, and starts a new live session after a connected camera failure. A new session means a new history buffer.

## Flow 5: decoding and detection

```text
Detector.observations(segment)
  -> av.open(segment.path)
  -> require H.264 video
  -> decode each frame
  -> require timestamps and no B-frames
  -> require first frame to be a keyframe
  -> sample at most every 0.125 seconds
  -> resize analysis image
  -> GPU OpenCLMotion.apply(...) OR CPU Detector.moving(...)
  -> yield (capture_time, positive)
```

The CPU path crops the zone, applies the MOG2 background subtractor, finds contours, and returns true if any contour reaches `min_area`.

The GPU path is in `gpu.py`. It updates a per-pixel background and variance model, removes isolated mask pixels, adds the remaining moving pixels, and compares the total with `min_area`.

The detector marks about two seconds after a new frame shape as warm-up. It returns `positive=False` during warm-up.

## Flow 6: event timing

```text
Detector.observations
  -> EventClock.observe(t, positive)
       -> keep one positive sample as pending
       -> require a consecutive positive sample
       -> create Event(first, last)
       -> close after post-roll when motion stays quiet
       -> split long motion at PART_MOTION_SECONDS
  -> return a closed Event or None
```

`events.Event` calculates its requested range through properties:

```text
start = first - CONTEXT_SECONDS
end   = last + CONTEXT_SECONDS
```

The clock also exposes `history_cutoff()`. `Archive.expire()` uses that cutoff to delete old segment files while preserving the footage needed by an active or pending event.

## Flow 7: archive and export

```text
Archive.save(event)
  -> select buffered segments overlapping event.start..event.end
  -> check disk space
  -> write session/concat.txt
  -> run FFmpeg concat with stream copy
  -> open temporary MP4 with PyAV
  -> check video stream, first frame, and duration
  -> calculate complete flag
  -> move temporary file to clips/YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS-ffffff.mp4
  -> INSERT event row in events.sqlite3
```

The archive uses relative segment names in `concat.txt` and runs FFmpeg with the session directory as its working directory. This keeps the concat manifest portable and avoids putting full paths into the manifest.

The row is inserted only after the output has been validated and moved into its date folder under `clips/`.

## Flow 8: native receiver startup

```text
receiver.main
  -> parse arguments
  -> load output/settings.json
  -> resolve FFmpeg and processor
  -> create Server and Receiver
  -> create/read output/.pairing-key
  -> create one-time Pairing code
  -> serve HTTP requests
  -> Server.service_actions calls Receiver.idle()
  -> on shutdown Receiver.stop()
```

`Receiver.__init__()` also checks `phone-buffer/` for a journaled active event. If it finds one, it rebuilds the event from acknowledged segment files before closing or exporting the recovered stream.

## Flow 9: phone pairing

```text
MonitorActivity.begin
  -> validate Linux endpoint
  -> use entered six-digit code or saved token
  -> startForegroundService(CameraService)
       -> CameraService.onStartCommand
       -> start notification and wake lock
       -> start camera thread and uploader thread
       -> Wire.pair(address, code) when needed
            -> POST /pair with Bearer <six-digit-code>
            -> receiver.Pairing.exchange()
            -> return reusable pairing token
```

`Pairing.exchange()` is protected by a lock, expires after ten minutes, consumes the code after one successful exchange, and limits incorrect attempts. `CameraService` stores the returned token in Android preferences for later connections.

## Flow 10: native phone capture and upload

```text
CameraService.connectAndUpload
  -> openCamera
  -> choose a compatible H.264 encoder/configuration
  -> startEncoder
  -> connectCamera
  -> configureCapture
  -> repeatCapture
  -> MediaCodec output callback
  -> encode
  -> seal at keyframes / size limit
  -> uploads queue
  -> upload thread
       -> Wire.send
       -> update phone status and preview
       -> discard uploaded temporary file
       -> Wire.end on completion
```

The service tries to show a local Camera2 preview at the same time as encoding. If the camera cannot provide a usable local preview, it falls back to the JPEG preview returned by the receiver.

`CameraService` detects encoder stalls, invalid timestamps, camera disconnects, and camera errors. It can reopen the camera with backoff and can fall back to the buffered YUV configuration. The queue is capped at three chunks to bound memory and disk use.

## Flow 11: native receiver HTTP requests

`receiver.Handler` has two distinct authentication paths.

### Pairing

```text
POST /pair
  -> require an empty body
  -> Pairing.exchange(client IP, Authorization)
  -> return reusable .pairing-key token on success
```

### Segment upload

```text
POST /camera/<owner>/<sequence>
  -> compare Authorization with receiver token
  -> parse size, time bounds, and zone
  -> read MP4 body
  -> Receiver.receive(...)
  -> return JPEG preview and X-Camera-Status
```

The `/camera/<owner>/end` route closes the stream for the matching owner. The receiver also exposes browser dashboard routes for login, status, preview, and saved clips.

## Flow 12: stopping and reconnecting

### Stop from the control panel

```text
ControlManager.stop / CameraControl.stop
  -> Worker.stop
  -> touch temporary stop file
  -> backend sees stop_requested
  -> finalize active event
  -> close database and media processes
  -> worker exits
  -> supervisor log records exit
```

If the backend does not exit during its grace period, `Worker.poll()` escalates to a process signal. The backend still gets the normal opportunity to finalize clips first.

### Reconnect after a live-source failure

`recorder.record()` catches a connected live-source interruption, waits with backoff, and calls `record_session()` again. `Receiver.receive()` handles a missing sequence or mismatched timestamp by closing the old phone stream. Both cases intentionally begin a new history rather than joining across an unknown gap.

## Flow 13: preview paths

There are three related previews:

1. Android local preview: Camera2 writes directly to a `PreviewTarget` surface.
2. Receiver JPEG preview: the first frame of an upload is converted to JPEG and returned to Android or the receiver dashboard.
3. IP-camera desktop preview: FFmpeg writes `preview.jpg`; `PreviewWorker` watches that file, converts it to PPM for Tkinter, or `web_control.py` serves it as multipart MJPEG.

The preview is for feedback only. Motion analysis and clip export use the encoded video segments.

## Reading order for a new contributor

For the main recording behavior, read these files in order:

1. `events.py` — understand event boundaries first.
2. `recorder.py` — read `Detector`, `Archive`, and `record_session`.
3. `receiver.py` — read `Stream.accept()` and `Receiver.receive()` to see how phone uploads reuse the engine.
4. `control.py` — read `worker_command()` and `Worker`.
5. `web_control.py` — read the HTTP routes and status polling.
6. `android/src/Wire.java` — learn the wire protocol.
7. `android/src/CameraService.java` — follow phone capture, segment sealing, retry, and upload.

For performance details, then read `gpu.py`. For failure cleanup and recovery, read `capture_state.py` and the recovery tests in `tests/test_long_events.py` and `tests/test_reconnect.py`.
