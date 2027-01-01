import http.client
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from web_control import ControlManager, Handler, Server, dashboard


class PreviewTests(unittest.TestCase):
    def dashboard_html(self, source):
        manager = Mock(lock=threading.RLock())
        manager.selected = 'Default'
        manager.profiles = {'Default': {
            'source': source, 'url': '', 'username': '', 'password': '', 'output': 'recordings',
            'bind': '0.0.0.0', 'port': '8766', 'zone': ('0', '0', '1', '1'),
            'min_area': '45', 'reserve_mb': '256', 'retention_days': '7', 'processor': 'auto'}}
        manager.status.return_value = {
            'source': source, 'running': False, 'state': 'Stopped', 'device': '—',
            'camera': '—', 'pin': '—', 'notice': '', 'preview': False, 'preview_file': ''}
        return dashboard(manager).decode('utf-8')

    def test_ip_dashboard_has_drag_zone_selector(self):
        page = self.dashboard_html('mjpeg')
        self.assertIn('id="preview-frame"', page)
        self.assertIn('id="zone-selection"', page)
        self.assertIn('Drag on the live image', page)
        self.assertIn('pointerdown', page)
        self.assertIn('id="full-frame"', page)

    def test_android_dashboard_keeps_phone_zone_selection(self):
        page = self.dashboard_html('android')
        self.assertNotIn('id="preview-frame"', page)
        self.assertIn('Select the monitored area in the Motion Camera phone app', page)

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
