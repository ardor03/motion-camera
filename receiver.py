"""Single-phone LAN receiver. Run beside recorder.py on the Linux computer."""
import argparse
import diagnostics
from collections import deque
from dataclasses import dataclass
import html
import hmac
import json
import logging
import math
import os
import re
import secrets
import signal
import shutil
import sqlite3
import threading
import time
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import av
import cv2
from events import Event, EventClock
from recorder import Archive, Detector, Segment, processor_description, resolve_processor
from retention import cleanup_old_clips

MAX_BYTES = 4 * 1024 * 1024
FULL = (0., 0., 1., 1.)
PAIRING_SECONDS = 600
ATTEMPT_WINDOW = 60
ATTEMPTS_PER_SOURCE = 5
ATTEMPTS_TOTAL = 30
PROCESSING_MODES = ("auto", "gpu", "cpu")


def validate_config(values):
    try:
        min_area = float(values["min_area"])
        reserve_mb = int(values["reserve_mb"])
        retention_days = int(values.get("retention_days", 7))
        processor = str(values.get("processor", values.get("processing", "auto")))
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid receiver configuration")
    if not math.isfinite(min_area) or min_area <= 0:
        raise ValueError("Minimum moving area must be positive")
    if reserve_mb < 0:
        raise ValueError("Disk reserve cannot be negative")
    if retention_days < 0:
        raise ValueError("Retention days cannot be negative")
    if processor not in PROCESSING_MODES:
        raise ValueError("Unknown processing mode")
    return dict(min_area=min_area, reserve_mb=reserve_mb, retention_days=retention_days,
                processor=processor, processing=processor)


class Pairing:
    def __init__(self, clock=time.monotonic):
        self.code = f"{secrets.randbelow(1_000_000):06d}"
        self.clock = clock
        self.expires = clock() + PAIRING_SECONDS
        self.lock = threading.Lock()
        self.failures = deque()

    def exchange(self, source, authorization):
        with self.lock:
            now = self.clock()
            if self.code is None or now >= self.expires:
                return 401
            while self.failures and now - self.failures[0][0] >= ATTEMPT_WINDOW:
                self.failures.popleft()
            if (len(self.failures) >= ATTEMPTS_TOTAL or
                    sum(address == source for _, address in self.failures) >= ATTEMPTS_PER_SOURCE):
                return 429
            if not hmac.compare_digest(authorization.encode(), f"Bearer {self.code}".encode()):
                self.failures.append((now, source))
                return 401
            self.code = None
            return 200


def parse_zone(value):
    if value == "preview":
        return None
    try:
        x, y, r, b = map(float, value.split(","))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Expected four zone coordinates")
    if not (0 <= x < r <= 1 and 0 <= y < b <= 1):
        raise ValueError("Zone lies outside the encoded frame")
    return (x, y, r, b)


@dataclass
class PreparedUpload:
    segment: Segment
    zone: tuple | None
    preview: bytes
    status: str
    completed: deque[Event]


