"""Bounded backend diagnostics. Callers supply only credential-free fields."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading
import traceback

log = logging.getLogger("motion.diagnostics")
log.propagate = False
log.addHandler(logging.NullHandler())


def failure(operation, error):
    frames = traceback.extract_tb(error.__traceback__)[-6:]
    trace = " > ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)
    log.error("%s failed: %s at %s", operation, type(error).__name__, trace)


def file_handler(output, component):
    try:
        directory = Path(output).expanduser() / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(directory / f"{component}.log", maxBytes=1024**2,
                                      backupCount=2, encoding="utf-8")
    except OSError:
        logging.warning("Cannot write diagnostic log in recording folder")
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s pid=%(process)d %(message)s"))
    return handler


def worker_exit(output, code, stopping):
    handler = file_handler(output, "supervisor")
    if handler is None:
        return
    logger = logging.Logger("worker")
    logger.addHandler(handler)
    try:
        logger.info("Backend exited code=%d stop_requested=%s", code, stopping)
    finally:
        handler.close()


def start(output, component):
    handler = file_handler(output, component)
    if handler is None:
        return
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    log.info("Backend started")
    original = sys.excepthook
    def report(kind, error, tb):
        failure("Uncaught backend exception", error)
        original(kind, error, tb)
    sys.excepthook = report
    original_thread = threading.excepthook
    def report_thread(args):
        failure("Uncaught thread exception", args.exc_value)
        original_thread(args)
    threading.excepthook = report_thread
