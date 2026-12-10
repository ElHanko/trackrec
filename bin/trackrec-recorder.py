#!/usr/bin/env python3
import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import time

from dbus.mainloop.glib import DBusGMainLoop
import dbus
from gi.repository import GLib
from trackrec_runtime import (
    checked_output, inherited_lock, process_identity, read_json, start_child, state_directory,
    write_json,
)


MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER = "org.mpris.MediaPlayer2.Player"
PROPERTIES = "org.freedesktop.DBus.Properties"
DBUS = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"
BOUNDARY_TOLERANCE = 0.25
EVENT_SETTLE_SECONDS = 0.04
PLAY_EVENT_SETTLE_SECONDS = 0.12
INDEX_RECORD = "# trackrec-complete-v1 "
PLAYBACK_PROPERTIES = {"Metadata", "PlaybackStatus", "Rate"}


@dataclass(frozen=True)
class Playback:
    status: str
    metadata: dict
    position: int | None
    rate: float


@dataclass
class Capture:
    proc: subprocess.Popen
    path: str
    partial_path: str
    started_at: float
    metadata: dict
    covers_start: bool


def sanitize(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"[\/\\\:\*\?\"\<\>\|]+", "_", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:180] if s else "unknown"


def to_int_str(v) -> str:
    if v is None:
        return ""
    try:
        i = int(v)
        return str(i) if i > 0 else ""
    except Exception:
        return ""


def same_track(first, second):
    if first["trackid"] and second["trackid"]:
        return (first["trackid"] == second["trackid"]
                and (not first["url"] or not second["url"] or first["url"] == second["url"]))
    return bool(first["url"] and first["url"] == second["url"]
                and first["artist"] == second["artist"] and first["title"] == second["title"])


def duplicate_key(metadata):
    url = metadata["url"]
    if url and "\n" not in url and "\r" not in url and metadata["title"] and metadata["length"]:
        return url, metadata["length"], metadata["artist"], metadata["title"]
    return None


def file_stamp(path):
    try:
        info = Path(path).lstat()
    except OSError:
        return None
    if stat.S_ISREG(info.st_mode):
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return None


