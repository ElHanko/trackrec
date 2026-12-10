#!/usr/bin/env python3
"""Own one recording session, its routing, and the Recorder child."""

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

from trackrec_runtime import (
    ChildStillRunning, CommandTimedOut, STOP_TIMEOUT, checked_output, is_running, open_session_lock,
    process_identity, read_json, read_recording, start_child, state_directory,
    try_lock, write_json,
)


SCRIPT_DIR = Path(__file__).resolve().parent
ACTIVE_PHASES = {"starting", "running", "stopping"}
RECORDING_FIELDS = (
    "state", "artist", "title", "file", "started_at", "spotify_url",
    "last_result", "last_duration", "last_file", "last_spotify_url",
    "autoskip", "autoskip_delay", "autoskip_pending", "encoder_state", "encoder_exit_code",
)


def stream_identity(stream):
    properties = stream.get("properties", {})
    return [stream.get("client"), properties.get("object.serial"),
            properties.get("application.process.id")]


def original_volume(stream):
    volume = stream.get("volume", {})
    channels = [name.strip() for name in stream.get("channel_map", "").split(",")]
    values = [volume.get(name, {}).get("value") for name in channels]
    return values if all(isinstance(value, int) for value in values) else []


class Routing:
    def __init__(self, path, session, lock_fd=None):
        self.path = path
        self.session = session
        self.lock_fd = lock_fd
        self.deadline = None

    def save(self):
        write_json(self.path, self.session)

    def pactl(self, *args, structured=False):
        timeout = 2 if self.deadline is None else min(2, self.deadline - time.monotonic())
        if timeout <= 0:
            raise RuntimeError("Routing cleanup timed out")
        command = ["pactl", *(["-f", "json"] if structured else []), *map(str, args)]
        stdout, _ = checked_output(
            command, timeout, pass_fds=(self.lock_fd,) if self.lock_fd is not None else (),
        )
        return json.loads(stdout) if structured else stdout.strip()

    def list(self, kind):
        return self.pactl("list", kind, structured=True)

    def load_module(self, name, *args):
        # Record intent before the request. The token also identifies a module
        # if pactl exits before returning the module index.
        self.session["modules"].append(name)
        self.save()
        self.pactl("load-module", name, *args)

    @property
    def module_tag(self):
        return f"trackrec.session={self.session['id']}"

    def prepare(self, listen):
        if not any(sink["name"] == "rec" for sink in self.list("sinks")):
            self.load_module("module-null-sink", "sink_name=rec",
                             f'sink_properties="device.description=REC {self.module_tag}"')
        if not listen:
            return
        modules = self.list("modules")
        if any(is_monitor(module) for module in modules):
            return
        sink = self.pactl("get-default-sink")
        if not sink or sink == "rec":
            raise RuntimeError("Monitoring requires an output sink other than rec")
        self.load_module("module-loopback", "source=rec.monitor", f"sink={sink}",
                         "latency_msec=10", f"sink_input_properties={self.module_tag}")

    def matching_streams(self, pattern, force_volume, stopping):
        streams = self.list("sink-inputs")
        rec = next((sink["index"] for sink in self.list("sinks") if sink["name"] == "rec"), None)
        if rec is None:
            raise RuntimeError("Recording sink rec disappeared")
        for stream in streams:
            if stopping():
                return
            properties = stream.get("properties", {})
            text = "\n".join(properties.get(key, "") for key in
                             ("application.name", "application.process.binary", "media.name"))
            if stream["sink"] == rec or pattern not in text.casefold():
                continue
            identity = stream_identity(stream)
            sid = stream["index"]
            if any(row["id"] == sid and row["identity"] == identity for row in self.session["routes"]):
                continue
            volume = original_volume(stream) if force_volume else []
            self.session["routes"].append({
                "id": sid, "identity": identity, "orig_sink": stream["sink"], "volume": volume,
            })
            self.save()
            try:
                self.pactl("move-sink-input", sid, "rec")
                if volume and not stopping():
                    self.pactl("set-sink-input-volume", sid, "100%")
            except (ChildStillRunning, CommandTimedOut):
                raise
            except RuntimeError:
                if any(row["index"] == sid and stream_identity(row) == identity
                       for row in self.list("sink-inputs")):
                    raise

    def restore(self):
        deadline = time.monotonic() + 10
        self.deadline = min(self.deadline, deadline) if self.deadline is not None else deadline
        if self.session["routes"]:
            streams = {stream["index"]: stream for stream in self.list("sink-inputs")}
            sinks = {sink["index"]: sink["name"] for sink in self.list("sinks")}
            for record in self.session["routes"][:]:
                stream = streams.get(record["id"])
                if stream is not None and (
                    (record["identity"] is not None and stream_identity(stream) == record["identity"])
                    or (record["identity"] is None and sinks.get(stream["sink"]) == "rec")
                ):
                    try:
                        self.restore_stream(record, stream, sinks)
                    except (ChildStillRunning, CommandTimedOut):
                        raise
                    except RuntimeError:
                        # A move can fail because the stream went away during cleanup.
                        if any(row["index"] == record["id"] and
                               stream_identity(row) == stream_identity(stream)
                               for row in self.list("sink-inputs")):
                            raise
                self.session["routes"].remove(record)
                self.save()
        for name in reversed(self.session["modules"][:]):
            for module in self.list("modules"):
                if module["name"] == name and self.module_tag in (module.get("argument") or ""):
                    # Preserve a session-created sink if somebody else is now using it.
                    if name == "module-null-sink":
                        rec = next((sink["index"] for sink in self.list("sinks")
                                    if sink["name"] == "rec"), None)
                        if any(stream["sink"] == rec for stream in self.list("sink-inputs")):
                            raise RuntimeError("Recording sink rec is still in use")
                    self.pactl("unload-module", module["index"])
            self.session["modules"].remove(name)
            self.save()

    def restore_stream(self, record, stream, sinks):
        sid = record["id"]
        target = record["orig_sink"]
        if target not in sinks:
            default = self.pactl("get-default-sink")
            target = next((idx for idx, name in sinks.items() if name == default and name != "rec"), None)
        if target is None:
            raise RuntimeError(f"No valid output sink for stream #{sid}")
        if target != stream["sink"]:
            self.pactl("move-sink-input", sid, target)
        if record["volume"] and record["volume"] != original_volume(stream):
            self.pactl("set-sink-input-volume", sid, *record["volume"])
        restored = next((row for row in self.list("sink-inputs") if row["index"] == sid
                         and stream_identity(row) == stream_identity(stream)), None)
        if restored is not None and (restored["sink"] != target or
                                     record["volume"] and original_volume(restored) != record["volume"]):
            raise RuntimeError(f"Unable to confirm restoration of stream #{sid}")


