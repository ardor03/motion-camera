# Motion camera recorder

Watch one part of a camera feed and keep the full frame when something moves. The recorder saves from **15 seconds before the first detected movement through 15 seconds after the last**. Movement during the quiet period extends the same clip.

This release contains the recording worker. It accepts an H.264 file or an existing RTSP feed. You select the detection zone on the command line. The Android camera publisher and touch-based zone editor are planned.

## See what triggers a recording

These screenshots come from the included 45-second synthetic video and the MP4 produced by the recorder. The demo watches the **right half** of the frame.

| Outside the zone at 5.5 s | Inside the zone at 22 s |
| --- | --- |
| ![Source frame showing a white box on the left, outside the watched area](docs/screenshots/outside-zone.png) | ![Exported clip frame showing a white box on the right, inside the watched area](docs/screenshots/saved-event.png) |
| The left-hand box produces no event. | The right-hand box triggers one full-frame clip. |

In the reference run, the detector saw movement from **21.07 to 22.93 seconds**. The saved clip covers **6.00 to 38.00 seconds** of the source. The slight extra footage comes from cutting at video keyframes.

## Set up on Linux

The commands below target Ubuntu 24.04 with Python 3.12. On another distribution, install Python 3.12 with venv support and FFmpeg with the segment and concat formats. The test suite also needs the libx264 encoder.

1. Install the system tools.

   ~~~sh
   sudo apt update
   sudo apt install git python3.12 python3.12-venv ffmpeg sqlite3
   ~~~

2. Clone this repository and open its root directory.

   ~~~sh
   git clone https://github.com/ardor03/motion-camera.git
   cd motion-camera
   ~~~

3. Create an isolated Python environment and install the recorder dependencies.

   ~~~sh
   python3.12 -m venv .venv
   . .venv/bin/activate
   python -m pip install -r requirements.txt
   python recorder.py --help
   ~~~

4. Run the included demo from the repository root. Use a fresh output directory for a single-event result.

   ~~~sh
   python recorder.py examples/zone-demo.mp4 --output demo-recordings --zone 0.5 0 1 1
   ~~~

5. Inspect the event and open the MP4 at the returned path under the output directory.

   ~~~sh
   sqlite3 -header -column demo-recordings/events.sqlite3 \
     'SELECT round(first_motion,2) AS onset, round(last_motion,2) AS last_motion, actual_start, actual_end, complete, clip FROM events;'
   ~~~

   Expect one row, with `complete` equal to 1. The timestamps are seconds from the start of the source. MP4s are stored in `demo-recordings/clips/`. Running the same input again appends another event.

## Use a camera feed

Once an H.264 camera or publisher is available through MediaMTX or another RTSP server, substitute its stream address for the demo file. This example reads a stream already available on the Linux machine.

~~~sh
python recorder.py rtsp://127.0.0.1:8554/camera --output recordings --zone 0.5 0 1 1
~~~

Use a stationary camera. Start with 720p at 15 fps and 2 Mbps, continuous timestamps, closed GOPs, no B-frames and a keyframe about once per second. RTSP ingest uses TCP. Provide the desired orientation in the encoded pixels.

| Setting | Meaning |
| --- | --- |
| `--zone LEFT TOP RIGHT BOTTOM` | Fractions of the encoded image measured from the top left. For the right half, use `0.5 0 1 1`. Omit this option to watch the full frame. |
| `--min-area 45` | Minimum moving contour area in analysis pixels. Lower it to detect smaller movement and check for false triggers. |
| `--output recordings` | Directory for buffered segments, saved clips and the SQLite index. |
| `--ffmpeg /path/to/ffmpeg` | Select an FFmpeg binary when it is outside PATH. The `FFMPEG` environment variable also works for the recorder and tests. |

## Recording behavior and verification

The worker analyzes each completed segment, learns the background for two seconds, and requires two consecutive positive observations to confirm motion. It keeps about 30 seconds of idle history. If a recording begins near startup or the source ends early, the index records the available bounds and flags the clip as partial.

~~~sh
python -m unittest discover -s tests -v
~~~

The seven tests cover timing around the quiet deadline, zone filtering, overlapping clips and partial footage. The media tests generate H.264 inputs and compare each exported frame with its source frame. The suite and bundled demo have been verified on Windows. Target Linux hardware, live phone streaming and a 24-hour unattended run still need validation.

Automatic reconnection, crash recovery, retention limits and free-space checks are pending. For supervised trials, monitor disk usage and check stream continuity.

[Implementation log](IMPLEMENTATION-LOG.md) · [Implementation plan (PDF)](docs/implementation-plan.pdf)
