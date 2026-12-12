from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
from queue import Empty
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest

import av
import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from control import Worker, default_profile


@unittest.skipUnless(shutil.which(os.environ.get('FFMPEG', 'ffmpeg')), 'FFmpeg required')
class ReconnectTests(unittest.TestCase):
    def test_mjpeg_worker_finalizes_and_retries_after_camera_drops(self):
        requests = []
        frames = []
        for offset in (None, 70, 79, 88, 97):
            image = np.full((90, 160, 3), 45, dtype=np.uint8)
            if offset is not None:
                image[27:65, offset:offset + 27] = 240
            ok, jpeg = cv2.imencode('.jpg', image)
            self.assertTrue(ok)
            frames.append(jpeg.tobytes())

        class Camera(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                requests.append(self.path)
                attempt = len(requests)
                if attempt == 2:
                    self.send_error(503)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
                self.end_headers()
                try:
                    for index in range(74):
                        jpeg = frames[0] if index < 36 else frames[1 + index % 4]
                        self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\n'
                                         + f'Content-Length: {len(jpeg)}\r\n\r\n'.encode() + jpeg + b'\r\n')
                        self.wfile.flush()
                        time.sleep(.067)
                except OSError:
                    pass

        with TemporaryDirectory() as directory, ThreadingHTTPServer(('127.0.0.1', 0), Camera) as server:
            server_thread = Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            path = Path(directory)
            profile = dict(default_profile(), source='mjpeg', processor='cpu', reserve_mb='0', output=str(path),
                           url=f'http://127.0.0.1:{server.server_port}/video?token=example')
            worker = Worker('Camera under test', profile)
            seen = []
            try:
                deadline = time.monotonic() + 28
                while time.monotonic() < deadline and seen.count(('camera', 'Reconnecting…')) < 2:
                    self.assertIsNone(worker.poll(), seen)
                    try:
                        seen.append(worker.events.get(timeout=.2))
                    except Empty:
                        pass
                self.assertEqual([value for kind, value in seen if kind == 'camera'],
                                 ['Camera connected', 'Reconnecting…', 'Camera connected', 'Reconnecting…'],
                                 (len(requests), seen))
                self.assertNotIn('example', repr(seen))
                self.assertGreaterEqual(len(requests), 3)
                with closing(sqlite3.connect(path / 'events.sqlite3')) as db:
                    clips = db.execute('SELECT first_motion, actual_start, actual_end, complete, clip '
                                       'FROM events ORDER BY rowid').fetchall()
                self.assertEqual(len(clips), 2, seen)
                for onset, start, end, complete, clip in clips:
                    self.assertGreaterEqual(onset, 2)
                    self.assertLess(start, onset)
                    self.assertGreater(end, onset)
                    self.assertLess(end, 8)
                    self.assertEqual(complete, 0)
                    with av.open(str(path / clip)) as media:
                        self.assertEqual(media.streams.video[0].codec_context.name, 'h264')
                        self.assertTrue(next(media.decode(video=0)).key_frame)
                with av.open(str(path / 'preview.jpg'), format='mjpeg') as preview:
                    frame = next(preview.decode(video=0))
                    self.assertLessEqual(frame.width, 640)
                    self.assertLessEqual(frame.height, 360)
            finally:
                worker.stop()
                deadline = time.monotonic() + 12
                while (code := worker.poll()) is None and time.monotonic() < deadline:
                    time.sleep(.05)
                if code is None:
                    worker.process.kill()
                    worker.process.wait(timeout=4)
                server.shutdown()
                server_thread.join(timeout=2)
            self.assertEqual(code, 0)
            self.assertEqual(list((path / 'buffer').iterdir()), [])
