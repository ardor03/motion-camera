# Motion Camera data flow

This document follows the data itself: camera pixels, timestamps, motion decisions, temporary files, and final clips.

## One-line view

```text
camera -> H.264 segment -> Linux buffer -> decoded frames -> motion decision
       -> event timing -> FFmpeg clip -> clips/YYYY-MM-DD/timestamp.mp4 + SQLite row
                                      -> retention cleanup after the configured age
```

The system keeps two kinds of information together:

- video data, stored in short MP4 segments;
- timing and state, stored in segment names, HTTP headers, in-memory objects, JSON journals, and SQLite.

## Flow A: native Android app

```text
Android Camera2
      |
      v
MediaCodec H.264 encoder
      |
      v
one-second MP4 files in Android cache
      |
      v
bounded upload queue (maximum 3 chunks)
      |
      | POST /camera/<session>/<sequence>
      | body: MP4 bytes
      | headers: start, end, zone, preview preference
      v
receiver.py HTTP handler
      |
      v
Receiver.receive()
      |
      v
Stream.accept()
      |
      +--> validate MP4, H.264, keyframe, timestamps and size
      +--> save as phone-buffer/<session>/s-<start>-<end>.mp4
      +--> decode frames for motion analysis
      +--> optionally make a JPEG preview
      v
EventClock + Archive
      |
      +--> keep segment for history or active event
      +--> export completed event
      v
clips/YYYY-MM-DD/timestamp.mp4 + events.sqlite3
```

### 1. Android creates a segment

`CameraService` opens the rear Camera2 device and sends frames to an H.264 `MediaCodec` encoder. It tries a surface-based encoder first and can use an `ImageReader`/YUV path when required by the device.

When a keyframe arrives, the service seals the previous MP4 and starts a new one. Each chunk has:

- a sequence number;
- a start time in microseconds;
- an end time in microseconds;
- the zone selected by the user;
- a temporary MP4 file.

The MP4 is designed to be independently decodable. The receiver therefore does not need the previous chunk to decode the first frame of the current chunk.

### 2. Android uploads the segment

`Wire.send()` sends the chunk to the receiver with a bearer token. The request URL includes a random phone session ID and the chunk sequence number. The receiver also receives the time interval and zone in headers.

The upload queue is deliberately small. If the network is temporarily unavailable, the phone retries. If the queue fills, the oldest unsent chunk can be discarded, creating a gap rather than allowing memory to grow without limit.

The phone asks for a JPEG preview only when the receiver preview is needed. When a local preview is working, it can avoid downloading duplicate preview images.

### 3. Linux validates and stores the segment

`receiver.Handler.do_POST()` authenticates the bearer token, checks the request size and parses `X-Start-Us`, `X-End-Us`, and `X-Zone`.

`Receiver.receive()` then checks:

- whether another phone owns the current session;
- whether the sequence number is new or a retry;
- whether the next segment follows the previous segment;
- whether the disk reserve would be crossed;
- whether a gap requires closing the old stream and starting a new history.

`Stream.accept()` writes the upload to `incoming.tmp`, decodes it with PyAV, validates its H.264 stream and timestamps, and then renames it to a stable name such as:

```text
phone-buffer/<session>/s-0000000123456789-0000000223456789.mp4
```

The rename happens only after validation, so an incomplete upload is not treated as a normal segment.

### 4. Linux returns status and preview data

The first frame can be converted to a small JPEG. The HTTP response contains:

- the JPEG body when requested;
- `X-Camera-Status`, such as `Preview`, `Buffering history`, `Monitoring`, or `Recording event`.

The Android service updates its status and local receiver preview from this response. The native receiver dashboard reads the latest preview from memory and shows recent events from SQLite.

## Flow B: RTSP, MJPEG, or local file

```text
profile in control panel
      |
      v
control.worker_command()
      |
      v
recorder.py
      |
      v
FFmpeg input
      |
      +--> RTSP: read H.264, usually copy the video
      +--> HTTP(S) MJPEG: normalize to timestamped H.264
      +--> file: read local H.264
      v
one-second MP4 segments + CSV segment list
      |
      +--> optional preview.jpg for live sources
      +--> PyAV decoder
      v
Detector -> EventClock -> Archive
```

For a live URL, `recorder.py` starts FFmpeg with a one-second segment muxer. FFmpeg writes segment names into stdout as CSV rows. A reader thread places those rows into a small queue so the capture process does not block while Python analyzes a segment.

