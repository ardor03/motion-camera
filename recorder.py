"""Motion recording for a local H.264 file, RTSP camera, or HTTP MJPEG camera."""
import argparse
import diagnostics
import csv
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import shutil
import signal
import sqlite3
import subprocess
from threading import Event, Thread
import time
from urllib.parse import urlsplit
import uuid
from collections import deque
from dataclasses import dataclass

import av
import cv2
from capture_state import CaptureState, cleanup_abandoned_buffers
from events import EventClock
from gpu import OpenCLMotion, runtime as gpu_runtime
from retention import cleanup_old_clips


@dataclass
class Segment:
    path: Path
    start: float
    end: float


def timestamped_clip_path(root, now=None):
    """Return a collision-safe, date-organized destination for a completed clip."""
    timestamp = now or datetime.now().astimezone()
    day = timestamp.strftime("%Y-%m-%d")
    stem = timestamp.strftime("%Y-%m-%d_%H-%M-%S-%f")
    directory = Path(root) / "clips" / day
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{stem}.mp4"
    suffix = 1
    while destination.exists():
        destination = directory / f"{stem}-{suffix}.mp4"
        suffix += 1
    return destination


def resolve_processor(processor):
    if processor == "cpu":
        return processor
    if processor not in ("auto", "gpu"):
        raise ValueError("Choose auto, gpu, or cpu processing.")
    try:
        gpu_runtime()
    except (ImportError, OSError, RuntimeError) as error:
        if processor == "gpu":
            raise RuntimeError("GPU processing is unavailable. Install requirements-gpu.txt "
                               "and a GPU driver with OpenCL support.") from error
        logging.warning("OpenCL GPU unavailable. Falling back to CPU (OpenCV).")
        return "cpu"
    return "gpu"


def processor_description(processor):
    if resolve_processor(processor) == "gpu":
        return f"GPU (OpenCL / {gpu_runtime()[3].name.strip()})"
    return "CPU (OpenCV)"


