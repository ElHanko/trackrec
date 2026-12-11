import json
import subprocess

from support import CommandTest, ROOT


class ReleaseTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.changelog = self.scratch / "CHANGELOG.md"
        self.changelog.write_text("# Changelog\n\n## v1.3.1\n\n- Prior version\n")
        self.calls = self.scratch / "git-calls.jsonl"
        self.stub("gh", '''
if [[ "$1 $2" == 'release view' ]]; then exit 1; fi
[[ "$1 $2 $3 $4 $7" == 'release create --verify-tag v1.3.2 --notes-file' ]] || exit 10
cat -- "$8" > released-notes
''')
        git = self.bin / "git"
        git.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open("git-calls.jsonl", "a") as log:
    print(json.dumps(args), file=log)
committed = Path("committed").exists()
tagged = Path("tagged").exists()
if args[0] == "rev-parse":
    print("release" if committed else "prior")
elif args[0] == "branch":
    print("main")
elif args[0] == "show-ref":
    sys.exit(0 if tagged else 1)
elif args[0] == "log":
    print("chore(release): prepare v1.3.2" if committed else "fix: preserve a recording")
elif args[0] == "show":
    print("# Changelog\\n\\n## v1.3.1\\n\\n- Prior version")
elif args[0] == "describe":
    print("v1.3.1")
elif args[0] == "commit":
    Path("committed").touch()
    sys.exit(int(os.environ.get("FAIL_AFTER_COMMIT", "0")))
elif args[0] == "tag":
    Path("tagged").touch()
elif args[0] == "push":
    sys.exit(int(os.environ.get("FAIL_PUSH", "0")))
elif args[0] not in {"add", "check-ref-format", "diff"}:
    sys.exit(11)
''')
        git.chmod(0o755)

    def release(self):
        return subprocess.run([ROOT / "scripts/release.sh", "v1.3.2"], env=self.env, cwd=self.scratch,
                              input="y\n", capture_output=True, text=True, timeout=10)

    def test_release_resumes_after_commit_and_failed_push(self):
        self.env["FAIL_AFTER_COMMIT"] = "1"
        self.assertNotEqual(self.release().returncode, 0)
        self.assertTrue((self.scratch / "committed").exists())
        self.assertFalse((self.scratch / "tagged").exists())
        self.env.pop("FAIL_AFTER_COMMIT")
        self.env["FAIL_PUSH"] = "1"
        self.assertNotEqual(self.release().returncode, 0)
        self.assertTrue((self.scratch / "tagged").exists())
        self.assertFalse((self.scratch / "released-notes").exists())
        self.env.pop("FAIL_PUSH")

        result = self.release()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.changelog.read_text().count("## v1.3.2\n"), 1)
        self.assertIn("preserve a recording", (self.scratch / "released-notes").read_text())
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(call[0] == "commit" for call in calls), 1)
        self.assertEqual(sum(call[0] == "tag" for call in calls), 1)
        self.assertTrue(all(call[1] == "--atomic" for call in calls if call[0] == "push"))
