# Motion Camera

Use an Android phone as a stationary camera and a Linux computer as the recorder. Draw a rectangle on the phone to choose which movement triggers a clip. Each MP4 keeps the full camera frame, starting **15 seconds before the first detected movement** and ending **15 seconds after the last**. Another movement within the quiet period extends the same clip.

## Set up on Linux

Use Ubuntu 24.04 or a machine with Python 3.12 and FFmpeg. Put both devices on the same trusted LAN. The native app sends H.264 MP4 segments and receives preview images through one HTTP connection per upload on TCP port 8766. The pairing key and video travel over the local network in cleartext. Keep this port on the trusted LAN or use a private VPN.

~~~sh
sudo apt update
sudo apt install git python3.12 python3.12-venv ffmpeg sqlite3
git clone https://github.com/ardor03/motion-camera.git
cd motion-camera
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
hostname -I
python receiver.py --output recordings
~~~

For an existing checkout, run `git pull --ff-only` first. Keep the receiver running. It prints its port and a pairing key, saved in `recordings/.pairing-key` for future launches. From the output of `hostname -I`, choose the address reachable on the phone's Wi-Fi network. If the Linux firewall is active, permit inbound TCP 8766 from the phone's IP. Guest Wi-Fi with client isolation can block this connection.

Open `http://<linux-ip>:8766/` in a browser on the trusted LAN to use the receiver control panel. Sign in with the same pairing key. The panel shows the phone connection, latest preview, disk usage and recent clips, and lets you change the minimum motion area, disk reserve and processing backend. Settings are saved in `recordings/settings.json` and apply immediately to the active receiver. **Auto** selects the GPU when an OpenCL GPU is available; **GPU / OpenCL** requires the OpenCL runtime, while **CPU** forces host processing. Completed clips remain in `recordings/clips/`.

## Install and connect the phone

1. On Android 8 or later, sign in to GitHub with access to this repository and open [MotionCamera.apk](android/MotionCamera.apk). Download the raw file and install it. Android may ask you to allow installs from the browser or Files app. Alternatively, with a USB debugging connection, run `adb install -r android/MotionCamera.apk` from the cloned repository.
2. Open **Motion Camera**. Enter the Linux IP and port, for example `192.168.1.50:8766`, and the pairing key printed on Linux. Tap **Connect camera** and grant camera permission.
3. Wait for **Preview**. This image has traveled from the phone camera to the Linux receiver and back. It refreshes about once per encoded segment. Mount the phone so the saved view has the orientation you want.
4. Drag across the preview and tap **Apply & monitor**. To watch the entire image, tap **Full frame** and then **Apply & monitor**. The status shows when the receiver acknowledges the selection. The app starts in preview mode on each new connection.
5. Wait until the history buffer has filled. Move inside the zone, then leave it quiet for at least 15 seconds plus a segment or two for export. Open the newest MP4 in `recordings/clips/`. The foreground camera service keeps capturing when the activity is hidden. **Disconnect camera** and the notification's **Stop** action finish the session.

~~~sh
sqlite3 -header -column recordings/events.sqlite3 \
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

The phone uses Camera2, hardware-compatible H.264 encoding up to 720p, and independently decodable MP4 segments. Linux keeps approximately 30 seconds of recent history, analyzes the selected region with OpenCV and publishes clips with FFmpeg. The motion background model can run through the OpenCL GPU path on a configured GPU; CPU mode remains available for machines without OpenCL. The phone retries interrupted uploads with a bounded queue. The receiver splits the session at gaps, closes idle sessions after 20 seconds, and recovers acknowledged active events after a restart. After a zone change the background detector warms up again. The receiver stops accepting video at its configured disk reserve (256 MiB by default). Manage retention of completed clips on the Linux machine.

| Symptom | What to check |
| --- | --- |
| Reconnecting or no preview | Verify the receiver is running, the phone can reach the Linux LAN address and port, and both devices share a routable network. |
| Pairing key rejected | Re-enter the key from the receiver using the same output directory. |
| No saved clip | Tap **Apply & monitor**, allow detector warm-up, and leave the zone quiet for 15 seconds after motion. Use a fresh test with larger movement or lower `--min-area`. |
| Short clip after an interruption | Compare requested and actual bounds in SQLite. Dropped segments start a new history buffer. |

## File and RTSP inputs

The standalone worker also accepts an existing RTSP feed or a video file. The following commands watch the right half. Omit `--zone` to watch the full image.

~~~sh
python recorder.py examples/zone-demo.mp4 --output demo-recordings --zone 0.5 0 1 1
python recorder.py rtsp://127.0.0.1:8554/camera --output rtsp-recordings --zone 0.5 0 1 1
~~~

## Build and verify

The included APK is signed for sideloading. To rebuild it, install JDK 17 or later, Android SDK platform 35 and Build Tools 35.0.0, set `ANDROID_HOME`, then run the following from the repository root. The build script generates a local development signing key under `android/.local/`. Android requires the same signing key for an in-place upgrade.

~~~sh
python android/build.py
python -m unittest discover -s tests -v
~~~

The suite includes an integration test that uses the same Java upload client as the Android app, checks the JPEG preview response and compares every decoded frame of the resulting clip with the source. A JDK enables that test.

On 6 December 2026, the installed **Android 1.3** APK paired with an Ubuntu receiver, displayed its returned preview and applied a rectangle drawn on the emulator screen. Motion ran from 36.36 to 39.31 seconds on the camera timeline. Linux saved a 500-frame MP4 spanning 21.18 to 54.86 seconds, with **15.18 seconds before motion and 15.55 seconds after**. All 11 recorder and transport tests passed in the same run. Physical-phone and overnight operation still need verification on the deployment hardware. [Successful run](https://github.com/ardor03/motion-camera/actions/runs/47647230833) · [Emulator screenshot and recorded MP4](https://github.com/ardor03/motion-camera/actions/runs/47647230833/artifacts/15986822493)

[Implementation log](IMPLEMENTATION-LOG.md) · [Original implementation plan (PDF)](docs/implementation-plan.pdf)
