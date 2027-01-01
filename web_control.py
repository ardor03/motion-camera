"""Browser control panel for Motion Camera.

Run with ``python control.py --web`` or ``python web_control.py``.
"""
import argparse
import html
import json
import os
import select
from pathlib import Path
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from control import FIELDS, SOURCES, Worker, default_profile, load_settings, save_settings, worker_command


PROCESSORS = {'gpu': 'GPU required', 'auto': 'Auto (GPU or CPU)', 'cpu': 'CPU only'}
ZONE_FIELDS = ('left', 'top', 'right', 'bottom')


def esc(value):
    return html.escape(str(value), quote=True)


def first(form, name, default=''):
    return form.get(name, [default])[0]


def preview_path(profile):
    return Path(profile['output']).expanduser().absolute() / 'preview.jpg'


class ControlManager:
    def __init__(self, path):
        self.path = path
        try:
            self.selected, self.profiles = load_settings(path)
        except (OSError, ValueError):
            self.selected, self.profiles = 'Default', {'Default': default_profile()}
            self.notice = 'Could not read saved settings. Review this profile before saving.'
        else:
            self.notice = ''
        self.lock = threading.RLock()
        self.worker = None
        self.pending = None
        self.state = 'Stopped'
        self.device = '—'
        self.camera = '—'
        self.pin = '—'
        self.error = ''
        self.preview_file = None
        self.closed = threading.Event()
        self.monitor_thread = threading.Thread(target=self.monitor, daemon=True)
        self.monitor_thread.start()

    def profile(self):
        with self.lock:
            return self.profiles[self.selected].copy()

    def form_profile(self, form):
        profile = default_profile()
        source = first(form, 'source')
        if source not in SOURCES:
            raise ValueError('Choose a valid camera source.')
        profile['source'] = source
        for field in FIELDS:
            if field not in ('source',):
                profile[field] = first(form, field, profile[field])
        profile['zone'] = tuple(first(form, f'zone_{name}', value)
                               for name, value in zip(ZONE_FIELDS, profile['zone']))
        return profile

    def save_form(self, form):
        name = first(form, 'profile', self.selected).strip()
        if not name or len(name) > 48 or not name.isprintable():
            raise ValueError('Enter a profile name from 1 to 48 printable characters.')
        profile = self.form_profile(form)
        worker_command(profile, Path('stop'))
        with self.lock:
            profiles = self.profiles.copy()
            profiles[name] = profile
            self.selected = name
            save_settings(self.path, self.selected, profiles)
            self.profiles = profiles
            self.notice = 'Settings saved.'
            if self.worker is not None:
                self.pending = (name, profile)
                self.worker.stop()
                self.state = 'Restarting'
        return profile

    def select(self, name):
        with self.lock:
            if name in self.profiles and self.worker is None:
                self.selected = name
                self.notice = ''

    def add_profile(self, name):
        name = name.strip()
        if not name or len(name) > 48 or not name.isprintable():
            raise ValueError('Enter a profile name from 1 to 48 printable characters.')
        with self.lock:
            if name.casefold() in {item.casefold() for item in self.profiles}:
                raise ValueError('A profile already uses that name.')
            profiles = self.profiles.copy()
            profiles[name] = default_profile()
            save_settings(self.path, name, profiles)
            self.profiles = profiles
            self.selected = name
            self.notice = ''

    def delete_selected(self):
        with self.lock:
            if self.worker is not None:
                raise ValueError('Stop the camera before removing a profile.')
            if len(self.profiles) == 1:
                raise ValueError('At least one camera profile is required.')
            profiles = self.profiles.copy()
            del profiles[self.selected]
            self.selected = min(profiles, key=str.casefold)
            save_settings(self.path, self.selected, profiles)
            self.profiles = profiles

    def start(self):
        with self.lock:
            if self.worker is not None:
                return
            name, profile = self.selected, self.profiles[self.selected].copy()
        if profile['source'] != 'android':
            path = preview_path(profile)
            path.unlink(missing_ok=True)
        try:
            worker = Worker(name, profile)
        except (OSError, RuntimeError, ValueError) as exc:
            with self.lock:
                self.error = str(exc)
                self.notice = self.error
                self.state = 'Stopped with error'
            return
        with self.lock:
            self.worker = worker
            self.preview_file = preview_path(profile) if profile['source'] != 'android' else None
            self.state = 'Starting'
            self.device = 'Checking…'
            self.camera = 'Waiting for phone' if profile['source'] == 'android' else 'Connecting…'
            self.pin = '—'
            self.error = ''
            self.notice = ''

    def stop(self):
        with self.lock:
            self.pending = None
            worker = self.worker
            if worker is not None:
                worker.stop()
                self.state = 'Stopping'

    def handle_event(self, kind, value):
        with self.lock:
            if kind == 'error':
                self.error = value
                self.notice = value
                self.state = 'Stopped with error'
            elif kind == 'notice':
                self.notice = value
            elif kind == 'pin':
                self.pin = value
            elif kind == 'pin-used':
                self.pin = 'Used'
            elif kind == 'processor':
                self.device = value
                self.state = 'Running'
            elif kind == 'camera':
                self.camera = value
                if self.state != 'Stopping' and value == 'Reconnecting…':
                    self.state = 'Reconnecting'
                elif self.state == 'Reconnecting' and value == 'Camera connected':
                    self.state = 'Running'

    def monitor(self):
        while not self.closed.is_set():
            with self.lock:
                worker = self.worker
            if worker is not None:
                while True:
                    try:
                        self.handle_event(*worker.events.get_nowait())
                    except Exception:
                        break
                code = worker.poll()
                if code is not None:
                    with self.lock:
                        if self.worker is worker:
                            self.worker = None
                            self.preview_file = None
                            pending = self.pending
                            self.pending = None
                            if pending is None:
                                self.state = 'Stopped' if code == 0 else 'Stopped with error'
                            else:
                                self.state = 'Starting'
                    if pending is not None and code == 0:
                        self.start_pending(*pending)
            time.sleep(.10)

    def start_pending(self, name, profile):
        with self.lock:
            if self.worker is not None:
                return
            self.selected = name
            self.profiles[name] = profile
        self.start()

    def status(self):
        with self.lock:
            profile = self.profiles[self.selected]
            return {
                'profile': self.selected,
                'state': self.state,
                'device': self.device,
                'camera': self.camera,
                'pin': self.pin,
                'notice': self.notice,
                'error': self.error,
                'running': self.worker is not None,
                'preview': self.preview_file is not None,
                'preview_file': str(self.preview_file) if self.preview_file else '',
                'source': profile['source'],
            }

    def preview_data(self, previous=None):
        with self.lock:
            path = self.preview_file
        if path is None:
            return None, None
        try:
            stat = path.stat()
            marker = (path, stat.st_mtime_ns)
            if marker == previous:
                return marker, None
            return marker, path.read_bytes()
        except (OSError, ValueError):
            return None, None

    def close(self):
        self.closed.set()
        self.stop()
        self.monitor_thread.join(timeout=5)


