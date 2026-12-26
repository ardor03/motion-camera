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
from recorder import (capture_command, capture_encoder, processor_description, record,
                      cuda_decode_available, nvenc_available, resolve_processor,
                      safe_ffmpeg_details)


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

    def test_rtsp_nvenc_normalizer_uses_constant_rate_h264(self):
        command, live = capture_command("rtsp://192.168.1.50:8554/camera", "ffmpeg",
                                        encoder="h264_nvenc")
        self.assertTrue(live)
        self.assertEqual(command[command.index("-c:v") + 1], "h264_nvenc")
        self.assertEqual(command[command.index("-fps_mode") + 1], "cfr")
        self.assertEqual(command[command.index("-r") + 1], "30")
        self.assertEqual(command[command.index("-bf") + 1], "0")
        self.assertIn("-force_key_frames", command)

    def test_gpu_capture_encoder_falls_back_when_nvenc_is_unavailable(self):
        with patch("recorder.nvenc_available", return_value=True):
            self.assertEqual(capture_encoder("rtsp://camera/stream", "ffmpeg", "gpu"),
                             "h264_nvenc")
        with patch("recorder.nvenc_available", return_value=False):
            self.assertEqual(capture_encoder("rtsp://camera/stream", "ffmpeg", "gpu"),
                             "libx264")
        self.assertEqual(capture_encoder(ROOT / "examples" / "zone-demo.mp4", "ffmpeg", "gpu"),
                         "copy")

    def test_ffmpeg_diagnostic_redacts_camera_url(self):
        details = safe_ffmpeg_details(
            "[rtsp @ 0x1] failed to open rtsp://user:password@camera/live?token=secret\n"
            "Connection refused")
        self.assertNotIn("password", details)
        self.assertNotIn("secret", details)
        self.assertIn("<camera-url-redacted>", details)

    def test_nvenc_probe_uses_supported_frame_dimensions(self):
        with patch("recorder.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "probe failed"
            self.assertFalse(nvenc_available("ffmpeg"))
        self.assertTrue(any("s=256x256" in argument for argument in run.call_args.args[0]))

    def test_cuda_decode_probe_requires_h264_cuvid_and_cuda_filters(self):
        results = [
            type("Result", (), {"returncode": 0, "stdout": "h264_cuvid", "stderr": ""})(),
            type("Result", (), {"returncode": 0, "stdout": "scale_cuda hwdownload", "stderr": ""})(),
            type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
        ]
        with patch("recorder.subprocess.run", side_effect=results) as run:
            self.assertTrue(cuda_decode_available("ffmpeg"))
        self.assertIn("hwupload_cuda,scale_cuda=256:256", run.call_args.args[0])

    def test_rtsp_cuda_decode_uses_nvdec_and_gpu_scaling(self):
        preview = Path("preview folder") / "preview.jpg"
        command, live = capture_command("rtsp://192.168.1.50:8554/camera", "ffmpeg", preview,
                                        encoder="h264_nvenc", cuda_decode=True)
        self.assertTrue(live)
        self.assertEqual(command[command.index("-hwaccel") + 1], "cuda")
        self.assertEqual(command[command.index("-c:v") + 1], "h264_cuvid")
        self.assertIn("scale_cuda=trunc(iw/2)*2:trunc(ih/2)*2", command)
        self.assertIn("scale_cuda=640:360:force_original_aspect_ratio=decrease,"
                      "hwdownload,format=nv12,fps=5", command)

    def test_live_capture_can_replace_an_atomic_preview(self):
        preview = Path("preview folder") / "preview.jpg"
        command, live = capture_command("rtsp://192.168.1.50:8554/camera", "ffmpeg", preview)
        self.assertTrue(live)
        self.assertIn("-y", command)
        self.assertEqual(command[-5:], ["-update", "1", "-atomic_writing", "1", str(preview.absolute())])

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