def is_monitor(module):
    return module["name"] == "module-loopback" and bool(re.search(
        r'(?:^|\s)source="?rec\.monitor"?(?:\s|$)', module.get("argument") or "",
    ))


def new_session():
    return {"id": uuid.uuid4().hex, "owner": process_identity(os.getpid()),
            "recorder": None, "phase": "starting", "routes": [], "modules": []}


def session_path():
    return state_directory() / "session.json"


def stop_request(session):
    return state_directory() / f"stop.{uuid.UUID(hex=session['id']).hex}"


def legacy_state(session):
    path = state_directory() / "recorder.pid"
    if path.exists():
        try:
            pid = int(path.read_text().strip())
            command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if any(Path(os.fsdecode(arg)).name == "trackrec-recorder.py" for arg in command[1:]):
                raise RuntimeError("A legacy TrackRec recorder is running. Stop it from its original session.")
        except (FileNotFoundError, ProcessLookupError, ValueError):
            pass
    path = state_directory() / "moved-streams.tsv"
    if path.exists():
        for line in path.read_text().splitlines():
            fields = line.split("\t")
            if len(fields) not in (2, 3):
                raise RuntimeError("Invalid legacy routing table")
            sid, sink = map(int, fields[:2])
            if any(record["id"] == sid for record in session["routes"]):
                continue
            session["routes"].append({"id": sid, "orig_sink": sink, "identity": None,
                                      "volume": list(map(int, fields[2].split())) if len(fields) == 3 else []})


def recover(lock, session, deadline=None):
    directory = state_directory()
    session = session or {**new_session(), "phase": "idle"}
    # A running child inherits the lock. Recovery can therefore only act once
    # every such child, including an in-flight pactl call, has released it.
    legacy_state(session)
    needs_cleanup = (session["routes"] or session["modules"] or
                     session["phase"] in ACTIVE_PHASES | {"cleanup_failed"})
    if needs_cleanup:
        directory.mkdir(mode=0o700, exist_ok=True)
        routing = Routing(session_path(), session, lock.fileno())
        routing.deadline = deadline
        # Move the legacy journal into the atomic session file before changing
        # any routes. Retries must not recreate entries already restored.
        routing.save()
    for name in ("moved-streams.tsv", "seen-streams.txt", "recorder.pid"):
        (directory / name).unlink(missing_ok=True)
    if needs_cleanup:
        finish(routing)
    return session