def dashboard(manager):
    with manager.lock:
        profile = manager.profiles[manager.selected]
        profiles = sorted(manager.profiles, key=str.casefold)
        selected = manager.selected
    status = manager.status()
    stream_action = '/stop' if status['running'] else '/start'
    stream_label = 'Stop' if status['running'] else 'Start'
    stream_class = 'secondary' if status['running'] else ''
    source_options = ''.join(
        f'<option value="{esc(key)}"{" selected" if profile["source"] == key else ""}>'
        f'{esc(label)}</option>' for key, label in SOURCES.items())
    processor_options = ''.join(
        f'<option value="{esc(key)}"{" selected" if profile["processor"] == key else ""}>'
        f'{esc(label)}</option>' for key, label in PROCESSORS.items())
    profile_options = ''.join(
        f'<option value="{esc(name)}"{" selected" if name == selected else ""}>{esc(name)}</option>'
        for name in profiles)
    zone = dict(zip(ZONE_FIELDS, profile['zone']))
    preview = ('<div id="preview-frame" class="preview-frame">'
               '<img id="preview" src="/preview.mjpg" alt="Live camera preview">'
               '<div id="zone-selection" class="zone-selection" aria-hidden="true"></div></div>'
               if status['source'] != 'android' else
               '<div class="muted">The phone receiver has its own browser preview.</div>')
    zone_hint = ('Drag on the live image to choose the monitored area. The four values below '
                 'will update automatically.' if status['source'] != 'android' else
                 'Select the monitored area in the Motion Camera phone app after pairing.')
    zone_button = ('<button type="button" class="secondary" id="full-frame">Full frame</button>'
                   if status['source'] != 'android' else '')
    notice = f'<div class="notice">{esc(status["notice"])}</div>' if status['notice'] else ''
    return f'''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Motion Camera control</title>
<style>
:root {{ color-scheme: dark; --bg:#101417; --panel:#192126; --line:#2a363d; --text:#eef3f4; --muted:#9aa9ae; --accent:#70d6b2; --bad:#e77777; }}
* {{ box-sizing:border-box; }} body {{ margin:0; background:var(--bg); color:var(--text); font:15px system-ui,sans-serif; }}
main {{ width:min(1120px,calc(100% - 32px)); margin:auto; padding:28px 0 50px; }}
h1 {{ margin:0 0 4px; }} h2 {{ font-size:18px; margin:0 0 14px; }} p,.muted {{ color:var(--muted); }}
.grid {{ display:grid; grid-template-columns:minmax(330px,.9fr) minmax(400px,1.1fr); gap:16px; }}
.card {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:20px; }}
label {{ display:block; color:var(--muted); font-size:13px; margin:12px 0 5px; }}
input,select {{ width:100%; background:#10171a; color:var(--text); border:1px solid var(--line); border-radius:8px; padding:10px; font:inherit; }}
.two {{ display:grid; grid-template-columns:1fr 1fr; gap:10px; }}
.section-heading {{ display:flex; align-items:center; justify-content:space-between; gap:12px; }}
.section-heading h2 {{ margin-bottom:0; }}
button {{ border:0; border-radius:8px; padding:10px 14px; background:var(--accent); color:#09201c; font-weight:700; cursor:pointer; }}
button.secondary {{ background:transparent; color:var(--text); border:1px solid var(--line); }}
.buttons {{ display:flex; gap:8px; flex-wrap:wrap; margin-top:18px; }}
.notice {{ background:#17372f; color:var(--accent); border-radius:8px; padding:10px 12px; margin:14px 0; }}
.error {{ color:var(--bad); }} .stats {{ display:grid; grid-template-columns:repeat(3,1fr); gap:9px; margin-bottom:14px; }}
.stat {{ background:#11191d; border-radius:9px; padding:12px; }} .stat strong {{ display:block; margin-top:5px; }}
.preview {{ min-height:360px; display:grid; place-items:center; background:#0b1012; border-radius:10px; overflow:hidden; }}
.preview-frame {{ position:relative; width:100%; line-height:0; cursor:crosshair; touch-action:none; }}
.preview-frame img {{ display:block; width:100%; height:auto; user-select:none; pointer-events:none; }}
.zone-selection {{ position:absolute; border:2px solid #70d6b2; background:#70d6b233; pointer-events:none; }}
.zone-tools {{ display:flex; align-items:center; justify-content:space-between; gap:12px; margin-top:8px; }}
.zone-tools .muted {{ font-size:13px; }}
@media(max-width:800px) {{ .grid {{ grid-template-columns:1fr; }} .preview {{ min-height:220px; }} }}
</style></head><body><main>
<h1>Motion Camera</h1><p>Browser control panel — recording and live preview use the same FFmpeg capture.</p>
{notice}
<div class="grid"><section class="card"><div class="section-heading"><h2>Camera setup</h2>
<button type="button" class="secondary" id="settings-toggle" aria-expanded="true">Hide settings</button></div>
<div id="settings-panel">
<form method="post" action="/select"><label>Camera profile</label><select name="profile" onchange="this.form.submit()">{profile_options}</select></form>
<form method="post" action="/save">
<input type="hidden" name="profile" value="{esc(selected)}">
<label>Source</label><select name="source">{source_options}</select>
<label>Camera URL</label><input name="url" value="{esc(profile['url'])}" placeholder="rtsp://192.168.1.40:8554/live">
<div class="two"><div><label>Username</label><input name="username" value="{esc(profile['username'])}"></div>
<div><label>Password</label><input id="password" type="password" name="password" value="{esc(profile['password'])}">
<label><input type="checkbox" style="width:auto" onclick="document.getElementById('password').type=this.checked?'text':'password'"> Show password</label></div></div>
<label>Recordings folder</label><input name="output" value="{esc(profile['output'])}">
<div class="two"><div><label>Motion area (px²)</label><input name="min_area" value="{esc(profile['min_area'])}"></div>
<div><label>Disk reserve (MiB)</label><input name="reserve_mb" value="{esc(profile['reserve_mb'])}"></div></div>
<label>Keep recordings for (days)</label><input name="retention_days" type="number" min="0" step="1" value="{esc(profile['retention_days'])}">
<div class="two"><div><label>Receiver bind address</label><input name="bind" value="{esc(profile['bind'])}"></div>
<div><label>Receiver port</label><input name="port" value="{esc(profile['port'])}"></div></div>
<label>Processor</label><select name="processor">{processor_options}</select>
<div class="zone-tools"><span class="muted">{zone_hint}</span>{zone_button}</div>
<div class="two"><div><label>Zone left / top</label><input name="zone_left" value="{esc(zone['left'])}"><input name="zone_top" value="{esc(zone['top'])}"></div>
<div><label>Zone right / bottom</label><input name="zone_right" value="{esc(zone['right'])}"><input name="zone_bottom" value="{esc(zone['bottom'])}"></div></div>
<div class="buttons"><button>Save settings</button></div></form>
<form method="post" action="/new"><label>New profile name</label><div class="two"><input name="name" placeholder="Front door"><button>Add profile</button></div></form>
<form method="post" action="/delete" class="buttons"><button class="secondary">Delete selected profile</button></form>
</div>
</section>
<section class="card"><h2>Live camera and recorder</h2><div class="stats">
<div class="stat"><span class="muted">State</span><strong id="state">{esc(status['state'])}</strong></div>
<div class="stat"><span class="muted">Camera</span><strong id="camera">{esc(status['camera'])}</strong></div>
<div class="stat"><span class="muted">Processor</span><strong id="device">{esc(status['device'])}</strong></div></div>
<p id="pairing" {"" if status["source"] == "android" else "hidden"}>Pairing code <strong id="pin">{esc(status["pin"])}</strong></p>
<div class="preview">{preview}</div>
<div class="buttons"><form id="stream-action" method="post" action="{stream_action}"><button id="stream-button" class="{stream_class}">{stream_label}</button></form></div>
<p id="notice" class="muted">{esc(status['notice'])}</p><p class="muted">Saved clips are in the configured recordings folder under <code>clips/YYYY-MM-DD/</code>.</p>
</section></div>
<script>
const settingsPanel=document.getElementById('settings-panel');
const settingsToggle=document.getElementById('settings-toggle');
function setSettingsHidden(hidden) {{
settingsPanel.hidden=hidden; settingsToggle.textContent=hidden?'Show settings':'Hide settings';
settingsToggle.setAttribute('aria-expanded', String(!hidden));
try {{ localStorage.setItem('motion-camera-settings-hidden', hidden?'1':'0'); }} catch (_) {{}}
}}
let settingsHidden=false;
try {{ settingsHidden=localStorage.getItem('motion-camera-settings-hidden')==='1'; }} catch (_) {{}}
setSettingsHidden(settingsHidden);
settingsToggle.addEventListener('click', () => setSettingsHidden(!settingsPanel.hidden));
const zoneImage=document.getElementById('preview');
const zoneFrame=document.getElementById('preview-frame');
const zoneSelection=document.getElementById('zone-selection');
const zoneFields=['zone_left','zone_top','zone_right','zone_bottom'].map(name => document.querySelector('input[name="' + name + '"]'));
let dragStart=null;
let dragZone=null;
function clamp(value) {{ return Math.max(0, Math.min(1, value)); }}
function readZone() {{
    const values=zoneFields.map(field => Number(field.value));
    return values.every(Number.isFinite) ? values : [0, 0, 1, 1];
}}
function orderedZone(first, second) {{
    return [Math.min(first[0], second[0]), Math.min(first[1], second[1]),
            Math.max(first[0], second[0]), Math.max(first[1], second[1])];
}}
function drawZone(values) {{
    if (!zoneImage || !zoneFrame || !zoneSelection) return;
    const image=zoneImage.getBoundingClientRect();
    const frame=zoneFrame.getBoundingClientRect();
    if (!image.width || !image.height) return;
    zoneSelection.style.left=(image.left-frame.left + values[0]*image.width) + 'px';
    zoneSelection.style.top=(image.top-frame.top + values[1]*image.height) + 'px';
    zoneSelection.style.width=((values[2]-values[0])*image.width) + 'px';
    zoneSelection.style.height=((values[3]-values[1])*image.height) + 'px';
}}
function updateZoneFields(values) {{
    zoneFields.forEach((field, index) => field.value=values[index].toFixed(4));
    drawZone(values);
}}
function imagePoint(event) {{
    const image=zoneImage.getBoundingClientRect();
    return [clamp((event.clientX-image.left)/image.width), clamp((event.clientY-image.top)/image.height)];
}}
if (zoneFrame && zoneImage) {{
    zoneFrame.addEventListener('pointerdown', event => {{
        if (event.button !== 0 || !zoneImage.getBoundingClientRect().width) return;
        event.preventDefault();
        dragStart=imagePoint(event);
        dragZone=[dragStart[0], dragStart[1], dragStart[0], dragStart[1]];
        zoneFrame.setPointerCapture(event.pointerId);
        drawZone(dragZone);
    }});
    zoneFrame.addEventListener('pointermove', event => {{
        if (!dragStart) return;
        event.preventDefault();
        dragZone=orderedZone(dragStart, imagePoint(event));
        drawZone(dragZone);
    }});
    const finishZone=event => {{
        if (!dragStart) return;
        dragZone=orderedZone(dragStart, imagePoint(event));
        if (dragZone[2]-dragZone[0] >= .005 && dragZone[3]-dragZone[1] >= .005) updateZoneFields(dragZone);
        dragStart=null;
        dragZone=null;
        if (zoneFrame.hasPointerCapture(event.pointerId)) zoneFrame.releasePointerCapture(event.pointerId);
        drawZone(readZone());
    }};
    zoneFrame.addEventListener('pointerup', finishZone);
    zoneFrame.addEventListener('pointercancel', finishZone);
    zoneImage.addEventListener('load', () => drawZone(readZone()));
    window.addEventListener('resize', () => drawZone(readZone()));
    zoneFields.forEach(field => field.addEventListener('input', () => drawZone(readZone())));
    drawZone(readZone());
    const fullFrame=document.getElementById('full-frame');
    if (fullFrame) fullFrame.addEventListener('click', () => updateZoneFields([0, 0, 1, 1]));
}}
setInterval(async () => {{ try {{ const s=await fetch('/api/status').then(r=>r.json());
document.getElementById('pin').textContent=s.pin; document.getElementById('state').textContent=s.state; document.getElementById('camera').textContent=s.camera;
document.getElementById('device').textContent=s.device; document.getElementById('notice').textContent=s.notice || '';
const streamAction=document.getElementById('stream-action'); const streamButton=document.getElementById('stream-button');
const running=Boolean(s.running); streamAction.action=running?'/stop':'/start'; streamButton.textContent=running?'Stop':'Start';
streamButton.classList.toggle('secondary', running);
}} catch (_) {{}} }}, 1000);
</script></main></body></html>'''.encode('utf-8')


