# Motion Camera

Use an Android phone as a stationary camera and a Linux computer as the recorder. Draw a rectangle on the phone to choose which movement triggers a clip. Each MP4 keeps the full camera frame, starting **15 seconds before the first detected movement** and ending **15 seconds after the last**. Another movement within the quiet period extends the same clip.

## Set up on Linux

Use Ubuntu 24.04 or a machine with Python 3.12 and FFmpeg. Put both devices on the same trusted LAN. The native app sends H.264 MP4 segments and receives preview images through one HTTP connection per upload on TCP port 8766. The pairing key and video travel over the local network in cleartext. Keep this port on the trusted LAN or use a private VPN.
Use Ubuntu 24.04. Put both devices on the same trusted LAN or private VPN. The native app uses HTTP on TCP port 8766. Its credentials and video travel in cleartext.

~~~sh
sudo apt update
sudo apt install git python3.12 python3.12-venv ffmpeg sqlite3 ocl-icd-libopencl1 clinfo
git clone https://github.com/ardor03/motion-camera.git
cd motion-camera
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-gpu.txt
clinfo -l
hostname -I
python control.py --web
~~~

For an existing checkout, run `git pull --ff-only` first. Open `http://127.0.0.1:8767/` in a browser after starting the browser control panel. Tkinter is optional; `python control.py` remains available as a legacy desktop control panel, while `python control.py --web` is the recommended setup.

The camera can be added, configured, and selected entirely in the browser:

1. In **Camera to use**, click **Add camera** and give the camera a name.
2. Select **Android IP camera — RTSP (H.264)** or **Android IP camera — HTTP(S) MJPEG**.
3. Enter the stream URL supplied by the Android camera app, then choose the recordings folder with **Browse…**.
4. Set the detection zone, motion area, disk reserve, and processor, then click **Apply settings** or **Start**.
5. Use the **Camera to use** dropdown to switch profiles. If the recorder is already running, click **Apply & restart** to start the selected camera.

RTSP and HTTP MJPEG profiles show a continuous live preview in the browser after **Start**. The same FFmpeg capture process writes the one-second recording segments and an atomic latest JPEG for the browser preview, so the preview does not open a second camera connection. The status panel also shows the device used for detection and the connection state. Restarting interrupts capture, which can shorten the current event.

One profile runs at a time. The browser control panel defaults to `~/Videos/Motion Camera` and stores profiles, including any camera URL credentials, in `~/.config/motion-camera/settings.json` or the configured XDG directory. Linux restricts this file to the current user. For an IP camera, enter the four fractional zone coordinates; **Full frame** is `0, 0, 1, 1`.

The desktop defaults to **GPU required**. Check that `clinfo -l` lists a GPU and install the GPU vendor's OpenCL driver if needed. This mode stops with an error if the kernels cannot initialize. **Auto** tries the GPU first and reports CPU fallback. **CPU only** runs the OpenCV detector. The GPU handles downsampling, the motion model, zone evaluation, noise filtering and motion decisions. Video decoding, MP4 handling, JPEG previews and MJPEG transcoding can still use the CPU. The GPU detector counts filtered moving pixels across the zone. OpenCV uses the largest moving contour. Check sensitivity when changing processors.

## Choose a connection

| Source | What to enter | Where to select the zone |
| --- | --- | --- |
| Motion Camera app | On Linux, listen on `0.0.0.0` or a specific local interface. On the phone, use the Linux LAN address and port. | Drag on the phone preview. |
| Android IP camera with RTSP | Paste the camera app's H.264 stream URL, for example `rtsp://192.168.1.40:8554/live`. Enter the optional username and password in their separate fields. Select a short keyframe interval and disable B-frames at the source. | Set the rectangle on Linux. |
| Android IP camera with HTTP MJPEG | Start the other camera app's server and paste the direct video URL, for example `http://192.168.1.40:8080/video`. Enter the optional username and password in their separate fields. FFmpeg converts MJPEG to H.264. | Set the rectangle on Linux. |

For the native app, start the receiver first. From `hostname -I`, choose the address reachable on the phone's Wi-Fi network. Allow TCP 8766 from the phone through the Linux firewall if needed. For an IP camera, Linux connects to the phone using the exact endpoint supplied by its camera app. Use the IP camera's own credentials and image controls. A URL with credentials may be visible to local users with permission to inspect the FFmpeg process.

## Install and connect the phone

1. On Android 8 or later, sign in to GitHub with access to this repository and open [MotionCamera.apk](android/MotionCamera.apk). Download the raw file and install it. Android may ask you to allow installs from the browser or Files app. Alternatively, with a USB debugging connection, run `adb install -r android/MotionCamera.apk` from the cloned repository.
2. Open **Motion Camera**. Enter the Linux IP and port, for example `192.168.1.50:8766`, and the six-digit code shown on Linux. Tap **Connect camera** and grant camera permission. Each code works once for ten minutes. Restart the receiver for a fresh code. The phone remembers the credential for reconnection. Keep `.pairing-key` private in the recording folder.
3. Wait for **Preview**. The app displays a local Camera2 feed on devices that can capture and preview together. The receiver's periodic JPEG is a fallback. Adjust contrast, focus, night mode and grayscale where the phone supports them. Mount the phone so the saved view has the orientation you want.
4. Drag across the preview and tap **Apply & monitor**. To watch the entire image, tap **Full frame** and then **Apply & monitor**. The status shows when the receiver acknowledges the selection. The app starts in preview mode on each new connection.
5. Wait until the history buffer has filled. Move inside the zone, then leave it quiet for at least 15 seconds plus a segment or two for export. Open the newest MP4 in the `clips/` subfolder of your chosen recording folder. **Disconnect camera** and the notification's **Stop** action finish the session.

