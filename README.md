# Motion Camera

Use an Android phone as a stationary camera and a Linux computer as the recorder. Draw a rectangle on the phone to choose which movement triggers a clip. Each MP4 keeps the full camera frame, starting **15 seconds before the first detected movement** and ending **15 seconds after the last**. Nearby motion extends the event. Sustained motion is saved in overlapping parts.

## Launch from the repository

Run this command from the repository folder on your Linux machine.

~~~sh
python3.12 launch.py
~~~

Open **http://127.0.0.1:8767/** on Linux, select your camera profile and click **Start**. The first launch creates `.venv` and installs the Python dependencies. Later launches reuse it, including after a reboot. The launcher refreshes dependencies when the requirements files change. First-time Linux users should install the system packages below.

## Set up on Linux

These commands target Ubuntu 24.04. Connect the phone and Linux machine to the same trusted LAN or private VPN. The native phone sends video over HTTP on TCP 8766. The control panel opens locally on port 8767.

### 1. Install and launch the receiver

~~~sh
sudo apt update
sudo apt install git python3.12 python3.12-venv ffmpeg sqlite3 ocl-icd-libopencl1 clinfo
git clone https://github.com/ardor03/motion-camera.git
cd motion-camera
python3.12 launch.py
~~~

Open **http://127.0.0.1:8767/** in a browser on the Linux machine. Keep the terminal running. For GPU detection, check that `clinfo -l` lists your GPU. The GPU requires its vendor's OpenCL driver. The web control panel works without Tkinter.

### 2. Choose one camera source

Under **Camera setup**, use the default profile or enter a **New profile name** and click **Add profile**. Enter a writable Linux path in **Recordings folder**, choose the processor, set the disk reserve, and choose how many days to keep completed recordings. Retention defaults to 7 days; set it to 0 to keep recordings indefinitely.

- **Motion Camera app** — select this source, leave the bind address at `0.0.0.0` and port at `8766`, click **Save settings**, then **Start**. Install the bundled APK and enter the Linux LAN address and the six-digit pairing code displayed under **Live camera and recorder**. On the phone, tap **Connect camera**, draw the zone, and tap **Apply & monitor**.
- **Android IP camera** — start streaming in the phone's IP-camera app. Choose **RTSP (H.264)** or **HTTP(S) MJPEG** to match its stream. Enter the direct **Camera URL** and credentials if required. Click **Save settings**, then **Start**. When the live preview appears, drag over the image to choose the motion zone; the normalized zone fields update automatically. Use **Full frame** for the entire image. Watch for **Camera connected** and the live preview in the browser.

![Camera profile ready to start, with the recordings folder and GPU selected](docs/screenshots/camera-setup.png)

### 3. Verify recording, stop, and restart

Allow at least 15 seconds for history to fill, move in the selected area, then leave it quiet for at least 15 seconds plus a few seconds for export. Open the newest MP4 in the date-named folder under the **clips** subfolder of the chosen recording folder. Clips use local timestamps in their filenames. Click **Stop** before closing the control panel so it can finalize any open clip.

On later runs, use these commands from the repository directory.

~~~sh
python3.12 launch.py
~~~

Open the same browser address, select the saved profile, then click **Start**. To update an existing install, stop capture, close the control panel, run `git pull --ff-only`, then restart with `python3.12 launch.py`. Install the updated APK over the previous version.

### If the stream stops

Each backend writes timestamps and its process ID in the recording folder under **logs**. For a third-party IP camera, inspect `recorder.log` for FFmpeg exit status, stalls, disk reserve and reconnect attempts. For the native app, inspect `receiver.log` for status changes, missing upload sequences, buffer counts and export failures. When launched through the panel, `supervisor.log` records the backend exit code and whether Stop was requested. Each log rotates at 1 MiB and keeps two older copies.

~~~sh
cd "$HOME/Videos/Motion Camera"   # substitute your chosen recording folder
ls -lh logs/
tail -n 100 logs/recorder.log     # IP camera
tail -n 100 logs/receiver.log     # native Android app
tail -n 20 logs/supervisor.log    # backend process exits
du -sh buffer phone-buffer clips 2>/dev/null
~~~

For a sudden Linux process exit, compare the time in the supervisor log with `journalctl -k --since "1 hour ago"` for kernel or out-of-memory events. For a native phone failure, connect it with USB debugging enabled and run `adb logcat -d -s MotionCapture AndroidRuntime`. Match the failure time to the Linux log.

