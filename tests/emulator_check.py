"""Drive the installed Android app on an emulator with a video-backed rear camera."""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import av
import numpy as np


def adb(*args):
    return subprocess.check_output(["adb", *map(str, args)], timeout=35).decode(errors="replace")


def node(value, timeout=60):
    deadline = time.monotonic() + timeout
    last = []
    while time.monotonic() < deadline:
        xml = adb("exec-out", "uiautomator", "dump", "/dev/tty")
        if "<?xml" in xml and "</hierarchy>" in xml:
            tree = ET.fromstring(xml[xml.index("<?xml"):xml.index("</hierarchy>")+12])
            last = [n.get("text") for n in tree.iter("node") if n.get("text")]
            # A cold, software-rendered emulator can show a system-process ANR
            # during boot. Allow that process to recover. App ANRs still fail.
            if "Process system isn't responding" in last and "Wait" in last:
                wait = next(n for n in tree.iter("node") if n.get("text") == "Wait")
                l,t,r,b = map(int, re.findall(r"\d+", wait.get("bounds")))
                adb("shell","input","tap",(l+r)//2,(t+b)//2)
                continue
            for field in ("content-desc", "text"):
                for n in tree.iter("node"):
                    if value == n.get(field) and n.get("enabled") == "true":
                        return list(map(int, re.findall(r"\d+", n.get("bounds"))))
        time.sleep(.5)
    raise RuntimeError(f"Missing enabled control {value}: {last}")


def tap(value):
    l,t,r,b = node(value)
    adb("shell","input","tap",(l+r)//2,(t+b)//2)


def run(root):
    root.mkdir(exist_ok=True)
    (root/".pairing-key").write_text("integration123")
    with (root/"receiver.log").open("w") as logs:
        process = subprocess.Popen([sys.executable,"-u","receiver.py","--bind","127.0.0.1",
                                    "--output",str(root)],stdout=logs,stderr=logs)
        try:
            adb("install","-r","android/MotionCamera.apk")
            adb("shell","pm","grant","io.motioncamera.phone","android.permission.CAMERA")
            adb("shell","wm","size","720x1440")
            adb("shell","wm","density","240")
            adb("shell","settings","put","secure","show_ime_with_hard_keyboard","0")
            adb("shell","am","start","-n","io.motioncamera.phone/.MonitorActivity")
            tap("Linux receiver")
            adb("shell","input","text","10.0.2.2:8765")
            tap("Pairing key")
            adb("shell","input","text","integration123")
            tap("Connect camera")
            node("Preview",90)
            print("Receiver preview reached the installed Android app", flush=True)
            l,t,r,b = node("Camera preview and detection zone")
            # Stay inside the aspect-fitted camera image and select its right side.
            adb("shell","input","swipe",(l+r)//2,(t+b)//2-(b-t)//4,
                r-(r-l)//8,(t+b)//2+(b-t)//4,400)
            tap("Apply & monitor")
            (root/"monitor.png").write_bytes(subprocess.check_output(["adb","exec-out","screencap","-p"],timeout=20))
            deadline = time.monotonic()+165
            inspected = set()
            while time.monotonic()<deadline:
                if process.poll() is not None:
                    raise RuntimeError("Receiver exited")
                with sqlite3.connect(root/"events.sqlite3") as db:
                    rows=db.execute("SELECT zone,first_motion,last_motion,actual_start,actual_end,clip "
                                    "FROM events WHERE complete=1").fetchall()
                for zone, onset, last, start, end, clip in rows:
                    x,y,right,bottom=json.loads(zone)
                    assert .4<x<.6 and right>x and bottom>y, zone
                    assert onset-start>=14.999 and end-last>=14.999
                    with av.open(str(root/clip)) as video:
                        count=sum(1 for _ in video.decode(video=0))
                        assert count>60
                    print(f"Installed APK + emulator camera + Linux receiver: {count} frames, "
                          f"event {onset:.2f}..{last:.2f}, clip {start:.2f}..{end:.2f}", flush=True)
                    tap("Disconnect camera")
                    return
                # Inspect a completed segment while it is still in the rolling buffer.
                paths = sorted((root/"phone-buffer").glob("*/s-*.mp4"))
                if paths and paths[-1] not in inspected:
                    path = paths[-1]
                    inspected.add(path)
                    with av.open(str(path)) as sample:
                        gray = next(sample.decode(video=0)).to_ndarray(format="gray")
                    yy, xx = np.where(gray > 150)
                    bright = (int(xx.min()),int(yy.min()),int(xx.max()),int(yy.max())) if xx.size else None
                    print("Camera sample",path.name,"mean",round(float(gray.mean()),1),"bright box",bright,flush=True)
                time.sleep(2)
            raise AssertionError("No complete motion event within the test window")
        except Exception:
            ui=adb("exec-out","uiautomator","dump","/dev/tty")
            if "<?xml" in ui and "</hierarchy>" in ui:
                tree=ET.fromstring(ui[ui.index("<?xml"):ui.index("</hierarchy>")+12])
                print("Phone status:", [n.get("text") for n in tree.iter("node")
                                        if n.get("class")=="android.widget.TextView" and n.get("text")])
            if (root/"events.sqlite3").exists():
                with sqlite3.connect(root/"events.sqlite3") as db:
                    print("Saved events:", db.execute(
                        "SELECT zone,first_motion,last_motion,actual_start,actual_end,complete FROM events"
                    ).fetchall(), flush=True)
            segments = sorted((root/"phone-buffer").glob("*/s-*.mp4"))
            print("Buffered segments:", len(segments), [s.name for s in segments[-4:]], flush=True)
            (root/"camera-state.txt").write_text(adb("shell","dumpsys","media.camera"))
            camera_lines = [line for line in adb("logcat", "-d", "-t", "4000").splitlines()
                            if re.search(r"camera|codec|muxer|goldfish", line, re.I)]
            (root/"camera.log").write_text("\n".join(camera_lines))
            print(adb("logcat","-d","MotionCapture:I","AndroidRuntime:E","CameraService:E","MediaCodec:E","*:S")[-8000:])
            raise
        finally:
            process.terminate()
            process.wait(timeout=10)


if __name__=="__main__":
    run(Path(os.environ.get("CAMERA_TEST_OUTPUT","demo-recordings")))
