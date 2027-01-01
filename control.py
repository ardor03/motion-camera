"""Motion Camera controls. Run with python control.py or python control.py --web."""
import diagnostics
import ipaddress
import base64
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
try:
    import tkinter as tk
    from tkinter import filedialog, font, messagebox, simpledialog, ttk
except ModuleNotFoundError:
    # The browser control panel does not need Tkinter.
    tk = filedialog = font = messagebox = simpledialog = ttk = None
from urllib.parse import quote, unquote, urlsplit, urlunsplit

try:
    import av
except ImportError:
    av = None


WORKSPACE = Path(__file__).resolve().parent
SOURCES = {
    'android': 'Motion Camera app',
    'rtsp': 'Android IP camera — RTSP (H.264)',
    'mjpeg': 'Android IP camera — HTTP(S) MJPEG',
}
PROCESSORS = {'gpu': 'GPU required', 'auto': 'Auto (GPU or CPU)', 'cpu': 'CPU only'}
FULL = ('0', '0', '1', '1')
FIELDS = ('source', 'url', 'username', 'password', 'output', 'bind', 'port', 'min_area',
          'reserve_mb', 'retention_days', 'processor')
PAIRING_SECONDS = 600
STOP_GRACE_SECONDS = 18


def default_profile():
    return dict(source='android', url='', username='', password='',
                output=str(Path.home() / 'Videos' / 'Motion Camera'),
                bind='0.0.0.0', port='8766', zone=FULL, min_area='45', reserve_mb='256',
                retention_days='7', processor='gpu')


def settings_path():
    xdg = os.environ.get('XDG_CONFIG_HOME', '')
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / '.config'
    return base / 'motion-camera' / 'settings.json'


def load_settings(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return 'Default', {'Default': default_profile()}
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('profiles'), dict):
        raise ValueError('Invalid settings format')
    profiles = {}
    for name, saved in data['profiles'].items():
        if not name or not isinstance(saved, dict):
            raise ValueError('Invalid camera profile')
        profile = default_profile()
        for field in FIELDS:
            if isinstance(saved.get(field), str):
                profile[field] = saved[field]
        zone = saved.get('zone')
        if isinstance(zone, list) and len(zone) == 4 and all(isinstance(v, str) for v in zone):
            profile['zone'] = tuple(zone)
        if profile['source'] not in SOURCES or profile['processor'] not in PROCESSORS:
            raise ValueError('Invalid source or processor in camera profile')
        profiles[name] = profile
    selected = data.get('selected')
    if not isinstance(selected, str) or selected not in profiles:
        raise ValueError('No selected camera profile')
    return selected, profiles


