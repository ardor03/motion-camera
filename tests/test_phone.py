import http.client
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from receiver import Handler, Receiver, Server
from test_recorder import frames


class PhoneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ffmpeg = os.environ.get("FFMPEG", "ffmpeg")
        self.source = ROOT/"examples/zone-demo.mp4"
        self.pieces = self.root/"segments"
        self.pieces.mkdir()
        subprocess.run([self.ffmpeg, "-loglevel", "error", "-i", str(self.source), "-c", "copy",
                        "-f", "segment", "-segment_time", "1", "-reset_timestamps", "1",
                        str(self.pieces/"%03d.mp4")], check=True)
        self.storage = self.root/"storage"
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.token = "test-key"
        self.server.receiver = Receiver(self.storage, self.ffmpeg)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.server.receiver.close()

    def rows(self):
        db = sqlite3.connect(self.storage/"events.sqlite3")
        try:
            return db.execute("SELECT actual_start,actual_end,complete,clip FROM events").fetchall()
        finally:
            db.close()

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "JDK needed for Android wire client")
    def test_android_client_through_network_to_mp4(self):
        classes = self.root/"classes"
        classes.mkdir()
        subprocess.run(["javac", "-d", str(classes), str(ROOT/"android/src/Wire.java"),
                        str(ROOT/"tests/PhoneReplay.java")], check=True)
        subprocess.run(["java", "-cp", str(classes), "PhoneReplay",
                        f"http://127.0.0.1:{self.server.server_port}", "test-key", str(self.pieces)], check=True)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        start, end, complete, clip = rows[0]
        self.assertEqual((start, end, complete), (6, 38, 1))
        self.assertEqual(frames(self.storage/clip), frames(self.source, start, end))
        self.assertFalse(list((self.storage/"phone-buffer").iterdir()))

    def test_key_required(self):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            c.request("POST", "/camera/"+"0"*32+"/end", body=b"")
            self.assertEqual(c.getresponse().status, 401)
        finally:
            c.close()

    def test_gap_and_restart_preserve_partial_event(self):
        r = self.server.receiver
        zone = (0.5,0,1,1)
        for i in range(25):
            r.receive("phone", i, i*1000000, (i+1)*1000000, zone, (self.pieces/f"{i:03}.mp4").read_bytes())
        # Simulate losing the process after acknowledging an active event.
        r.stream.db.close()
        r.stream = None
        self.server.receiver = Receiver(self.storage, self.ffmpeg)
        start, end, complete, clip = self.rows()[0]
        self.assertEqual((start, end, complete), (6, 25, 0))
        self.assertEqual(frames(self.storage/clip), frames(self.source, start, end))

    def test_missing_segment_splits_history(self):
        r = self.server.receiver
        zone = (0.5,0,1,1)
        for i in list(range(24))+[28,29]:
            r.receive("phone", i, i*1000000, (i+1)*1000000, zone, (self.pieces/f"{i:03}.mp4").read_bytes())
        r.close()
        start, end, complete, _ = self.rows()[0]
        self.assertEqual((start, end, complete), (6, 24, 0))