class Detector:
    def __init__(self, zone, min_area, processor="auto"):
        self.zone = zone
        self.min_area = min_area
        self.processor = resolve_processor(processor)
        self.gpu = OpenCLMotion(zone, min_area) if self.processor == "gpu" else None
        self.model = self.cpu_model() if self.gpu is None else None
        self.frame_shape = None
        self.next_sample = 0.0
        self.warmup_end = None

    @staticmethod
    def cpu_model():
        return cv2.createBackgroundSubtractorMOG2(history=240, varThreshold=24, detectShadows=True)

    def moving(self, gray, warmup):
        x0, y0, x1, y1 = self.zone
        height, width = gray.shape
        roi = gray[int(y0*height):math.ceil(y1*height), int(x0*width):math.ceil(x1*width)]
        mask = cv2.compare(self.model.apply(roi), 255, cv2.CMP_EQ)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        return any(cv2.contourArea(c) >= self.min_area for c in contours)

    def observations(self, segment):
        with av.open(str(segment.path)) as media:
            if not media.streams.video:
                raise ValueError("A segment contains no video.")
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
                shape = (frame.height, frame.width)
                if shape != self.frame_shape:
                    self.warmup_end = t + 2
                    if self.model is not None and self.frame_shape is not None:
                        self.model = self.cpu_model()
                    self.frame_shape = shape
                warmup = t < self.warmup_end
                if self.gpu is not None:
                    # H.264 cameras normally decode to planar 8-bit YUV. Upload its luma as-is.
                    component = frame.format.components[0]
                    if not (frame.format.is_planar and component.is_luma and component.bits == 8):
                        frame = frame.reformat(format="gray")
                    moving = self.gpu.apply(frame.planes[0], frame.width, frame.height,
                                            width, height, warmup)
                else:
                    gray = frame.reformat(width=width, height=height, format="gray").to_ndarray()
                    moving = self.moving(gray, warmup)
                yield t, not warmup and moving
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
        diagnostics.log.info(
            "Export start: requested_start=%.6f requested_end=%.6f motion_start=%.6f "
            "motion_end=%.6f candidate_segments=%d session=%s",
            event.start, event.end, event.first, event.last, len(segments), self.session.name)
        if not segments:
            diagnostics.log.error("Export failed before FFmpeg: no buffered segments overlap the event")
            raise RuntimeError("Buffered footage for an active event is missing")
        clip_id = clip_id or uuid.uuid4().hex
        if self.db.execute("SELECT 1 FROM events WHERE id=?", (clip_id,)).fetchone():
            diagnostics.log.info("Export skipped: clip_id=%s is already indexed", clip_id)
            return
        start, end = segments[0].start, segments[-1].end
        manifest_duration = sum(segment.end - segment.start for segment in segments)
        gaps = [next_segment.start - segment.end
                for segment, next_segment in zip(segments, segments[1:])]
        positive_gaps = [gap for gap in gaps if gap > 0.001]
        overlaps = [-gap for gap in gaps if gap < -0.001]
        diagnostics.log.info(
            "Export timeline: first_to_last=%.6f manifest_duration=%.6f gap_count=%d "
            "largest_gap=%.6f overlap_count=%d largest_overlap=%.6f",
            end-start, manifest_duration, len(positive_gaps), max(positive_gaps, default=0.0),
            len(overlaps), max(overlaps, default=0.0))
        clip_bytes = 0
        for segment in segments:
            try:
                clip_bytes += segment.path.stat().st_size
            except OSError as error:
                diagnostics.log.error("Export segment stat failed: path=%s error=%s",
                                      segment.path, error)
                raise
        free_bytes = shutil.disk_usage(self.session).free
        diagnostics.log.info(
            "Export inputs: clip_id=%s segments=%d first=%s last=%s buffered_bytes=%d "
            "free_bytes=%d first_bounds=%.6f..%.6f last_bounds=%.6f..%.6f",
            clip_id, len(segments), segments[0].path.name, segments[-1].path.name,
            clip_bytes, free_bytes, segments[0].start, segments[0].end,
            segments[-1].start, segments[-1].end)
        if free_bytes <= clip_bytes:
            diagnostics.log.error("Export stopped by disk check: free_bytes=%d required_bytes=%d",
                                  free_bytes, clip_bytes)
            raise OSError("There is too little free disk space to export the event. "
                          "The buffered video is still available.")
        manifest = self.session / "concat.txt"
        # Paths originate from the fixed numeric segment template.
        manifest_text = "".join(f"file '{s.path.name}'\nduration {s.end-s.start:.6f}\n"
                                 for s in segments)
        manifest.write_text(manifest_text, encoding="ascii")
        diagnostics.log.info("Export manifest written: path=%s bytes=%d", manifest,
                             len(manifest_text.encode("ascii")))
        temp = self.session / f"{clip_id}.mp4"
        ffmpeg_command = [self.ffmpeg, "-y", "-nostdin", "-loglevel", "error", "-f", "concat",
                          "-safe", "1", "-i", manifest.name, "-map", "0:v:0", "-c", "copy",
                          "-movflags", "+faststart", temp.name]
        diagnostics.log.info("Export FFmpeg start: output=%s segment_count=%d", temp,
                             len(segments))
        try:
            subprocess.run(ffmpeg_command, cwd=self.session, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except subprocess.CalledProcessError as error:
            details = (error.stderr or "").strip().replace("\n", " | ")[-2000:]
            diagnostics.log.error("Export FFmpeg failed: returncode=%s output_exists=%s "
                                  "output_bytes=%s stderr=%s", error.returncode, temp.exists(),
                                  temp.stat().st_size if temp.exists() else 0, details)
            raise
        diagnostics.log.info("Export FFmpeg complete: output=%s output_bytes=%d", temp,
                             temp.stat().st_size if temp.exists() else 0)
        with av.open(str(temp)) as media:
            diagnostics.log.info("Export media opened: path=%s video_streams=%d", temp,
                                 len(media.streams.video))
            if not media.streams.video:
                diagnostics.log.error("Export media validation failed: no video stream")
                raise ValueError("Exported clip has no readable video or duration")
            stream = media.streams.video[0]
            first_frame = next(media.decode(stream), None)
            diagnostics.log.info(
                "Export media metadata: codec=%s size=%sx%s duration_ticks=%s time_base=%s "
                "frames=%s first_frame=%s",
                stream.codec_context.name, stream.width, stream.height, stream.duration,
                stream.time_base, stream.frames, first_frame is not None)
            if stream.duration is None or first_frame is None:
                diagnostics.log.error("Export media validation failed: duration=%s first_frame=%s",
                                      stream.duration, first_frame is not None)
                raise ValueError("Exported clip has no readable video or duration")
            duration = float(stream.duration * stream.time_base)
        difference = duration - (end-start)
        if abs(difference) > 0.10:
            diagnostics.log.error(
                "Export timing mismatch: encoded_duration=%.6f expected_duration=%.6f "
                "difference=%.6f manifest_duration=%.6f segment_start=%.6f "
                "segment_end=%.6f segments=%d",
                duration, end-start, difference, manifest_duration, start, end, len(segments))
            raise ValueError("Exported duration disagrees with the buffered timeline")
        diagnostics.log.info("Export duration validated: encoded=%.6f expected=%.6f difference=%.6f",
                             duration, end-start, difference)
        complete = start <= event.start + 1e-6 and end >= event.end - 1e-6
        final = timestamped_clip_path(self.root)
        os.replace(temp, final)
        diagnostics.log.info("Export file moved: source=%s destination=%s bytes=%d", temp, final,
                             final.stat().st_size)
        with self.db:
            self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                clip_id, self.session.name, json.dumps(self.zone), event.first, event.last,
                event.start, event.end, start, end, int(complete),
                final.relative_to(self.root).as_posix()))
        diagnostics.log.info("Export database commit complete: clip=%s bounds=%.2f..%.2f %s",
                             final.name, start, end, "complete" if complete else "partial")

    def expire(self, newest, clock):
        cutoff = clock.history_cutoff(newest)
        while self.segments and self.segments[0].end <= cutoff:
            self.segments[0].path.unlink(missing_ok=True)
            self.segments.popleft()