For an HTTP(S) MJPEG source, FFmpeg converts the input to constant-rate H.264. For RTSP, the existing H.264 stream can be copied when it already meets the timestamp and keyframe requirements. If GPU normalization is selected and NVENC is available, FFmpeg may use `h264_nvenc`.

For a local file, the path is resolved first and FFmpeg still exposes the input through the same segment-processing path. Live inputs can reconnect after a connected stream fails; a new connection starts a fresh segment history.

## Flow C: motion analysis

```text
MP4 segment
    |
    v
PyAV decodes H.264 frames
    |
    +--> reject missing timestamps or B-frames
    +--> require first frame to be a keyframe
    +--> sample no faster than every 0.125 seconds
    v
resize analysis image
    |
    v
select normalized zone
    |
    +--> CPU: OpenCV MOG2 + contours
    +--> GPU: OpenCL background/variance model + filtering + pixel count
    v
(timestamp, moving yes/no)
```

The zone is stored as four fractions: `left, top, right, bottom`. For example, `0.5, 0, 1, 1` means the right half of the image.

The detector warms up for about two seconds after the first frame or a frame-size change. Warm-up observations do not start an event. When the zone changes, the receiver creates a new detector and resets event timing.

## Flow D: event timing

```text
motion observations
        |
        v
EventClock.observe(time, positive)
        |
        +--> first positive: pending candidate
        +--> consecutive positive: confirmed event
        +--> quiet period: event closes after post-roll
        +--> continued motion: extend event or create a long-event part
        v
Event(first_motion, last_motion)
        |
        +--> requested_start = first_motion - 15 seconds
        +--> requested_end   = last_motion + 15 seconds
```

The event clock works on capture time, not the computer wall clock. This makes the event boundaries follow the camera timeline even when processing takes a little time.

The event clock also tells the archive how far back the temporary history must be kept. Segments that are older than the safe history cutoff can be deleted. Segments belonging to an active or pending event are protected.

## Flow E: clip export and index

```text
closed Event
    |
    v
Archive selects overlapping buffered segments
    |
    v
concat.txt with relative filenames and durations
    |
    v
FFmpeg stream-copy export to temporary MP4
    |
    +--> PyAV opens output
    +--> verify video stream and duration
    +--> compare encoded duration with buffered timeline
    v
atomic move to clips/YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS-ffffff.mp4
    |
    v
INSERT row into events.sqlite3
```

The archive selects every segment that overlaps the requested event range. It checks free space before exporting, uses FFmpeg's concat demuxer, validates the resulting MP4, and only then moves it into the current date folder under `clips/`.

The SQLite row stores both requested and actual bounds. `complete=1` means the actual buffered range covers the request. A short source, upload gap, or early stop can produce `complete=0` while still saving a playable partial clip.

## Recovery and cleanup data flow

### Standalone recorder

`CaptureState` writes `.capture-state.json` inside each temporary session. It records the recorder PID, FFmpeg PID, and whether an active event needs the files. On a later start, `cleanup_abandoned_buffers()` removes only folders whose recorded processes are no longer running and that are not marked for preservation.

### Native receiver

When an active event exists, `Stream.checkpoint()` writes `event.json` with the event ID, motion bounds, zone, and the last acknowledged segment time. If the receiver restarts, `Receiver.__init__()` can rebuild the active event from the acknowledged `phone-buffer` segments and finish its export.

### Gaps and idle timeouts

If an upload sequence or timestamp interval has a gap, the receiver closes the current stream and starts a new history. If no upload arrives for 20 seconds, the receiver treats the phone as idle and closes the stream. These boundaries prevent unrelated video from being joined into one timeline.

## Data ownership summary

| Data | Created by | Used by | Lifetime |
| --- | --- | --- | --- |
| Camera frames | Android Camera2 or FFmpeg input | Encoder/segmenter | Until encoded or read |
| Temporary MP4 segment | Android service or FFmpeg | Receiver/recorder detector and archive | Until history expires or export completes |
| Detection observation | CPU/GPU detector | `EventClock` | In memory for the current session |
| Active event journal | Native receiver | Recovery code | Until event export completes |
| JPEG preview | Receiver or live FFmpeg command | Phone/dashboard/control panel | Replaced by newer preview |
| Final MP4 | `Archive` | User, dashboard, tests | Kept until the user removes it |
| Event metadata | `Archive` | Dashboard, SQLite queries, tests | Kept with the event index |