class Stream:
    def __init__(self, root, ffmpeg, zone, min_area, directory=None, processor="auto"):
        self.path = directory or (root / "phone-buffer" / uuid.uuid4().hex)
        self.path.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / "events.sqlite3", check_same_thread=False)
        self.archive = Archive(root, self.path, ffmpeg, zone or FULL, self.db)
        self.zone = zone
        self.processor = processor
        self.detector = Detector(zone or FULL, min_area, processor)
        self.clock = EventClock()
        self.clip_id = None
        self.journal = self.path / "event.json"
        self.started = None
        self.prepared = None

    def checkpoint(self):
        if self.clock.active:
            if self.clip_id is None:
                self.clip_id = uuid.uuid4().hex
            state = dict(id=self.clip_id, first=self.clock.active.first, last=self.clock.active.last,
                         zone=self.archive.zone, through=self.archive.segments[-1].end)
            tmp = self.path / "event.tmp"
            tmp.write_text(json.dumps(state), encoding="utf-8")
            tmp.replace(self.journal)

    def finish_event(self, event):
        if self.clip_id is None:
            self.clip_id = uuid.uuid4().hex
        self.archive.save(event, self.clip_id)
        self.journal.unlink(missing_ok=True)
        self.clip_id = None

    def commit_upload(self):
        upload = self.prepared
        while upload.completed:
            self.finish_event(upload.completed[0])
            upload.completed.popleft()
        self.checkpoint()
        self.archive.expire(upload.segment.end, self.clock)
        self.prepared = None
        return upload.preview, upload.status

    def accept(self, data, begin, end, zone, want_preview=True):
        path = self.path / f"s-{begin:016d}-{end:016d}.mp4"
        seg = Segment(path, begin / 1e6, end / 1e6)
        if self.prepared is not None:
            if self.prepared.segment != seg or self.prepared.zone != zone:
                raise ValueError("Retry the previous camera segment first.")
            return self.commit_upload()
        incoming = self.path / "incoming.tmp"
        preview = b""
        incoming.write_bytes(data)
        try:
            with av.open(str(incoming), format="mp4") as media:
                stream = media.streams.video[0]
                if stream.codec_context.name != "h264" or stream.width*stream.height > 1920*1080:
                    raise ValueError("Expected H.264 up to 1080p")
                prior = first = None
                for frame in media.decode(stream):
                    t = frame.time
                    if t is None or (prior is not None and not 0 < t-prior <= .55):
                        raise ValueError("Discontinuous camera timestamps")
                    if first is None:
                        if not frame.key_frame:
                            raise ValueError("Segment must start at a keyframe")
                        first = t
                        if want_preview:
                            width = min(512, frame.width)
                            height = max(1, round(width*frame.height/frame.width))
                            pixels = frame.reformat(width=width, height=height, format="bgr24").to_ndarray()
                            ok, image = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 70])
                            if not ok:
                                raise ValueError("Could not prepare preview")
                            preview = image.tobytes()
                    prior = t
                if first is None or not -.002 <= seg.end-seg.start-(prior-first) <= .55:
                    raise ValueError("Camera timestamps disagree with segment bounds")
        except Exception:
            incoming.unlink(missing_ok=True)
            raise
        incoming.replace(path)
        if zone != self.zone:
            if self.clock.active:
                self.finish_event(self.clock.active)
            self.clock = EventClock()
            self.zone = zone
            self.archive.zone = zone or FULL
            self.detector = Detector(zone or FULL, self.detector.min_area, self.processor)
        if self.started is None:
            self.started = seg.start
        self.archive.segments.append(seg)
        completed = deque()
        if zone is not None:
            for t, moving in self.detector.observations(seg):
                finished = self.clock.observe(t, moving)
                if finished:
                    completed.append(finished)
        if zone is None:
            status = "Preview"
        elif self.clock.active:
            status = "Recording event"
        elif seg.end - self.started < 15:
            status = "Buffering history"
        else:
            status = "Monitoring"
        self.prepared = PreparedUpload(seg, zone, preview, status, completed)
        return self.commit_upload()

    def close(self):
        try:
            if self.prepared is not None:
                self.commit_upload()
            if self.clock.active:
                self.finish_event(self.clock.active)
        finally:
            self.db.close()
        shutil.rmtree(self.path)