def nvenc_available(ffmpeg):
    """Return whether this FFmpeg can initialize NVIDIA's H.264 encoder."""
    # Some NVENC builds reject dimensions below 145x145; use a safe probe size.
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
               "-i", "color=c=black:s=256x256:r=1", "-frames:v", "1", "-an",
               "-c:v", "h264_nvenc", "-f", "null", "-"]
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        diagnostics.log.warning("NVENC probe failed before starting capture: %s", error)
        return False
    if result.returncode == 0:
        diagnostics.log.info("NVENC probe succeeded: h264_nvenc is available")
        return True
    detail = (result.stderr or "").strip().replace("\n", " | ")[-1000:]
    diagnostics.log.warning("NVENC probe failed: returncode=%s detail=%s",
                            result.returncode, detail or "no FFmpeg diagnostic")
    return False


def cuda_decode_available(ffmpeg):
    """Return whether this FFmpeg exposes a usable CUDA H.264 decode path."""
    decoder_command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-decoders"]
    filter_command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-filters"]
    try:
        decoders = subprocess.run(decoder_command, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, timeout=8, check=False)
        filters = subprocess.run(filter_command, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        diagnostics.log.warning("CUDA decode probe failed before capture: %s", error)
        return False
    if decoders.returncode or filters.returncode:
        diagnostics.log.warning("CUDA decode probe could not inspect FFmpeg capabilities: "
                                "decoders_status=%s filters_status=%s",
                                decoders.returncode, filters.returncode)
        return False
    if "h264_cuvid" not in (decoders.stdout or ""):
        diagnostics.log.warning("CUDA decode unavailable: FFmpeg has no h264_cuvid decoder")
        return False
    if "scale_cuda" not in (filters.stdout or "") or "hwdownload" not in (filters.stdout or ""):
        diagnostics.log.warning("CUDA decode unavailable: FFmpeg lacks scale_cuda or hwdownload")
        return False
    probe_command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                     "-i", "color=c=black:s=256x256:r=1", "-frames:v", "1",
                     "-vf", "hwupload_cuda,scale_cuda=256:256", "-f", "null", "-"]
    try:
        probe = subprocess.run(probe_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        diagnostics.log.warning("CUDA filter probe failed before capture: %s", error)
        return False
    if probe.returncode:
        detail = (probe.stderr or "").strip().replace("\n", " | ")[-1000:]
        diagnostics.log.warning("CUDA filter probe failed: returncode=%s detail=%s",
                                probe.returncode, detail or "no FFmpeg diagnostic")
        return False
    diagnostics.log.info("CUDA decode path available: decoder=h264_cuvid filters=scale_cuda")
    return True


def is_cuda_decode_error(error):
    details = str(error).lower()
    return any(marker in details for marker in ("cuda", "cuvid", "hwaccel", "scale_cuda", "nvdec"))


def capture_encoder(source, ffmpeg, processor):
    """Choose a live-stream normalizer without making NVENC mandatory."""
    source_text = os.fspath(source)
    scheme = source_text.partition("://")[0].lower() if "://" in source_text else ""
    if scheme not in ("rtsp", "rtsps", "http", "https"):
        return "copy"
    if processor != "gpu":
        diagnostics.log.info("Capture encoder selected: libx264 (processor=%s)", processor)
        return "libx264"
    if nvenc_available(ffmpeg):
        diagnostics.log.info("Capture encoder selected: h264_nvenc (GPU normalization enabled)")
        return "h264_nvenc"
    diagnostics.log.warning("Capture encoder selected: libx264 (NVENC unavailable; CPU fallback)")
    return "libx264"


def normalized_encoding(encoder, fps, cuda_frames=False):
    if encoder == "h264_nvenc":
        scale = "scale_cuda=trunc(iw/2)*2:trunc(ih/2)*2" if cuda_frames else \
                "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        pixel_format = [] if cuda_frames else ["-pix_fmt", "yuv420p"]
        command = ["-vf", scale, "-r", str(fps),
                   "-fps_mode", "cfr", "-c:v", "h264_nvenc", "-preset", "p4",
                   "-tune", "ll", *pixel_format, "-zerolatency", "1",
                "-g", str(fps), "-keyint_min", str(fps), "-bf", "0",
                "-no-scenecut", "1", "-force_key_frames", "expr:gte(t,n_forced*1)",
                "-forced-idr", "1"]
        return command
    if encoder == "libx264":
        return ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-r", str(fps),
                "-fps_mode", "cfr", "-c:v", "libx264", "-preset", "veryfast",
                "-tune", "zerolatency", "-pix_fmt", "yuv420p", "-g", str(fps),
                "-keyint_min", str(fps), "-sc_threshold", "0", "-bf", "0",
                "-force_key_frames", "expr:gte(t,n_forced*1)"]
    if encoder == "copy":
        return ["-c:v", "copy"]
    raise ValueError(f"Unsupported capture encoder: {encoder}")