def finish(routing, error="", *, blocked=False):
    session = routing.session
    cleanup_error = ""
    try:
        if blocked:
            raise RuntimeError("Session cleanup is pending. Run 'trackrec stop' again.")
        routing.restore()
    except (OSError, RuntimeError, ValueError) as exc:
        cleanup_error = str(exc)
    session["phase"] = "cleanup_failed" if cleanup_error else "failed" if error else "stopped"
    session["error"] = "; ".join(filter(None, (error, cleanup_error)))
    routing.save()
    stop_request(session).unlink(missing_ok=True)
    if cleanup_error:
        raise RuntimeError(cleanup_error)


def child_exited(proc):
    # Keep the child unreaped until its process group has been dealt with. Its
    # PID cannot be reused as a foreign group ID while it is still our child.
    return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def stop_recorder(proc):
    if not child_exited(proc):
        try:
            os.kill(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 11
        while not child_exited(proc) and time.monotonic() < deadline:
            time.sleep(0.05)
    forced = not child_exited(proc)
    if forced:
        print("Recorder did not stop in time. Terminating its process group.", file=sys.stderr)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        return proc.wait(timeout=2)
    except subprocess.TimeoutExpired as exc:
        raise ChildStillRunning("Recorder process group did not exit") from exc


def run(args):
    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    with open_session_lock() as lock:
        if not try_lock(lock):
            raise RuntimeError("A TrackRec session is already running. Use 'trackrec stop' first.")
        previous = read_json(session_path())
        recover(lock, previous)
        state_directory().mkdir(mode=0o700, exist_ok=True)
        session = new_session()
        routing = Routing(session_path(), session, lock.fileno())
        routing.save()
        (state_directory() / "recorder.status").unlink(missing_ok=True)
        marker = stop_request(session)
        proc = None
        code = 0
        error = ""
        blocked = False

        def stop_pending():
            return stopping or marker.exists()

        try:
            if not stop_pending():
                routing.prepare(args.listen)
            if not stop_pending():
                routing.matching_streams(args.pattern.casefold(), args.force_volume, stop_pending)
            if not stop_pending():
                command = [sys.executable, "-B", str(SCRIPT_DIR / "trackrec-recorder.py"), *args.recorder]
                proc = start_child(
                    command, start_new_session=True, pass_fds=(lock.fileno(),),
                    on_parent_exit=signal.SIGTERM,
                    env={**os.environ, "TRACKREC_LOCK_FD": str(lock.fileno()),
                         "TRACKREC_SESSION_ID": session["id"], "PYTHONUNBUFFERED": "1"},
                )
                session.update(phase="running", recorder=process_identity(proc.pid))
                routing.save()
                next_follow = time.monotonic() + args.interval
                while not stop_pending() and not child_exited(proc):
                    now = time.monotonic()
                    if args.follow and now >= next_follow:
                        routing.matching_streams(args.pattern.casefold(), args.force_volume, stop_pending)
                        next_follow = time.monotonic() + args.interval
                    time.sleep(0.05)
        except (OSError, RuntimeError, ValueError) as exc:
            error = str(exc)
            # A timed-out server request may have been accepted by PipeWire
            # without a reply. Keep the journal for a fresh recovery attempt.
            blocked = isinstance(exc, (ChildStillRunning, CommandTimedOut))
        finally:
            # Following is performed inline. At this point no further stream
            # moves can start, and the last pactl child has been waited for.
            session["phase"] = "stopping"
            try:
                routing.save()
            finally:
                if proc is not None:
                    try:
                        code = stop_recorder(proc)
                    except ChildStillRunning as exc:
                        error = str(exc)
                        blocked = True
            if code and not error:
                error = f"Recorder exited with code {code}"
            finish(routing, error, blocked=blocked)
        if error:
            raise RuntimeError(error)
    return 0


def stop():
    target = None
    deadline = time.monotonic() + STOP_TIMEOUT
    with open_session_lock() as lock:
        while True:
            if try_lock(lock):
                session = read_json(session_path())
                if target and session and session["id"] == target:
                    if session["phase"] in ("failed", "cleanup_failed"):
                        raise RuntimeError(session["error"])
                    if session["phase"] == "stopped":
                        print("trackrec stop: done")
                        return 0
                recover(lock, session, deadline)
                print("trackrec stop: done")
                return 0
            session = read_json(session_path())
            if target and session and session["id"] != target:
                print("trackrec stop: requested session ended")
                return 0
            # A new owner can still be restoring an interrupted session while
            # holding the lock. Wait for its own session before requesting stop.
            if (not target and session and session["phase"] in ACTIVE_PHASES
                    and is_running(session.get("owner"))):
                target = session["id"]
                stop_request(session).touch(exist_ok=True)
            if time.monotonic() >= deadline:
                raise RuntimeError("Stop timed out. The session or its cleanup is still active.")
            time.sleep(0.05)


def snapshot():
    path = state_directory()
    session = read_json(session_path(), {})
    recording, phase, running, encoder_running = read_recording(session)
    audio = Routing(session_path(), {})
    info, sinks, sources, modules, streams = {}, [], [], [], []
    audio_error = ""
    try:
        info = audio.pactl("info", structured=True)
        sinks, sources, modules, streams = (audio.list(kind) for kind in
                                           ("sinks", "sources", "modules", "sink-inputs"))
    except (OSError, RuntimeError, ValueError) as exc:
        audio_error = str(exc)
    rec = next((sink["index"] for sink in sinks if sink["name"] == "rec"), None)
    monitor = next((module["index"] for module in modules if is_monitor(module)), None)
    routed = []
    for stream in streams:
        if stream["sink"] == rec:
            p = stream.get("properties", {})
            routed.append({"id": stream["index"], "app": p.get("application.name", ""),
                           "bin": p.get("application.process.binary", ""), "media": p.get("media.name", "")})
    routes = session.get("routes", [])
    return {
        "server": info.get("server_name", "unknown"), "default_sink": info.get("default_sink_name", ""),
        "default_source": info.get("default_source_name", ""), "rec_present": int(rec is not None),
        "rec_monitor_present": int(any(source["name"] == "rec.monitor" for source in sources)),
        "loopback_on": int(monitor is not None), "loopback_module_id": "" if monitor is None else str(monitor),
        "recorder_running": int(running), "encoder_running": int(encoder_running),
        "recorder_processes": [f"{session['recorder']['pid']} trackrec-recorder.py"] if running else [],
        "rec_sink_id": "" if rec is None else str(rec), "streams_routed_to_rec": routed,
        "rec_run_state_present": int(phase not in ("idle", "stopped", "failed")),
        "moved_streams_map_present": int(bool(routes)),
        "moved_streams": [{key: row[key] for key in ("id", "orig_sink")} for row in routes],
        "session_phase": phase, "session_error": session.get("error", ""), "audio_error": audio_error,
        "recorder_state": {key: recording.get(key.upper(), "") for key in RECORDING_FIELDS},
    }


def status(args):
    while True:
        data = snapshot()
        if args.json:
            print(json.dumps(data), flush=True)
        else:
            if args.watch is not None and sys.stdout.isatty():
                print("\033[H\033[J", end="")
            print(f"Session       : {data['session_phase']}")
            print(f"Recorder      : {'running' if data['recorder_running'] else 'not running'}")
            print(f"Encoder       : {'running' if data['encoder_running'] else 'not running'}")
            print(f"rec sink      : {'present' if data['rec_present'] else 'missing'}")
            print(f"rec.monitor   : {'present' if data['rec_monitor_present'] else 'missing'}")
            print(f"Loopback      : {'on' if data['loopback_on'] else 'off'}")
            started_at = str(data["recorder_state"]["started_at"])
            if data["recorder_state"]["state"] == "recording" and started_at.isdecimal():
                elapsed = max(0, int(time.time()) - int(started_at))
                print(f"Elapsed       : {elapsed // 60:02d}:{elapsed % 60:02d}")
            if args.watch is None:
                print(f"Server        : {data['server']}")
                print(f"Default sink  : {data['default_sink']}")
                print(f"Default source: {data['default_source']}")
                for stream in data["streams_routed_to_rec"]:
                    print(f"Routed stream : #{stream['id']}  {stream['app']}  {stream['media']}")
            for key, value in data["recorder_state"].items():
                if value:
                    print(f"  {key.upper()}={value}")
            for key in ("session_error", "audio_error"):
                if data[key]:
                    print(f"Error: {data[key]}")
            sys.stdout.flush()
        if args.watch is None:
            return 0
        time.sleep(args.watch)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    record = sub.add_parser("run")
    record.add_argument("--pattern", required=True)
    record.add_argument("--listen", type=int, choices=(0, 1), required=True)
    record.add_argument("--follow", type=int, choices=(0, 1), required=True)
    record.add_argument("--force-volume", type=int, choices=(0, 1), required=True)
    record.add_argument("--interval", type=float, required=True)
    record.add_argument("recorder", nargs=argparse.REMAINDER)
    sub.add_parser("stop")
    view = sub.add_parser("status")
    view.add_argument("--json", action="store_true")
    view.add_argument("--watch", nargs="?", const=1, type=int, metavar="SECONDS")
    args = parser.parse_args()
    try:
        if args.command == "run":
            if not 0 < args.interval < float("inf"):
                parser.error("follow interval must be a positive, finite number")
            if args.recorder[:1] == ["--"]:
                args.recorder.pop(0)
            return run(args)
        if args.command == "stop":
            return stop()
        if args.watch is not None and args.watch <= 0:
            parser.error("watch interval must be positive")
        return status(args)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"trackrec {args.command}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
