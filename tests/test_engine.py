from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

import av
import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from recorder import capture_command, processor_description, record, resolve_processor


class ProcessorTests(unittest.TestCase):
    def test_processor_unavailable(self):
        with patch("recorder.gpu_runtime", side_effect=RuntimeError("Missing driver")):
            with self.assertLogs(level=logging.WARNING) as logs:
                self.assertEqual(resolve_processor("auto"), "cpu")
            self.assertIn("Falling back to CPU", logs.output[0])
            self.assertEqual(processor_description("cpu"), "CPU (OpenCV)")
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "archive"
                with self.assertRaisesRegex(RuntimeError, "GPU processing is unavailable"):
                    record("missing.mp4", output, (0, 0, 1, 1), 45, "ffmpeg", "gpu")
                self.assertFalse(output.exists())

    def test_demo_runs_on_opencl_gpu(self):
        try:
            self.assertEqual(resolve_processor("gpu"), "gpu")
        except RuntimeError as error:
            self.skipTest(str(error))
        self.assertIn("GPU (OpenCL / ", processor_description("gpu"))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "archive"
            video = ROOT / "examples" / "zone-demo.mp4"
            record(video, output, (.5, 0, 1, 1), 45, os.environ.get("FFMPEG", "ffmpeg"), "gpu")
            with closing(sqlite3.connect(output / "events.sqlite3")) as db:
                rows = db.execute("SELECT first_motion, last_motion, actual_start, actual_end, "
                                  "complete, clip FROM events").fetchall()
            self.assertEqual(len(rows), 1)
            first, last, start, end, complete, clip = rows[0]
            self.assertGreater(first, 20)
            self.assertLess(first, 23)
            self.assertLessEqual(start, first - 15)
            self.assertGreaterEqual(end, last + 15)
            self.assertEqual(complete, 1)
            with av.open(str(output / clip)) as media:
                self.assertTrue(next(media.decode(video=0)).key_frame)


class CameraInputs(unittest.TestCase):
    def serve(self, handler, path="/video"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}{path}"

    def test_rtsp_uses_tcp_and_keeps_h264_packets(self):
        command, live = capture_command("rtsp://192.168.1.50:8554/camera", "ffmpeg")
        self.assertTrue(live)
        self.assertEqual(command[command.index("-rtsp_transport") + 1], "tcp")
        self.assertEqual(command[command.index("-c:v") + 1], "copy")

    def test_live_capture_can_write_atomic_preview(self):
        command, live = capture_command("rtsp://192.168.1.50:8554/camera", "ffmpeg", "/tmp/preview.jpg")
        self.assertTrue(live)
        self.assertEqual(command[-5:-3], ["-update", "1"])
        self.assertEqual(command[-3:-1], ["-atomic_writing", "1"])
        self.assertIn("-atomic_writing", command)
        self.assertEqual(command[-1], "/tmp/preview.jpg")

    def test_mjpeg_motion_is_saved_as_partial_h264_when_stopped(self):
        stop = Event()
        frames = []
        box_positions = (75, 80, 85, 90)
        for x in (None, *box_positions):
            image = np.full((96, 160, 3), 45, dtype=np.uint8)
            if x is not None:
                image[34:65, x:x+30] = 235
            ok, jpeg = cv2.imencode(".jpg", image)
            self.assertTrue(ok)
            frames.append(jpeg.tobytes())

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                try:
                    for index in range(82):
                        image = frames[0] if index < 33 or index >= 61 else frames[1 + index % 4]
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                         + f"Content-Length: {len(image)}\r\n\r\n".encode()
                                         + image + b"\r\n")
                        self.wfile.flush()
                        if index == 66:
                            stop.set()
                        time.sleep(.083)
                except OSError:
                    pass

        url = self.serve(Handler)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "archive"
            record(url, output, (.4, 0, 1, 1), 45, os.environ.get("FFMPEG", "ffmpeg"), "cpu",
                   stop_requested=stop.is_set, preview_file=output / "preview.jpg")
            self.assertTrue((output / "preview.jpg").is_file())
            with closing(sqlite3.connect(output / "events.sqlite3")) as db:
                rows = db.execute(
                    "SELECT first_motion, last_motion, requested_start, requested_end, "
                    "actual_start, actual_end, complete, clip FROM events"
                ).fetchall()
            self.assertEqual(len(rows), 1)
            first, last, requested_start, requested_end, start, end, complete, clip = rows[0]
            # The first sample at exactly two seconds is eligible after warmup.
            self.assertGreaterEqual(first, 2)
            self.assertGreater(last, first)
            self.assertAlmostEqual(first - requested_start, 15)
            self.assertAlmostEqual(requested_end - last, 15)
            self.assertLessEqual(start, first)
            self.assertGreater(end, last)
            self.assertEqual(complete, 0)
            self.assertEqual(list((output / "buffer").iterdir()), [])
            with av.open(str(output / clip)) as media:
                self.assertEqual(media.streams.video[0].codec_context.name, "h264")
                self.assertFalse(media.streams.audio)
                positions = set()
                box_at_onset = False
                for frame in media.decode(video=0):
                    timestamp = start + frame.time
                    if not first - .04 <= timestamp <= last + .04:
                        continue
                    gray = frame.to_ndarray(format="gray")
                    columns = np.flatnonzero(np.count_nonzero(gray[34:65] > 150, axis=0) > 15)
                    if not 27 <= len(columns) <= 33:
                        continue
                    left = int(columns[0])
                    position = min(box_positions, key=lambda x: abs(x - left))
                    if abs(position - left) > 1:
                        continue
                    positions.add(position)
                    if abs(timestamp - first) <= .04:
                        box_at_onset = True
                self.assertTrue(box_at_onset, "The decoded clip must show the box at motion onset")
                self.assertGreaterEqual(len(positions), 2, "The decoded clip must show the box moving")

    def test_failed_http_camera_keeps_credentials_out_of_error(self):
        requested = Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                requested.set()
                self.send_error(404)

        url = self.serve(Handler, "/video?token=secret")
        url = url.replace("http://", "http://user:password@", 1)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "archive"
            with self.assertRaisesRegex(RuntimeError, "no readable frames") as error:
                record(url, output, (0, 0, 1, 1), 45, os.environ.get("FFMPEG", "ffmpeg"), "cpu")
            self.assertTrue(requested.is_set())
            self.assertNotIn("secret", str(error.exception))
            self.assertNotIn("password", str(error.exception))
            self.assertEqual(list((output / "buffer").iterdir()), [])

    def test_full_disk_reserve_prevents_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "archive"
            usage = type("Usage", (), {"free": 10 * 1024 ** 2})
            with patch("recorder.shutil.disk_usage", return_value=usage):
                with self.assertRaisesRegex(OSError, "disk space"):
                    record(ROOT / "examples" / "zone-demo.mp4", output, (0, 0, 1, 1), 45,
                           "ffmpeg", "cpu", reserve_mb=20)
            self.assertFalse((output / "buffer").exists())


if __name__ == "__main__":
    unittest.main()