class Recorder:
    def __init__(
        self,
        out_dir,
        source,
        preferred_player,
        comp_level,
        min_seconds,
        dedupe,
        out_format,
        mp3_bitrate,
        sample_rate,
        autoskip,
        autoskip_delay,
    ):
        self.out_dir = out_dir
        self.source = source
        self.comp_level = comp_level
        self.min_seconds = min_seconds
        self.dedupe = dedupe
        self.out_format = out_format
        self.mp3_bitrate = mp3_bitrate
        self.sample_rate = sample_rate
        self.autoskip = bool(autoskip)
        self.autoskip_delay = autoskip_delay
        self.autoskip_source = None
        self.autoskip_attempted = False
        self.playback_generation = 0

        self.bus = dbus.SessionBus()
        self.player_name = MPRIS_PREFIX + preferred_player.removeprefix(MPRIS_PREFIX)
        self.owner = ""
        self.props = None
        self.player = None
        self.player_signals = []
        self.next_player_check = 0.0
        self.audio_route = None

        self.capture = None
        self.playback = None
        self.refresh_at = None
        self.seeked = False
        self.interruption_reported = False
        self.track_interrupted = False
        self.failed = False
        self.stopping = False

        self.index_file = os.path.join(self.out_dir, ".spotify_index")
        self.completed = {}
        if self.dedupe:
            self._load_index()

        self.status_file = state_directory() / "recorder.status"
        self.status = {"SESSION_ID": os.environ.get("TRACKREC_SESSION_ID", "")}
        self._write_status(
            STATE="waiting_player", PLAYER_NAME=self.player_name, PLAYER_OWNER="", PLAYER_PID=0,
            AUTOSKIP=("1" if self.autoskip else "0"),
            AUTOSKIP_DELAY=str(self.autoskip_delay),
            AUTOSKIP_PENDING="0",
        )

    def _write_status(self, **fields):
        self.status.update(fields)
        try:
            write_json(self.status_file, self.status)
        except OSError as exc:
            print(f"Cannot write Recorder status: {exc}")
            self.failed = True

    def _load_index(self):
        try:
            with open(self.index_file, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.startswith(INDEX_RECORD):
                        continue
                    try:
                        entry = json.loads(line[len(INDEX_RECORD):])
                        key = tuple(entry["key"])
                        name, stamp = entry["file"], entry["stamp"]
                        if len(key) == 4 and name and Path(name).name == name and len(stamp) == 5:
                            self.completed[key] = (name, stamp)
                    except (KeyError, TypeError, ValueError):
                        continue
        except FileNotFoundError:
            pass

    def _is_duplicate(self, key):
        entry = self.completed.get(key) if self.dedupe and key else None
        return bool(entry and file_stamp(Path(self.out_dir) / entry[0]) == entry[1])

    def _append_index(self, key, path, stamp):
        if not key or not stamp or file_stamp(path) != stamp:
            return
        name = Path(path).name
        entry = json.dumps({"key": key, "file": name, "stamp": stamp})
        try:
            with open(self.index_file, "a", encoding="utf-8") as f:
                # Legacy readers can still recognize the URL. Only the
                # verification record authorizes a duplicate in this version.
                f.write(f"\n{INDEX_RECORD}{entry}\n{key[0]}\n")
        except OSError as exc:
            print(f"Warning: could not write index file '{self.index_file}': {exc}")
        else:
            self.completed[key] = (name, stamp)

    def watch_player(self):
        self.bus.add_signal_receiver(
            self.on_owner_changed, signal_name="NameOwnerChanged", dbus_interface=DBUS,
            bus_name=DBUS, path=DBUS_PATH, arg0=self.player_name,
        )

    def connect_player(self):
        self.next_player_check = time.monotonic() + 1
        try:
            owner = str(self.bus.call_blocking(
                DBUS, DBUS_PATH, DBUS, "GetNameOwner", "s", (self.player_name,), timeout=0.5,
            ))
            pid = int(self.bus.call_blocking(
                DBUS, DBUS_PATH, DBUS, "GetConnectionUnixProcessID", "s", (owner,), timeout=0.5,
            ))
            obj = self.bus.get_object(owner, MPRIS_PATH, introspect=False)
        except dbus.DBusException as exc:
            if exc.get_dbus_name() not in (f"{DBUS}.Error.NameHasNoOwner", f"{DBUS}.Error.ServiceUnknown",
                                           f"{DBUS}.Error.NoReply"):
                raise
            return

        self.owner = owner
        self.props = dbus.Interface(obj, PROPERTIES)
        self.player = dbus.Interface(obj, PLAYER)
        self.player_signals.append(self.bus.add_signal_receiver(
            self.on_properties_changed, signal_name="PropertiesChanged", dbus_interface=PROPERTIES,
            bus_name=owner, path=MPRIS_PATH, sender_keyword="sender",
        ))
        self.player_signals.append(self.bus.add_signal_receiver(
            self.on_seeked, signal_name="Seeked", dbus_interface=PLAYER,
            bus_name=owner, path=MPRIS_PATH, sender_keyword="sender",
        ))
        self._write_status(STATE="waiting_audio", PLAYER_OWNER=owner, PLAYER_PID=pid)
        print(f"Using MPRIS player: {self.player_name} ({owner}, PID {pid})")

    def disconnect_player(self):
        self._finalize("player_lost")
        self._clear_autoskip()
        for match in self.player_signals:
            match.remove()
        self.player_signals.clear()
        self.owner, self.props, self.player = "", None, None
        self.playback, self.audio_route, self.refresh_at = None, None, None
        self.seeked = False
        self.interruption_reported = False
        self._write_status(STATE="waiting_player", PLAYER_OWNER="", PLAYER_PID=0,
                           ARTIST="", TITLE="", SPOTIFY_URL="", AUTOSKIP_PENDING="0")

    def on_owner_changed(self, name, old, new):
        if self.stopping or self.failed or name != self.player_name or old == new:
            return
        if self.owner and self.owner == old:
            self.disconnect_player()
        self.next_player_check = 0

    def selected_route(self):
        session = read_json(state_directory() / "session.json", {})
        route = session.get("audio_route") or {}
        if session.get("id") == self.status["SESSION_ID"] and route.get("owner") == self.owner:
            return route
        return None

    def check_player(self):
        if not self.owner and time.monotonic() >= self.next_player_check:
            self.connect_player()
        if not self.owner:
            return
        route = self.selected_route()
        if route != self.audio_route:
            self._finalize("route_lost")
            self.audio_route, self.playback = route, None
            self.seeked, self.interruption_reported, self.refresh_at = False, False, None
            self._clear_autoskip()
            if route:
                self.request_refresh(delay=0)
            elif not self.failed:
                self._write_status(STATE="waiting_audio")
        if (route and not self.stopping and not self.failed and self.refresh_at is not None
                and time.monotonic() >= self.refresh_at):
            self.refresh_at = None
            try:
                playback = self.read_playback()
            except dbus.DBusException:
                self.disconnect_player()
                return
            self.apply_playback(playback)

    def read_playback(self):
        properties = self.props.GetAll(PLAYER, timeout=0.5)
        metadata = properties.get("Metadata", {})
        if metadata.get("mpris:trackid") == NO_TRACK:
            metadata = {}
        artists = metadata.get("xesam:artist") or []
        length = metadata.get("mpris:length")
        track = {
            "trackid": str(metadata.get("mpris:trackid", "")),
            "artist": str(artists[0]) if artists else "",
            "title": str(metadata.get("xesam:title", "")),
            "album": str(metadata.get("xesam:album", "")),
            "url": str(metadata.get("xesam:url", "")),
            "tracknumber": to_int_str(metadata.get("xesam:trackNumber")),
            "discnumber": to_int_str(metadata.get("xesam:discNumber")),
            "length": int(length) if isinstance(length, int) and length > 0 else None,
        }
        position = properties.get("Position")
        return Playback(str(properties.get("PlaybackStatus", "")), track,
                        int(position) if isinstance(position, int) and position >= 0 else None,
                        properties.get("Rate", 0.0))

    def unique_path(self, base):
        base = sanitize(base)
        ext = ".flac" if self.out_format == "flac" else ".mp3"
        path = os.path.join(self.out_dir, f"{base}{ext}")
        if not os.path.lexists(path):
            return path
        i = 2
        while True:
            p = os.path.join(self.out_dir, f"{base} ({i}){ext}")
            if not os.path.lexists(p):
                return p
            i += 1

    def _clear_autoskip(self):
        self.playback_generation += 1
        self.autoskip_attempted = False
        if self.autoskip_source is not None:
            GLib.source_remove(self.autoskip_source)
            self.autoskip_source = None
            self._write_status(AUTOSKIP_PENDING="0")

    def _autoskip_next(self, generation, track):
        if generation != self.playback_generation:
            return False
        self.autoskip_source = None
        self._write_status(AUTOSKIP_PENDING="0")
        if (self.stopping or self.failed or self.capture or self.seeked
                or not self.audio_route or self.selected_route() != self.audio_route):
            return False

        try:
            owner = self.bus.call_blocking(
                DBUS, DBUS_PATH, DBUS, "GetNameOwner", "s", (self.player_name,), timeout=0.5,
            )
            latest = self.read_playback()
            key = duplicate_key(latest.metadata)
            if (owner != self.owner or latest.status != "Playing"
                    or not same_track(track, latest.metadata) or key != duplicate_key(track)
                    or not self._is_duplicate(key) or self.stopping):
                self.request_refresh(delay=0)
                return False
            print("AUTOSKIP -> Next")
            self.player.Next(timeout=0.5)
        except dbus.DBusException as exc:
            print(f"Warning: autoskip failed: {exc}")
        return False

    def _schedule_autoskip(self, md):
        if not self.autoskip or self.autoskip_attempted:
            return
        self.autoskip_attempted = True
        generation = self.playback_generation
        delay = max(0, int(self.autoskip_delay))
        if delay == 0:
            self._autoskip_next(generation, md)
            return
        self._write_status(AUTOSKIP_PENDING="1")
        print(f"AUTOSKIP scheduled in {delay}s")
        self.autoskip_source = GLib.timeout_add(delay * 1000, self._autoskip_next, generation, md)

    def _audio_duration(self, path):
        stdout, stderr = checked_output(
            ["ffprobe", "-v", "error", "-err_detect", "crccheck+explode", "-select_streams", "a",
             "-count_frames", "-show_entries", "stream=codec_name,nb_read_frames,duration",
             "-of", "json", "-i", path],
            timeout=3, pass_fds=inherited_lock(),
        )
        if stderr.strip():
            raise RuntimeError(f"Audio validation failed: {stderr.strip()}")
        streams = json.loads(stdout).get("streams", [])
        if (len(streams) != 1 or streams[0].get("codec_name") != self.out_format
                or int(streams[0].get("nb_read_frames", 0)) <= 0):
            raise RuntimeError("The recorder output has no decodable audio in the expected format")
        try:
            duration = float(streams[0]["duration"])
        except (KeyError, ValueError):
            return None
        return duration if math.isfinite(duration) and duration > 0 else None

    def _publish(self, capture, stamp):
        # The temporary file is next to the destination and has no audio
        # extension. Keep it if a concurrent writer claimed the final name.
        checked_output(
            ["mv", "-nT", "--", capture.partial_path, capture.path],
            timeout=2, pass_fds=inherited_lock(),
        )
        if os.path.lexists(capture.partial_path):
            raise RuntimeError(f"Output already exists: {capture.path}")
        published = file_stamp(capture.path)
        if not published or published[:4] != stamp[:4]:
            raise RuntimeError(f"Output changed during publication: {capture.path}")
        return published

    def _finish_encoder(self, proc):
        if proc.poll() is not None:
            proc.stdin.close()
            return "interrupted" if proc.returncode in (255, -signal.SIGINT, -signal.SIGTERM) else "exited"
        try:
            proc.communicate(input=b"q", timeout=3)
            if proc.returncode == 0:
                return "finished"
            return "interrupted" if proc.returncode in (255, -signal.SIGINT, -signal.SIGTERM) else "exited"
        except (OSError, subprocess.TimeoutExpired):
            proc.terminate()
        try:
            proc.communicate(timeout=1)
            return "interrupted"
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)
            return "killed"

    def _finalize(self, reason):
        capture = self.capture
        if not capture:
            return

        self._write_status(STATE="finalizing", ENCODER_STATE="finalizing")
        result = "ERROR"
        termination = "error"
        last_file = capture.partial_path
        duration = 0.0
        published = None
        try:
            termination = self._finish_encoder(capture.proc)
            duration = time.monotonic() - capture.started_at
            stamp = file_stamp(capture.partial_path)
            if not stamp:
                raise RuntimeError("The temporary recording is unavailable")
            if stamp[2] == 0:
                Path(capture.partial_path).unlink()
                last_file = ""
            else:
                audio_seconds = self._audio_duration(capture.partial_path)
                if file_stamp(capture.partial_path) != stamp:
                    raise RuntimeError("The temporary recording changed during validation")
                if audio_seconds is not None:
                    duration = audio_seconds
                if termination == "finished" and duration < self.min_seconds:
                    Path(capture.partial_path).unlink()
                    result = "DROP"
                    last_file = ""
                else:
                    published = self._publish(capture, stamp)
                    length = capture.metadata["length"]
                    expected = length / 1_000_000 if length else 0
                    complete = (termination == "finished" and reason in ("track_change", "player_stopped")
                                and capture.covers_start and expected and audio_seconds is not None
                                and abs(audio_seconds - expected) <= min(BOUNDARY_TOLERANCE, expected / 10))
                    result = "KEEP" if complete else "PARTIAL"
                    last_file = capture.path
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            print(f"Recording finalization failed: {exc}")
        finally:
            self.capture = None

        print(f"{result} ({duration:.1f}s, {reason}, FFmpeg {termination}, exit {capture.proc.returncode}) -> "
              f"{last_file or capture.path}")
        if result == "KEEP" and self.dedupe:
            self._append_index(duplicate_key(capture.metadata), capture.path, published)
        self.failed |= result == "ERROR" or termination != "finished"

        self._write_status(
            STATE="encoder_failed" if self.failed else "idle",
            FILE="", STARTED_AT="", ENCODER=None,
            ENCODER_STATE=termination, ENCODER_EXIT_CODE=str(capture.proc.returncode),
            LAST_RESULT=result, LAST_END_REASON=reason, LAST_DURATION=f"{duration:.1f}",
            LAST_FILE=last_file or "",
            LAST_SPOTIFY_URL=capture.metadata["url"],
            AUTOSKIP=("1" if self.autoskip else "0"),
            AUTOSKIP_DELAY=str(self.autoskip_delay),
            AUTOSKIP_PENDING="0",
        )

    def _start(self, playback):
        if self.stopping:
            return
        md = playback.metadata

        name = f"{md['artist']} - {md['title']}".strip(" -")
        out_path = self.unique_path(name)

        cmd = [
            "ffmpeg",
            "-hide_banner", "-loglevel", "error", "-y",
            "-ar", str(self.sample_rate),
            "-f", "pulse", "-i", self.source,
        ]

        if self.out_format == "flac":
            cmd += [
                "-acodec", "flac",
                "-compression_level", str(self.comp_level),
            ]
        elif self.out_format == "mp3":
            cmd += [
                "-acodec", "libmp3lame",
                "-b:a", self.mp3_bitrate,
            ]
        else:
            raise RuntimeError(f"Unsupported format: {self.out_format}")

        cmd += [
            "-metadata", f"ARTIST={md['artist']}",
            "-metadata", f"TITLE={md['title']}",
        ]

        if md["album"]:
            cmd += ["-metadata", f"ALBUM={md['album']}"]
        if md["url"]:
            cmd += ["-metadata", f"SPOTIFY_URL={md['url']}"]
        if md["tracknumber"]:
            cmd += ["-metadata", f"TRACKNUMBER={md['tracknumber']}"]
        if md["discnumber"]:
            cmd += ["-metadata", f"DISCNUMBER={md['discnumber']}"]

        try:
            fd, partial = tempfile.mkstemp(prefix=".trackrec-", suffix=".part", dir=self.out_dir)
            os.close(fd)
            try:
                proc = start_child(
                    [*cmd, "-f", self.out_format, partial],
                    pass_fds=inherited_lock(), stdin=subprocess.PIPE,
                )
            except OSError:
                Path(partial).unlink(missing_ok=True)
                raise
        except OSError as exc:
            print(f"Could not start Recorder output: {exc}")
            self.failed = True
            self._write_status(STATE="encoder_failed", ENCODER_STATE="start_failed")
            return

        print(f"REC -> {out_path}")
        covers_start = (not self.track_interrupted and playback.rate == 1 and playback.position is not None
                        and playback.position <= BOUNDARY_TOLERANCE * 1_000_000)
        self.capture = Capture(proc, out_path, partial, time.monotonic(), md, covers_start)

        self._write_status(
            STATE="recording",
            ARTIST=md.get("artist", "").strip(),
            TITLE=md.get("title", "").strip(),
            FILE=partial,
            STARTED_AT=str(int(time.time())),
            ENCODER=process_identity(proc.pid),
            ENCODER_STATE="running", ENCODER_EXIT_CODE="",
            SPOTIFY_URL=md["url"],
            AUTOSKIP=("1" if self.autoskip else "0"),
            AUTOSKIP_DELAY=str(self.autoskip_delay),
            AUTOSKIP_PENDING="0",
        )

    def _ensure_started(self):
        playback = self.playback
        if (self.failed or self.stopping or not playback or playback.status != "Playing"
                or not self.audio_route or self.capture):
            return

        md = playback.metadata
        if not md["title"] or not (md["trackid"] or md["url"]):
            self._write_status(STATE="waiting_metadata")
            return
        if self._is_duplicate(duplicate_key(md)):
            self._write_status(STATE="skipped", ARTIST=md["artist"], TITLE=md["title"],
                               SPOTIFY_URL=md["url"])
            self._schedule_autoskip(md)
            return
        if self.autoskip_source is not None:
            self._clear_autoskip()
        self._start(playback)

    def request_refresh(self, delay=EVENT_SETTLE_SECONDS):
        when = time.monotonic() + delay
        if self.refresh_at is None or when < self.refresh_at:
            self.refresh_at = when

    def on_properties_changed(self, interface, changed, invalidated, sender=None):
        if sender != self.owner or interface != PLAYER or self.failed or self.stopping:
            return
        if PLAYBACK_PROPERTIES.intersection(changed) or PLAYBACK_PROPERTIES.intersection(invalidated):
            status = changed.get("PlaybackStatus")
            self.interruption_reported |= status in ("Paused", "Stopped")
            separated_play = (status == "Playing" and "Metadata" not in changed
                              and self.playback is not None and self.playback.status != "Playing")
            self.request_refresh(PLAY_EVENT_SETTLE_SECONDS if separated_play else EVENT_SETTLE_SECONDS)

    def on_seeked(self, position, sender=None):
        if sender == self.owner and not (self.failed or self.stopping):
            self.seeked = True
            self.request_refresh()

    def apply_playback(self, playback):
        if self.stopping or self.failed:
            return
        previous = self.playback
        self.playback = playback
        seeked, self.seeked = self.seeked, False
        interrupted, self.interruption_reported = self.interruption_reported, False
        track_changed = previous is not None and not same_track(previous.metadata, playback.metadata)

        if previous is None or track_changed or previous.status == "Stopped" and playback.status == "Playing":
            self.track_interrupted = False
        if seeked or self.capture and playback.status == "Paused":
            self.track_interrupted = True
        if previous is None or track_changed or seeked or previous.status != playback.status:
            self._clear_autoskip()
            if seeked and not track_changed:
                # A seek in a duplicate is an explicit user interaction with that track.
                self.autoskip_attempted = True

        if self.capture:
            if interrupted and playback.status == "Playing":
                self.capture.covers_start = False
            if seeked:
                reason = "seek"
            elif playback.status == "Paused":
                reason = "pause"
            elif playback.status == "Stopped":
                reason = "player_stopped"
            elif track_changed:
                reason = "track_change" if playback.metadata["trackid"] or playback.metadata["url"] else "metadata_lost"
            elif playback.status != "Playing":
                reason = "playback_unknown"
            else:
                if (playback.rate != 1 or playback.metadata["length"] != self.capture.metadata["length"]
                        or playback.metadata["url"] != self.capture.metadata["url"]):
                    self.capture.covers_start = False
                return
            self._finalize(reason)
            # Closing the encoder can take time. Consult the current player
            # state before starting another capture.
            self.request_refresh(delay=0)
            return

        if playback.status == "Playing":
            self._ensure_started()
        else:
            self._write_status(STATE="paused" if playback.status == "Paused" else "idle")

    def shutdown(self):
        self._clear_autoskip()
        self._finalize("stop")

    def check_encoder(self):
        if self.capture is not None and self.capture.proc.poll() is not None:
            self._finalize("encoder_exit")


