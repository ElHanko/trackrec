import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


class CommandTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="trackrec-test-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.bin = self.scratch / "bin"
        self.input = self.scratch / "input"
        self.home = self.scratch / "home"
        for directory in (self.bin, self.input, self.home):
            directory.mkdir()
        self.env = {
            "HOME": str(self.home),
            "LC_ALL": "C",
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(self.scratch),
        }

    def command(self, *args, check=False, timeout=15):
        return subprocess.run(
            args, cwd=self.scratch, env=self.env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout, check=check,
        )

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def audio(self, path, rate=44100):
        self.command(
            FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            f"sine=frequency=440:sample_rate={rate}:duration=2",
            "-metadata", "title=TrackRec fixture", path, check=True,
        )
        return path

    def real_ffmpeg(self):
        return shlex.quote(FFMPEG)