<img src="docs/screenshots/android-monitor.png" width="300" alt="Motion Camera 2.0 on the Android emulator with a selected detection zone">

The green rectangle marks the detection zone in the Android emulator test. The moving white square is the test camera's motion source. This emulator lacks the four optional camera controls, so the app disables them.

To inspect the event index, change to your chosen recording folder and run this query.

~~~sh
sqlite3 -header -column events.sqlite3 \
  'SELECT round(first_motion,2) AS onset, round(last_motion,2) AS last_motion, actual_start, actual_end, complete, clip FROM events ORDER BY rowid DESC LIMIT 5;'
~~~

Times in the index are capture seconds relative to the phone's streaming session. Keyframes can add footage at either boundary. Startup, a changed zone, missing uploads or disconnection can shorten the available interval. A partial event has `complete=0`.

## See what triggers a recording

The included synthetic example watches the right half of the image.

| Outside the zone at 5.5 s | Inside the zone at 22 s |
| --- | --- |
| ![Source frame showing a white box outside the monitored right half](docs/screenshots/outside-zone.png) | ![Exported clip showing the box inside the monitored right half](docs/screenshots/saved-event.png) |
| The left-hand box produces no event. | The right-hand box produces one full-frame clip covering 6 to 38 seconds. |

## Recording and recovery

The phone uses Camera2 and independently decodable H.264 MP4 segments up to 720p. Linux keeps approximately 30 seconds of recent history, analyzes the selected region and exports clips with FFmpeg. The phone retries interrupted uploads with a bounded queue. The receiver splits the session at gaps, closes idle sessions after 20 seconds, and recovers acknowledged active events after a restart. After a zone change the detector warms up again. The receiver stops accepting video at its configured disk reserve (256 MiB by default). Manage retention of completed clips on the Linux machine.

| Symptom | What to check |
| --- | --- |
| Reconnecting or no preview | Verify the receiver is running, the phone can reach the Linux LAN address and port, and both devices share a routable network. |
| Pairing code rejected | Check for a leading zero. After repeated wrong codes, wait a minute. Restart the receiver to replace a used or expired code. |
| No saved clip | Tap **Apply & monitor**, allow detector warm-up, and leave the zone quiet for 15 seconds after motion. Use a fresh test with larger movement or lower `--min-area`. |
| Short clip after an interruption | Compare requested and actual bounds in SQLite. Dropped segments start a new history buffer. |

## Run without a desktop

Run one command at a time. The native receiver prints the pairing code. The IP camera and file examples watch the right half. Omit `--zone` to watch the full image. Zone values are fractions of the frame in left, top, right, bottom order. The command line defaults to `auto` for existing installations. Pass `--processor gpu` to require the GPU.

~~~sh
python receiver.py --processor gpu --output recordings
python recorder.py examples/zone-demo.mp4 --processor gpu --output demo-recordings --zone 0.5 0 1 1
python recorder.py rtsp://192.168.1.40:8554/live --processor gpu --output rtsp-recordings --zone 0.5 0 1 1
python recorder.py http://192.168.1.40:8080/video --processor gpu --output mjpeg-recordings --zone 0.5 0 1 1
~~~

## Build and verify

The included APK is signed for sideloading. To rebuild it, install JDK 17 or later, Android SDK platform 35 and Build Tools 35.0.0, set `ANDROID_HOME`, then run the following from the repository root. The build script generates a local development signing key under `android/.local/`. Android requires the same signing key for an in-place upgrade.

~~~sh
python android/build.py
python -m unittest discover -s tests -v
~~~

The suite includes an integration test that uses the same Java upload client as the Android app, checks the JPEG preview response and compares every decoded frame of the resulting clip with the source. A JDK enables that test.

On 10 December 2026, the installed **Android 2.0** APK paired with an Ubuntu receiver using a one-time code. The test confirmed a local preview frame, receiver acknowledgment and a rectangle drawn on the emulator. Linux saved a 253-frame MP4 spanning 39.71 to 73.58 seconds for motion at 54.92 to 57.75 seconds. The recording included **15.21 seconds before motion and 15.83 seconds after**. [Successful run](https://github.com/ardor03/motion-camera/actions/runs/48472993603) · [Emulator screenshot and recorded MP4](https://github.com/ardor03/motion-camera/actions/runs/48472993603/artifacts/16365834176)

All 27 tests passed locally on Windows with an NVIDIA RTX 3050 Laptop GPU. Ubuntu CI ran the desktop test under Xvfb and skipped the hardware GPU test. Live RTSP and MJPEG loopback tests each produced a 32-second recording on the GPU detector. Physical-phone camera controls, sustained preview frame rate and overnight operation still need verification on deployment hardware.

[Implementation log](IMPLEMENTATION-LOG.md) · [Original implementation plan (PDF)](docs/implementation-plan.pdf)