def capture_command(source, ffmpeg, preview_file=None, encoder=None, cuda_decode=False):
    source = os.fspath(source)
    scheme = source.partition("://")[0].lower() if "://" in source else ""
    if scheme:
        try:
            address = urlsplit(source)
            host, port = address.hostname, address.port
            valid_address = bool(host) and port != 0
        except ValueError:
            valid_address = False
        if scheme not in ("rtsp", "rtsps", "http", "https") or not valid_address:
            raise ValueError("Enter a valid RTSP or HTTP(S) camera URL.")
    if encoder is None:
        encoder = "libx264" if scheme in ("http", "https") else "copy"
    transport = []
    decode = []
    encoding = ["-c:v", "copy"]
    if scheme in ("rtsp", "rtsps"):
        transport = ["-rtsp_transport", "tcp", "-timeout", "5000000"]
        if cuda_decode:
            decode = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
                      "-c:v", "h264_cuvid"]
        if encoder != "copy":
            encoding = normalized_encoding(encoder, 30, cuda_decode)
    elif scheme in ("http", "https"):
        transport = ["-rw_timeout", "5000000", "-use_wallclock_as_timestamps", "1",
                     "-analyzeduration", "1000000", "-probesize", "32768"]
        encoding = normalized_encoding(encoder, 15)
    else:
        source = str(Path(source).resolve(strict=True))
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", *transport, *decode, "-i", source,
               "-map", "0:v:0", *encoding, "-f", "segment", "-segment_time", "1",
               "-segment_list", "pipe:1", "-segment_list_type", "csv", "-reset_timestamps", "1",
               "seg-%09d.mp4"]
    if preview_file is not None and scheme:
        preview_filter = ("scale_cuda=640:360:force_original_aspect_ratio=decrease,"
                          "hwdownload,format=nv12,fps=5" if cuda_decode else
                          "fps=5,scale=640:360:force_original_aspect_ratio=decrease")
        command += ["-y", "-map", "0:v:0", "-vf", preview_filter,
                    "-q:v", "5", "-f", "image2", "-update", "1", "-atomic_writing", "1",
                    str(Path(preview_file).absolute())]
    return command, bool(scheme)


