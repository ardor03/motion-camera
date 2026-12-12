"""Identify disposable buffer directories after an interrupted recorder."""
import json
import logging
import os
import re
import shutil


STATE_FILE = ".capture-state.json"


class CaptureState:
    def __init__(self, directory):
        self.path = directory / STATE_FILE
        self.state = dict(recorder=os.getpid(), encoder=None, preserve=False)
        self.write()

    def write(self):
        pending = self.path.with_suffix(".tmp")
        pending.write_text(json.dumps(self.state), encoding="utf-8")
        pending.replace(self.path)

    def started(self, pid):
        self.state["encoder"] = pid
        self.write()

    def preserve(self, active):
        if self.state["preserve"] != active:
            self.state["preserve"] = active
            self.write()


def is_running(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER means PID gone.
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def cleanup_abandoned_buffers(buffer):
    if not buffer.is_dir() or buffer.resolve() != buffer:
        return
    for directory in buffer.iterdir():
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            continue
        try:
            if not directory.is_dir() or directory.resolve() != directory:
                continue
            state = json.loads((directory / STATE_FILE).read_text(encoding="utf-8"))
            recorder, encoder, preserve = state["recorder"], state["encoder"], state["preserve"]
            pids = [recorder] if encoder is None else [recorder, encoder]
            if preserve is not False or any(type(pid) is not int or not 0 < pid < 2 ** 31 for pid in pids):
                continue
            if any(is_running(pid) for pid in pids):
                continue
            shutil.rmtree(directory)
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            continue
        except OSError:
            logging.warning("Could not remove abandoned buffer %s.", directory.name)
