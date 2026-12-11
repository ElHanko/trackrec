import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest

from support import CommandTest, FFMPEG, FFPROBE, ROOT


PACTL = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import time

path = Path(os.environ["AUDIO_FIXTURE"])
state = json.loads(path.read_text())
args = sys.argv[1:]
structured = args[:2] == ["-f", "json"]
if structured:
    args = args[2:]
if args == ["info"]:
    print(json.dumps({"server_name": "Fixture", "default_sink_name": "speakers"}))
elif args == ["get-default-sink"]:
    print("speakers")
elif args == ["list", "short", "modules"]:
    for module in state["modules"]:
        print(f'{module["index"]}\t{module["name"]}\t{module["argument"]}\t')
elif args == ["list", "short", "sinks"]:
    for sink in state["sinks"]:
        print(f'{sink["index"]}\t{sink["name"]}')
elif args == ["list", "short", "sink-inputs"]:
    for stream in state["sink-inputs"]:
        print(f'{stream["index"]}\t{stream["sink"]}')
elif args == ["list", "modules"]:
    print(json.dumps([{k: v for k, v in module.items() if k != "index"}
                      for module in state["modules"]]))
elif args == ["list", "sink-inputs"] and not structured:
    for stream in state["sink-inputs"]:
        print(f'Sink Input #{stream["index"]}')
        print(f'\tapplication.name = "{stream["properties"]["application.name"]}"')
        print()
elif args[0] == "list":
    print(json.dumps(state[args[1]]))
else:
    if args[0] == "load-module":
        name, *options = args[1:]
        number = 60 + len(state["modules"])
        state["modules"].append({"name": name, "index": number, "argument": " ".join(options)})
        if name == "module-null-sink":
            state["sinks"].append({"name": "rec", "index": 9})
            state["sources"].append({"name": "rec.monitor", "index": 9})
        print(number)
    elif args[0] == "unload-module":
        module = next(row for row in state["modules"] if row["index"] == int(args[1]))
        if module["name"] == "module-null-sink" and path.with_name("fail-unload-sink").exists():
            raise SystemExit(7)
        state["modules"].remove(module)
        if module["name"] == "module-null-sink":
            state["sinks"] = [s for s in state["sinks"] if s["name"] != "rec"]
            state["sources"] = [s for s in state["sources"] if s["name"] != "rec.monitor"]
    else:
        stream = next(s for s in state["sink-inputs"] if s["index"] == int(args[1]))
        if args[0] == "move-sink-input":
            operation = "move" if args[2] == "rec" else "restore"
            if path.with_name(f"hold-{operation}").exists():
                path.with_name(f"{operation}-started").touch()
                deadline = time.monotonic() + 1.8
                while not path.with_name(f"release-{operation}").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            if args[2] == "rec" and path.with_name("timeout-move").exists():
                time.sleep(60)
            if args[2] != "rec" and path.with_name("fail-restore").exists():
                raise SystemExit(7)
            stream["sink"] = 9 if args[2] == "rec" else 1
        elif args[0] == "set-sink-input-volume":
            if args[2] == "100%" and path.with_name("fail-start-volume").exists():
                raise SystemExit(7)
            if args[2] != "100%" and path.with_name("fail-volume").exists():
                raise SystemExit(7)
            levels = [65536, 65536] if args[2:] == ["100%"] else list(map(int, args[2:]))
            stream["volume"] = dict(zip(("front-left", "front-right"),
                                        ({"value": level} for level in levels)))
        else:
            raise SystemExit(7)
    temp = path.with_suffix(f".{os.getpid()}")
    temp.write_text(json.dumps(state))
    temp.replace(path)
    with path.with_name("pactl.log").open("a") as log:
        print(" ".join(args), file=log)
"""

DBUS = r"""
import json
import os
from pathlib import Path
import time

fixture = Path(os.environ["AUDIO_PLAYERS"])
matches = []
handled = 0

class DBusException(RuntimeError):
    def get_dbus_name(self):
        return str(self)

class Match:
    def __init__(self, callback, options):
        self.callback = callback
        self.options = options

    def remove(self):
        matches.remove(self)