class Receiver:
    def __init__(self, root, ffmpeg, min_area=45, reserve_mb=256, processor="auto",
                 retention_days=7):
        self.root, self.ffmpeg = Path(root).resolve(), ffmpeg
        (self.root / "clips").mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "settings.json"
        self.min_area, self.reserve_mb = min_area, reserve_mb
        self.reserve = reserve_mb * 1024**2
        self.retention_days = retention_days
        self.processing = processor
        self.processor = resolve_processor(processor)
        self.lock = threading.RLock()
        self.stream = self.owner = self.result = None
        self.preview = None
        self.status = "Disconnected"
        self.seq = self.end = -1
        self.last_seen = 0.
        self.stopped = False
        self.next_retention_cleanup = time.monotonic()
        cleanup_old_clips(self.root, self.retention_days)
        # Resume the last acknowledged active event from complete on-disk segments.
        for directory in (self.root / "phone-buffer").glob("*"):
            if not directory.is_dir() or not re.fullmatch("[0-9a-f]{32}", directory.name):
                continue
            recovered = Stream(self.root, ffmpeg, None, min_area, directory, self.processor)
            if recovered.journal.exists():
                state = json.loads(recovered.journal.read_text(encoding="utf-8"))
                recovered.clip_id = state["id"]
                recovered.archive.zone = state["zone"]
                recovered.clock.active = Event(state["first"], state["last"])
                for path in sorted(directory.glob("s-*.mp4")):
                    _, a, b = path.stem.split("-")
                    if int(b)/1e6 <= state["through"]:
                        recovered.archive.segments.append(Segment(path, int(a)/1e6, int(b)/1e6))
            recovered.close()

    def close(self):
        with self.lock:
            connected = self.result is not None
            if self.stream:
                try:
                    self.stream.close()
                finally:
                    self.stream = self.owner = self.result = None
                    self.seq = self.end = -1
                    self.preview = None
                    self.status = "Disconnected"
            if connected:
                print("Camera disconnected", flush=True)

    def stop(self):
        with self.lock:
            self.stopped = True
            self.close()

    def idle(self):
        with self.lock:
            if self.stream and time.monotonic()-self.last_seen > 20:
                diagnostics.log.warning("Camera idle timeout after seq=%s", self.seq)
                self.close()

    def cleanup_retention(self, force=False):
        with self.lock:
            now = time.monotonic()
            if not force and now < self.next_retention_cleanup:
                return
            self.next_retention_cleanup = now + 3600
            database = self.stream.db if self.stream else None
            cleanup_old_clips(self.root, self.retention_days, db=database)

    def receive(self, owner, seq, begin, end, zone, data, want_preview=True):
        with self.lock:
            if self.stopped:
                raise RuntimeError("Receiver is stopping")
            self.idle()
            if self.owner and owner != self.owner:
                raise FileExistsError("Another camera is connected")
            if seq == self.seq:
                return self.result
            if seq < self.seq:
                raise ValueError("Old camera segment")
            if shutil.disk_usage(self.root).free < self.reserve + len(data):
                diagnostics.log.warning("Upload paused: disk reserve reached")
                raise OSError("Recorder disk reserve reached")
            if self.stream and (seq != self.seq+1 or self.end != begin):
                diagnostics.log.warning("Upload gap: previous_seq=%s next_seq=%s", self.seq, seq)
                self.close()
            if self.stream is None:
                self.stream = Stream(self.root, self.ffmpeg, zone, self.min_area, processor=self.processor)
                self.owner = owner
            self.last_seen = time.monotonic()
            previous_status = self.result[1] if self.result else None
            try:
                self.result = self.stream.accept(data, begin, end, zone,
                                                 want_preview or self.preview is None or
                                                 time.monotonic() >= self.next_dashboard_frame)
            except Exception:
                if self.result is None:
                    self.close()
                raise
            self.last_seen = time.monotonic()
            frame, self.status = self.result
            if frame:
                self.preview = frame
                self.next_dashboard_frame = self.last_seen + 5
            if not want_preview:
                self.result = b"", self.status
            self.seq, self.end = seq, end
            if seq % 60 == 0:
                diagnostics.log.info("Upload seq=%s duration_ms=%.0f size_bytes=%s buffered_segments=%s",
                                     seq, (end-begin)/1000, len(data), len(self.stream.archive.segments))
            if self.result[1] != previous_status:
                diagnostics.log.info("Camera state=%s seq=%s", self.result[1], seq)
            if previous_status is None:
                print("Camera connected", flush=True)
            if self.result[1] != previous_status:
                print(f"Camera status: {self.result[1]}", flush=True)
            return self.result

    def configure(self, values):
        config = validate_config(values)
        processor = resolve_processor(config["processor"])
        with self.lock:
            detector = None
            if self.stream:
                detector = Detector(self.stream.zone or FULL, config["min_area"], processor)
            self.min_area = config["min_area"]
            self.reserve_mb = config["reserve_mb"]
            self.reserve = config["reserve_mb"] * 1024**2
            self.retention_days = config["retention_days"]
            self.processing = config["processor"]
            self.processor = processor
            if detector:
                self.stream.detector = detector
                self.stream.processor = processor
        temp = self.config_path.with_suffix(".tmp")
        temp.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        temp.replace(self.config_path)
        self.cleanup_retention(force=True)
        return config

    def config(self):
        with self.lock:
            return dict(min_area=self.min_area, reserve_mb=self.reserve_mb,
                        retention_days=self.retention_days, processor=self.processing,
                        processing=self.processing)

    def snapshot(self):
        with self.lock:
            connected = self.stream is not None and time.monotonic() - self.last_seen <= 20
            last_seen = max(0, time.monotonic() - self.last_seen) if self.last_seen else None
            status = self.status if connected else "Disconnected"
            disk = shutil.disk_usage(self.root)
            preview = self.preview
            backend = self.stream.detector.processor if self.stream else self.processor
        events = []
        database = self.root / "events.sqlite3"
        if database.exists():
            db = sqlite3.connect(database)
            db.row_factory = sqlite3.Row
            try:
                events = [dict(row) for row in db.execute(
                    "SELECT first_motion,last_motion,actual_start,actual_end,complete,clip "
                    "FROM events ORDER BY rowid DESC LIMIT 8")]
            except sqlite3.Error:
                events = []
            finally:
                db.close()
        return dict(config=self.config(), backend=backend, connected=connected, status=status,
                    last_seen=last_seen, disk_free=disk.free, disk_total=disk.total,
                    events=events, preview=preview)


