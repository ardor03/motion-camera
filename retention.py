"""Automatic cleanup of completed motion clips."""
from datetime import datetime, timedelta
import logging
import re
import sqlite3
from pathlib import Path


log = logging.getLogger(__name__)
CLIP_NAME = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{6})(?:-\d+)?\.mp4$")
DATE_DIRECTORY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _local_time(value=None):
    value = value or datetime.now().astimezone()
    return value.astimezone() if value.tzinfo is None else value


def _event_target(root, relative):
    if not isinstance(relative, str):
        return None
    target = (root / relative).resolve()
    clips = (root / "clips").resolve()
    try:
        target.relative_to(clips)
    except ValueError:
        return None
    return target


def _reconcile_database(root, db):
    missing = []
    for (relative,) in db.execute("SELECT clip FROM events WHERE clip IS NOT NULL"):
        target = _event_target(root, relative)
        if target is None or not target.is_file():
            missing.append(relative)
    if missing:
        db.executemany("DELETE FROM events WHERE clip=?", ((relative,) for relative in missing))
    return len(missing)


def cleanup_old_clips(root, retention_days, now=None, db=None):
    """Delete completed clips older than *retention_days* and reconcile metadata.

    The timestamp in each generated clip filename is the recording/export time.
    A retention value of zero disables deletion, but still removes stale database
    rows for files that are already missing.
    """
    if type(retention_days) is not int or retention_days < 0:
        raise ValueError("Retention days must be a non-negative integer")
    root = Path(root).resolve()
    clips = root / "clips"
    clips_available = clips.is_dir() and not clips.is_symlink()
    current = _local_time(now)
    cutoff = current - timedelta(days=retention_days)
    deleted = 0

    if retention_days and clips_available:
        try:
            directories = list(clips.iterdir())
        except OSError as error:
            log.warning("Could not inspect clip directory %s: %s", clips, error)
            directories = []
        for directory in directories:
            if (directory.is_symlink() or not directory.is_dir() or
                    not DATE_DIRECTORY.fullmatch(directory.name)):
                continue
            try:
                paths = list(directory.iterdir())
            except OSError as error:
                log.warning("Could not inspect clip date directory %s: %s", directory, error)
                continue
            for path in paths:
                if path.is_symlink() or not path.is_file():
                    continue
                match = CLIP_NAME.fullmatch(path.name)
                if not match:
                    continue
                try:
                    timestamp = datetime.strptime(match.group("stamp"),
                                                  "%Y-%m-%d_%H-%M-%S-%f").replace(
                                                      tzinfo=current.tzinfo)
                except ValueError:
                    continue
                if timestamp >= cutoff:
                    continue
                try:
                    path.unlink()
                except OSError as error:
                    log.warning("Could not remove expired clip %s: %s", path, error)
                else:
                    deleted += 1

            try:
                directory.rmdir()
            except OSError:
                pass

    owns_db = db is None
    database = db
    database_path = root / "events.sqlite3"
    if database is None and database_path.exists():
        database = sqlite3.connect(database_path, timeout=15)
    stale = 0
    if database is not None:
        try:
            with database:
                stale = _reconcile_database(root, database)
        except sqlite3.Error as error:
            log.warning("Could not reconcile recording metadata: %s", error)
        finally:
            if owns_db:
                database.close()
        if deleted or stale:
            log.info("Recording retention cleanup: deleted_clips=%d removed_events=%d",
                     deleted, stale)
    elif deleted:
        log.info("Recording retention cleanup: deleted_clips=%d", deleted)
    return deleted