def capture_rows(pipe, rows, cancelled):
    try:
        for row in csv.reader(pipe):
            while not cancelled.is_set():
                try:
                    rows.put(row, timeout=0.2)
                    break
                except Full:
                    continue
            if cancelled.is_set():
                return
    finally:
        while not cancelled.is_set():
            try:
                rows.put(None, timeout=0.2)
                break
            except Full:
                continue


def stop_capture(proc):
    try:
        proc.stdin.write("q\n")
        proc.stdin.flush()
    except OSError:
        pass


def safe_ffmpeg_details(details):
    details = re.sub(r"(?i)\b(?:rtsps?|https?)://[^\s'\"<>]+",
                     "<camera-url-redacted>", details or "")
    return details.strip().replace("\n", " | ")[-2000:]


def capture_stderr_rows(pipe, rows):
    for line in pipe:
        rows.append(line)


class CameraInterrupted(RuntimeError):
    def __init__(self, error, connected):
        super().__init__(str(error))
        self.error = error
        self.connected = connected


def record(source, output, zone, min_area, ffmpeg, processor="auto", reserve_mb=256, *,
           retention_days=7, stop_requested=None, preview_file=None):
    if reserve_mb < 0:
        raise ValueError("The free disk reserve must be zero or greater.")
    if type(retention_days) is not int or retention_days < 0:
        raise ValueError("Retention days must be a non-negative integer.")
    processor = resolve_processor(processor)
    logging.info("Processor: %s", processor_description(processor))
    diagnostics.log.info("Motion processor=%s reserve_mib=%s", processor, reserve_mb)
    encoder = capture_encoder(source, ffmpeg, processor)
    source_text = os.fspath(source)
    scheme = source_text.partition("://")[0].lower() if "://" in source_text else ""
    cuda_decode = (encoder == "h264_nvenc" and scheme in ("rtsp", "rtsps") and
                   cuda_decode_available(ffmpeg))
    diagnostics.log.info("Capture configuration: live=%s encoder=%s decode=%s",
                         "://" in source_text, encoder,
                         "cuda/h264_cuvid" if cuda_decode else "cpu")
    command, live = capture_command(source, ffmpeg, preview_file, encoder, cuda_decode)
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=True)
    cleanup_abandoned_buffers(root / "buffer")
    has_connected = False
    delay = 1
    while not (stop_requested and stop_requested()):
        try:
            record_session(command, live, root, zone, min_area, ffmpeg, processor, reserve_mb,
                           retention_days, stop_requested, encoder, cuda_decode)
            return
        except CameraInterrupted as interruption:
            if stop_requested and stop_requested():
                return
            if cuda_decode and not interruption.connected and is_cuda_decode_error(interruption.error):
                diagnostics.log.warning("CUDA H.264 decode failed during startup; "
                                        "retrying with CPU decode and GPU encoding")
                cuda_decode = False
                command, live = capture_command(source, ffmpeg, preview_file, encoder, cuda_decode)
                continue
            if interruption.connected:
                has_connected = True
                delay = 1
                logging.warning("Camera connection lost. Reconnecting.")
            if not has_connected:
                raise interruption.error from None
            diagnostics.log.warning("Retrying camera in %ss", delay)
            deadline = time.monotonic() + delay
            while not (stop_requested and stop_requested()):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(.2, remaining))
            delay = min(delay * 2, 10)