def save_settings(path, selected, profiles):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == 'posix':
        path.parent.chmod(0o700)
    fd, temporary = tempfile.mkstemp(prefix='.settings-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(dict(version=1, selected=selected, profiles=profiles), out, indent=2)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def parse_zone(values):
    try:
        left, top, right, bottom = map(float, values)
    except ValueError:
        raise ValueError('Enter four detection zone coordinates between 0 and 1.') from None
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError('Detection zone needs left < right and top < bottom, within 0 to 1.')
    return left, top, right, bottom


def camera_url(profile):
    """Return the source URL with optional separate UI credentials applied."""
    url = profile['url'].strip()
    username = profile.get('username', '').strip()
    password = profile.get('password', '')
    if not username and not password:
        return url
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        # Let the normal URL validation below report the useful error.
        return url
    if not host:
        return url
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    login = quote(username, safe='')
    if username or password:
        login += ':' + quote(password, safe='')
        login += '@'
    netloc = login + host
    if port is not None:
        netloc += f':{port}'
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def worker_command(profile, stop_file):
    source = profile['source']
    output = profile['output'].strip()
    if not output:
        raise ValueError('Choose a recordings folder.')
    output_path = Path(output).expanduser().absolute()
    try:
        min_area = float(profile['min_area'])
        reserve = int(profile['reserve_mb'])
        retention_days = int(profile['retention_days'])
    except (TypeError, ValueError):
        raise ValueError('Enter a positive motion area and whole numbers for disk reserve '
                         'and retention.') from None
    if (not math.isfinite(min_area) or min_area <= 0 or reserve < 0 or
            retention_days < 0):
        raise ValueError('Enter a positive motion area, a nonnegative disk reserve, '
                         'and a nonnegative retention period.')
    processor = profile['processor']
    if processor not in PROCESSORS:
        raise ValueError('Choose a processor mode.')
    env = os.environ.copy()
    env.pop('MOTION_CAMERA_URL', None)
    common = ['--output', str(output_path), '--min-area', str(min_area), '--reserve-mb', str(reserve),
              '--retention-days', str(retention_days),
              '--processor', processor, '--stop-file', str(stop_file)]
    command = [sys.executable, '-u']
    if source == 'android':
        try:
            bind, port = ipaddress.IPv4Address(profile['bind'].strip()), int(profile['port'])
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError('Enter a bind IPv4 address and a port between 1 and 65535.') from None
        return command + [str(WORKSPACE / 'receiver.py'), '--bind', str(bind), '--port', str(port)] + common, env
    if source not in ('rtsp', 'mjpeg'):
        raise ValueError('Choose a camera source.')
    url = camera_url(profile)
    schemes = {'rtsp'} if source == 'rtsp' else {'http', 'https'}
    try:
        parts = urlsplit(url)
        if (parts.scheme not in schemes or not parts.hostname or parts.port == 0 or
                any(c.isspace() or ord(c) < 32 for c in url)):
            raise ValueError
    except ValueError:
        scheme = 'rtsp://' if source == 'rtsp' else 'http:// or https://'
        raise ValueError(f'Enter a camera URL starting with {scheme}.') from None
    zone = parse_zone(profile['zone'])
    env['MOTION_CAMERA_URL'] = url
    common += ['--preview-file', str(output_path / 'preview.jpg')]
    return command + [str(WORKSPACE / 'recorder.py'), '-', '--zone', *map(str, zone)] + common, env


def event_from_output(line, url):
    line = line.strip().removeprefix('INFO ')
    pairing = re.fullmatch(r'Pairing code: (\d{6})', line)
    if pairing:
        return 'pin', pairing[1]
    if line == 'Pairing code used':
        return 'pin-used', ''
    if line == 'WARNING Camera connection lost. Reconnecting.':
        return 'camera', 'Reconnecting…'
    if line in ('Camera connected', 'Camera disconnected'):
        return 'camera', line
    if line.startswith('Camera status: '):
        status = line.removeprefix('Camera status: ')
        if status in ('Preview', 'Recording event', 'Buffering history', 'Monitoring'):
            return 'camera', status
    if 'Address already in use' in line or 'WinError 10048' in line:
        return 'error', 'The selected bind address and port are already in use.'
    if line.startswith('ERROR '):
        kind, detail = 'error', line.removeprefix('ERROR ')
    elif line.startswith(('Recorder error: ', 'recorder.py: error: ', 'receiver.py: error: ')):
        kind, detail = 'error', line.split(': ', 1)[1].removeprefix('error: ')
    elif line == 'WARNING OpenCL GPU unavailable. Falling back to CPU (OpenCV).':
        return 'notice', 'OpenCL GPU unavailable. Running in CPU mode.'
    elif line.startswith(('Processor: GPU', 'Processor: CPU')):
        kind, detail = 'processor', line.removeprefix('Processor: ')
    else:
        return None
    if url:
        parts = urlsplit(url)
        secrets = [url, unquote(url), parts.username, parts.password]
        secrets.extend(unquote(part) for part in (parts.username, parts.password) if part)
        for secret in sorted(filter(None, set(secrets)), key=len, reverse=True):
            detail = detail.replace(secret, '[hidden]')
    detail = re.sub(r'(?i)(?:rtsp|https?)://\S+', '[camera URL]', detail)
    return kind, ''.join(c for c in detail if c.isprintable())[:240]


class Worker:
    def __init__(self, name, profile):
        self.name, self.profile = name, profile.copy()
        self.events = SimpleQueue()
        self.drained = threading.Event()
        self.stop_started = None
        self.escalated = False
        self.exited_at = None
        self.folder = tempfile.TemporaryDirectory(prefix='motion-camera-')
        self.stop_file = Path(self.folder.name) / 'stop'
        try:
            cmd, env = worker_command(profile, self.stop_file)
            self.process = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            encoding='utf-8', errors='replace',
                                            start_new_session=os.name == 'posix')
        except Exception:
            self.folder.cleanup()
            raise
        threading.Thread(target=self.read, args=(env.get('MOTION_CAMERA_URL', ''),), daemon=True).start()

    def read(self, url):
        try:
            with self.process.stdout as stream:
                for line in stream:
                    event = event_from_output(line, url)
                    if event is not None:
                        self.events.put(event)
        finally:
            try:
                diagnostics.worker_exit(self.profile["output"], self.process.wait(), self.stop_started is not None)
            finally:
                self.drained.set()

    def stop(self):
        if self.stop_started is not None:
            return
        self.stop_started = time.monotonic()
        try:
            self.stop_file.touch()
        except OSError:
            self.terminate(signal.SIGTERM)

    def terminate(self, sig):
        try:
            if os.name == 'posix':
                os.killpg(self.process.pid, sig)
            elif self.escalated:
                self.process.kill()
            else:
                self.process.terminate()
        except ProcessLookupError:
            pass

    def poll(self):
        code = self.process.poll()
        if code is None and self.stop_started is not None:
            elapsed = time.monotonic() - self.stop_started
            if elapsed >= STOP_GRACE_SECONDS + 4:
                self.terminate(signal.SIGKILL if os.name == 'posix' else signal.SIGTERM)
            elif elapsed >= STOP_GRACE_SECONDS and not self.escalated:
                self.terminate(signal.SIGTERM)
                self.escalated = True
        if code is not None:
            if self.exited_at is None:
                self.exited_at = time.monotonic()
            if self.drained.is_set() or time.monotonic() - self.exited_at >= 1:
                self.folder.cleanup()
                return code
        return None


