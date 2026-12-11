import json
from pathlib import Path
from shlex import quote
import subprocess
import time

from support import FFMPEG, FFPROBE
from test_session import SessionFixture


FIXTURE_PLAYER = "org.mpris.MediaPlayer2.fixture"
PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"


class TrackBoundaryTest(SessionFixture):
    def wait_state(self, **fields):
        def matches():
            state = self.load(self.recording)
            return state if all(state.get(key) == value for key, value in fields.items()) else None
        return self.until(matches)

    def notify(self, updated, *, payload=None, invalidated=()):
        player = self.players["players"][FIXTURE_PLAYER]
        player["properties"].update(updated)
        self.update_players({"sender": player["owner"], "signal": "PropertiesChanged",
                             "args": [PLAYER_INTERFACE, updated if payload is None else payload, invalidated]})

    @staticmethod
    def metadata(number, **fields):
        return {"mpris:trackid": f"/fixture/{number}", "xesam:title": f"Track {number}",
                "xesam:artist": ["Fixture"], "xesam:url": f"fixture:track:{number}",
                "mpris:length": 2_000_000, **fields}

    def set_track(self, number, *, position=0, playback="Playing", announce=True):
        state = {"PlaybackStatus": playback, "Metadata": self.metadata(number), "Position": position}
        if announce:
            self.notify(state)
        else:
            self.players["players"][FIXTURE_PLAYER]["properties"].update(state)
            self.update_players()

    def track_started(self, number):
        return self.wait_state(STATE="recording", SPOTIFY_URL=f"fixture:track:{number}")

    def prepared_capture(self, extension="flac"):
        audio = self.audio(self.scratch / f"capture.{extension}")
        self.env.update(AUDIO_ENCODER="file-on-stop", AUDIO_CAPTURE_FILE=str(audio))
        return audio

    def hold_probe(self):
        release = self.scratch / "release-probe"
        started = self.scratch / "probe-started"
        self.stub("ffprobe", f"""
touch {quote(str(started))}
while [[ ! -e {quote(str(release))} ]]; do sleep 0.02; done
exec {quote(FFPROBE)} "$@"
""")
        return started, release

    def index_fixture(self, source, *numbers):
        verified = self.input / "verified.flac"
        verified.write_bytes(source.read_bytes())
        info = verified.stat()
        stamp = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        entries = [
            "# trackrec-complete-v1 " + json.dumps({
                "key": [f"fixture:track:{number}", 2_000_000, "Fixture", f"Track {number}"],
                "file": verified.name, "stamp": stamp,
            }) for number in numbers
        ]
        (self.input / ".spotify_index").write_text("\n".join(entries) + "\n")

    def test_play_and_metadata_are_reconciled_before_start_and_late_events_are_safe(self):
        self.set_track(1, playback="Paused", announce=False)
        runner = self.start()
        self.wait_state(STATE="paused")
        self.set_track(2)
        active = self.wait_for_audio()
        self.assertEqual(active["SPOTIFY_URL"], "fixture:track:2")
        self.notify({}, payload={"PlaybackStatus": "Paused", "Metadata": self.metadata(1)})
        self.notify({}, invalidated=["PlaybackStatus", "Metadata"])
        self.notify({"Metadata": self.metadata(2, **{"xesam:title": "Corrected title"})})
        delivered = self.scratch / "events-handled"
        self.until(lambda: delivered.exists() and delivered.read_text() == "4")
        time.sleep(0.15)
        self.assertEqual(self.load(self.recording)["FILE"], active["FILE"])
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        saved, = self.input.glob("*.flac")
        self.assertEqual(saved.name, "Fixture - Track 2.flac")
        tags = self.command(FFPROBE, "-v", "error", "-show_entries",
                            "format_tags=title,TRACKREC_SOURCE_URL,SPOTIFY_URL",
                            "-of", "json", saved, check=True)
        self.assertEqual({key.lower(): value for key, value in json.loads(tags.stdout)["format"]["tags"].items()},
                         {"title": "Track 2", "trackrec_source_url": "fixture:track:2"})

    def test_pause_resume_and_seek_keep_separate_unindexed_segments(self):
        self.prepared_capture()
        self.set_track(1, announce=False)
        runner = self.start()
        first = self.track_started(1)["FILE"]
        self.notify({"PlaybackStatus": "Paused", "Position": 1_000_000})
        self.wait_state(STATE="paused", LAST_END_REASON="pause", LAST_RESULT="PARTIAL")
        self.notify({"PlaybackStatus": "Playing"})
        second = self.track_started(1)["FILE"]
        self.assertNotEqual(second, first)
        self.players["players"][FIXTURE_PLAYER]["properties"]["Position"] = 1_500_000
        self.update_players({"sender": ":1.42", "signal": "Seeked", "args": [1_500_000]})
        third = self.wait_state(STATE="recording", LAST_END_REASON="seek", LAST_RESULT="PARTIAL")
        self.assertNotIn(third["FILE"], (first, second))
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.wait_state(LAST_END_REASON="stop", LAST_RESULT="PARTIAL")
        self.assertEqual(len(list(self.input.glob("*.flac"))), 3)
        self.assertFalse((self.input / ".spotify_index").exists())

    def test_mp3_recording_keeps_the_qualified_spotify_source_alias(self):
        source = "spotify:track:" + "0" * 22
        self.notify({"Metadata": self.metadata(1, **{"xesam:url": source}), "Position": 0})
        runner = self.start("--format", "mp3")
        self.wait_for_audio()
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        saved, = self.input.glob("*.mp3")
        tags = self.command(FFPROBE, "-v", "error", "-show_entries",
                            "format_tags=TRACKREC_SOURCE_URL,SPOTIFY_URL",
                            "-of", "json", saved, check=True)
        found = {key.lower(): value for key, value in json.loads(tags.stdout)["format"]["tags"].items()}
        self.assertEqual(found, {"trackrec_source_url": source, "spotify_url": source})

    def test_play_signal_before_metadata_waits_for_the_new_track(self):
        self.set_track(1, playback="Paused", announce=False)
        runner = self.start()
        self.wait_state(STATE="paused")
        self.notify({"PlaybackStatus": "Playing"})
        time.sleep(0.065)
        self.notify({"Metadata": self.metadata(2)})
        active = self.wait_for_audio()
        self.assertEqual(active["SPOTIFY_URL"], "fixture:track:2")
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assertNotIn("REC -> " + str(self.input / "Fixture - Track 1.flac"), self.log.read_text())

    def test_mid_track_start_is_partial_even_with_matching_duration(self):
        self.prepared_capture()
        self.set_track(1, position=800_000, announce=False)
        runner = self.start()
        self.track_started(1)
        self.set_track(2)
        state = self.wait_state(LAST_SPOTIFY_URL="fixture:track:1", LAST_RESULT="PARTIAL")
        self.assertEqual(state["LAST_END_REASON"], "track_change")
        self.assert_playable(Path(state["LAST_FILE"]))
        self.assertFalse((self.input / ".spotify_index").exists())
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_complete_recording_preserves_legacy_index_and_requires_the_verified_file(self):
        self.prepared_capture()
        index = self.input / ".spotify_index"
        legacy = "fixture:track:1\nfixture:track:old"
        index.write_text(legacy)
        self.set_track(1, announce=False)
        runner = self.start()
        self.track_started(1)
        self.set_track(2)
        saved = self.wait_state(LAST_SPOTIFY_URL="fixture:track:1", LAST_RESULT="KEEP")
        complete = Path(saved["LAST_FILE"])
        self.assert_playable(complete)
        self.assertTrue(index.read_text().startswith(legacy + "\n"))
        self.assertIn("# trackrec-complete-v1 ", index.read_text())
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

        self.set_track(1, announce=False)
        again = self.start("--autoskip", "1", "--autoskip-delay", "0")
        self.wait_state(STATE="skipped", SPOTIFY_URL="fixture:track:1")
        calls = self.scratch / "next-calls"
        self.until(lambda: calls.exists() and calls.read_text().splitlines() == [":1.42"])
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(again.wait(timeout=3), 0)

        complete.write_bytes(b"damaged after recording")
        recover = self.start("--autoskip", "1", "--autoskip-delay", "0")
        self.track_started(1)
        self.assertEqual(calls.read_text().splitlines(), [":1.42"])
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(recover.wait(timeout=3), 0)
        self.assertEqual(complete.read_bytes(), b"damaged after recording")

    def test_decoded_duration_tolerates_small_gaps_and_rejects_larger_ones(self):
        source = self.prepared_capture()
        for number, (seconds, expected) in enumerate((("1.85", "KEEP"), ("1.55", "PARTIAL")), 1):
            with self.subTest(seconds=seconds):
                cut = self.scratch / f"cut-{number}.flac"
                self.command(FFMPEG, "-v", "error", "-i", source, "-t", seconds, cut, check=True)
                self.env["AUDIO_CAPTURE_FILE"] = str(cut)
                self.set_track(number, announce=False)
                runner = self.start()
                self.track_started(number)
                self.notify({"PlaybackStatus": "Stopped"})
                result = self.wait_state(LAST_END_REASON="player_stopped", LAST_SPOTIFY_URL=f"fixture:track:{number}")
                self.assertEqual(result["LAST_RESULT"], expected)
                self.assert_playable(Path(result["LAST_FILE"]))
                self.assertEqual(self.stop().returncode, 0)
                self.assertEqual(runner.wait(timeout=3), 0)

        indexed = (self.input / ".spotify_index").read_text().splitlines()
        self.assertIn("fixture:track:1", indexed)
        self.assertNotIn("fixture:track:2", indexed)

    def test_truncated_flac_with_intact_frames_does_not_count_as_complete(self):
        source = self.prepared_capture()
        positions = self.command(FFPROBE, "-v", "error", "-select_streams", "a:0", "-show_packets",
                                 "-show_entries", "packet=pos", "-of", "csv=p=0", source, check=True)
        offsets = [int(line) for line in positions.stdout.splitlines()]
        truncated = source.read_bytes()[:offsets[len(offsets) // 2]]
        source.write_bytes(truncated)
        self.set_track(1, announce=False)
        runner = self.start()
        self.track_started(1)
        self.notify({"PlaybackStatus": "Stopped"})
        state = self.wait_state(LAST_END_REASON="player_stopped")
        self.assertEqual(state["LAST_RESULT"], "ERROR")
        self.assertNotEqual(runner.wait(timeout=6), 0)
        self.assertEqual(Path(state["LAST_FILE"]).read_bytes(), truncated)
        self.assertFalse(list(self.input.glob("*.flac")))
        self.assertFalse((self.input / ".spotify_index").exists())

    def test_mp3_coverage_uses_decoded_samples(self):
        self.prepared_capture("mp3")
        self.set_track(1, announce=False)
        runner = self.start("--format", "mp3")
        self.track_started(1)
        self.notify({"PlaybackStatus": "Stopped"})
        state = self.wait_state(LAST_RESULT="KEEP", LAST_END_REASON="player_stopped")
        self.assertEqual(state["LAST_DURATION"], "2.0")
        self.assertEqual(Path(state["LAST_FILE"]).suffix, ".mp3")
        self.assert_playable(Path(state["LAST_FILE"]))
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_old_autoskip_timer_cannot_advance_a_new_duplicate(self):
        self.index_fixture(self.prepared_capture(), 1, 2)
        self.set_track(1, announce=False)
        runner = self.start("--autoskip", "1", "--autoskip-delay", "1")
        self.wait_state(STATE="skipped", SPOTIFY_URL="fixture:track:1", AUTOSKIP_PENDING="1")
        first_scheduled = time.monotonic()
        time.sleep(0.55)
        self.set_track(2)
        self.wait_state(STATE="skipped", SPOTIFY_URL="fixture:track:2", AUTOSKIP_PENDING="1")
        time.sleep(max(0, first_scheduled + 1.17 - time.monotonic()))
        calls = self.scratch / "next-calls"
        self.assertFalse(calls.exists())
        self.until(lambda: calls.exists() and calls.read_text() == ":1.42\n")
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_pause_and_stop_cancel_pending_autoskip(self):
        self.index_fixture(self.prepared_capture(), 1)
        self.set_track(1, announce=False)
        runner = self.start("--autoskip", "1", "--autoskip-delay", "1")
        self.wait_state(STATE="skipped", AUTOSKIP_PENDING="1")
        self.notify({"PlaybackStatus": "Paused"})
        self.wait_state(STATE="paused", AUTOSKIP_PENDING="0")
        time.sleep(1.05)
        self.assertFalse((self.scratch / "next-calls").exists())
        self.notify({"PlaybackStatus": "Playing"})
        self.wait_state(STATE="skipped", AUTOSKIP_PENDING="1")
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assertFalse((self.scratch / "next-calls").exists())

    def test_autoskip_checks_current_metadata_when_the_signal_is_late(self):
        self.index_fixture(self.prepared_capture(), 1)
        self.set_track(1, announce=False)
        runner = self.start("--autoskip", "1", "--autoskip-delay", "1")
        self.wait_state(STATE="skipped", AUTOSKIP_PENDING="1")
        self.set_track(2, announce=False)
        self.track_started(2)
        self.assertFalse((self.scratch / "next-calls").exists())
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)

    def test_next_capture_starts_while_probe_is_pending_and_stop_drains_both(self):
        probe_started, release = self.hold_probe()
        self.set_track(1, announce=False)
        runner = self.start()
        first = self.wait_for_audio()
        self.notify({"Metadata": self.metadata(2, **{"xesam:title": "Track 1"})})
        self.until(probe_started.exists)
        second = self.track_started(2)
        self.assertNotEqual(first["ENCODER"]["pid"], second["ENCODER"]["pid"])
        self.assertFalse(Path(f"/proc/{first['ENCODER']['pid']}").exists())
        self.assertEqual(second["FINALIZING"], 1)
        self.assertFalse(list(self.input.glob("*.flac")))
        partial = Path(second["FILE"])
        self.until(lambda: partial.stat().st_size > 9000)

        stop = subprocess.Popen([self.trackrec, "stop"], cwd=self.scratch, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup_process, stop)
        self.until(lambda: self.load(self.session)["phase"] == "stopping")
        self.assertIsNone(stop.poll())
        release.touch()
        _, error = stop.communicate(timeout=10)
        self.assertEqual(stop.returncode, 0, error)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.wait_state(FINALIZING=0, LAST_END_REASON="stop", LAST_RESULT="PARTIAL")
        self.assertEqual({path.name for path in self.input.glob("*.flac")},
                         {"Fixture - Track 1.flac", "Fixture - Track 1 (2).flac"})
        self.assertFalse(list(self.input.glob("*.part")))
        self.assert_restored()

    def test_capture_backlog_is_bounded_and_resumes_with_current_metadata(self):
        self.prepared_capture()
        probe_started, release = self.hold_probe()
        self.set_track(1, announce=False)
        runner = self.start()
        self.track_started(1)
        self.set_track(2)
        self.until(probe_started.exists)
        self.track_started(2)
        self.set_track(3)
        self.wait_state(STATE="waiting_finalization", FINALIZING=2, FILE="")
        self.set_track(4)
        release.touch()
        self.track_started(4)
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assertEqual({path.name for path in self.input.glob("*.flac")},
                         {"Fixture - Track 1.flac", "Fixture - Track 2.flac", "Fixture - Track 4.flac"})
        self.assertFalse(list(self.input.glob("*.part")))

    def test_track_changes_during_encoder_close_use_the_latest_snapshot(self):
        self.prepared_capture()
        release = self.scratch / "encoder-release"
        self.env["AUDIO_ENCODER_STOP_GATE"] = str(release)
        self.set_track(1, announce=False)
        runner = self.start()
        self.track_started(1)
        self.set_track(2)
        self.until(release.with_suffix(".started").exists)
        self.set_track(3)
        release.touch()
        self.track_started(3)
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assertFalse((self.input / "Fixture - Track 2.flac").exists())

    def test_player_loss_publishes_partial_and_leaves_recorder_waiting(self):
        self.set_track(1, announce=False)
        runner = self.start()
        self.wait_for_audio()
        self.players["players"].pop(FIXTURE_PLAYER)
        self.update_players({"sender": "org.freedesktop.DBus", "signal": "NameOwnerChanged",
                             "args": [FIXTURE_PLAYER, ":1.42", ""]})
        state = self.wait_state(STATE="waiting_player", FINALIZING=0,
                                LAST_RESULT="PARTIAL", LAST_END_REASON="player_lost")
        self.assert_playable(Path(state["LAST_FILE"]))
        self.assertFalse((self.input / ".spotify_index").exists())
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(runner.wait(timeout=3), 0)
        self.assert_restored()