def record_session(command, live, root, zone, min_area, ffmpeg, processor, reserve_mb,
                   retention_days=7, stop_requested=None, encoder="copy", cuda_decode=False):
    reserve = reserve_mb * 1024 ** 2
    if shutil.disk_usage(root).free <= reserve:
        raise OSError(f"Free disk space is below the {reserve_mb} MiB reserve.")
    detector, clock = Detector(zone, min_area, processor), EventClock()
    session = root / "buffer" / uuid.uuid4().hex
    session.mkdir(parents=True)
    diagnostics.log.info("Capture session started: session=%s live=%s encoder=%s decode=%s",
                         session.name, live, encoder,
                         "cuda/h264_cuvid" if cuda_decode else "cpu")
    capture_state = CaptureState(session)
    (root / "clips").mkdir(exist_ok=True)
    db = sqlite3.connect(root / "events.sqlite3", timeout=15)
    proc = None
    stderr_rows = deque(maxlen=32)
    stderr_reader = None
    reader = None
    cancelled = Event()
    previous_end = None
    connected = False
    stopping = None
    low_disk = False
    timed_out = False
    capture_error = None
    try:
        archive = Archive(root, session, ffmpeg, zone, db)
        cleanup_old_clips(root, retention_days, db=db)
        isolation = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                     else {"start_new_session": True})
        proc = subprocess.Popen(command, cwd=session, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE if live else None, text=True, **isolation)
        diagnostics.log.info("Capture FFmpeg started: pid=%s encoder=%s decode=%s live=%s",
                             proc.pid, encoder,
                             "cuda/h264_cuvid" if cuda_decode else "cpu", live)
        capture_state.started(proc.pid)
        rows = Queue(maxsize=8)
        reader = Thread(target=capture_rows, args=(proc.stdout, rows, cancelled), daemon=True)
        reader.start()
        if live:
            stderr_reader = Thread(target=capture_stderr_rows,
                                    args=(proc.stderr, stderr_rows), daemon=True)
            stderr_reader.start()
        last_segment_at = time.monotonic()
        last_retention_check = time.monotonic()
        while True:
            if time.monotonic() - last_retention_check >= 3600:
                cleanup_old_clips(root, retention_days, db=db)
                last_retention_check = time.monotonic()
            if stopping is None:
                low_disk = shutil.disk_usage(root).free <= reserve
                if low_disk or (stop_requested and stop_requested()):
                    stopping = time.monotonic()
                    stop_capture(proc)
            elif time.monotonic() - stopping > 8 and proc.poll() is None:
                proc.kill()
            try:
                row = rows.get(timeout=0.2)
            except Empty:
                if live and stopping is None and time.monotonic() - last_segment_at > 15:
                    timed_out = True
                    stopping = time.monotonic()
                    stop_capture(proc)
                continue
            if row is None:
                break
            last_segment_at = time.monotonic()
            filename, start, end = row
            seg = Segment(session / filename, float(start), float(end))
            try:
                if previous_end is not None and abs(seg.start-previous_end) > 0.10:
                    raise ValueError("Discontinuous segment timestamps. Start a fresh recording session.")
                observations = list(detector.observations(seg))
            except (ValueError, av.FFmpegError) as error:
                if not live:
                    raise
                capture_error = error
                if proc.poll() is None:
                    proc.kill()
                break
            if live and not connected:
                logging.info("Camera connected")
                connected = True
            previous_end = seg.end
            archive.segments.append(seg)
            for t, positive in observations:
                finished = clock.observe(t, positive)
                if finished:
                    capture_state.preserve(True)
                    archive.save(finished)
            capture_state.preserve(clock.active is not None)
            archive.expire(seg.end, clock)
        if clock.active:
            archive.save(clock.active)
        status = proc.wait()
        if stderr_reader is not None:
            stderr_reader.join(timeout=1)
        ffmpeg_details = safe_ffmpeg_details("".join(stderr_rows))
        diagnostics.log.info(
            "FFmpeg exit=%s encoder=%s connected=%s stalled=%s low_disk=%s "
            "last_segment_end=%s",
            status, encoder, connected, timed_out, low_disk, previous_end)
        if status:
            diagnostics.log.error("Capture FFmpeg exited with a non-zero status: status=%s "
                                  "encoder=%s segments=%d last_segment_end=%s stderr=%s",
                                  status, encoder, len(archive.segments), previous_end,
                                  ffmpeg_details or "no FFmpeg diagnostic")
        if low_disk:
            capture_error = OSError(f"Recording stopped because free disk space reached the {reserve_mb} MiB reserve.")
        elif capture_error is None and (stopping is None or timed_out):
            if previous_end is None:
                if live:
                    detail = f" FFmpeg: {ffmpeg_details}" if ffmpeg_details else ""
                    capture_error = RuntimeError("Camera sent no readable frames. "
                                                 "Check the URL, network, and camera format." + detail)
                else:
                    capture_error = RuntimeError("The video file contains no readable frames.")
            elif live:
                capture_error = RuntimeError("The camera stream ended. Check the phone camera and network connection.")
            elif status:
                capture_error = RuntimeError("FFmpeg input ended with an error. Check the video file and buffer.")
    finally:
        cancelled.set()
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if reader is not None:
                reader.join(timeout=1)
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.stdout.close()
            if stderr_reader is not None:
                stderr_reader.join(timeout=1)
            if proc.stderr is not None:
                proc.stderr.close()
        db.close()
    if live or capture_error is None:
        shutil.rmtree(session)
    if capture_error is not None:
        if live and not low_disk:
            raise CameraInterrupted(capture_error, connected)
        raise capture_error


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", help="H.264 video file, RTSP or HTTP(S) URL, or '-' to use MOTION_CAMERA_URL")
    p.add_argument("--output", default="recordings")
    p.add_argument("--zone", type=float, nargs=4, default=(0, 0, 1, 1), metavar=("LEFT","TOP","RIGHT","BOTTOM"))
    p.add_argument("--min-area", type=float, default=45, help="Minimum moving area in analysis pixels")
    p.add_argument("--ffmpeg", default=os.environ.get("FFMPEG", "ffmpeg"))
    p.add_argument("--processor", choices=("auto", "gpu", "cpu"), default="auto")
    p.add_argument("--reserve-mb", type=int, default=256, help="Minimum free disk space to keep in MiB")
    p.add_argument("--retention-days", type=int, default=7,
                   help="Delete completed clips older than this many days; zero disables cleanup")
    p.add_argument("--preview-file", type=Path, help="Continuously update a latest JPEG for a live viewer")
    p.add_argument("--stop-file", type=Path, help="Finalize the recording when this file is created")
    args = p.parse_args()
    left, top, right, bottom = args.zone
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1 and 0 < args.min_area < math.inf):
        p.error("Use normalized, ordered zone corners and a positive minimum area")
    if args.reserve_mb < 0:
        p.error("--reserve-mb must be zero or greater")
    if args.retention_days < 0:
        p.error("--retention-days must be zero or greater")
    binary = shutil.which(args.ffmpeg)
    if not binary:
        p.error("FFmpeg is required on PATH or via --ffmpeg")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    diagnostics.start(args.output, "recorder")
    source = os.environ.pop("MOTION_CAMERA_URL", "") if args.source == "-" else args.source
    if not source:
        p.error("Set MOTION_CAMERA_URL to the camera URL when the source is '-'.")
    stopped = Event()
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    try:
        record(source, args.output, args.zone, args.min_area, str(Path(binary).resolve()),
               args.processor, args.reserve_mb, retention_days=args.retention_days,
               stop_requested=lambda: stopped.is_set() or (args.stop_file and args.stop_file.exists()),
               preview_file=args.preview_file)
    except (OSError, ValueError, RuntimeError, av.FFmpegError) as error:
        diagnostics.failure("Capture", error)
        logging.error("%s", error)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
