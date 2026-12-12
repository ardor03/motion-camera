from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from capture_state import STATE_FILE, cleanup_abandoned_buffers, is_running
from events import EventClock
from receiver import Receiver
from recorder import Archive, Detector, record
from test_recorder import frames, make_fixture


def continuous_observations(_detector, segment):
    for index in range(round(segment.start * 8), round(segment.end * 8)):
        t = index / 8
        yield t, 20 <= t < 155


class LongEventTests(unittest.TestCase):
    def test_candidate_preserves_preroll_until_confirmed(self):
        clock = EventClock()
        self.assertEqual(clock.history_cutoff(30), 14)
        self.assertIsNone(clock.observe(25, True))
        self.assertEqual(clock.history_cutoff(30), 10)
        self.assertIsNone(clock.observe(30, True))
        self.assertEqual(clock.active.first, 25)
        self.assertEqual(clock.history_cutoff(30), 10)

    def test_quiet_after_boundary_does_not_repeat_event(self):
        clock = EventClock()
        for second in range(63):
            self.assertIsNone(clock.observe(second, second >= 2))
        finished = None
        for second in range(63, 79):
            result = clock.observe(second, False)
            if result:
                self.assertIsNone(finished)
                finished = result
        self.assertEqual((finished.first, finished.last), (2, 62))
        self.assertIsNone(clock.active)

    def test_abandoned_cleanup_keeps_current_capture_and_recoverable_footage(self):
        self.assertTrue(is_running(os.getpid()))
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            child.wait()
            ended_pid = child.pid
        self.assertFalse(is_running(ended_pid))
        with tempfile.TemporaryDirectory() as directory:
            buffer = Path(directory).resolve()
            stale, active, encoder_alive, recoverable, legacy = [
                buffer / uuid.uuid4().hex for _ in range(5)]
            for session in (stale, active, encoder_alive, recoverable, legacy):
                session.mkdir()
                (session / "seg-000000000.mp4").write_bytes(b"video")
            for session, state in [
                (stale, dict(recorder=ended_pid, encoder=ended_pid, preserve=False)),
                (active, dict(recorder=os.getpid(), encoder=None, preserve=False)),
                (encoder_alive, dict(recorder=ended_pid, encoder=os.getpid(), preserve=False)),
                (recoverable, dict(recorder=ended_pid, encoder=ended_pid, preserve=True)),
            ]:
                (session / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
            cleanup_abandoned_buffers(buffer)
            self.assertEqual(set(buffer.iterdir()), {active, encoder_alive, recoverable, legacy})

    def test_file_motion_splits_and_releases_history(self):
        ffmpeg = os.environ.get("FFMPEG", "ffmpeg")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "recording.mp4", root / "archive"
            make_fixture(source, ffmpeg, duration=175, bursts=[])
            retained_seconds = []
            expire = Archive.expire

            def measure_and_expire(archive, newest, clock):
                expire(archive, newest, clock)
                retained_seconds.append(sum(s.end - s.start for s in archive.segments))

            with patch.object(Detector, "observations", continuous_observations):
                with patch.object(Archive, "expire", measure_and_expire):
                    record(source, output, (0, 0, 1, 1), 45, ffmpeg, "cpu")
            self.assertLessEqual(max(retained_seconds), 90)
            self.assertLessEqual(max(retained_seconds[:20]), 16)
            with closing(sqlite3.connect(output / "events.sqlite3")) as db:
                rows = db.execute("SELECT first_motion, actual_start, actual_end, complete, clip "
                                  "FROM events ORDER BY rowid").fetchall()
            self.assertEqual([row[:4] for row in rows],
                             [(20, 5, 95, 1), (80, 65, 155, 1), (140, 125, 170, 1)])
            for _, start, end, _, clip in rows:
                self.assertEqual(frames(output / clip), frames(source, start, end))
            self.assertEqual(list((output / "buffer").iterdir()), [])

    def test_phone_retries_split_export_and_recovers_next_part(self):
        ffmpeg = os.environ.get("FFMPEG", "ffmpeg")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "recording.mp4", root / "archive"
            make_fixture(source, ffmpeg, duration=106, bursts=[])
            pieces = root / "pieces"
            pieces.mkdir()
            subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(source),
                            "-c", "copy", "-f", "segment", "-segment_time", "1",
                            "-reset_timestamps", "1", str(pieces / "%03d.mp4")], check=True)
            receiver = Receiver(output, ffmpeg, processor="cpu")
            export_ids = []
            save = Archive.save

            def fail_first_export(archive, event, clip_id=None):
                export_ids.append(clip_id)
                if len(export_ids) == 1:
                    raise OSError("Temporary archive write failure")
                return save(archive, event, clip_id)

            with patch.object(Detector, "observations", continuous_observations):
                with patch.object(Archive, "save", fail_first_export):
                    for index, path in enumerate(sorted(pieces.glob("*.mp4"))):
                        args = ("camera", index, index * 1_000_000, (index + 1) * 1_000_000,
                                (0., 0., 1., 1.), path.read_bytes(), False)
                        if index == 95:
                            with self.assertRaisesRegex(OSError, "Temporary archive write failure"):
                                receiver.receive(*args)
                        receiver.receive(*args)
            self.assertEqual(len(export_ids), 2)
            self.assertIsNotNone(export_ids[0])
            self.assertEqual(export_ids[0], export_ids[1])
            self.assertEqual(len(set(s.path for s in receiver.stream.archive.segments)),
                             len(receiver.stream.archive.segments))
            self.assertLessEqual(len(list(receiver.stream.path.glob("s-*.mp4"))), 42)
            # Simulate exit without finalization after the continuation was acknowledged.
            receiver.stream.db.close()
            receiver.stream = None
            recovered = Receiver(output, ffmpeg, processor="cpu")
            recovered.stop()
            with closing(sqlite3.connect(output / "events.sqlite3")) as db:
                rows = db.execute("SELECT first_motion, actual_start, actual_end, complete, clip "
                                  "FROM events ORDER BY rowid").fetchall()
            self.assertEqual([row[:4] for row in rows], [(20, 5, 95, 1), (80, 65, 106, 0)])
            for _, start, end, _, clip in rows:
                self.assertEqual(frames(output / clip), frames(source, start, end))
            self.assertEqual(list((output / "phone-buffer").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