class PreviewWorker:
    """Read the recorder's latest JPEG without opening another camera connection."""

    def __init__(self, profile):
        self.path = Path(profile['output']).expanduser().absolute() / 'preview.jpg'
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.frame = None
        self.frame_number = 0
        self.connected = False
        self.error = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()

    def snapshot(self):
        with self.lock:
            return self.frame_number, self.frame, self.connected, self.error

    def run(self):
        if av is None:
            with self.lock:
                self.error = 'Preview requires the project Python dependencies. Run pip install -r requirements.txt.'
            return
        last_modified = None
        while not self.stop_event.wait(.2):
            try:
                modified = self.path.stat().st_mtime_ns
                if modified == last_modified:
                    continue
                with av.open(str(self.path), format='mjpeg') as image:
                    frame = next(image.decode(video=0))
                rgb = frame.to_ndarray(format='rgb24')
            except (OSError, av.FFmpegError, StopIteration):
                continue
            last_modified = modified
            ppm = f'P6\n{frame.width} {frame.height}\n255\n'.encode('ascii') + rgb.tobytes()
            with self.lock:
                self.frame = ppm
                self.frame_number += 1
                self.connected = True


def phone_address(profile):
    bind = profile['bind'].strip()
    if bind == '0.0.0.0':
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(('192.0.2.1', 9))
                bind = probe.getsockname()[0]
        except OSError:
            return f"Use the Linux LAN IP and port {profile['port']} on the phone."
    return f"Phone address  {bind}:{profile['port'].strip()}"