class Handler(BaseHTTPRequestHandler):
    server_version = 'MotionCameraWeb/1.0'

    @property
    def manager(self):
        return self.server.manager

    def log_message(self, *_args):
        pass

    def reply(self, status, body, content_type='text/html; charset=utf-8'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def redirect(self):
        self.send_response(303)
        self.send_header('Location', '/')
        self.end_headers()

    def form(self):
        size = int(self.headers.get('Content-Length', '-1'))
        if not 0 <= size <= 32 * 1024:
            raise ValueError('Invalid form body')
        return parse_qs(self.rfile.read(size).decode('utf-8'), keep_blank_values=True)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/':
            return self.reply(200, dashboard(self.manager))
        if path == '/api/status':
            return self.reply(200, json.dumps(self.manager.status()).encode(), 'application/json')
        if path == '/preview.mjpg':
            return self.preview_stream()
        return self.reply(404, b'Not found', 'text/plain; charset=utf-8')

    def preview_stream(self):
        self.connection.settimeout(5)
        self.send_response(200)
        self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=frame')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        previous = None
        while not self.manager.closed.is_set():
            marker, data = self.manager.preview_data(previous)
            if data is not None and marker != previous:
                try:
                    self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\n'
                                     + f'Content-Length: {len(data)}\r\n\r\n'.encode()
                                     + data + b'\r\n')
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                previous = marker
            # A closed tab makes the socket readable even when the camera is
            # offline and there are no frames to write.
            if select.select([self.connection], [], [], .10)[0]:
                return

    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            form = self.form()
            if path == '/select':
                self.manager.select(first(form, 'profile'))
            elif path == '/save':
                self.manager.save_form(form)
            elif path == '/start':
                self.manager.start()
            elif path == '/stop':
                self.manager.stop()
            elif path == '/new':
                self.manager.add_profile(first(form, 'name'))
            elif path == '/delete':
                self.manager.delete_selected()
            else:
                return self.reply(404, b'Not found', 'text/plain; charset=utf-8')
        except (OSError, ValueError) as exc:
            self.manager.notice = str(exc)
        self.redirect()


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, manager):
        super().__init__(address, Handler)
        self.manager = manager


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1', help='Web interface bind address')
    parser.add_argument('--port', type=int, default=8768, help='Web interface port')
    parser.add_argument('--settings', type=Path, help='Settings JSON path')
    args = parser.parse_args(argv)
    path = args.settings or (Path(os.environ['XDG_CONFIG_HOME']) / 'motion-camera' / 'settings.json'
                             if os.environ.get('XDG_CONFIG_HOME', '').startswith('/') else
                             Path.home() / '.config' / 'motion-camera' / 'settings.json')
    manager = ControlManager(path)
    server = Server((args.bind, args.port), manager)
    print(f'Open http://{args.bind}:{args.port}/ in a browser.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.close()
        server.server_close()


if __name__ == '__main__':
    main()