def main():
    ap = argparse.ArgumentParser(
        description="Record the selected MPRIS player as tagged FLAC or MP3 tracks."
    )
    ap.add_argument("--out", default="./recordings", help="Output directory")
    ap.add_argument("--source", required=True, help="Pulse/PipeWire source, e.g. rec.monitor")
    ap.add_argument("--player", required=True, help="Exact MPRIS player (e.g. spotify)")
    ap.add_argument("--comp", type=int, default=5, choices=range(0, 9), help="FLAC compression level 0..8")
    ap.add_argument("--format", default="flac", choices=("flac", "mp3"), help="Output format")
    ap.add_argument("--mp3-bitrate", default="320k", help="MP3 bitrate, e.g. 192k, 256k, 320k")
    ap.add_argument("--min-seconds", type=int, default=30, help="Drop recordings shorter than this")
    ap.add_argument("--dedupe", action="store_true", help="Skip verified complete recordings listed in <out>/.spotify_index")
    ap.add_argument("--sample-rate", type=int, default=44100, choices=(44100, 48000), help="Capture sample rate in Hz")
    ap.add_argument("--autoskip", type=int, default=0, choices=(0, 1), help="Automatically skip duplicate tracks via MPRIS Next")
    ap.add_argument("--autoskip-delay", type=int, default=5, help="Delay in seconds before triggering autoskip")
    args = ap.parse_args()

    if not os.environ.get("TRACKREC_SESSION_ID") or not inherited_lock():
        ap.error("start the recorder with 'trackrec run'")

    stopping = False
    r = None

    def request_stop(*_):
        nonlocal stopping
        stopping = True
        if r is not None:
            r.stopping = True

    # Bash can start a background command with SIGINT ignored. Install both
    # handlers explicitly and let GLib observe the request from its timer.
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    DBusGMainLoop(set_as_default=True)

    r = Recorder(
        args.out,
        args.source,
        args.player,
        args.comp,
        args.min_seconds,
        args.dedupe,
        args.format,
        args.mp3_bitrate,
        args.sample_rate,
        args.autoskip,
        args.autoskip_delay,
    )
    loop = GLib.MainLoop()

    def check_runtime():
        if not stopping and not r.failed:
            r.check_encoder()
            if not r.failed:
                r.check_player()
        if stopping or r.failed:
            loop.quit()
            return False
        return True

    try:
        if not stopping and not r.failed:
            os.makedirs(r.out_dir, exist_ok=True)
            r.watch_player()
            r.check_player()
        if not stopping and not r.failed:
            GLib.timeout_add(50, check_runtime)
            loop.run()
    finally:
        r.shutdown()
    return int(r.failed)


if __name__ == "__main__":
    raise SystemExit(main())
