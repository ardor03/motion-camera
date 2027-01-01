from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from retention import cleanup_old_clips


class RetentionTests(unittest.TestCase):
    def test_deletes_expired_clips_and_reconciles_events(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clips = root / "clips"
            old_directory = clips / "2026-12-20"
            new_directory = clips / "2026-12-21"
            old_directory.mkdir(parents=True)
            new_directory.mkdir()
            old = old_directory / "2026-12-20_11-59-59-000000.mp4"
            boundary = old_directory / "2026-12-20_12-00-00-000000.mp4"
            new = new_directory / "2026-12-21_12-00-00-000000.mp4"
            malformed = old_directory / "manual.mp4"
            for path in (old, boundary, new, malformed):
                path.write_bytes(b"clip")

            database = sqlite3.connect(root / "events.sqlite3")
            database.execute("CREATE TABLE events (clip TEXT)")
            database.executemany("INSERT INTO events VALUES (?)", [
                ("clips/2026-12-20/2026-12-20_11-59-59-000000.mp4",),
                ("clips/2026-12-21/2026-12-21_12-00-00-000000.mp4",),
            ])
            database.commit()

            deleted = cleanup_old_clips(
                root, 7, datetime(2026, 12, 27, 12, tzinfo=timezone.utc), database)
            database.close()

            self.assertEqual(deleted, 1)
            self.assertFalse(old.exists())
            self.assertTrue(boundary.exists())
            self.assertTrue(new.exists())
            self.assertTrue(malformed.exists())
            with sqlite3.connect(root / "events.sqlite3") as check:
                self.assertEqual(check.execute("SELECT clip FROM events").fetchall(), [
                    ("clips/2026-12-21/2026-12-21_12-00-00-000000.mp4",)])

    def test_zero_disables_deletion_but_removes_missing_event_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "clips" / "2020-01-01" / "2020-01-01_00-00-00-000000.mp4"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"clip")
            database = sqlite3.connect(root / "events.sqlite3")
            database.execute("CREATE TABLE events (clip TEXT)")
            database.execute("INSERT INTO events VALUES (?)", ("clips/missing.mp4",))
            database.commit()

            self.assertEqual(cleanup_old_clips(root, 0, db=database), 0)
            database.close()
            self.assertTrue(path.exists())
            with sqlite3.connect(root / "events.sqlite3") as check:
                self.assertEqual(check.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_does_not_touch_temporary_buffers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("buffer", "phone-buffer"):
                path = root / name / "session" / "old.mp4"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"temporary")

            cleanup_old_clips(root, 1, datetime(2026, 12, 27, tzinfo=timezone.utc))

            self.assertTrue((root / "buffer" / "session" / "old.mp4").exists())
            self.assertTrue((root / "phone-buffer" / "session" / "old.mp4").exists())


if __name__ == "__main__":
    unittest.main()