One profile runs at a time. The browser control panel defaults to `~/Videos/Motion Camera` and stores profiles, including any camera URL credentials, in `~/.config/motion-camera/settings.json` or the configured XDG directory. Linux restricts this file to the current user. For an IP camera, drag over the live browser preview or edit the four fractional zone coordinates; **Full frame** is `0, 0, 1, 1`.

The desktop defaults to **GPU required**. Check that `clinfo -l` lists a GPU and install the GPU vendor's OpenCL driver if needed. This mode stops with an error if the kernels cannot initialize. **Auto** tries the GPU first and reports CPU fallback. **CPU only** runs the OpenCV detector. The GPU handles downsampling, the motion model, zone evaluation, noise filtering and motion decisions. For live RTSP or MJPEG sources, the recorder also normalizes video to timestamped, constant-rate H.264: GPU mode prefers NVIDIA `h264_nvenc` when FFmpeg can initialize it, and automatically logs and falls back to `libx264` if NVENC is unavailable. H.264 RTSP capture also prefers NVIDIA `h264_cuvid` decoding and `scale_cuda`, with a CPU-decoding fallback when the CUDA path is unavailable. MP4 handling and JPEG preview encoding can still use the CPU. The GPU detector counts filtered moving pixels across the zone. OpenCV uses the largest moving contour. Check sensitivity when changing processors.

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
5. Wait until the history buffer has filled. Move inside the zone, then leave it quiet for at least 15 seconds plus a segment or two for export. Open the newest MP4 in the date-named folder under the `clips/` subfolder of your chosen recording folder. **Disconnect camera** and the notification's **Stop** action finish the session.

![Browser control panel showing Running, Recording event and the active NVIDIA GPU](docs/screenshots/camera-recording.png)

For a snapshot from the paired phone, open the receiver dashboard on the recorder at **http://127.0.0.1:8766/** using the default port. Sign in with the key from the recordings folder's `.pairing-key` file. The dashboard shows the latest phone frame, available disk space and recent clips.

![Receiver dashboard showing the phone preview during motion, disk space and completed clips](docs/screenshots/receiver-event.png)

To inspect the event index, change to your chosen recording folder and run this query.

~~~sh
sqlite3 -header -column events.sqlite3 \
  'SELECT round(first_motion,2) AS onset, round(last_motion,2) AS last_motion, actual_start, actual_end, complete, clip FROM events ORDER BY rowid DESC LIMIT 5;'
~~~

Times in the index are capture seconds relative to the phone's streaming session. Keyframes can add footage at either boundary. Startup, a changed zone, missing uploads or disconnection can shorten the available interval. A partial event has `complete=0`.

## Recording and recovery

The phone uses Camera2 and independently decodable H.264 MP4 segments up to 720p. Linux keeps approximately 16 seconds of idle video history on disk, analyzes the selected region and exports clips with FFmpeg. The phone retries interrupted uploads with a bounded queue. The receiver splits the session at gaps, closes idle sessions after 20 seconds, and recovers acknowledged active events after a restart. After a zone change the detector warms up again. The receiver stops accepting video at its configured disk reserve (256 MiB by default). During continuous motion, the recorder exports a part after about 60 seconds of confirmed movement and 15 seconds of following footage. Consecutive parts overlap by about 30 seconds. Temporary segment storage scales with bitrate and keyframe spacing. Completed clips are automatically removed after the configured retention period, which is 7 days by default; set retention to 0 to keep them indefinitely.

Android 2.1 limits the upload queue to three segments, skips downloading preview images while showing a local preview or while hidden, and retries temporary camera interruptions. An interrupted stream can leave a gap in the timeline. Established RTSP and MJPEG streams reconnect with a fresh history buffer. To update an existing installation, pull the latest receiver code, restart it, and install the bundled APK over the previous version.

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

On 10 December 2026, the installed **Android 2.0** APK paired with an Ubuntu receiver using a one-time code. The test confirmed a local preview frame, receiver acknowledgment and a rectangle drawn on the emulator. Linux saved a 253-frame MP4 spanning 39.71 to 73.58 seconds for motion at 54.92 to 57.75 seconds. The recording included **15.21 seconds before motion and 15.83 seconds after**. [Successful run](https://github.com/ardor03/motion-camera/actions/runs/48472993603)

All 27 tests passed locally on Windows with an NVIDIA RTX 3050 Laptop GPU. Ubuntu CI ran the desktop test under Xvfb and skipped the hardware GPU test. Live RTSP and MJPEG loopback tests each produced a 32-second recording on the GPU detector. Physical-phone camera controls, sustained preview frame rate and overnight operation still need verification on deployment hardware.

[Implementation log](IMPLEMENTATION-LOG.md) · [Original implementation plan (PDF)](docs/implementation-plan.pdf)
