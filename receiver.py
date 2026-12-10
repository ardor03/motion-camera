"""Single-phone LAN receiver. Run beside recorder.py on the Linux computer."""
import argparse
from collections import deque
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
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import av
import cv2
from events import Event, EventClock
from recorder import Archive, Detector, Segment, processor_description, resolve_processor

MAX_BYTES = 4 * 1024 * 1024
FULL = (0., 0., 1., 1.)
PAIRING_SECONDS = 600
ATTEMPT_WINDOW = 60
ATTEMPTS_PER_SOURCE = 5
ATTEMPTS_TOTAL = 30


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
        self.archive.save(event, self.clip_id)
        self.journal.unlink(missing_ok=True)
        self.clip_id = None

    def accept(self, data, begin, end, zone):
        path = self.path / f"s-{begin:016d}-{end:016d}.mp4"
        incoming = self.path / "incoming.tmp"
        incoming.write_bytes(data)
        seg = Segment(path, begin / 1e6, end / 1e6)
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
                        width = min(512, frame.width)
                        height = max(1, round(width*frame.height/frame.width))
                        pixels = frame.reformat(width=width, height=height, format="bgr24").to_ndarray()
                        ok, image = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 70])
                        if not ok:
                            raise ValueError("Could not prepare preview")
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
        if zone is not None:
            for t, moving in self.detector.observations(seg):
                finished = self.clock.observe(t, moving)
                if finished:
                    self.finish_event(finished)
            self.checkpoint()
        self.archive.expire(seg.end, self.clock.active)
        if zone is None:
            status = "Preview"
        elif self.clock.active:
            status = "Recording event"
        elif seg.end - self.started < 15:
            status = "Buffering history"
        else:
            status = "Monitoring"
        return image.tobytes(), status

    def close(self):
        try:
            if self.clock.active:
                self.finish_event(self.clock.active)
        finally:
            self.db.close()
        shutil.rmtree(self.path)


class Receiver:
    def __init__(self, root, ffmpeg, min_area=45, reserve_mb=256, processor="auto"):
        self.processor = resolve_processor(processor)
        self.root, self.ffmpeg = Path(root).resolve(), ffmpeg
        (self.root / "clips").mkdir(parents=True, exist_ok=True)
        self.min_area, self.reserve = min_area, reserve_mb * 1024**2
        self.lock = threading.RLock()
        self.stream = self.owner = self.result = None
        self.seq = self.end = -1
        self.last_seen = 0.
        self.stopped = False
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
            if connected:
                print("Camera disconnected", flush=True)

    def stop(self):
        with self.lock:
            self.stopped = True
            self.close()

    def idle(self):
        with self.lock:
            if self.stream and time.monotonic()-self.last_seen > 20:
                self.close()

    def receive(self, owner, seq, begin, end, zone, data):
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
                raise OSError("Recorder disk reserve reached")
            if self.stream and (seq != self.seq+1 or self.end != begin):
                self.close()
            if self.stream is None:
                self.stream = Stream(self.root, self.ffmpeg, zone, self.min_area, processor=self.processor)
                self.owner = owner
            self.last_seen = time.monotonic()
            previous_status = self.result[1] if self.result else None
            try:
                self.result = self.stream.accept(data, begin, end, zone)
            except Exception:
                if self.result is None:
                    self.close()
                raise
            self.seq, self.end = seq, end
            if previous_status is None:
                print("Camera connected", flush=True)
            if self.result[1] != previous_status:
                print(f"Camera status: {self.result[1]}", flush=True)
            return self.result


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, code, data=b"", mime="text/plain", status=None):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if status:
            self.send_header("X-Camera-Status", status)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        token = self.headers.get("Authorization", "")
        if self.path == "/pair":
            return self.pair(token)
        if not hmac.compare_digest(token.encode(), ("Bearer "+self.server.token).encode()):
            return self.reply(401, b"Incorrect pairing key")
        route = re.fullmatch(r"/camera/([a-f0-9]{32})/(end|[0-9]{1,12})", self.path)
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
            frame, status = receiver.receive(owner, int(action), begin, end, zone, data)
            self.reply(200, frame, "image/jpeg", status)
        except FileExistsError as exc:
            self.reply(409, str(exc).encode())
        except (ValueError, av.error.InvalidDataError, IndexError) as exc:
            self.reply(422, str(exc).encode()[:180])
        except (ConnectionError, TimeoutError):
            return
        except Exception:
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
    def service_actions(self):
        self.receiver.idle()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--output", type=Path, default=Path("recordings"))
    p.add_argument("--min-area", type=float, default=45)
    p.add_argument("--reserve-mb", type=int, default=256)
    p.add_argument("--processor", choices=("gpu", "auto", "cpu"), default="auto")
    p.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    args = p.parse_args()
    if not math.isfinite(args.min_area) or args.min_area <= 0 or args.reserve_mb < 0:
        p.error("Invalid area or disk reserve")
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
            server.receiver = Receiver(args.output, ffmpeg, args.min_area, args.reserve_mb, args.processor)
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