def dispatch():
    global handled
    for event in json.loads(fixture.read_text())["events"][handled:]:
        for match in matches[:]:
            options = match.options
            sender = event["sender"]
            if options["signal_name"] != event["signal"]:
                continue
            if "arg0" in options and options["arg0"] != event["args"][0]:
                continue
            if options.get("bus_name") != sender and not event.get("late"):
                continue
            keywords = {options["sender_keyword"]: sender} if "sender_keyword" in options else {}
            match.callback(*event["args"], **keywords)
        handled += 1
        fixture.with_name("events-handled").write_text(str(handled))

class SessionBus:
    def call_blocking(self, bus_name, path, interface, method, signature, args, **kwargs):
        if os.environ.get("AUDIO_PLAYER") == "hanging":
            Path(os.environ["AUDIO_FIXTURE"]).with_name("player-wait").touch()
            time.sleep(60)
        entries = json.loads(fixture.read_text())["players"]
        if method == "GetNameOwner" and args[0] in entries:
            return entries[args[0]]["owner"]
        if method == "GetConnectionUnixProcessID":
            for entry in entries.values():
                if entry["owner"] == args[0]:
                    return entry["pid"]
        raise DBusException("org.freedesktop.DBus.Error.NameHasNoOwner")

    def get_object(self, owner, path, **kwargs):
        return Proxy(owner)

    def add_signal_receiver(self, *args, **kwargs):
        match = Match(args[0], kwargs)
        matches.append(match)
        return match

class Proxy:
    def __init__(self, owner):
        self.owner = owner

    def Get(self, interface, key, **kwargs):
        return self.GetAll(interface)[key]

    def GetAll(self, interface, **kwargs):
        entries = json.loads(fixture.read_text())["players"]
        for entry in entries.values():
            if entry["owner"] == self.owner:
                return {"PlaybackStatus": os.environ.get("AUDIO_PLAYBACK", "Playing"),
                        "Position": 0, "Rate": 1.0, **entry["properties"]}
        raise DBusException("org.freedesktop.DBus.Error.NameHasNoOwner")

    def Next(self, **kwargs):
        with fixture.with_name("next-calls").open("a") as log:
            print(self.owner, file=log)

def Interface(obj, interface):
    return obj
"""

GLIB = """
import dbus
from itertools import count
import time

callbacks = {}
ids = count(1)

def add(delay, fn, *args):
    source = next(ids)
    callbacks[source] = (time.monotonic() + delay, delay, fn, args)
    return source

class MainLoop:
    def run(self):
        self.running = True
        while self.running:
            dbus.dispatch()
            for source, (due, delay, fn, args) in list(callbacks.items()):
                if source in callbacks and time.monotonic() >= due:
                    if fn(*args):
                        callbacks[source] = (time.monotonic() + delay, delay, fn, args)
                    else:
                        callbacks.pop(source, None)
            time.sleep(0.01)
    def quit(self):
        self.running = False

class GLib:
    MainLoop = MainLoop
    timeout_add = staticmethod(lambda delay, fn, *args: add(delay / 1000, fn, *args))
    source_remove = staticmethod(lambda source: callbacks.pop(source, None) is not None)
"""

ENCODER = r"""#!/usr/bin/env python3
import os
from pathlib import Path
import signal
import sys
import time

if "pulse" not in sys.argv:
    os.execv(os.environ["REAL_FFMPEG"], ["ffmpeg", *sys.argv[1:]])

mode = os.environ.get("AUDIO_ENCODER", "fixture")
if mode == "file-on-stop":
    sys.stdin.buffer.read()
    gate = os.environ.get("AUDIO_ENCODER_STOP_GATE")
    if gate:
        release = Path(gate)
        release.with_suffix(".started").touch()
        while not release.exists():
            time.sleep(0.01)
    Path(sys.argv[-1]).write_bytes(Path(os.environ["AUDIO_CAPTURE_FILE"]).read_bytes())
    raise SystemExit(0)
if mode in ("failure", "hanging", "bad-success"):
    Path(sys.argv[-1]).write_bytes(b"synthetic invalid audio")
    if mode == "failure":
        raise SystemExit(7)
    if mode == "bad-success":
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(60)
    raise SystemExit(7)
