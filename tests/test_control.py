import os
from pathlib import Path
from queue import SimpleQueue
import stat
import sys
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from control import CameraControl, SOURCES, default_profile, event_from_output, load_settings
from control import save_settings, worker_command


class FakeWorker:
    def __init__(self, name, profile):
        self.name, self.profile = name, profile
        self.stop_started = None
        self.events = SimpleQueue()
        self.events.put(('processor', 'CPU (OpenCV)'))
        if profile['source'] == 'android':
            self.events.put(('pin', '012345'))

    def poll(self):
        return 0 if self.stop_started is not None else None

    def stop(self):
        self.stop_started = 1


class ControlTests(unittest.TestCase):
    def hidden_window(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk display unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        return window

    def test_settings_roundtrip_and_failed_replace(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / 'motion-camera' / 'settings.json'
            front = dict(default_profile(), source='rtsp', url='rtsp://user:password@camera/stream',
                         zone=('0.25', '0', '1', '0.75'))
            profiles = {'Hall': default_profile(), 'Front': front}
            save_settings(target, 'Front', profiles)
            self.assertEqual(load_settings(target), ('Front', profiles))
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
            with patch('control.os.replace', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    save_settings(target, 'Hall', profiles)
            self.assertEqual(load_settings(target), ('Front', profiles))
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_worker_arguments(self):
        stop = Path('working directory') / 'stop'
        receiver, env = worker_command(default_profile(), stop)
        self.assertEqual(receiver[:2], [sys.executable, '-u'])
        self.assertEqual(Path(receiver[2]).name, 'receiver.py')
        self.assertEqual(receiver[receiver.index('--processor') + 1], 'gpu')
        self.assertEqual(receiver[receiver.index('--retention-days') + 1], '7')
        self.assertNotIn('MOTION_CAMERA_URL', env)
        for source, url in [('rtsp', 'rtsp://user:password@camera/stream'),
                            ('mjpeg', 'https://user:password@camera/video')]:
            with self.subTest(source=source):
                profile = dict(default_profile(), source=source, url=url, processor='auto')
                command, env = worker_command(profile, stop)
                self.assertEqual(Path(command[2]).name, 'recorder.py')
                self.assertEqual(command[3], '-')
                self.assertNotIn(url, ' '.join(command))
                self.assertEqual(env['MOTION_CAMERA_URL'], url)
                self.assertEqual(command[command.index('--stop-file') + 1], str(stop))

        profile = dict(default_profile(), source='rtsp', url='rtsp://camera:8554/live',
                       username='camera user', password='p@ss:word')
        _, env = worker_command(profile, stop)
        self.assertEqual(env['MOTION_CAMERA_URL'],
                         'rtsp://camera%20user:p%40ss%3Aword@camera:8554/live')

    def test_source_and_region_validation(self):
        for changes in ({'source': 'mjpeg', 'url': 'rtsp://cam/stream'}, {'port': '70000'},
                        {'bind': 'camera.local'}, {'min_area': 'nan'}, {'reserve_mb': '-1'},
                        {'retention_days': '-1'},
                        {'source': 'rtsp', 'url': 'rtsp://cam/', 'zone': ('1', '0', '1', '1')}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                worker_command(dict(default_profile(), **changes), Path('stop'))

    def test_runtime_reports_device_and_redacts_credentials(self):
        url = 'rtsp://admin:r%40wpass@camera.local/feed'
        self.assertEqual(event_from_output('INFO Processor: GPU (OpenCL / Device)', url),
                         ('processor', 'GPU (OpenCL / Device)'))
        self.assertEqual(event_from_output('INFO Camera connected', url), ('camera', 'Camera connected'))
        self.assertEqual(event_from_output('Pairing code: 001234', ''), ('pin', '001234'))
        self.assertEqual(event_from_output('Pairing code used', ''), ('pin-used', ''))
        self.assertIsNone(event_from_output(f'unstructured output {url}', url))
        event = event_from_output(f'ERROR Could not open {url} for admin using r@wpass', url)
        self.assertEqual(event, ('error', 'Could not open [hidden] for [hidden] using [hidden]'))

    def test_hidden_tk_start_pair_restart_and_stop(self):
        window = self.hidden_window()
        with TemporaryDirectory() as folder, patch('control.Worker', FakeWorker):
            app = CameraControl(window, Path(folder) / 'settings.json')
            self.assertEqual(app.form()['processor'], 'gpu')
            app.inputs['source'].set(SOURCES['mjpeg'])
            app.source_changed()
            self.assertEqual(app.form()['source'], 'mjpeg')
            app.show_profile('Default')
            app.start()
            app.tick()
            first = app.worker
            self.assertEqual((app.pin.get(), app.device.get()), ('012345', 'CPU (OpenCV)'))
            first.events.put(('pin-used', ''))
            app.tick()
            self.assertEqual(app.pin.get(), '—')
            self.assertEqual(str(app.restart_pin['state']), 'normal')
            app.regenerate()
            self.assertIs(app.worker, first)
            app.tick()
            self.assertIsNot(app.worker, first)
            self.assertEqual(first.stop_started, 1)
            app.stop()
            app.tick()
            self.assertEqual(app.state.get(), 'Stopped')

    def test_hidden_tk_ip_reconnect_reuses_the_worker(self):
        window = self.hidden_window()
        with TemporaryDirectory() as folder, patch('control.Worker', FakeWorker):
            app = CameraControl(window, Path(folder) / 'settings.json')
            url = 'rtsp://camera/stream'
            app.spawn('IP camera', dict(default_profile(), source='rtsp', url=url))
            worker = app.worker
            connected = event_from_output('INFO Camera connected', url)
            reconnecting = event_from_output('WARNING Camera connection lost. Reconnecting.', url)
            for event, state in ((connected, 'Running'), (reconnecting, 'Reconnecting'), (connected, 'Running')):
                worker.events.put(event)
                app.tick()
                self.assertEqual(app.state.get(), state)
                self.assertEqual(app.camera.get(), event[1])
                self.assertEqual(app.device.get(), 'CPU (OpenCV)')
                self.assertIs(app.worker, worker)
            worker.events.put(reconnecting)
            app.tick()
            self.assertEqual(str(app.stop_button['state']), 'normal')
            app.stop()
            worker.events.put(connected)
            app.tick()
            self.assertEqual(app.state.get(), 'Stopped')
            self.assertIsNone(app.worker)
