import hashlib
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import av
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from events import EventClock
from recorder import record, timestamped_clip_path


class ClockTests(unittest.TestCase):
    def play(self, observations):
        clock = EventClock()
        events = []
        for t, moving in observations:
            event = clock.observe(t, moving)
            if event:
                events.append(event)
        if clock.active:
            events.append(clock.active)
        return [(e.first, e.last) for e in events]

    def test_single_frame_noise(self):
        self.assertEqual(self.play([(4, True), (4.2, False)]), [])

    def test_confirmation_crosses_deadline(self):
        self.assertEqual(self.play([(0, True), (.2, True), (1, False),
                                    (15.15, True), (15.35, True)]), [(0, 15.35)])

    def test_unconfirmed_candidate_expires(self):
        self.assertEqual(self.play([(0, True), (.2, True), (1, False),
                                    (15.15, True), (15.35, False)]), [(0, .2)])

    def test_two_events_can_share_footage(self):
        self.assertEqual(self.play([(0, True), (.2, True), (1, False),
                                    (15.3, True), (15.5, True)]), [(0, .2), (15.3, 15.5)])


class ClipPathTests(unittest.TestCase):
    def test_timestamped_clip_path_groups_by_day_and_avoids_collisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            timestamp = datetime(2026, 12, 26, 14, 30, 5, 123456, tzinfo=timezone.utc)
            first = timestamped_clip_path(root, timestamp)
            first.touch()
            second = timestamped_clip_path(root, timestamp)

            self.assertEqual(first.relative_to(root).as_posix(),
                             "clips/2026-12-26/2026-12-26_14-30-05-123456.mp4")
            self.assertEqual(second.relative_to(root).as_posix(),
                             "clips/2026-12-26/2026-12-26_14-30-05-123456-1.mp4")


def make_fixture(path, ffmpeg, duration, bursts):
    # Each frame carries a binary frame counter in the top strip, outside the ROI.
    # The box moves to exercise an actual background model.
    fps, width, height = 8, 160, 96
    cmd = [ffmpeg, "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "gray",
           "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0", "-c:v", "libx264",
           "-g", "8", "-keyint_min", "8", "-sc_threshold", "0", "-bf", "0",
           "-pix_fmt", "yuv420p", str(path)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as proc:
        for index in range(duration * fps):
            t = index/fps
            frame = np.full((height, width), 48, dtype=np.uint8)
            for bit in range(12):
                if index & (1 << bit):
                    frame[:4, bit*5:bit*5+4] = 220
            for start, end, left in bursts:
                if start <= t < end:
                    x = left + index % 7
                    frame[40:57, x:x+17] = 220
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        if proc.wait() != 0:
            raise RuntimeError("Fixture encoder failed")


def frames(path, start=-1, end=float("inf")):
    with av.open(str(path)) as media:
        return [hashlib.sha256(f.to_ndarray(format="gray").tobytes()).digest()
                for f in media.decode(video=0) if start <= f.time < end]


class RecordingTests(unittest.TestCase):
    def run_fixture(self, seconds, bursts):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        video, output = root / "sample.mp4", root / "archive"
        ffmpeg = os.environ.get("FFMPEG", "ffmpeg")
        make_fixture(video, ffmpeg, seconds, bursts)
        record(str(video), output, (.5, .25, 1, 1), 35, ffmpeg)
        db = sqlite3.connect(output / "events.sqlite3")
        db.row_factory = sqlite3.Row
        try:
            rows = db.execute("SELECT * FROM events ORDER BY first_motion").fetchall()
        finally:
            db.close()
        for event in rows:
            relative_clip = Path(event["clip"])
            self.assertEqual(len(relative_clip.parts), 3)
            self.assertRegex(relative_clip.parts[1], r"^\d{4}-\d{2}-\d{2}$")
            self.assertRegex(relative_clip.name,
                             r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{6}(?:-\d+)?\.mp4$")
            self.assertEqual(relative_clip.parts[1], relative_clip.name[:10])
            self.assertEqual(frames(output/event["clip"]),
                             frames(video, event["actual_start"], event["actual_end"]))
        self.assertEqual(list((output / "buffer").iterdir()), [])
        return rows

    def test_roi_retrigger_and_overlapping_clips(self):
        rows = self.run_fixture(70, [(6, 8, 16), (20.375, 22, 96), (28.375, 30, 96),
                                     (50.375, 52, 96)])
        self.assertEqual(len(rows), 2)
        for row, onset in zip(rows, [20.375, 50.375]):
            self.assertAlmostEqual(row["first_motion"], onset)
            self.assertEqual(row["complete"], 1)
            self.assertLessEqual(row["actual_start"], row["first_motion"]-15)
            self.assertGreaterEqual(row["actual_end"], row["last_motion"]+15)
        self.assertGreater(rows[0]["last_motion"], 28.375)
        self.assertGreater(rows[0]["actual_end"], rows[1]["actual_start"])

    def test_partial_at_start_and_end(self):
        rows = self.run_fixture(10, [(4.375, 6, 96)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["complete"], 0)
        self.assertEqual((rows[0]["actual_start"], rows[0]["actual_end"]), (0, 10))

    def test_outside_only(self):
        self.assertEqual(self.run_fixture(12, [(5, 8, 16)]), [])


if __name__ == "__main__":
    unittest.main()
