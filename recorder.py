"""Single-camera recording worker for a local video or a MediaMTX RTSP feed."""
import argparse
import csv
import json
import logging
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import uuid
from collections import deque
from dataclasses import dataclass

import av
import cv2
from events import EventClock


@dataclass
class Segment:
    path: Path
    start: float
    end: float


class Detector:
    def __init__(self, zone, min_area):
        self.zone = zone
        self.min_area = min_area
        self.model = cv2.createBackgroundSubtractorMOG2(history=240, varThreshold=24, detectShadows=True)
        self.next_sample = 0.0
        self.warmup_end = None

    def observations(self, segment):
        with av.open(str(segment.path)) as media:
            stream = media.streams.video[0]
            if stream.codec_context.name != "h264":
                raise ValueError("Configure the source for H.264 video.")
            origin = None
            for frame in media.decode(stream):
                if frame.time is None or frame.pict_type == av.video.frame.PictureType.B:
                    raise ValueError("Use timestamped, low-latency H.264 with B-frames disabled.")
                if origin is None:
                    if not frame.key_frame:
                        raise ValueError("A segment must begin with an independently decodable keyframe.")
                    origin = frame.time
                t = segment.start + frame.time - origin
                if t + 1e-7 < self.next_sample:
                    continue
                self.next_sample = t + 0.125
                width = min(frame.width, 640)
                height = max(1, round(frame.height * width / frame.width))
                gray = frame.reformat(width=width, height=height, format="gray").to_ndarray()
                x0, y0, x1, y1 = self.zone
                roi = gray[int(y0*height):math.ceil(y1*height), int(x0*width):math.ceil(x1*width)]
                mask = cv2.compare(self.model.apply(roi), 255, cv2.CMP_EQ)
                contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                if self.warmup_end is None:
                    self.warmup_end = t + 2
                yield t, t >= self.warmup_end and any(cv2.contourArea(c) >= self.min_area for c in contours)
            if origin is None:
                raise ValueError(f"Empty segment: {segment.path.name}")


class Archive:
    def __init__(self, root, session, ffmpeg, zone, db):
        self.root, self.session, self.ffmpeg, self.zone = root, session, ffmpeg, zone
        self.segments = deque()
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY, session TEXT, zone TEXT, first_motion REAL, last_motion REAL,
            requested_start REAL, requested_end REAL, actual_start REAL, actual_end REAL,
            complete INTEGER, clip TEXT)""")

    def save(self, event, clip_id=None):
        segments = [s for s in self.segments if s.end > event.start and s.start < event.end]
        if not segments:
            raise RuntimeError("Buffered footage for an active event is missing")
        clip_id = clip_id or uuid.uuid4().hex
        if self.db.execute("SELECT 1 FROM events WHERE id=?", (clip_id,)).fetchone():
            return
        manifest = self.session / "concat.txt"
        # Paths originate from the fixed numeric segment template.
        manifest.write_text("".join(f"file '{s.path.name}'\nduration {s.end-s.start:.6f}\n"
                                    for s in segments), encoding="ascii")
        temp = self.session / f"{clip_id}.mp4"
        subprocess.run([self.ffmpeg, "-y", "-nostdin", "-loglevel", "error", "-f", "concat",
                        "-safe", "1", "-i", manifest.name, "-map", "0:v:0", "-c", "copy",
                        "-movflags", "+faststart", temp.name], cwd=self.session, check=True)
        with av.open(str(temp)) as media:
            stream = media.streams.video[0]
            if stream.duration is None or next(media.decode(stream), None) is None:
                raise ValueError("Exported clip has no readable video or duration")
            duration = float(stream.duration * stream.time_base)
        start, end = segments[0].start, segments[-1].end
        if abs(duration - (end-start)) > 0.10:
            raise ValueError("Exported duration disagrees with the buffered timeline")
        complete = start <= event.start + 1e-6 and end >= event.end - 1e-6
        final = self.root / "clips" / temp.name
        os.replace(temp, final)
        with self.db:
            self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                clip_id, self.session.name, json.dumps(self.zone), event.first, event.last,
                event.start, event.end, start, end, int(complete), "clips/" + final.name))
        logging.info("Saved %s (%.2f to %.2f s, %s)", final.name, start, end,
                     "complete" if complete else "partial")

    def expire(self, newest, active):
        cutoff = newest - 30
        if active:
            cutoff = min(cutoff, active.start)
        while self.segments and self.segments[0].end <= cutoff:
            self.segments.popleft().path.unlink()


def record(source, output, zone, min_area, ffmpeg):
    root = Path(output).resolve()
    session = root / "buffer" / uuid.uuid4().hex
    session.mkdir(parents=True)
    (root / "clips").mkdir(exist_ok=True)
    live = source.lower().startswith(("rtsp://", "rtsps://"))
    input_args = ["-rtsp_transport", "tcp", "-timeout", "10000000"] if live else []
    if not live:
        source = str(Path(source).resolve(strict=True))
    command = [ffmpeg, "-nostdin", "-loglevel", "error", *input_args, "-i", source,
               "-map", "0:v:0", "-c:v", "copy", "-f", "segment", "-segment_time", "1",
               "-segment_list", "pipe:1", "-segment_list_type", "csv", "-reset_timestamps", "1",
               "seg-%09d.mp4"]
    detector, clock = Detector(zone, min_area), EventClock()
    db = sqlite3.connect(root / "events.sqlite3", timeout=15)
    proc = None
    previous_end = None
    try:
        archive = Archive(root, session, ffmpeg, zone, db)
        proc = subprocess.Popen(command, cwd=session, stdout=subprocess.PIPE, text=True)
        for filename, start, end in csv.reader(proc.stdout):
            seg = Segment(session / filename, float(start), float(end))
            if previous_end is not None and abs(seg.start-previous_end) > 0.10:
                raise ValueError("Discontinuous segment timestamps; start a fresh recording session")
            previous_end = seg.end
            archive.segments.append(seg)
            for t, positive in detector.observations(seg):
                finished = clock.observe(t, positive)
                if finished:
                    archive.save(finished)
            archive.expire(seg.end, clock.active)
        if clock.active:
            archive.save(clock.active)
        if proc.wait() != 0:
            raise RuntimeError("FFmpeg input ended with an error; inspect the source and buffer")
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
        db.close()
    shutil.rmtree(session)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", help="H.264 video file or RTSP URL")
    p.add_argument("--output", default="recordings")
    p.add_argument("--zone", type=float, nargs=4, default=(0, 0, 1, 1), metavar=("LEFT","TOP","RIGHT","BOTTOM"))
    p.add_argument("--min-area", type=float, default=45, help="Minimum moving contour area in analysis pixels")
    p.add_argument("--ffmpeg", default=os.environ.get("FFMPEG", "ffmpeg"))
    args = p.parse_args()
    left, top, right, bottom = args.zone
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1 and 0 < args.min_area < math.inf):
        p.error("Use normalized, ordered zone corners and a positive minimum area")
    binary = shutil.which(args.ffmpeg)
    if not binary:
        p.error("FFmpeg is required on PATH or via --ffmpeg")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    record(args.source, args.output, args.zone, args.min_area, str(Path(binary).resolve()))


if __name__ == "__main__":
    main()