args = sys.argv[1:]
offset = args.index("-ar")
args[offset:offset+6] = ["-re", "-f", "lavfi", "-i", "sine=sample_rate=44100:duration=60"]
args[-1:-1] = ["-flush_packets", "1"]
os.execv(os.environ["REAL_FFMPEG"], ["ffmpeg", *args])
"""


@unittest.skipUnless(sys.platform == "linux" and FFMPEG and FFPROBE, "requires Linux and FFmpeg")
class SessionFixture(CommandTest):
    def setUp(self):
        super().setUp()
        self.trackrec = ROOT / "bin/trackrec"
        self.session = self.scratch / "trackrec-run/session.json"
        self.recording = self.session.with_name("recorder.status")
        self.fixture = self.scratch / "audio.json"
        self.players_file = self.scratch / "players.json"
        self.log = self.scratch / "session.log"
        self.audio_state = {
            "sinks": [{"name": "speakers", "index": 1}],
            "sources": [], "modules": [], "sink-inputs": [self.stream(27)],
        }
        self.fixture.write_text(json.dumps(self.audio_state))
        self.players = {"players": {"org.mpris.MediaPlayer2.fixture": self.player()}, "events": []}
        self.players_file.write_text(json.dumps(self.players))
        self.env.update(XDG_RUNTIME_DIR=str(self.scratch), AUDIO_FIXTURE=str(self.fixture),
                        AUDIO_PLAYERS=str(self.players_file), REAL_FFMPEG=FFMPEG,
                        PYTHONPATH=str(self.scratch / "modules"))
        for path, text in (
            (self.bin / "pactl", PACTL),
            (self.bin / "ffmpeg", ENCODER),
            (self.scratch / "modules/dbus/__init__.py", DBUS),
            (self.scratch / "modules/dbus/mainloop/glib.py", "def DBusGMainLoop(**kwargs): pass\n"),
            (self.scratch / "modules/gi/repository.py", GLIB),
            (self.scratch / "modules/gi/__init__.py", ""),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)

    @staticmethod
    def stream(index, pid=4242):
        return {
            "index": index, "client": 55, "sink": 1, "channel_map": "front-left,front-right",
            "properties": {"application.name": "fixture", "object.serial": str(index),
                           "application.process.id": str(pid)},
            "volume": {"front-left": {"value": 41000}, "front-right": {"value": 42000}},
        }

    @staticmethod
    def player(owner=":1.42", pid=4242, **properties):
        properties.setdefault("Metadata", {
            "mpris:trackid": "/fixture/1", "xesam:title": 'Fixture\t"track"\u0001',
            "xesam:artist": ["Fixture"], "xesam:url": "fixture:track:1",
        })
        return {"owner": owner, "pid": pid, "properties": properties}

    def update_players(self, *events):
        self.players["events"].extend(events)
        temporary = self.players_file.with_suffix(".updated")
        temporary.write_text(json.dumps(self.players))
        temporary.replace(self.players_file)

    def wait_for_route(self):
        return self.until(lambda: self.load(self.session).get("audio_route"))

    def load(self, path):
        return json.loads(path.read_text()) if path.exists() else {}

    def until(self, condition, timeout=12):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = condition()
            if value:
                return value
            time.sleep(0.03)
        self.fail(f"Condition not reached. Session log:\n{self.log.read_text() if self.log.exists() else ''}")

    def start(self, *args, ignore_interrupt=False):
        command = [str(self.trackrec), "run", "fixture", "--out", str(self.input),
                   "--min-seconds", "0", "--follow-interval", "0.1", *args]
        if ignore_interrupt:
            command = [sys.executable, "-B", "-c",
                       "import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_IGN); "
                       "os.execv(sys.argv[1], sys.argv[1:])", *command]
        with self.log.open("a") as log:
            process = subprocess.Popen(
                command, cwd=self.scratch, env=self.env, stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True,
            )
        self.addCleanup(self.cleanup_process, process)
        return process

    def cleanup_process(self, process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=14)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

    def current_streams(self):
        return self.load(self.fixture)["sink-inputs"]

    def assert_restored(self):
        self.assertEqual(self.current_streams(), [self.stream(27)])
        self.assertEqual(self.load(self.fixture)["modules"], [])
        self.assertEqual(self.load(self.session)["routes"], [])

    def stop(self):
        return self.command(self.trackrec, "stop", timeout=33)

    def status(self):
        return json.loads(self.command(self.trackrec, "status", "--json", check=True).stdout)

    def recording_data(self):
        def active():
            data = self.load(self.recording)
            return data if data.get("STATE") == "recording" else None
        return self.until(active)

    def wait_for_audio(self):
        existing = set(self.input.glob("*.flac"))
        data = self.recording_data()
        partial = Path(data["FILE"])
        self.until(lambda: partial.is_file() and partial.stat().st_size > 9000)
        self.assertEqual(partial.suffix, ".part")
        self.assertEqual(set(self.input.glob("*.flac")), existing)
        return data

    def assert_playable(self, file):
        self.command(FFMPEG, "-v", "error", "-xerror", "-i", file, "-f", "null", "-", check=True)


class SessionTest(SessionFixture):
    def test_manual_route_matches_literally_and_reports_success(self):
        self.audio_state["sinks"].append({"name": "rec", "index": 9})
        self.audio_state["sink-inputs"].append(self.stream(28))
        for stream, name in zip(self.audio_state["sink-inputs"], ("fixture[1]", "fixture1")):
            stream["properties"]["application.name"] = name
        self.fixture.write_text(json.dumps(self.audio_state))

        result = self.command(self.trackrec, "route", "Fixture[1]")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([stream["sink"] for stream in self.current_streams()], [9, 1])

    def test_manual_listen_only_removes_owned_loopbacks(self):
        self.command(self.trackrec, "listen", "on", check=True)
        self.command(self.trackrec, "listen", "on", check=True)
        state = self.load(self.fixture)
        manual, = state["modules"]
        self.assertIn("sink_input_properties=trackrec.monitor=manual", manual["argument"])
        foreign = {"index": 58, "name": "module-loopback", "argument": "source=rec.monitor sink=speakers"}
        state["modules"].append(foreign)
        self.fixture.write_text(json.dumps(state))

        self.command(self.trackrec, "listen", "off", check=True)
        self.command(self.trackrec, "listen", "off", check=True)
        self.assertEqual(self.load(self.fixture)["modules"], [foreign])

    def test_parallel_start_stop_and_restart_with_real_encoder(self):
        first = self.start("--listen")
        self.wait_for_audio()
        status = self.status()
        self.assertEqual((status["encoder_running"], status["loopback_on"], status["loopback_module_id"]),
                         (1, 1, "61"))
        self.assertEqual(status["audio_error"], "")
        second = self.command(self.trackrec, "run", "fixture", "--out", self.input)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("already running", second.stderr)
        stop = self.stop()
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(first.wait(timeout=3), 0)
        self.assertEqual(self.stop().returncode, 0)
        self.assert_restored()
        status = self.status()
        self.assertEqual((status["recorder_running"], status["loopback_on"], status["loopback_module_id"]),
                         (0, 0, ""))
        self.assertEqual(self.load(self.recording)["LAST_RESULT"], "PARTIAL")
        path, = self.input.glob("*.flac")
        self.assert_playable(path)
        self.assertFalse((self.input / ".spotify_index").exists())
        again = self.start("--no-dedupe")
        self.wait_for_audio()
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(again.wait(timeout=3), 0)
        self.assertEqual(len(list(self.input.glob("*.flac"))), 2)

    def test_ctrl_c_is_handled_when_sigint_was_inherited_ignored(self):
        runner = self.start(ignore_interrupt=True)
        self.wait_for_audio()
        os.killpg(runner.pid, signal.SIGINT)
        self.assertEqual(runner.wait(timeout=10), 0, self.log.read_text())
        self.assert_restored()
        path, = self.input.glob("*.flac")
        self.assert_playable(path)

    def test_good_flac_after_encoder_sigint_is_kept_without_indexing(self):
        runner = self.start()
        data = self.wait_for_audio()
        os.kill(data["ENCODER"]["pid"], signal.SIGINT)
        self.assertNotEqual(runner.wait(timeout=10), 0)
        state = self.load(self.recording)
        self.assertEqual(state["ENCODER_EXIT_CODE"], "255")
        self.assertEqual(state["LAST_RESULT"], "PARTIAL")
        self.assert_playable(Path(state["LAST_FILE"]))
        self.assertFalse((self.input / ".spotify_index").exists())
        self.assert_restored()

    def test_failed_encoder_is_detected_without_mpris_changes(self):
        self.env["AUDIO_ENCODER"] = "failure"
        runner = self.start()
        self.assertNotEqual(runner.wait(timeout=7), 0)
        state = self.load(self.recording)
        self.assertEqual(state["LAST_RESULT"], "ERROR")
        self.assertEqual(state["ENCODER_EXIT_CODE"], "7")
        self.assertEqual(Path(state["LAST_FILE"]).suffix, ".part")
        self.assertEqual(list(self.input.glob("*.flac")), [])
        self.assertFalse((self.input / ".spotify_index").exists())
        self.assertEqual(self.status()["encoder_running"], 0)
        self.assert_restored()

    def test_bad_output_with_encoder_exit_zero_is_not_published_or_indexed(self):
        self.env["AUDIO_ENCODER"] = "bad-success"
        runner = self.start()
        self.assertNotEqual(runner.wait(timeout=7), 0)
        state = self.load(self.recording)
        self.assertEqual((state["LAST_RESULT"], state["ENCODER_EXIT_CODE"]), ("ERROR", "0"))
        self.assertEqual(list(self.input.glob("*.flac")), [])
        self.assertFalse((self.input / ".spotify_index").exists())

    def test_decoding_error_after_successful_stop_is_not_published_or_indexed(self):
        damaged = self.scratch / "damaged.flac"
        self.command(FFMPEG, "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                     "-c:a", "flac", damaged, check=True)
        data = bytearray(damaged.read_bytes())
        data[-1] ^= 0x80  # Corrupt the last frame's checksum, leaving its header intact.
        damaged.write_bytes(data)
        self.env.update(AUDIO_ENCODER="file-on-stop", AUDIO_CAPTURE_FILE=str(damaged))
        runner = self.start()
        self.recording_data()
        self.assertNotEqual(self.stop().returncode, 0)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        state = self.load(self.recording)
        self.assertEqual((state["LAST_RESULT"], state["ENCODER_EXIT_CODE"]), ("ERROR", "0"))
        self.assertEqual(Path(state["LAST_FILE"]).read_bytes(), data)
        self.assertFalse(list(self.input.glob("*.flac")))
        self.assertFalse((self.input / ".spotify_index").exists())
        self.assert_restored()

    def test_encoder_ignoring_term_is_terminated_with_a_bounded_wait(self):
        self.env["AUDIO_ENCODER"] = "hanging"
        runner = self.start()
        self.recording_data()
        result = self.stop()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        self.assertEqual(self.load(self.recording)["ENCODER_STATE"], "killed")
        self.assertEqual(self.status()["encoder_running"], 0)
        self.assert_restored()

    def test_hanging_recorder_is_stopped_and_routing_is_restored(self):
        self.env["AUDIO_PLAYER"] = "hanging"
        runner = self.start()
        self.until(lambda: (self.scratch / "player-wait").exists())
        result = self.stop()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        self.assertIn("Terminating its process group", self.log.read_text())
        self.assertEqual(self.status()["recorder_running"], 0)
        self.assert_restored()
        self.assertEqual(self.stop().returncode, 0)

    def test_failed_start_releases_owned_sink_and_streams(self):
        (self.scratch / "fail-start-volume").touch()
        runner = self.start("--listen")
        self.assertNotEqual(runner.wait(timeout=7), 0)
        self.assert_restored()
        self.assertEqual(self.load(self.session)["phase"], "failed")

    def test_no_late_follower_move_after_restore(self):
        self.env["AUDIO_PLAYBACK"] = "Paused"
        runner = self.start()
        self.wait_for_route()
        (self.scratch / "hold-move").touch()
        state = self.load(self.fixture)
        state["sink-inputs"] = [self.stream(28)]
        temp = self.fixture.with_suffix(".updated")
        temp.write_text(json.dumps(state))
        temp.replace(self.fixture)
        self.until(lambda: (self.scratch / "move-started").exists())
        stop = subprocess.Popen(
            [self.trackrec, "stop"], env=self.env, cwd=self.scratch,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.cleanup_process, stop)
        self.until(lambda: list(self.session.parent.glob("stop.*")))
        for row in self.load(self.session)["routes"]:
            self.assertEqual(row["orig_sink"], 1)
        self.assertEqual(self.current_streams()[0]["sink"], 1)
        (self.scratch / "release-move").touch()
        _, error = stop.communicate(timeout=10)
        self.assertEqual(stop.returncode, 0, error)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assertEqual(self.current_streams(), [self.stream(28)])
        log = (self.scratch / "pactl.log").read_text().splitlines()
        self.assertLess(log.index("move-sink-input 28 rec"), log.index("move-sink-input 28 1"))

    def test_failed_restore_is_reported_and_can_be_retried(self):
        self.env["AUDIO_PLAYBACK"] = "Paused"
        runner = self.start()
        self.wait_for_route()
        failure = self.scratch / "fail-restore"
        failure.touch()
        result = self.stop()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        self.assertEqual(self.load(self.session)["phase"], "cleanup_failed")
        self.assertEqual(self.load(self.session)["routes"][0]["volume"], [41000, 42000])
        self.assertEqual(self.current_streams()[0]["sink"], 9)
        failure.unlink()
        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_restored()

    def test_volume_failure_is_retried_after_the_sink_was_restored(self):
        self.env["AUDIO_PLAYBACK"] = "Paused"
        runner = self.start()
        self.wait_for_route()
        failure = self.scratch / "fail-volume"
        failure.touch()
        result = self.stop()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        self.assertEqual(self.current_streams()[0]["sink"], 1)
        self.assertEqual(self.current_streams()[0]["volume"]["front-left"]["value"], 65536)
        self.assertEqual(self.load(self.session)["routes"][0]["volume"], [41000, 42000])
        failure.unlink()
        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_restored()

    def test_module_unload_failure_is_retried_after_the_loopback_is_removed(self):
        self.env["AUDIO_PLAYBACK"] = "Paused"
        runner = self.start("--listen")
        self.wait_for_route()
        failure = self.scratch / "fail-unload-sink"
        failure.touch()
        result = self.stop()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        self.assertIn("unload-module 60", result.stderr)
        self.assertEqual(self.current_streams(), [self.stream(27)])
        self.assertEqual(self.load(self.session)["phase"], "cleanup_failed")
        self.assertEqual(self.load(self.session)["modules"], ["module-null-sink"])
        self.assertEqual(self.status()["loopback_on"], 0)
        failure.unlink()
        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_restored()
        self.assertEqual(self.load(self.session)["modules"], [])

    def test_move_timeout_keeps_the_routing_journal_for_recovery(self):
        (self.scratch / "timeout-move").touch()
        runner = self.start()
        self.assertNotEqual(runner.wait(timeout=7), 0, self.log.read_text())
        stale = self.load(self.session)
        self.assertEqual(stale["phase"], "cleanup_failed")
        self.assertEqual(stale["routes"][0]["orig_sink"], 1)
        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_restored()

    def test_stop_restores_the_route_inherited_by_the_reopened_player_stream(self):
        key = "sink-input-by-media-role:video"
        original, = self.audio_state["sink-inputs"]
        original["properties"]["module-stream-restore.id"] = key
        self.fixture.write_text(json.dumps(self.audio_state))
        self.env["AUDIO_PLAYBACK"] = "Paused"
        runner = self.start("--listen")
        self.wait_for_route()
        replacement = self.stream(28)
        replacement["properties"]["module-stream-restore.id"] = key
        replacement["sink"] = 9
        for channel in replacement["volume"].values():
            channel["value"] = 65536
        state = self.load(self.fixture)
        state["sink-inputs"] = [replacement]
        temp = self.fixture.with_suffix(".updated")
        temp.write_text(json.dumps(state))
        temp.replace(self.fixture)
        self.until(lambda: (self.load(self.session).get("audio_route") or {}).get("id") == 28)

        failure = self.scratch / "fail-volume"
        failure.touch()
        result = self.stop()
        self.assertIn("set-sink-input-volume 28", result.stderr)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        route, = self.load(self.session)["routes"]
        self.assertEqual((route["id"], route["volume"]), (28, [41000, 42000]))
        self.assertEqual(self.current_streams()[0]["sink"], original["sink"])
        failure.unlink()

        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        replacement["sink"], replacement["volume"] = original["sink"], original["volume"]
        self.assertEqual(self.current_streams(), [replacement])
        self.assertEqual(self.load(self.fixture)["modules"], [])
        self.assertEqual(self.load(self.session)["routes"], [])

    def test_stop_preserves_a_foreign_stream_with_the_same_restore_id(self):
        key = "sink-input-by-media-role:video"
        self.audio_state["sink-inputs"][0]["properties"]["module-stream-restore.id"] = key
        self.fixture.write_text(json.dumps(self.audio_state))
        self.env["AUDIO_PLAYBACK"] = "Paused"
        runner = self.start()
        self.wait_for_route()
        foreign = self.stream(28, pid=4343)
        foreign["properties"]["module-stream-restore.id"] = key
        foreign["sink"] = 9
        state = self.load(self.fixture)
        state["sink-inputs"] = [foreign]
        temp = self.fixture.with_suffix(".updated")
        temp.write_text(json.dumps(state))
        temp.replace(self.fixture)

        result = self.stop()
        self.assertIn("Recording sink rec is still in use", result.stderr)
        self.assertNotEqual(runner.wait(timeout=3), 0)
        self.assertEqual(self.current_streams(), [foreign])
        self.assertEqual(self.load(self.session)["modules"], ["module-null-sink"])

    def test_replaced_stream_and_preexisting_audio_modules_are_not_modified(self):
        self.audio_state["sinks"].append({"name": "rec", "index": 9})
        self.audio_state["sources"].append({"name": "rec.monitor", "index": 9})
        self.audio_state["modules"].append(
            {"name": "module-loopback", "index": 42, "argument": "source=rec.monitor sink=speakers"},
        )
        self.fixture.write_text(json.dumps(self.audio_state))
        self.env["AUDIO_PLAYBACK"] = "Paused"
        runner = self.start("--listen", "--no-follow")
        self.wait_for_route()
        self.assertEqual(self.status()["loopback_module_id"], "42")
        replacement = self.stream(27)
        replacement["properties"]["object.serial"] = "different-stream"
        self.audio_state["sink-inputs"] = [replacement]
        temp = self.fixture.with_suffix(".updated")
        temp.write_text(json.dumps(self.audio_state))
        temp.replace(self.fixture)
        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assertEqual(self.load(self.fixture), self.audio_state)
        self.assertEqual(self.load(self.session)["routes"], [])

    def test_stale_process_identity_and_legacy_pid_do_not_signal_foreign_process(self):
        foreign = subprocess.Popen(["sleep", "30"])
        self.addCleanup(self.cleanup_process, foreign)
        self.session.parent.mkdir()
        self.session.with_name("recorder.pid").write_text(f"{foreign.pid}\n")
        stale = {"pid": foreign.pid, "start_time": -1}
        self.session.write_text(json.dumps({
            "id": "0" * 32, "phase": "running", "owner": stale, "recorder": stale,
            "routes": [], "modules": [],
        }))
        self.assertEqual(self.status()["session_phase"], "interrupted")
        self.assertEqual(self.status()["recorder_running"], 0)
        self.assertEqual(self.stop().returncode, 0)
        self.assertIsNone(foreign.poll())

    def test_stop_during_startup_recovery_targets_the_new_session(self):
        self.audio_state["sinks"].append({"name": "rec", "index": 9})
        self.audio_state["sink-inputs"][0]["sink"] = 9
        self.fixture.write_text(json.dumps(self.audio_state))
        self.session.parent.mkdir()
        self.session.write_text(json.dumps({
            "id": "0" * 32, "phase": "running",
            "owner": {"pid": os.getpid(), "start_time": -1}, "recorder": None,
            "routes": [{"id": 27, "identity": [55, "27", "4242"], "orig_sink": 1, "volume": []}],
            "modules": [],
        }))
        self.env["AUDIO_PLAYBACK"] = "Paused"
        (self.scratch / "hold-restore").touch()
        runner = self.start()
        self.until(lambda: (self.scratch / "restore-started").exists())
        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(runner.wait(timeout=5), 0)
        self.assertEqual(self.current_streams(), [self.stream(27)])
        self.assertEqual(self.status()["session_phase"], "stopped")

    def test_json_preserves_metadata_containing_control_characters(self):
        runner = self.start()
        self.wait_for_audio()
        title = 'Fixture\t"track"\u0001'
        self.assertEqual(self.status()["recorder_state"]["title"], title)
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_selected_player_controls_only_its_audio_and_signals(self):
        self.audio_state["sink-inputs"].append(self.stream(28, pid=4343))
        self.fixture.write_text(json.dumps(self.audio_state))
        self.players["players"]["org.mpris.MediaPlayer2.another"] = self.player(":1.43", 4343)
        self.update_players()
        runner = self.start()
        first = self.wait_for_audio()
        self.assertEqual(self.wait_for_route()["id"], 27)
        self.assertEqual(self.current_streams()[1], self.stream(28, pid=4343))
        self.update_players({"sender": ":1.43", "signal": "PropertiesChanged", "late": True,
                             "args": ["org.mpris.MediaPlayer2.Player", {"PlaybackStatus": "Paused"}, []]})
        self.until(lambda: (self.scratch / "events-handled").exists())
        self.assertEqual(self.load(self.recording)["FILE"], first["FILE"])
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_explicit_player_waits_without_falling_back_and_can_appear_late(self):
        runner = self.start("--player", "org.mpris.MediaPlayer2.preferred")
        self.until(lambda: self.load(self.recording).get("STATE") == "waiting_player")
        self.assertIsNone(self.load(self.session)["audio_route"])
        self.assertEqual(self.current_streams(), [self.stream(27)])
        name = "org.mpris.MediaPlayer2.preferred"
        self.players["players"][name] = self.player(":1.43")
        self.update_players({"sender": "org.freedesktop.DBus", "signal": "NameOwnerChanged",
                             "args": [name, "", ":1.43"]})
        state = self.wait_for_audio()
        self.assertEqual((state["PLAYER_NAME"], state["PLAYER_OWNER"]), (name, ":1.43"))
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_restarted_player_binds_new_owner_and_restores_old_stream(self):
        name = "org.mpris.MediaPlayer2.fixture"
        runner = self.start("--no-dedupe")
        first = self.wait_for_audio()
        state = self.load(self.fixture)
        state["sink-inputs"].append(self.stream(28, pid=4343))
        temp = self.fixture.with_suffix(".updated")
        temp.write_text(json.dumps(state))
        temp.replace(self.fixture)
        self.players["players"][name] = self.player(":1.43", 4343)
        self.update_players({"sender": "org.freedesktop.DBus", "signal": "NameOwnerChanged",
                             "args": [name, ":1.42", ":1.43"]})
        self.until(lambda: self.load(self.session).get("audio_route", None)
                   and self.load(self.session)["audio_route"]["id"] == 28)
        second = self.recording_data()
        self.assertEqual(second["PLAYER_OWNER"], ":1.43")
        self.assertNotEqual(second["FILE"], first["FILE"])
        self.assertEqual(self.current_streams()[0], self.stream(27))
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_supervisor_death_releases_children_before_recovery(self):
        runner = self.start()
        self.wait_for_audio()
        runner.kill()
        runner.wait(timeout=3)
        result = self.stop()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_restored()
        status = self.status()
        self.assertEqual((status["recorder_running"], status["encoder_running"]), (0, 0))

    def test_recorder_death_does_not_leave_an_encoder_or_index_a_partial(self):
        runner = self.start()
        data = self.wait_for_audio()
        recorder = self.load(self.session)["recorder"]
        os.kill(recorder["pid"], signal.SIGKILL)
        self.assertNotEqual(runner.wait(timeout=10), 0)
        self.assertTrue(Path(data["FILE"]).exists())
        self.assertFalse((self.input / ".spotify_index").exists())
        self.assertEqual(self.stop().returncode, 0)
        self.assert_restored()
        status = self.status()
        self.assertEqual((status["recorder_running"], status["encoder_running"]), (0, 0))
