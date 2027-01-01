import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.parse import urlencode

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from receiver import Handler, Receiver, Server


class ReceiverUiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.token = "test-key"
        self.server.receiver = Receiver(self.root, "ffmpeg")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.server.receiver.close()

    def request(self, method, path, fields=None, cookie=None):
        body = urlencode(fields or {})
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if cookie:
            headers["Cookie"] = cookie
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        headers = dict(response.getheaders())
        connection.close()
        return response.status, headers, data

    def test_panel_requires_login(self):
        status, _, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"pairing key", body)

        status, _, _ = self.request("GET", "/api/status")
        self.assertEqual(status, 401)

    def test_login_status_and_settings(self):
        status, headers, _ = self.request("POST", "/login", {"key": "test-key"})
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        session_id = cookie.split("=", 1)[1]
        csrf = self.server.sessions[session_id][1]

        status, _, body = self.request("GET", "/api/status", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["config"]["processing"], "auto")
        self.assertEqual(json.loads(body)["config"]["retention_days"], 7)

        status, _, body = self.request("GET", "/", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"Receiver mode", body)

        status, headers, _ = self.request("POST", "/settings", {
            "csrf": csrf, "processing": "cpu", "gpu_device": "0",
            "min_area": "82.5", "reserve_mb": "512", "retention_days": "3"}, cookie)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/")
        self.assertEqual(self.server.receiver.min_area, 82.5)
        self.assertEqual(self.server.receiver.reserve_mb, 512)
        self.assertEqual(self.server.receiver.retention_days, 3)
        self.assertEqual(json.loads((self.root / "settings.json").read_text())["processing"], "cpu")
        self.assertEqual(json.loads((self.root / "settings.json").read_text())["retention_days"], 3)

    def test_date_folder_clip_is_served(self):
        relative = Path("clips/2026-12-26/2026-12-26_14-30-05-123456.mp4")
        target = self.root / relative
        target.parent.mkdir(parents=True)
        target.write_bytes(b"test clip")

        status, headers, _ = self.request("POST", "/login", {"key": "test-key"})
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, headers, body = self.request("GET", "/" + relative.as_posix(), cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(body, b"test clip")


if __name__ == "__main__":
    unittest.main()
