import json
from shlex import quote
import shutil
import subprocess
import unittest

from support import CommandTest, ROOT


class StemReleaseGateTest(CommandTest):
    def test_legacy_config_cannot_enable_unqualified_stems(self):
        helper = self.stub("fixture-processor", 'touch processor-ran')
        self.stub("ssh", 'touch ssh-ran')
        config = self.home / ".config/trackrec/trackrec.conf"
        config.parent.mkdir(parents=True)
        (self.input / "fixture.flac").touch()
        for mode in ("local", "remote"):
            with self.subTest(mode=mode):
                config.write_text(f"TRACKREC_STEM_MODE={mode}\n"
                                  f"TRACKREC_STEM_CMD={quote(str(helper))}\n"
                                  "TRACKREC_STEM_REMOTE_HOST=fixture-host\n"
                                  f"TRACKREC_STEM_REMOTE_BASE={quote(str(self.scratch / 'remote'))}\n"
                                  "TRACKREC_ALLOW_UNQUALIFIED_STEMS=1\n")
                result = self.command(ROOT / "bin/trackrec", "stem", self.input)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("outside the qualified release scope", result.stderr)
                self.assertFalse((self.scratch / "processor-ran").exists())
                self.assertFalse((self.scratch / "ssh-ran").exists())
                self.assertFalse((self.input / "stems").exists())


@unittest.skipUnless(shutil.which("rsync"), "requires rsync")
class RemoteStemTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.remote = self.scratch / "remote jobs ' & #"
        self.log = self.scratch / "jobs.jsonl"
        self.env["STEM_TEST_JOBS"] = str(self.log)
        self.env["TRACKREC_ALLOW_UNQUALIFIED_STEMS"] = "1"
        self.command_path = self.scratch / "processor ' with spaces"
        self.command_path.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
source, target = Path(sys.argv[2]), Path(sys.argv[4])
with open(os.environ["STEM_TEST_JOBS"], "a") as log:
    print(json.dumps({"job": str(source.parent), "inputs": sorted(p.name for p in source.iterdir())}), file=log)
for path in source.iterdir():
    (target / (path.stem + ".stem.mp4")).write_bytes(b"valid test result")
''')
        self.command_path.chmod(0o755)
        self.stub("ssh", '''
if [[ "$1" == -- ]]; then shift; fi
[[ "$1" == fixture-host ]] || exit 8
shift
exec /bin/sh -c "$*"
''')
        self.config = self.home / ".config/trackrec/trackrec.conf"
        self.config.parent.mkdir(parents=True)
        self.config.write_text('TRACKREC_STEM_MODE=remote\nTRACKREC_STEM_REMOTE_HOST=fixture-host\n'
                               f'TRACKREC_STEM_REMOTE_BASE={quote(str(self.remote))}\n'
                               f'TRACKREC_STEM_CMD={quote(str(self.command_path))}\n')
        (self.input / "-song #1's.FLAC").touch()
        work = self.input / ".stem-work"
        work.mkdir()
        (work / "bass.flac").touch()
        self.output = self.input / "stems"
        self.output.mkdir()
        (self.output / "old archive.flac").write_bytes(b"previous archive")
        self.cli = [ROOT / "bin/trackrec", "stem", self.input]

    def test_concurrent_jobs_transfer_only_top_level_audio_and_preserve_unowned_jobs(self):
        foreign = self.remote / "job.EXISTING"
        foreign.mkdir(parents=True)
        jobs = []
        for _ in range(2):
            process = subprocess.Popen(self.cli, env=self.env, cwd=self.scratch,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True)
            self.addCleanup(self.reap, process)
            jobs.append(process)
        for job in jobs:
            output, _ = job.communicate(timeout=15)
            self.assertEqual(job.returncode, 0, output)
        logs = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len({entry["job"] for entry in logs}), 2)
        self.assertTrue(all(entry["inputs"] == ["-song #1's.FLAC"] for entry in logs))
        self.assertEqual(list(self.remote.iterdir()), [foreign])
        self.assertEqual((self.output / "-song #1's.stem.mp4").read_bytes(), b"valid test result")
        self.assertEqual((self.output / "old archive.flac").read_bytes(), b"previous archive")

    def test_conflicting_output_retains_job_for_inspection(self):
        output = self.output / "-song #1's.stem.mp4"
        output.write_bytes(b"other result")
        result = self.command(*self.cli)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(output.read_bytes(), b"other result")
        retained, = self.remote.iterdir()
        self.assertIn(str(retained), result.stderr)
        self.assertTrue((retained / "output" / output.name).is_file())
        self.assertFalse(list(self.output.glob(".trackrec-remote.*")))

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
        process.communicate()
