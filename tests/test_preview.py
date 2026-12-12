import http.client
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from web_control import ControlManager, Handler, Server


class PreviewTests(unittest.TestCase):
    def test_closed_browser_releases_stream_while_camera_offline(self):
        finished = threading.Event()

        class ObservedHandler(Handler):
            def preview_stream(self):
                try:
                    super().preview_stream()
                finally:
                    finished.set()

        manager = Mock(closed=threading.Event())
        manager.preview_data.return_value = (None, None)
        with Server(("127.0.0.1", 0), manager) as server:
            server.RequestHandlerClass = ObservedHandler
            thread = threading.Thread(target=server.handle_request)
            thread.start()
            conn = http.client.HTTPConnection(*server.server_address, timeout=4)
            try:
                conn.request("GET", "/preview.mjpg")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                response.close()
                conn.close()
                self.assertTrue(finished.wait(3))
            finally:
                manager.closed.set()
                conn.close()
                thread.join(4)

    def test_repeated_poll_skips_reading_unchanged_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "preview.jpg"
            path.write_bytes(b"frame")
            manager = Mock(lock=threading.RLock(), preview_file=path)
            marker, data = ControlManager.preview_data(manager)
            self.assertEqual(data, b"frame")
            with patch.object(Path, "read_bytes", side_effect=AssertionError):
                self.assertEqual(ControlManager.preview_data(manager, marker), (marker, None))
