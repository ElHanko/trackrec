"""Local session files and lifetime of TrackRec child processes."""

import ctypes
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile


STOP_TIMEOUT = 30


def state_directory():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "trackrec-run"


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path, data):
    fd, temp = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=True)
            file.write("\n")
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def open_session_lock():
    path = state_directory().with_name("trackrec-run.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "r+b")


def try_lock(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def process_identity(pid):
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        # The command name may contain spaces and parentheses.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] in ("Z", "X"):
            return None
        return {"pid": pid, "start_time": int(fields[19])}
    except (OSError, ValueError, IndexError):
        return None


def is_running(identity):
    return bool(identity and process_identity(identity.get("pid")) == identity)


def read_recording(session=None):
    session = session if session is not None else read_json(state_directory() / "session.json", {})
    recording = read_json(state_directory() / "recorder.status", {}) if session else {}
    if recording.get("SESSION_ID") != session.get("id"):
        recording = {}
    running = is_running(session.get("recorder"))
    encoder_running = is_running(recording.get("ENCODER"))
    phase = session.get("phase", "idle")
    if phase in ("starting", "running", "stopping") and not is_running(session.get("owner")):
        phase = "interrupted"
    if phase == "running" and not running:
        phase = "interrupted"
    if phase != "running":
        recording["STATE"] = phase
    elif recording.get("STATE") == "recording" and not encoder_running:
        recording["STATE"] = "finalizing"
    recording.setdefault("STATE", "idle" if running else phase)
    return recording, phase, running, encoder_running


def inherited_lock():
    value = os.environ.get("TRACKREC_LOCK_FD")
    return (int(value),) if value is not None else ()


def start_child(command, *, pass_fds=(), on_parent_exit=signal.SIGKILL, **options):
    return subprocess.Popen(
        [sys.executable, "-B", __file__, str(os.getpid()), str(int(on_parent_exit)), *command],
        pass_fds=pass_fds, **options,
    )


class ChildStillRunning(RuntimeError):
    pass


class CommandTimedOut(RuntimeError):
    pass


def checked_output(command, timeout, *, pass_fds=()):
    proc = start_child(
        command, pass_fds=pass_fds, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        try:
            proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            proc.stdout.close()
            proc.stderr.close()
            raise ChildStillRunning(f"{command[0]} did not exit after SIGKILL") from exc
        raise CommandTimedOut(f"{command[0]} timed out") from exc
    if proc.returncode:
        raise RuntimeError(f"{' '.join(command)}: {stderr.strip() or f'exit {proc.returncode}'}")
    return stdout, stderr


if __name__ == "__main__":
    # Install the Linux parent-death signal in a fresh interpreter, so the
    # Recorder can start children without Python code in preexec_fn.
    parent, sig = map(int, sys.argv[1:3])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, sig, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG)")
    if os.getppid() != parent:
        raise SystemExit(1)
    os.execvp(sys.argv[3], sys.argv[3:])
