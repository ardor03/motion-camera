"""Start the Motion Camera web control panel from a repository checkout."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main():
    root = Path(__file__).resolve().parent
    if not shutil.which(os.environ.get("FFMPEG", "ffmpeg")):
        raise SystemExit("FFmpeg is required. On Ubuntu, run: sudo apt install ffmpeg")
    environment = root / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        print("Creating the Motion Camera Python environment…", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(environment)], check=True)

    requirements = root / "requirements-gpu.txt"
    fingerprint = hashlib.sha256((root / "requirements.txt").read_bytes() +
                                 b"\0" + requirements.read_bytes()).hexdigest()
    stamp = environment / ".motion-camera-requirements"
    if not stamp.is_file() or stamp.read_text().strip() != fingerprint:
        print("Installing Motion Camera dependencies…", flush=True)
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(requirements)], check=True)
        stamp.write_text(fingerprint + "\n")
    os.chdir(root)
    command = [str(python), "-u", "control.py", "--web", *sys.argv[1:]]
    if os.name == "nt":
        raise SystemExit(subprocess.call(command))
    os.execv(str(python), command)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