class CameraControl:
    def __init__(self, root, path=None):
        self.root = root
        self.path = path if path is not None else settings_path()
        self.worker = self.pending = None
        self.preview_worker = None
        self.preview_image = None
        self.preview_frame_number = -1
        self.pin_until = 0
        self.closing = False
        self.error = ''
        try:
            self.selected, self.profiles = load_settings(self.path)
        except (OSError, ValueError):
            self.selected, self.profiles = 'Default', {'Default': default_profile()}
            self.error = 'Could not read saved settings. Review this profile before saving.'

        self.inputs = {key: tk.StringVar(root) for key in FIELDS}
        self.coords = [tk.StringVar(root) for _ in FULL]
        self.profile_name = tk.StringVar(root)
        self.state = tk.StringVar(root, 'Stopped')
        self.running_profile = tk.StringVar(root, 'Select a profile and start the recorder.')
        self.device = tk.StringVar(root, '—')
        self.camera = tk.StringVar(root, '—')
        self.pin = tk.StringVar(root, '—')
        self.pin_note = tk.StringVar(root, 'Start the receiver to generate a code.')
        self.address = tk.StringVar(root)
        self.show_password = tk.BooleanVar(root, False)
        self.notice = tk.StringVar(root, self.error)
        self.draw_origin = None
        self.draw_target = None
        self._layout()
        self.show_profile(self.selected)
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(100, self.tick)

    def _layout(self):
        root = self.root
        root.title('Motion Camera')
        root.geometry('960x738')
        root.minsize(820, 680)
        root.configure(background='#edf2f7')
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        family = font.nametofont('TkDefaultFont').actual('family')
        style = ttk.Style(root)
        style.theme_use('clam')
        style.configure('.', font=(family, 10), foreground='#16273d')
        style.configure('TFrame', background='#ffffff')
        style.configure('TLabel', background='#ffffff')
        style.configure('Surface.TFrame', background='#edf2f7')
        style.configure('Surface.TLabel', background='#edf2f7')
        style.configure('Header.TFrame', background='#12253e')
        style.configure('Title.TLabel', background='#12253e', foreground='#ffffff', font=(family, 21, 'bold'))
        style.configure('HeaderStatus.TLabel', background='#12253e', foreground='#bce3ff', font=(family, 11, 'bold'))
        style.configure('Heading.TLabel', font=(family, 13, 'bold'))
        style.configure('Muted.TLabel', foreground='#52677b')
        style.configure('Notice.TLabel', background='#edf2f7', foreground='#91371b')
        style.configure('Pin.TLabel', foreground='#00615b', font=(family, 28, 'bold'))
        style.configure('TButton', padding=(10, 5))
        style.configure('Action.TButton', background='#075f59', foreground='#ffffff', padding=(15, 7))
        style.map('Action.TButton', background=[('disabled', '#d9e3e5'), ('active', '#064b48')],
                  foreground=[('disabled', '#5c7078')])
        style.configure('TEntry', padding=(7, 5), fieldbackground='#f9fbfd')
        style.configure('TCombobox', padding=(7, 5), fieldbackground='#f9fbfd')

        header = ttk.Frame(root, style='Header.TFrame', padding=(24, 14))
        header.grid(row=0, column=0, sticky='ew')
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text='Motion Camera', style='Title.TLabel').grid(row=0, column=0, sticky='w')
        ttk.Label(header, textvariable=self.state, style='HeaderStatus.TLabel').grid(row=0, column=1, sticky='e')

        body = ttk.Frame(root, style='Surface.TFrame', padding=(20, 15, 20, 0))
        body.grid(row=1, column=0, sticky='nsew')
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(1, weight=1)
        selector = ttk.Frame(body, padding=(14, 9))
        selector.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 12))
        selector.columnconfigure(1, weight=1)
        ttk.Label(selector, text='Camera to use').grid(row=0, column=0, padx=(0, 12))
        self.profile_box = ttk.Combobox(selector, textvariable=self.profile_name, state='readonly')
        self.profile_box.grid(row=0, column=1, sticky='ew')
        self.profile_box.bind('<<ComboboxSelected>>', self.select_profile)
        ttk.Button(selector, text='Add camera', command=self.new_profile).grid(row=0, column=2, padx=(10, 5))
        ttk.Button(selector, text='Remove', command=self.remove_profile).grid(row=0, column=3)

        source = ttk.Frame(body, padding=15)
        source.grid(row=1, column=0, sticky='nsew', padx=(0, 6))
        source.columnconfigure(0, weight=1)
        ttk.Label(source, text='Camera source', style='Heading.TLabel').grid(row=0, column=0, sticky='w')
        self.source_box = ttk.Combobox(source, textvariable=self.inputs['source'], values=list(SOURCES.values()),
                                        state='readonly')
        self.source_box.grid(row=1, column=0, sticky='ew', pady=(7, 10))
        self.source_box.bind('<<ComboboxSelected>>', self.source_changed)

        self.native_fields = ttk.Frame(source)
        self.native_fields.grid(row=2, column=0, sticky='ew')
        self.native_fields.columnconfigure(0, weight=2)
        self.native_fields.columnconfigure(1, weight=1)
        self.field(self.native_fields, 'Bind IPv4 address', 'bind', 0, 0, (0, 10))
        self.field(self.native_fields, 'Port', 'port', 0, 1)
        ttk.Label(self.native_fields, text='Set the detection zone on the phone after pairing.', style='Muted.TLabel',
                  wraplength=340).grid(row=2, column=0, columnspan=2, sticky='w', pady=(12, 0))

        self.ip_fields = ttk.Frame(source)
        self.ip_fields.grid(row=2, column=0, sticky='ew')
        self.ip_fields.columnconfigure(0, weight=1)
        self.ip_fields.columnconfigure(1, weight=1)
        self.field(self.ip_fields, 'Camera URL', 'url', 0, columnspan=2)
        self.url_note = ttk.Label(self.ip_fields, style='Muted.TLabel', wraplength=340)
        self.url_note.grid(row=2, column=0, columnspan=2, sticky='w', pady=(1, 0))
        credentials = ttk.Frame(self.ip_fields)
        credentials.grid(row=3, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        credentials.columnconfigure(0, weight=1)
        credentials.columnconfigure(1, weight=1)
        self.field(credentials, 'Username (optional)', 'username', 0, padding=(0, 8))
        self.password_entry = self.field(credentials, 'Password (optional)', 'password', 0, column=1, show='•')
        ttk.Checkbutton(credentials, text='Show password', variable=self.show_password,
                        command=self.toggle_password).grid(row=2, column=1, sticky='w', pady=(2, 0))
        zone_controls = ttk.Frame(self.ip_fields)
        zone_controls.grid(row=4, column=0, columnspan=2, sticky='ew', pady=(10, 3))
        zone_controls.columnconfigure(0, weight=1)
        ttk.Label(zone_controls, text='Detection zone').grid(row=0, column=0, sticky='w')
        ttk.Button(zone_controls, text='Full frame', command=lambda: self.set_zone(FULL)).grid(row=0, column=1)
        self.diagram = tk.Canvas(self.ip_fields, background='#deebf3', highlightthickness=0,
                                 height=112, width=230, cursor='crosshair')
        self.diagram.grid(row=5, column=0, columnspan=2, sticky='ew')
        self.diagram.bind('<Configure>', self.redraw)
        self.diagram.bind('<ButtonPress-1>', self.drag_start)
        self.diagram.bind('<B1-Motion>', self.drag_move)
        self.diagram.bind('<ButtonRelease-1>', self.drag_end)
        coordinates = ttk.Frame(self.ip_fields)
        coordinates.grid(row=6, column=0, columnspan=2, sticky='ew', pady=(5, 0))
        for i, label in enumerate(('Left', 'Top', 'Right', 'Bottom')):
            coordinates.columnconfigure(i, weight=1)
            ttk.Label(coordinates, text=label).grid(row=0, column=i, sticky='w')
            ttk.Entry(coordinates, textvariable=self.coords[i], width=7).grid(row=1, column=i, sticky='ew',
                                                                            padx=(0, 5 if i < 3 else 0))
            self.coords[i].trace_add('write', self.redraw)

        right = ttk.Frame(body, style='Surface.TFrame')
        right.grid(row=1, column=1, sticky='nsew', padx=(6, 0))
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        storage = ttk.Frame(right, padding=15)
        storage.grid(row=0, column=0, sticky='new')
        storage.columnconfigure(0, weight=1)
        ttk.Label(storage, text='Recording', style='Heading.TLabel').grid(row=0, column=0, sticky='w')
        ttk.Label(storage, text='Recordings folder').grid(row=1, column=0, sticky='w', pady=(7, 3))
        folder = ttk.Frame(storage)
        folder.grid(row=2, column=0, sticky='ew')
        folder.columnconfigure(0, weight=1)
        ttk.Entry(folder, textvariable=self.inputs['output'], width=12).grid(row=0, column=0, sticky='ew')
        ttk.Button(folder, text='Browse…', command=self.choose_folder).grid(row=0, column=1, padx=(7, 0))
        thresholds = ttk.Frame(storage)
        thresholds.grid(row=3, column=0, sticky='ew', pady=(3, 0))
        thresholds.columnconfigure((0, 1, 2), weight=1)
        self.field(thresholds, 'Motion area (px²)', 'min_area', 0, 0, (0, 10))
        self.field(thresholds, 'Disk reserve (MiB)', 'reserve_mb', 0, 1)
        self.field(thresholds, 'Keep recordings (days)', 'retention_days', 0, 2)
        ttk.Label(storage, text='Processor').grid(row=4, column=0, sticky='w', pady=(7, 3))
        ttk.Combobox(storage, textvariable=self.inputs['processor'], values=list(PROCESSORS.values()),
                     state='readonly').grid(row=5, column=0, sticky='ew')

        runtime = ttk.Frame(right, padding=15)
        runtime.grid(row=1, column=0, sticky='nsew', pady=(12, 0))
        runtime.columnconfigure(1, weight=1)
        runtime.rowconfigure(4, weight=1)
        ttk.Label(runtime, text='Recorder status', style='Heading.TLabel').grid(row=0, column=0, columnspan=2, sticky='w')
        ttk.Label(runtime, textvariable=self.running_profile, style='Muted.TLabel', wraplength=300).grid(
            row=1, column=0, columnspan=2, sticky='w', pady=(2, 7))
        ttk.Label(runtime, text='Device').grid(row=2, column=0, sticky='nw', padx=(0, 14))
        ttk.Label(runtime, textvariable=self.device, wraplength=215).grid(row=2, column=1, sticky='w')
        ttk.Label(runtime, text='Camera').grid(row=3, column=0, sticky='w', padx=(0, 14))
        ttk.Label(runtime, textvariable=self.camera).grid(row=3, column=1, sticky='w')
        self.preview_label = tk.Label(runtime, text='Live preview starts when the camera is running.',
                                     background='#10171a', foreground='#d9e3e5',
                                     anchor='center', justify='center')
        self.preview_label.grid(row=4, column=0, columnspan=2, sticky='nsew', pady=(12, 0))
        self.pairing = ttk.Frame(source)
        self.pairing.grid(row=3, column=0, sticky='new', pady=(24, 0))
        ttk.Separator(self.pairing).grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 12))
        self.pairing.columnconfigure(0, weight=1)
        ttk.Label(self.pairing, text='Pairing code').grid(row=1, column=0, sticky='w')
        ttk.Label(self.pairing, textvariable=self.pin, style='Pin.TLabel').grid(row=2, column=0, sticky='w')
        ttk.Label(self.pairing, textvariable=self.address, style='Muted.TLabel', wraplength=300).grid(
            row=3, column=0, sticky='w')
        ttk.Label(self.pairing, textvariable=self.pin_note, style='Muted.TLabel', wraplength=300).grid(
            row=4, column=0, sticky='w', pady=(2, 6))
        self.restart_pin = ttk.Button(self.pairing, text='Restart for new code', command=self.regenerate)
        self.restart_pin.grid(row=2, column=1, sticky='e', padx=(10, 0))

        footer = ttk.Frame(root, style='Surface.TFrame', padding=(20, 9, 20, 12))
        footer.grid(row=2, column=0, sticky='ew')
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.notice, style='Notice.TLabel', wraplength=445).grid(row=0, column=0, sticky='w')
        self.apply_button = ttk.Button(footer, text='Apply settings', command=self.apply)
        self.apply_button.grid(row=0, column=1, padx=(10, 7))
        self.stop_button = ttk.Button(footer, text='Stop', command=self.stop)
        self.stop_button.grid(row=0, column=2, padx=(0, 7))
        self.start_button = ttk.Button(footer, text='Start', style='Action.TButton', command=self.start)
        self.start_button.grid(row=0, column=3)

    def field(self, parent, label, field, row, column=0, padding=(0, 0), show='', columnspan=1):
        ttk.Label(parent, text=label).grid(row=row, column=column, columnspan=columnspan,
                                           sticky='w', pady=(3, 3), padx=padding)
        entry = ttk.Entry(parent, textvariable=self.inputs[field], width=12, show=show)
        entry.grid(
            row=row + 1, column=column, columnspan=columnspan, sticky='ew', padx=padding)
        return entry

    def toggle_password(self):
        self.password_entry.configure(show='' if self.show_password.get() else '•')

    def preview_message(self, message):
        self.preview_image = None
        self.preview_frame_number = -1
        self.preview_label.configure(image='', text=message)

    def start_preview(self, profile):
        self.stop_preview(False)
        self.preview_message('Connecting to camera preview…')
        self.preview_worker = PreviewWorker(profile)
        self.preview_worker.start()

    def stop_preview(self, show_message=True):
        if self.preview_worker is not None:
            self.preview_worker.stop()
            self.preview_worker = None
        self.preview_image = None
        self.preview_frame_number = -1
        if show_message:
            self.preview_message('Live preview stopped.')

    def refresh_preview(self):
        if self.preview_worker is None or self.camera.get() != 'Camera connected':
            return
        number, ppm, connected, error = self.preview_worker.snapshot()
        if ppm is not None and number != self.preview_frame_number:
            try:
                self.preview_image = tk.PhotoImage(
                    data=base64.b64encode(ppm).decode('ascii'), format='PPM')
            except tk.TclError as exc:
                self.preview_message(f'Could not display preview: {exc}')
            else:
                self.preview_frame_number = number
                self.preview_label.configure(image=self.preview_image, text='')
        elif error and self.preview_image is None:
            self.preview_message(f'Preview unavailable:\n{error}')
        elif connected and self.preview_image is None:
            self.preview_label.configure(text='Connected; waiting for video frame…')

    def set_zone(self, values):
        for var, value in zip(self.coords, values):
            var.set(value)

    def redraw(self, *_args):
        canvas = self.diagram
        canvas.delete('all')
        width, height = max(1, canvas.winfo_width() - 1), max(1, canvas.winfo_height() - 1)
        for division in (.25, .5, .75):
            canvas.create_line(width * division, 0, width * division, height, fill='#cadbe7')
            canvas.create_line(0, height * division, width, height * division, fill='#cadbe7')
        try:
            region = self.drag_zone() if self.draw_origin and self.draw_target else parse_zone(
                [var.get() for var in self.coords])
        except ValueError:
            return
        x, y, r, b = region
        canvas.create_rectangle(x * width, y * height, r * width, b * height, outline='#00665c', width=3)

    def diagram_point(self, event):
        return (max(0, min(1, event.x / max(1, self.diagram.winfo_width() - 1))),
                max(0, min(1, event.y / max(1, self.diagram.winfo_height() - 1))))

    def drag_zone(self):
        x, y = self.draw_origin
        r, b = self.draw_target
        return min(x, r), min(y, b), max(x, r), max(y, b)

    def drag_start(self, event):
        self.draw_origin = self.draw_target = self.diagram_point(event)

    def drag_move(self, event):
        if self.draw_origin is not None:
            self.draw_target = self.diagram_point(event)
            self.redraw()

    def drag_end(self, event):
        if self.draw_origin is None:
            return
        self.draw_target = self.diagram_point(event)
        zone = tuple(f'{value:.4f}' for value in self.drag_zone())
        self.draw_origin = self.draw_target = None
        try:
            parse_zone(zone)
        except ValueError:
            self.redraw()
        else:
            self.set_zone(zone)

    def choose_folder(self):
        folder = self.inputs['output'].get()
        chosen = filedialog.askdirectory(parent=self.root, initialdir=folder if Path(folder).is_dir() else Path.home(),
                                         mustexist=False, title='Choose recordings folder')
        if chosen:
            self.inputs['output'].set(chosen)

    def form(self):
        result = {field: value.get() for field, value in self.inputs.items()}
        result['source'] = tuple(SOURCES)[self.source_box.current()]
        result['processor'] = {label: mode for mode, label in PROCESSORS.items()}[result['processor']]
        result['zone'] = tuple(var.get() for var in self.coords)
        return result

    def show_profile(self, name):
        self.selected = name
        self.profile_box.configure(values=sorted(self.profiles, key=str.casefold))
        self.profile_name.set(name)
        profile = self.profiles[name]
        for field in FIELDS:
            self.inputs[field].set(profile[field])
        self.inputs['source'].set(SOURCES[profile['source']])
        self.inputs['processor'].set(PROCESSORS[profile['processor']])
        self.set_zone(profile['zone'])
        self.source_changed()

    def source_changed(self, _event=None):
        if self.inputs['source'].get() == SOURCES['android']:
            self.ip_fields.grid_remove()
            self.native_fields.grid()
            if self.preview_worker is None:
                self.preview_message('Live preview is supplied by the phone app.')
        else:
            self.native_fields.grid_remove()
            self.ip_fields.grid()
            if self.inputs['source'].get() == SOURCES['rtsp']:
                self.url_note.configure(text='Enter the Android camera app’s RTSP URL, including its port and path.')
            else:
                self.url_note.configure(text='Enter the Android camera app’s direct HTTP or HTTPS MJPEG URL.')
            if self.preview_worker is None:
                self.preview_message('Start the camera to show its live preview.')
        self.buttons()

    def store(self, selected, profiles):
        try:
            save_settings(self.path, selected, profiles)
        except OSError:
            self.notice.set('Could not save settings. Check write access to your configuration folder.')
            return False
        self.profiles = profiles
        return True

    def save_form(self):
        profile = self.form()
        try:
            worker_command(profile, Path('stop'))
        except (OSError, RuntimeError, ValueError) as exc:
            self.notice.set(str(exc))
            return None
        if self.store(self.selected, {**self.profiles, self.selected: profile}):
            return profile
        return None

    def leave_profile(self):
        if self.form() == self.profiles[self.selected]:
            return True
        decision = messagebox.askyesnocancel('Unsaved settings', 'Save edits to this camera profile?', parent=self.root)
        return decision is False or (decision is True and self.save_form() is not None)

    def select_profile(self, _event=None):
        selected = self.profile_name.get()
        if selected == self.selected:
            return
        if self.leave_profile() and self.store(selected, self.profiles):
            self.show_profile(selected)
        else:
            self.profile_name.set(self.selected)

    def new_profile(self):
        if not self.leave_profile():
            return
        name = simpledialog.askstring('New camera profile', 'Profile name', parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name or len(name) > 48 or not name.isprintable():
            self.notice.set('Enter a profile name from 1 to 48 characters.')
        elif name.casefold() in {existing.casefold() for existing in self.profiles}:
            self.notice.set('A profile already uses that name.')
        elif self.store(name, {**self.profiles, name: default_profile()}):
            self.show_profile(name)
            self.notice.set('')

    def remove_profile(self):
        if len(self.profiles) == 1:
            self.notice.set('A camera profile is required. Create a second profile to remove this one.')
            return
        if not messagebox.askyesno('Remove camera profile', f'Remove the profile “{self.selected}”?', parent=self.root):
            return
        profiles = self.profiles.copy()
        del profiles[self.selected]
        next_name = min(profiles, key=str.casefold)
        if self.store(next_name, profiles):
            self.show_profile(next_name)
            self.notice.set('')

    def buttons(self):
        busy = self.worker is not None
        stopping = busy and self.worker.stop_started is not None
        self.start_button.configure(state='disabled' if busy or self.closing else 'normal')
        self.stop_button.configure(state='normal' if busy and not stopping else 'disabled')
        self.apply_button.configure(state='disabled' if stopping or self.closing else 'normal',
                                    text='Apply & restart' if busy else 'Apply settings')
        native = self.worker.profile['source'] == 'android' if busy else True
        if native and self.inputs['source'].get() == SOURCES['android']:
            self.pairing.grid()
        else:
            self.pairing.grid_remove()
        ready = busy and self.state.get() == 'Running'
        self.restart_pin.configure(state='normal' if ready and native and not stopping else 'disabled')

    def spawn(self, name, profile):
        self.notice.set('')
        self.error = ''
        try:
            self.worker = Worker(name, profile)
        except (OSError, RuntimeError, ValueError):
            self.notice.set('Could not start the recorder. Check your Python setup and recordings folder.')
            return
        self.state.set('Starting')
        self.running_profile.set(name)
        self.device.set('Checking…')
        self.camera.set('Connecting…' if profile['source'] != 'android' else 'Waiting for phone')
        self.reset_pin('Starting receiver…')
        self.address.set(phone_address(profile) if profile['source'] == 'android' else '')
        if profile['source'] == 'android':
            self.preview_message('Live preview is supplied by the phone app.')
        else:
            self.start_preview(profile)
        self.buttons()

    def start(self):
        if self.worker is not None or self.closing:
            return
        if (profile := self.save_form()) is not None:
            self.spawn(self.selected, profile)

    def apply(self):
        if self.closing or (self.worker and self.worker.stop_started is not None):
            return
        profile = self.save_form()
        if profile is None:
            return
        self.notice.set('Settings saved.')
        if self.worker:
            self.pending = self.selected, profile
            self.request_stop()

    def regenerate(self):
        if self.worker and self.worker.profile['source'] == 'android' and self.worker.stop_started is None:
            self.pending = self.worker.name, self.worker.profile
            self.request_stop()

    def reset_pin(self, detail):
        self.pin_until = 0
        self.pin.set('—')
        self.pin_note.set(detail)

    def request_stop(self):
        self.stop_preview()
        self.worker.stop()
        self.state.set('Stopping')
        self.reset_pin('Stopping receiver…')
        self.buttons()

    def stop(self):
        self.pending = None
        if self.worker:
            self.request_stop()

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.stop_preview(False)
        if self.worker:
            self.stop()
        else:
            self.root.destroy()

    def show_event(self, kind, value):
        if kind == 'error':
            self.error = value
            self.notice.set(value)
        elif kind == 'notice':
            self.notice.set(value)
        if self.worker.stop_started is not None:
            return
        if kind == 'pin':
            self.pin.set(value)
            self.pin_until = time.monotonic() + PAIRING_SECONDS
            self.pin_note.set('Enter this single-use code within 10 minutes.')
        elif kind == 'pin-used':
            self.reset_pin('Code used. Restart the receiver to issue a fresh code.')
        elif kind == 'processor':
            self.device.set(value)
            self.state.set('Running')
        elif kind == 'camera':
            self.camera.set(value)
            if self.worker.profile['source'] != 'android':
                if value == 'Reconnecting…':
                    self.state.set('Reconnecting')
                    self.preview_message('Reconnecting to camera…')
                elif value == 'Camera connected':
                    self.state.set('Running')

    def tick(self):
        if self.worker:
            code = self.worker.poll()
            while True:
                try:
                    self.show_event(*self.worker.events.get_nowait())
                except Empty:
                    break
            if code is not None:
                stopped = self.worker.stop_started is not None
                self.worker = None
                self.stop_preview(False)
                self.device.set('—')
                self.camera.set('—')
                self.address.set('')
                self.reset_pin('Start the receiver to generate a code.')
                if self.closing:
                    self.root.destroy()
                    return
                if self.pending and code == 0:
                    restart, self.pending = self.pending, None
                    self.spawn(*restart)
                else:
                    self.pending = None
                    self.running_profile.set('Select a profile and start the recorder.')
                    if code == 0:
                        self.state.set('Stopped')
                    else:
                        self.state.set('Stopped with error')
                        if not self.error:
                            self.notice.set('The recorder did not close cleanly.' if stopped else
                                            f'Recorder exited (status {code}). Check the camera and recorder setup.')
        self.refresh_preview()
        if self.pin_until and time.monotonic() >= self.pin_until:
            self.reset_pin('Code expired. Restart the receiver to issue a fresh code.')
        self.buttons()
        self.root.after(100, self.tick)


def main():
    if '--web' in sys.argv:
        from web_control import main as web_main
        web_main([argument for argument in sys.argv[1:] if argument != '--web'])
        return
    if tk is None:
        raise SystemExit('Tkinter is unavailable. Run "python control.py --web" for the browser panel.')
    root = tk.Tk()
    app = CameraControl(root)

    def close(_signal, _frame):
        root.after_idle(app.close)

    signal.signal(signal.SIGTERM, close)
    signal.signal(signal.SIGINT, close)
    root.mainloop()


if __name__ == '__main__':
    main()