def byte_size(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def tooltip(message):
    escaped = html.escape(message, quote=True)
    return (f"<span class='tooltip' tabindex='0' role='img' aria-label='{escaped}' "
            f"title='{escaped}'>?<span class='tooltip-text' role='tooltip'>{escaped}</span></span>")


def dashboard(snapshot, csrf, message=None, error=False):
    config = snapshot["config"]
    selected = lambda value: " selected" if config["processing"] == value else ""
    event_rows = "".join(
        f"<tr><td><a href='/clips/{html.escape(str(event['clip']).removeprefix('clips/'))}'>"
        f"{html.escape(str(event['clip']).removeprefix('clips/'))}</a></td>"
        f"<td>{float(event['actual_start']):.1f}s – {float(event['actual_end']):.1f}s</td>"
        f"<td><span class='badge {'good' if event['complete'] else 'warn'}'>"
        f"{'Complete' if event['complete'] else 'Partial'}</span></td></tr>"
        for event in snapshot["events"])
    if not event_rows:
        event_rows = "<tr><td colspan='3' class='muted'>No saved events yet.</td></tr>"
    notice = (f"<div class='notice {'error' if error else 'success'}'>{html.escape(message)}</div>"
              if message else "")
    connected = "Connected" if snapshot["connected"] else "Waiting for phone"
    last_seen = (f"{snapshot['last_seen']:.0f}s ago" if snapshot["last_seen"] is not None else "—")
    disk_percent = min(100, round(snapshot["disk_free"] / snapshot["disk_total"] * 100))
    preview = (f"<img id='preview' src='/preview.jpg?t={time.time_ns()}' alt='Latest camera preview'>"
               if snapshot["preview"] else "<span class='muted'>Connect the phone to receive a preview.</span>")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="30"><title>Motion Camera</title>
<style>
:root {{ color-scheme: dark; --bg:#101417; --panel:#192126; --line:#2a363d; --text:#eef3f4; --muted:#9aa9ae; --accent:#70d6b2; --warn:#e9b86a; --bad:#e77777; }}
* {{ box-sizing:border-box; }} body {{ margin:0; background:radial-gradient(circle at 90% 0,#1c3435 0,transparent 40%),var(--bg); color:var(--text); font:15px system-ui,sans-serif; }}
main {{ width:min(1080px,calc(100% - 32px)); margin:0 auto; padding:32px 0 56px; }} header {{ display:flex; align-items:center; justify-content:space-between; gap:16px; margin-bottom:28px; }}
h1 {{ font-size:28px; letter-spacing:-.04em; margin:0 0 4px; }} h2 {{ font-size:17px; margin:0 0 18px; }} p {{ color:var(--muted); margin:4px 0; }}
a,button {{ color:var(--accent); }} a {{ text-decoration:none; }} button {{ border:0; border-radius:9px; padding:11px 16px; background:var(--accent); color:#09201c; font-weight:700; cursor:pointer; }}
.ghost {{ background:transparent; border:1px solid var(--line); color:var(--text); }} .grid {{ display:grid; grid-template-columns:1.1fr .9fr; gap:16px; }} .card {{ background:color-mix(in srgb,var(--panel) 92%,transparent); border:1px solid var(--line); border-radius:14px; padding:20px; box-shadow:0 12px 32px #0002; }}
.wide {{ grid-column:1/-1; }} .stats {{ display:grid; grid-template-columns:repeat(3,1fr); gap:10px; }} .stat {{ background:#11191d; border-radius:10px; padding:14px; }} .stat strong {{ display:block; font-size:20px; margin-top:5px; }} .muted {{ color:var(--muted); }} .good {{ color:var(--accent); }} .warn {{ color:var(--warn); }}
label {{ display:block; color:var(--muted); font-size:13px; margin:14px 0 6px; }} input,select {{ width:100%; background:#10171a; color:var(--text); border:1px solid var(--line); border-radius:8px; padding:10px; font:inherit; }}
.tooltip {{ position:relative; display:inline-grid; place-items:center; width:17px; height:17px; margin-left:5px; border:1px solid var(--muted); border-radius:50%; color:var(--muted); font-size:11px; font-weight:700; cursor:help; outline:none; }} .tooltip-text {{ position:absolute; z-index:2; left:22px; bottom:calc(100% + 7px); width:245px; padding:9px 10px; border:1px solid var(--line); border-radius:8px; background:#0b1012; color:var(--text); box-shadow:0 8px 22px #0008; font-size:12px; font-weight:400; line-height:1.4; visibility:hidden; opacity:0; transition:opacity .15s; pointer-events:none; }} .tooltip:hover .tooltip-text, .tooltip:focus .tooltip-text {{ visibility:visible; opacity:1; }}
.preview {{ min-height:220px; display:grid; place-items:center; background:#0b1012; border-radius:10px; overflow:hidden; }} .preview img {{ display:block; max-width:100%; max-height:420px; }} table {{ width:100%; border-collapse:collapse; }} th,td {{ text-align:left; border-bottom:1px solid var(--line); padding:11px 8px; }} th {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.08em; }} .badge {{ font-size:12px; }} .notice {{ border-radius:8px; padding:11px 13px; margin-bottom:16px; }} .success {{ background:#17372f; color:var(--accent); }} .error {{ background:#422427; color:var(--bad); }}
@media(max-width:760px) {{ .grid {{ grid-template-columns:1fr; }} .wide {{ grid-column:auto; }} header {{ align-items:flex-start; }} .stats {{ grid-template-columns:1fr; }} }}
</style></head><body><main>
<header><div><h1>Motion Camera</h1><p>Linux receiver control panel</p></div><form method="post" action="/logout"><button class="ghost">Sign out</button></form></header>
{notice}<div class="grid">
<section class="card"><h2>Camera status</h2><div class="stats">
<div class="stat"><span class="muted">Connection</span><strong class="{'good' if snapshot['connected'] else 'warn'}">{connected}</strong></div>
<div class="stat"><span class="muted">Receiver mode</span><strong>{html.escape(snapshot['status'])}</strong></div>
<div class="stat"><span class="muted">Last upload</span><strong>{last_seen}</strong></div></div><label>Latest phone preview</label><div class="preview">{preview}</div></section>
<section class="card"><h2>Detection settings</h2><form method="post" action="/settings"><input type="hidden" name="csrf" value="{html.escape(csrf)}">
<label for="processing">Processing {tooltip('Auto uses the GPU when an OpenCL GPU is available. GPU requires a working OpenCL runtime; CPU forces host processing.')}</label>
<select id="processing" name="processing"><option value="auto"{selected('auto')}>Auto (GPU when available)</option><option value="gpu"{selected('gpu')}>GPU / OpenCL</option><option value="cpu"{selected('cpu')}>CPU</option></select>
<label for="min_area">Minimum moving area <span class="muted">(analysis pixels)</span> {tooltip('The smallest moving contour counted as motion. Lower values detect smaller movement but may create more false positives; higher values ignore small movement.')}</label>
<input id="min_area" name="min_area" type="number" min="0.1" step="0.1" value="{config['min_area']}">
<label for="reserve_mb">Disk reserve <span class="muted">(MiB)</span> {tooltip('Minimum free space kept on the recording disk. New segments stop when this reserve would be crossed. This is disk storage, not RAM or GPU memory.')}</label>
<input id="reserve_mb" name="reserve_mb" type="number" min="0" step="1" value="{config['reserve_mb']}">
<label for="retention_days">Keep recordings for <span class="muted">(days)</span> {tooltip('Completed clips older than this many days are deleted automatically. Set this to 0 to keep clips indefinitely.')}</label>
<input id="retention_days" name="retention_days" type="number" min="0" step="1" value="{config['retention_days']}">
<div class="actions"><button>Save settings</button><span class="muted">Active backend: <strong class="good">{snapshot['backend'].upper()}</strong></span></div></form></section>
<section class="card wide"><h2>Storage</h2><div class="stats"><div class="stat"><span class="muted">Free space</span><strong>{byte_size(snapshot['disk_free'])}</strong></div><div class="stat"><span class="muted">Total space</span><strong>{byte_size(snapshot['disk_total'])}</strong></div><div class="stat"><span class="muted">Free percentage</span><strong>{disk_percent}%</strong></div></div></section>
<section class="card wide"><h2>Recent events</h2><table><thead><tr><th>Clip</th><th>Captured range</th><th>Result</th></tr></thead><tbody>{event_rows}</tbody></table></section>
</div></main></body></html>""".encode("utf-8")


def login_page(message=None):
    notice = f"<p class='error'>{html.escape(message)}</p>" if message else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Motion Camera login</title>
<style>:root {{ color-scheme:dark; }} body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#101417; color:#eef3f4; font:15px system-ui,sans-serif; }} main {{ width:min(390px,calc(100% - 40px)); background:#192126; border:1px solid #2a363d; border-radius:14px; padding:28px; }} h1 {{ margin:0 0 5px; }} p {{ color:#9aa9ae; }} .error {{ color:#e77777; }} label {{ display:block; color:#9aa9ae; margin:22px 0 6px; }} input {{ width:100%; box-sizing:border-box; background:#10171a; color:#eef3f4; border:1px solid #2a363d; border-radius:8px; padding:11px; font:inherit; }} button {{ margin-top:18px; width:100%; border:0; border-radius:9px; padding:11px; background:#70d6b2; color:#09201c; font-weight:700; }}</style></head><body><main><h1>Motion Camera</h1><p>Enter the pairing key printed by the receiver.</p>{notice}<form method="post" action="/login"><label for="key">Pairing key</label><input id="key" name="key" type="password" autofocus required><button>Open control panel</button></form></main></body></html>""".encode("utf-8")


def load_config(path, defaults):
    if not path.exists():
        return validate_config(defaults)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        values = dict(defaults)
        values.update(saved)
        return validate_config(values)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Could not load {path}: {exc}") from exc


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, code, data=b"", mime="text/plain", status=None, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if status:
            self.send_header("X-Camera-Status", status)
        for name, value in headers or ():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def request_path(self):
        return urlsplit(self.path).path

    def session(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        value = cookie.get("motion_session")
        if not value:
            return None
        with self.server.session_lock:
            session = self.server.sessions.get(value.value)
            if session and session[0] > time.time():
                return value.value, session[1]
            self.server.sessions.pop(value.value, None)
        return None

    def require_session(self):
        session = self.session()
        if session:
            return session
        self.reply(401, login_page("Sign in to manage the receiver."), "text/html; charset=utf-8")
        return None

    def read_form(self):
        size = int(self.headers.get("Content-Length", "-1"))
        if not 0 <= size <= 16 * 1024:
            raise ValueError("Invalid form body")
        return {key: values[0] for key, values in parse_qs(
            self.rfile.read(size).decode("utf-8"), keep_blank_values=True).items()}

    def do_GET(self):
        path = self.request_path()
        if path in ("/", "/ui"):
            session = self.session()
            if not session:
                return self.reply(200, login_page(), "text/html; charset=utf-8")
            return self.reply(200, dashboard(self.server.receiver.snapshot(), session[1]),
                              "text/html; charset=utf-8")
        if path == "/api/status":
            if not self.require_session():
                return
            snapshot = self.server.receiver.snapshot()
            snapshot.pop("preview", None)
            return self.reply(200, json.dumps(snapshot).encode(), "application/json")
        if path == "/preview.jpg":
            if not self.require_session():
                return
            preview = self.server.receiver.snapshot()["preview"]
            return self.reply(200, preview or b"", "image/jpeg" if preview else "text/plain")
        clip = re.fullmatch(r"/clips/(.+\.mp4)", path)
        if clip:
            if not self.require_session():
                return
            root = (self.server.receiver.root / "clips").resolve()
            target = (root / clip.group(1)).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                return self.reply(404)
            if not target.is_file():
                return self.reply(404)
            try:
                with target.open("rb") as video:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(os.fstat(video.fileno()).st_size))
                    self.end_headers()
                    shutil.copyfileobj(video, self.wfile, length=64 * 1024)
            except FileNotFoundError:
                return self.reply(404)
            except (ConnectionError, TimeoutError):
                pass
            return
        return self.reply(404)

    def do_POST(self):
        path = self.request_path()
        if path == "/login":
            try:
                form = self.read_form()
            except (UnicodeDecodeError, ValueError):
                return self.reply(400, login_page("Invalid login request."), "text/html; charset=utf-8")
            if not hmac.compare_digest(form.get("key", "").encode(), self.server.token.encode()):
                return self.reply(401, login_page("Incorrect pairing key."), "text/html; charset=utf-8")
            session_id, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            with self.server.session_lock:
                self.server.sessions[session_id] = (time.time() + 12 * 60 * 60, csrf)
            return self.reply(303, b"", headers=[("Location", "/"),
                                                  ("Set-Cookie", f"motion_session={session_id}; HttpOnly; SameSite=Strict; Path=/")])
        if path == "/logout":
            session = self.session()
            if session:
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
                value = cookie.get("motion_session")
                with self.server.session_lock:
                    self.server.sessions.pop(value.value, None)
            return self.reply(303, b"", headers=[("Location", "/"),
                                                  ("Set-Cookie", "motion_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/")])
        if path == "/settings":
            session = self.require_session()
            if not session:
                return
            try:
                form = self.read_form()
                if not hmac.compare_digest(form.get("csrf", "").encode(), session[1].encode()):
                    raise ValueError("Invalid form session")
                self.server.receiver.configure(form)
            except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
                return self.reply(400, dashboard(self.server.receiver.snapshot(), session[1],
                                                 str(exc), True), "text/html; charset=utf-8")
            return self.reply(303, b"", headers=[("Location", "/")])

        token = self.headers.get("Authorization", "")
        if path == "/pair":
            return self.pair(token)
        if not hmac.compare_digest(token.encode(), ("Bearer "+self.server.token).encode()):
            return self.reply(401, b"Incorrect pairing key")
        route = re.fullmatch(r"/camera/([a-f0-9]{32})/(end|[0-9]{1,12})", path)
        if not route:
            return self.reply(404)
        owner, action = route.groups()
        receiver = self.server.receiver
        try:
            if action == "end":
                with receiver.lock:
                    if receiver.owner == owner:
                        receiver.close()
                return self.reply(200)
            size = int(self.headers.get("Content-Length", "-1"))
            if not 0 < size <= MAX_BYTES:
                return self.reply(413, b"Segment too large or missing length")
            begin = int(self.headers.get("X-Start-Us", "-1"))
            end = int(self.headers.get("X-End-Us", "-1"))
            if not 0 <= begin < end < 2**53 or end-begin > 10_000_000:
                raise ValueError("Invalid camera segment interval")
            zone = parse_zone(self.headers.get("X-Zone"))
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("Incomplete upload")
            want_preview = self.headers.get("X-Preview") != "none"
            frame, status = receiver.receive(owner, int(action), begin, end, zone, data, want_preview)
            self.reply(200, frame, "image/jpeg", status)
        except FileExistsError as exc:
            self.reply(409, str(exc).encode())
        except (ValueError, av.error.InvalidDataError, IndexError) as exc:
            self.reply(422, str(exc).encode()[:180])
        except (ConnectionError, TimeoutError):
            return
        except Exception as exc:
            diagnostics.failure("Camera upload", exc)
            logging.exception("Camera segment failed")
            self.reply(503, b"Recorder error; check Linux terminal and disk space")

    def pair(self, authorization):
        sizes = self.headers.get_all("Content-Length", [])
        if sizes != ["0"] or self.headers.get("Transfer-Encoding") is not None:
            return self.reply(400, b"Pairing request must have an empty body")
        pairing = getattr(self.server, "pairing", None)
        if pairing is None:
            return self.reply(404)
        result = pairing.exchange(self.client_address[0], authorization)
        if result == 200:
            print("Pairing code used", flush=True)
            return self.reply(200, self.server.token.encode())
        if result == 429:
            return self.reply(429, b"Too many incorrect codes. Wait one minute and try again.")
        return self.reply(401, b"Pairing code is incorrect, expired, or already used")

    def log_message(self, fmt, *args):
        logging.debug(fmt, *args)


class Server(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sessions = {}
        self.session_lock = threading.RLock()

    def service_actions(self):
        try:
            self.receiver.idle()
            self.receiver.cleanup_retention()
        except Exception as exc:
            diagnostics.failure("Receiver maintenance", exc)
            logging.exception("Receiver maintenance failed; keeping footage for recovery.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--output", type=Path, default=Path("recordings"))
    p.add_argument("--min-area", type=float, default=45)
    p.add_argument("--reserve-mb", type=int, default=256)
    p.add_argument("--retention-days", type=int, default=7)
    p.add_argument("--processor", choices=("gpu", "auto", "cpu"), default="auto")
    p.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    diagnostics.start(args.output, "receiver")
    try:
        config = load_config(args.output / "settings.json", dict(
            min_area=args.min_area, reserve_mb=args.reserve_mb,
            retention_days=args.retention_days, processor=args.processor))
    except ValueError as exc:
        p.error(str(exc))
    ffmpeg = shutil.which(os.environ.get("FFMPEG", "ffmpeg"))
    if not ffmpeg:
        p.error("Install FFmpeg or set FFMPEG to its path")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    with Server((args.bind, args.port), Handler) as server:
        try:
            server.receiver = Receiver(args.output, ffmpeg, config["min_area"],
                                       config["reserve_mb"], config["processor"],
                                       config["retention_days"])
        except RuntimeError as exc:
            p.exit(1, f"Recorder error: {exc}\n")
        try:
            secret = args.output / ".pairing-key"
            if not secret.exists():
                with os.fdopen(os.open(secret, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
                    f.write(secrets.token_hex(32))
            server.token = secret.read_text().strip()
            if not server.token:
                p.error("Pairing key file is empty")
            server.pairing = Pairing()
            server.timeout = .25
            print(f"Processor: {processor_description(server.receiver.processor)}", flush=True)
            print(f"Camera receiver port {server.server_port}", flush=True)
            print(f"Pairing code: {server.pairing.code}", flush=True)
            print("On the phone, enter the Linux machine's LAN IP and this pairing code within 10 minutes.", flush=True)
            while not stopping and not (args.stop_file and args.stop_file.exists()):
                server.handle_request()
                server.service_actions()
        finally:
            server.receiver.stop()


if __name__ == "__main__":
    main()
