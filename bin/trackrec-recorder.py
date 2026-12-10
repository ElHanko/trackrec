#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import re
import signal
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
        self.autoskip_pending = False
        self.autoskip_track_id = None

        self.bus = dbus.SessionBus()
        self.player_name = MPRIS_PREFIX + preferred_player.removeprefix(MPRIS_PREFIX)
        self.owner = ""
        self.props = None
        self.player = None
        self.player_signals = []
        self.next_player_check = 0.0
        self.audio_route = None

        self.proc = None
        self.current_path = None
        self.partial_path = None
        self.current_started_at = None
        self.current_track_id = None
        self.current_url = None

        self.playback_status = None
        self.pending = {}
        self.failed = False
        self.stopping = False

        self.index_file = os.path.join(self.out_dir, ".spotify_index")
        self.seen_urls = set()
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
                    u = line.strip()
                    if u:
                        self.seen_urls.add(u)
        except FileNotFoundError:
            pass

    def _append_index(self, url: str):
        if not url:
            return
        self.seen_urls.add(url)
        try:
            with open(self.index_file, "a", encoding="utf-8") as f:
                f.write(url + "\n")
        except Exception as e:
            print(f"Warning: could not write index file '{self.index_file}': {e}")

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
        self._write_status(STATE="waiting_audio", PLAYER_OWNER=owner, PLAYER_PID=pid)
        print(f"Using MPRIS player: {self.player_name} ({owner}, PID {pid})")

    def disconnect_player(self):
        self._finalize()
        self._clear_autoskip()
        for match in self.player_signals:
            match.remove()
        self.player_signals.clear()
        self.owner, self.props, self.player = "", None, None
        self.playback_status, self.pending, self.audio_route = None, {}, None
        self._write_status(STATE="waiting_player", PLAYER_OWNER="", PLAYER_PID=0,
                           ARTIST="", TITLE="", SPOTIFY_URL="", AUTOSKIP_PENDING="0")

    def on_owner_changed(self, name, old, new):
        if self.stopping or self.failed or name != self.player_name or old == new:
            return
        if self.owner and self.owner == old:
            self.disconnect_player()
        self.next_player_check = 0

    def check_player(self):
        if not self.owner and time.monotonic() >= self.next_player_check:
            self.connect_player()
        if not self.owner:
            return
        session = read_json(state_directory() / "session.json", {})
        route = session.get("audio_route") or {}
        if session.get("id") != self.status["SESSION_ID"] or route.get("owner") != self.owner:
            route = None
        if route == self.audio_route:
            return
        self._finalize()
        self.audio_route = route
        if route and not self.failed and not self.stopping:
            try:
                self.prime()
            except dbus.DBusException:
                self.disconnect_player()
        elif not self.failed:
            self._clear_autoskip()
            self._write_status(STATE="waiting_audio", AUTOSKIP_PENDING="0")

    def get_playback_status(self):
        return str(self.props.Get(PLAYER, "PlaybackStatus", timeout=0.5))

    def get_metadata(self):
        md = self.props.Get(PLAYER, "Metadata", timeout=0.5)

        artists = md.get("xesam:artist") or []
        artist = str(artists[0]) if artists else ""

        return {
            "trackid": str(md.get("mpris:trackid", "")),
            "artist": artist,
            "title": str(md.get("xesam:title", "")),
            "album": str(md.get("xesam:album", "")),
            "url": str(md.get("xesam:url", "")),
            "tracknumber": to_int_str(md.get("xesam:trackNumber")),
            "discnumber": to_int_str(md.get("xesam:discNumber")),
        }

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
        self.autoskip_pending = False
        self.autoskip_track_id = None

    def _autoskip_next(self):
        if self.stopping or not self.audio_route:
            return False
        artist = self.pending.get("artist", "").strip() if isinstance(self.pending, dict) else ""
        title = self.pending.get("title", "").strip() if isinstance(self.pending, dict) else ""

        try:
            if not self.autoskip_pending:
                return False

            # do not skip if we already moved on to another track
            if self.current_track_id != self.autoskip_track_id:
                self._clear_autoskip()
                return False

            # do not skip if a new recording is already running
            if self.proc:
                self._clear_autoskip()
                return False

            print("AUTOSKIP -> Next")
            self.player.Next()
        except Exception as e:
            print(f"Warning: autoskip failed: {e}")
        finally:
            self._clear_autoskip()
            self._write_status(
                STATE="skipped",
                ARTIST=artist,
                TITLE=title,
                SPOTIFY_URL=self.current_url or "",
                LAST_RESULT="SKIP",
                LAST_DURATION="-",
                LAST_FILE="-",
                AUTOSKIP=("1" if self.autoskip else "0"),
                AUTOSKIP_DELAY=str(self.autoskip_delay),
                AUTOSKIP_PENDING="0",
            )

        return False

    def _schedule_autoskip(self, md):
        if not self.autoskip:
            return

        track_id = md.get("trackid") or None

        if self.autoskip_pending and self.autoskip_track_id == track_id:
            return

        self.autoskip_pending = True
        self.autoskip_track_id = track_id

        self._write_status(
            STATE="skipped",
            ARTIST=md.get("artist", "").strip(),
            TITLE=md.get("title", "").strip(),
            SPOTIFY_URL=md.get("url", "") or "",
            AUTOSKIP=("1" if self.autoskip else "0"),
            AUTOSKIP_DELAY=str(self.autoskip_delay),
            AUTOSKIP_PENDING="1",
        )

        delay = max(0, int(self.autoskip_delay))
        if delay == 0:
            self._autoskip_next()
            return

        print(f"AUTOSKIP scheduled in {delay}s")
        GLib.timeout_add_seconds(delay, self._autoskip_next)

    def _valid_audio(self):
        stdout, stderr = checked_output(
            ["ffprobe", "-v", "error", "-err_detect", "crccheck+explode", "-select_streams", "a",
             "-count_frames", "-show_entries", "stream=codec_name,nb_read_frames",
             "-of", "json", "-i", self.partial_path],
            timeout=3, pass_fds=inherited_lock(),
        )
        if stderr.strip():
            raise RuntimeError(f"Audio validation failed: {stderr.strip()}")
        streams = json.loads(stdout).get("streams", [])
        return (len(streams) == 1
                and streams[0].get("codec_name") == self.out_format
                and int(streams[0].get("nb_read_frames", 0)) > 0)

    def _publish(self):
        # The temporary file is next to the destination and has no audio
        # extension. Keep it if a concurrent writer claimed the final name.
        checked_output(
            ["mv", "-nT", "--", self.partial_path, self.current_path],
            timeout=2, pass_fds=inherited_lock(),
        )
        if os.path.lexists(self.partial_path):
            raise RuntimeError(f"Output already exists: {self.current_path}")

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

    def _finalize(self):
        if not self.proc:
            return

        proc = self.proc
        self._write_status(STATE="finalizing", ENCODER_STATE="finalizing")
        result = "ERROR"
        termination = "error"
        last_file = self.partial_path
        duration = 0.0
        try:
            termination = self._finish_encoder(proc)
            duration = time.monotonic() - self.current_started_at
            if Path(self.partial_path).stat().st_size == 0:
                Path(self.partial_path).unlink()
                last_file = ""
            elif self._valid_audio():
                if termination == "finished" and duration < self.min_seconds:
                    Path(self.partial_path).unlink()
                    result = "DROP"
                    last_file = ""
                else:
                    self._publish()
                    result = "KEEP" if termination == "finished" else "PARTIAL"
                    last_file = self.current_path
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            print(f"Recording finalization failed: {exc}")
        finally:
            self.proc = None

        print(f"{result} ({duration:.1f}s, FFmpeg {termination}, exit {proc.returncode}) -> "
              f"{last_file or self.current_path}")
        if result == "KEEP" and self.dedupe and self.current_url:
            self._append_index(self.current_url)
        self.failed |= result in ("PARTIAL", "ERROR")

        self._write_status(
            STATE="encoder_failed" if self.failed else "idle",
            FILE="", STARTED_AT="", ENCODER=None,
            ENCODER_STATE=termination, ENCODER_EXIT_CODE=str(proc.returncode),
            LAST_RESULT=result,
            LAST_DURATION=f"{duration:.1f}",
            LAST_FILE=last_file or "",
            LAST_SPOTIFY_URL=self.current_url or "",
            AUTOSKIP=("1" if self.autoskip else "0"),
            AUTOSKIP_DELAY=str(self.autoskip_delay),
            AUTOSKIP_PENDING="0",
        )

        self.current_path = None
        self.partial_path = None
        self.current_started_at = None
        self.current_track_id = None
        self.current_url = None

    def _start(self, md):
        if self.stopping:
            return
        url = md.get("url") or ""

        if self.dedupe and url and url in self.seen_urls:
            artist = md.get("artist", "").strip()
            title = md.get("title", "").strip()
            print(f"SKIP duplicate (SPOTIFY_URL seen): {artist} - {title}")

            self._write_status(
                STATE="skipped",
                ARTIST=artist,
                TITLE=title,
                SPOTIFY_URL=url,
                LAST_RESULT="SKIP",
                LAST_DURATION="-",
                LAST_FILE="-",
                AUTOSKIP=("1" if self.autoskip else "0"),
                AUTOSKIP_DELAY=str(self.autoskip_delay),
                AUTOSKIP_PENDING="0",
            )

            self.current_track_id = md.get("trackid")
            self.current_url = url
            self._schedule_autoskip(md)
            return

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
                self.proc = start_child(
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
        self.current_path = out_path
        self.partial_path = partial
        self.current_started_at = time.monotonic()
        self.current_track_id = md["trackid"]
        self.current_url = url

        self._write_status(
            STATE="recording",
            ARTIST=md.get("artist", "").strip(),
            TITLE=md.get("title", "").strip(),
            FILE=partial,
            STARTED_AT=str(int(time.time())),
            ENCODER=process_identity(self.proc.pid),
            ENCODER_STATE="running", ENCODER_EXIT_CODE="",
            SPOTIFY_URL=url,
            AUTOSKIP=("1" if self.autoskip else "0"),
            AUTOSKIP_DELAY=str(self.autoskip_delay),
            AUTOSKIP_PENDING="0",
        )

    def _ensure_started(self):
        if (self.failed or self.stopping or not self.audio_route
                or self.playback_status != "Playing" or self.proc):
            return

        md = self.pending
        if not md.get("title"):
            md = self.get_metadata()
            self.pending = md

        if md.get("title"):
            self._start(md)

    def on_properties_changed(self, interface, changed, invalidated, sender=None):
        if (not self.owner or sender != self.owner or interface != PLAYER or not self.audio_route
                or self.failed or self.stopping):
            return

        if "PlaybackStatus" in changed:
            self.playback_status = str(changed["PlaybackStatus"])
            if self.playback_status in ("Paused", "Stopped"):
                self._finalize()
            elif self.playback_status == "Playing":
                self._ensure_started()

        if "Metadata" in changed:
            md = self.get_metadata()

            if self.autoskip_pending and md.get("trackid") != self.autoskip_track_id:
                self._clear_autoskip()

            self.pending = md

            if self.playback_status != "Playing":
                return

            if not self.proc:
                self._ensure_started()
            elif md["trackid"] and md["trackid"] != self.current_track_id:
                self._finalize()
                if not self.failed:
                    self._start(md)

    def prime(self):
        os.makedirs(self.out_dir, exist_ok=True)

        self.playback_status = self.get_playback_status()
        self.pending = self.get_metadata()
        if self.playback_status == "Playing":
            self._ensure_started()

    def shutdown(self):
        self._finalize()

    def check_encoder(self):
        if self.proc is not None and self.proc.poll() is not None:
            self._finalize()


def main():
    ap = argparse.ArgumentParser(
        description="MPRIS (PlaybackStatus+Metadata) -> split recorder with FLAC/MP3 output, tags, no timestamp filenames, dedupe by SPOTIFY_URL, and status export for trackrec-status."
    )
    ap.add_argument("--out", default="./recordings", help="Output directory")
    ap.add_argument("--source", required=True, help="Pulse/PipeWire source, e.g. rec.monitor")
    ap.add_argument("--player", required=True, help="Exact MPRIS player (e.g. spotify)")
    ap.add_argument("--comp", type=int, default=5, choices=range(0, 9), help="FLAC compression level 0..8")
    ap.add_argument("--format", default="flac", choices=("flac", "mp3"), help="Output format")
    ap.add_argument("--mp3-bitrate", default="320k", help="MP3 bitrate, e.g. 192k, 256k, 320k")
    ap.add_argument("--min-seconds", type=int, default=30, help="Drop recordings shorter than this")
    ap.add_argument("--dedupe", action="store_true", help="Skip recording if SPOTIFY_URL was already kept before (stored in <out>/.spotify_index)")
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
            r.watch_player()
            r.check_player()
        if not stopping and not r.failed:
            GLib.timeout_add(100, check_runtime)
            loop.run()
    finally:
        r.shutdown()
    return int(r.failed)


if __name__ == "__main__":
    raise SystemExit(main())
