import importlib.util
import io
import json
import os
import select
from shlex import quote
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from support import CommandTest, FFMPEG, ROOT
from test_metadata import png


HAS_MUTAGEN = importlib.util.find_spec("mutagen") is not None
if HAS_MUTAGEN:
    with patch.object(sys, "path", [str(ROOT / "bin"), *sys.path]):
        import trackrec_musicbrainz as mb
        from trackrec_metadata import MetadataFile, ProviderError, RateLimited, RecordingQuery
        from trackrec_tags import AudioTags, Cover


REC = "01000000-0000-4000-8000-000000000001"
OTHER = "02000000-0000-4000-8000-000000000002"
RELEASE = "03000000-0000-4000-8000-000000000003"
REISSUE = "04000000-0000-4000-8000-000000000004"
GROUP = "05000000-0000-4000-8000-000000000005"
TRACK = "06000000-0000-4000-8000-000000000006"
CODE = "DEF012400123"
ARTIST = [{"name": "Fixture Artist", "joinphrase": ""}]
EXTENDED = {"id": REC, "title": "Signal (Extended Mix)", "length": 420000, "artist-credit": ARTIST,
            "isrcs": [CODE], "genres": [{"name": "house", "count": 2}]}
RADIO = {**EXTENDED, "id": OTHER, "title": "Signal (Radio Edit)", "length": 183000, "score": 100}
ALBUM = {"id": RELEASE, "title": "Selected Signals", "date": "2024-06-07", "release-group": {"id": GROUP},
         "artist-credit": [{"name": "Various Artists", "joinphrase": ""}],
         "label-info": [{"label": {"name": "Fixture Records"}, "catalog-number": "FIX 001"}],
         "media": [{"position": 2, "tracks": [
             {"id": TRACK, "title": EXTENDED["title"], "recording": EXTENDED, "position": 3,
              "number": "C3", "length": 420000},
         ]}]}


class FixtureClient:
    def __init__(self, documents):
        self.documents = documents
        self.calls = []

    def get(self, entity, identifier="", **params):
        self.calls.append((entity, identifier, params))
        return self.documents[(entity, identifier)]


class Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def fixture_http_error(code, header=None):
    return HTTPError("https://musicbrainz.org/ws/2/recording", code, "", header or {},
                     io.BytesIO(b"private synthetic response"))


@unittest.skipUnless(HAS_MUTAGEN, "requires Mutagen")
class MusicBrainzMatchTest(CommandTest):
    def query(self, duration=419679, **tags):
        fields = {"title": (EXTENDED["title"],), "artist": ("Fixture Artist",), **tags}
        return RecordingQuery("", fields, {}, duration)

    def search(self, documents, query, fields=None):
        client = FixtureClient(documents)
        provider = mb.MusicBrainzProvider(client)
        requested = fields if fields is not None else mb.RECORDING_FIELDS | mb.RELEASE_FIELDS
        return provider.search(query, requested), client.calls

    def test_exact_recording_and_release_with_distinct_provenance(self):
        query = self.query(album=(ALBUM["title"],), date=("2024",), discnumber=("2",), tracknumber=("C3",))
        record = {**EXTENDED, "releases": [
            ALBUM, {**ALBUM, "id": REISSUE, "date": "2025-05-06"},
        ]}
        match, calls = self.search({
            ("recording", ""): {"recordings": [RADIO, EXTENDED], "count": 2},
            ("recording", REC): record, ("release", RELEASE): ALBUM,
        }, query)
        self.assertEqual(match.confidence, "exact")
        self.assertEqual(match.identifier, REC)
        self.assertEqual(match.details["release_status"], "exact")
        self.assertEqual(match.fields, {
            "title": EXTENDED["title"], "artist": "Fixture Artist", "isrc": CODE, "genre": ("house",),
            mb.RECORDING_ID: REC, mb.RELEASE_ID: RELEASE, mb.GROUP_ID: GROUP, mb.TRACK_ID: TRACK,
            "album": ALBUM["title"], "albumartist": "Various Artists", "date": "2024-06-07",
            "year": "2024-06-07", "label": ("Fixture Records",), "catalognumber": ("FIX 001",),
            "tracknumber": "3", "discnumber": "2",
        })
        self.assertEqual(match.field_sources["album"], RELEASE)
        self.assertEqual(match.field_sources["tracknumber"], TRACK)
        self.assertEqual([(entity, identifier) for entity, identifier, _ in calls],
                         [("recording", ""), ("recording", REC), ("release", RELEASE)])
        self.assertIn('recording:"Signal (Extended Mix)"', calls[0][2]["query"])

    def test_release_ambiguity_keeps_safe_recording_fields(self):
        record = {**EXTENDED, "releases": [ALBUM, {**ALBUM, "id": REISSUE, "date": ""}]}
        query = self.query(**{mb.RECORDING_ID: (REC,)}, album=(ALBUM["title"],), date=("2024-06-07",))
        match, calls = self.search({("recording", REC): record}, query)
        self.assertEqual((match.confidence, match.details["release_status"]), ("exact", "ambiguous"))
        self.assertEqual(match.fields["isrc"], CODE)
        self.assertFalse(match.fields.keys() & mb.RELEASE_FIELDS)
        self.assertEqual(len(calls), 1)

    def test_without_release_hints_a_single_release_is_not_assumed(self):
        match, _ = self.search({("recording", REC): {**EXTENDED, "releases": [ALBUM]}},
                               self.query(**{mb.RECORDING_ID: (REC,)}))
        self.assertEqual((match.confidence, match.details["release_status"]), ("exact", "unresolved"))
        self.assertNotIn(mb.RELEASE_ID, match.fields)

    def test_same_title_artist_score_or_length_are_insufficient_for_versions(self):
        same_title = {**EXTENDED, "id": OTHER, "length": 180000, "score": 100}
        cases = (
            ([EXTENDED, same_title], 2, "ambiguous"),
            ([EXTENDED], 84, "ambiguous"),
            ([{**EXTENDED, "artist-credit": [{"name": "Different Artist"}], "score": 100}], 1, "missing"),
            ([{**EXTENDED, "disambiguation": "2025 remaster"}], 1, "likely"),
            ([RADIO], 1, "missing"),
            ([], 0, "missing"),
        )
        for records, count, expected in cases:
            with self.subTest(count=count, expected=expected):
                match, calls = self.search({("recording", ""): {"recordings": records, "count": count}}, self.query())
                self.assertEqual(match.confidence, expected)
                self.assertEqual(match.fields, {})
                self.assertEqual(len(calls), 1)

    def test_recording_duration_accepts_capture_gap_without_choosing_an_edit_by_score(self):
        docs = {("recording", ""): {"recordings": [EXTENDED], "count": 1}, ("recording", REC): EXTENDED}
        for duration, outcome in ((419679, "exact"), (419000, "exact"), (418999, "likely"), (183000, "likely")):
            with self.subTest(duration=duration):
                match, _ = self.search(docs, self.query(duration), mb.RECORDING_FIELDS)
                self.assertEqual(match.confidence, outcome)

    def test_isrc_lookup_uses_the_agreeing_recording_and_preserves_a_release_boundary(self):
        match, calls = self.search({
            ("recording", ""): {"recordings": [RADIO, EXTENDED], "count": 2},
            ("recording", REC): EXTENDED,
        }, self.query(500, isrc=("DE-F01-24-00123",)))
        self.assertEqual(match.identifier, REC)
        self.assertEqual(match.fields["isrc"], CODE)
        self.assertEqual(calls[0][2]["query"], f"isrc:{CODE}")
        self.assertFalse(match.fields.keys() & mb.RELEASE_FIELDS)

    def test_release_track_id_and_recording_id_are_different_entities(self):
        query = RecordingQuery("", {mb.TRACK_ID: (TRACK,), mb.GROUP_ID: (GROUP,)}, {}, 500)
        match, calls = self.search({
            ("release", ""): {"releases": [ALBUM], "release-count": 1},
            ("recording", REC): EXTENDED,
        }, query)
        self.assertEqual(match.confidence, "exact")
        self.assertEqual(calls[0][2]["track"], TRACK)
        self.assertEqual(match.fields[mb.RECORDING_ID], REC)
        self.assertEqual(match.fields[mb.TRACK_ID], TRACK)
        self.assertEqual(match.fields[mb.RELEASE_ID], RELEASE)
        self.assertEqual(match.fields[mb.GROUP_ID], GROUP)

    def test_known_release_does_not_guess_one_of_two_track_positions(self):
        second = {**ALBUM["media"][0]["tracks"][0], "id": REISSUE, "position": 6}
        repeated = {**ALBUM, "media": [
            {"position": 2, "tracks": [*ALBUM["media"][0]["tracks"], second]},
        ]}
        query = self.query(**{mb.RELEASE_ID: (RELEASE,), mb.RECORDING_ID: (REC,)})
        match, _ = self.search({("release", RELEASE): repeated, ("recording", REC): EXTENDED}, query)
        self.assertEqual((match.details["release_status"], match.details["track_status"]), ("exact", "ambiguous"))
        self.assertEqual(match.fields["album"], ALBUM["title"])
        self.assertFalse(match.fields.keys() & {mb.TRACK_ID, "tracknumber", "discnumber"})

    def test_conflicting_or_false_ids_are_rejected_before_fetching(self):
        candidates = [
            RecordingQuery(f"https://musicbrainz.org/recording/{OTHER}", {mb.RECORDING_ID: (REC,)}, {}, 0),
            RecordingQuery("", {mb.RECORDING_ID: ("not-an-id",)}, {}, 0),
        ]
        client = FixtureClient({})
        provider = mb.MusicBrainzProvider(client)
        for query in candidates:
            with self.subTest(query=query), self.assertRaises(ProviderError):
                provider.search(query, mb.RECORDING_FIELDS)
        self.assertEqual(client.calls, [])
        foreign = RecordingQuery(f"https://fixture.invalid/recording/{REC}", {}, {}, 0)
        self.assertEqual(provider.search(foreign, mb.RECORDING_FIELDS).confidence, "missing")

    def test_http_retries_and_independent_clients_use_the_shared_request_interval(self):
        lock = self.scratch / "rate.lock"
        clock = Clock()
        calls = []
        prior = mb.MusicBrainzClient(interval=2, lock_path=lock)
        current = mb.MusicBrainzClient(max_retries=2, lock_path=lock)
        effects = [{"id": REC}, fixture_http_error(503, {"Retry-After": "3"}),
                   URLError("synthetic transport"), {"id": OTHER}]

        def offline(request, timeout):
            self.assertEqual(request.get_header("User-agent"), mb.USER_AGENT)
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.get_header("Authorization"))
            calls.append(clock.now)
            response = effects.pop(0)
            if isinstance(response, Exception):
                raise response
            return io.BytesIO(json.dumps(response).encode())

        prior.open = current.open = offline
        with patch.object(mb, "time", clock):
            self.assertEqual(prior.get("recording", REC), {"id": REC})
            self.assertEqual(current.get("recording", OTHER), {"id": OTHER})
            self.assertEqual(current.get("recording", OTHER), {"id": OTHER})
        self.assertEqual(calls, [100, 101, 104, 106])
        self.assertFalse(effects)

    def test_long_service_wait_and_malformed_response_are_distinct(self):
        clock = Clock()
        client = mb.MusicBrainzClient(max_retries=2, lock_path=self.scratch / "rate.lock")
        with patch.object(mb, "time", clock), patch.object(
            client, "open", side_effect=fixture_http_error(503, {"Retry-After": "120"}),
        ) as transport, self.assertRaises(RateLimited) as error:
            client.get("recording", REC)
        transport.assert_called_once()
        self.assertEqual(error.exception.retry_after, 120)
        self.assertEqual(clock.now, 100)
        with patch.object(mb, "time", clock), patch.object(
            client, "open", return_value=io.BytesIO(b"not json"),
        ) as transport, self.assertRaisesRegex(ProviderError, "invalid MusicBrainz JSON"):
            client.get("recording", REC)
        transport.assert_called_once()

    def test_redirected_musicbrainz_identifier_leaves_the_lookup_unresolved(self):
        client = mb.MusicBrainzClient(lock_path=self.scratch / "rate.lock")
        redirect = fixture_http_error(301, {"Location": f"{mb.API}/recording/{OTHER}"})
        with patch.object(client, "open", side_effect=redirect) as transport:
            with self.assertRaisesRegex(ProviderError, "MusicBrainz HTTP 301"):
                client.get("recording", REC)
        transport.assert_called_once()


@unittest.skipUnless(HAS_MUTAGEN and FFMPEG, "requires Mutagen and FFmpeg")
class MusicBrainzFileTest(CommandTest):
    def audio_fixture(self, name):
        path = self.input / name
        self.command(FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.55",
                     path, check=True)
        return path

    def hashes(self, path):
        return [self.command(FFMPEG, "-nostdin", "-v", "error", "-xerror", "-i", path, "-map", "0:a:0",
                             "-c:a", codec, "-f", "hash", "-hash", "sha256", "-", check=True).stdout
                for codec in ("copy", "pcm_s32le")]

    def test_picard_identifiers_and_release_tags_round_trip_without_audio_changes(self):
        from mutagen.id3 import ID3
        from mutagen.mp4 import MP4

        cover = Cover(png(42), "image/png")
        for name in ("fixture.flac", "fixture.mp3", "fixture.m4a", "fixture.opus", "fixture.ogg"):
            with self.subTest(name=name):
                path = self.audio_fixture(name)
                tags = AudioTags(path)
                tags.set_text(mb.RECORDING_ID, (REC,))
                tags.set_text(mb.RELEASE_ID, (RELEASE,))
                tags.set_text("TRACKREC_SOURCE_URL", ("file:///fixture",))
                tags.set_text("SPOTIFY_TRACK_ID", ("0" * 22,))
                tags.set_text("title", ("Local title",))
                tags.set_text("PRIVATE_NOTE", ("Keep this",))
                tags.set_cover(cover)
                tags.save()
                before, sound = path.read_bytes(), self.hashes(path)
                audio = MetadataFile(path)
                provider = mb.MusicBrainzProvider(FixtureClient({
                    ("recording", REC): EXTENDED, ("release", RELEASE): ALBUM,
                }))
                fields = mb.RECORDING_FIELDS | mb.RELEASE_FIELDS
                match = provider.search(audio.query(), fields)
                audio.apply(provider.name, match, fields)
                self.assertEqual(before, path.read_bytes())
                audio.apply(provider.name, match, fields, write=True)
                saved = MetadataFile(path)
                self.assertEqual(saved.tags.values("title"), ("Local title",))
                self.assertEqual(saved.tags.values("PRIVATE_NOTE"), ("Keep this",))
                self.assertEqual(saved.tags.values("TRACKREC_SOURCE_URL"), ("file:///fixture",))
                self.assertEqual(saved.tags.values("SPOTIFY_TRACK_ID"), ("0" * 22,))
                self.assertEqual(saved.tags.values(mb.TRACK_ID), (TRACK,))
                self.assertEqual(saved.tags.values("label"), ("Fixture Records",))
                self.assertEqual(saved.tags.values("catalognumber"), ("FIX 001",))
                self.assertEqual(saved.tags.values("date"), ("2024-06-07",))
                self.assertEqual(saved.written["date"], ["musicbrainz", RELEASE])
                self.assertEqual(saved.written["discnumber"], ["musicbrainz", TRACK])
                self.assertTrue(saved.tags.has_cover())
                self.assertEqual(self.hashes(path), sound)
                if path.suffix == ".mp3":
                    native = ID3(path)
                    self.assertEqual(native["UFID:http://musicbrainz.org"].data, REC.encode())
                    self.assertEqual(native["TXXX:MusicBrainz Release Track Id"].text, [TRACK])
                    self.assertEqual(native["TPUB"].text, ["Fixture Records"])
                    self.assertEqual(native.getall("APIC")[0].data, cover.data)
                if path.suffix == ".m4a":
                    native = MP4(path).tags
                    self.assertEqual(bytes(native["----:com.apple.iTunes:MusicBrainz Track Id"][0]), REC.encode())
                    self.assertEqual(bytes(native["covr"][0]), cover.data)

    def test_force_on_an_ambiguous_release_preserves_existing_release_tags_and_cover(self):
        path = self.audio_fixture("fixture.flac")
        cover = Cover(png(55), "image/png")
        tags = AudioTags(path)
        tags.set_text(mb.RECORDING_ID, (REC,))
        tags.set_text("album", (ALBUM["title"],))
        tags.set_text("date", ("2024",))
        tags.set_text("label", ("Original Label",))
        tags.set_cover(cover)
        tags.save()
        audio = MetadataFile(path)
        record = {**EXTENDED, "releases": [ALBUM, {**ALBUM, "id": REISSUE, "date": "2024-09-10"}]}
        provider = mb.MusicBrainzProvider(FixtureClient({("recording", REC): record}))
        fields = mb.RECORDING_FIELDS | mb.RELEASE_FIELDS
        match = provider.search(audio.query(), fields)
        self.assertEqual(match.details["release_status"], "ambiguous")
        audio.apply(provider.name, match, fields, write=True, force=True)
        saved = MetadataFile(path)
        self.assertEqual(saved.tags.values("date"), ("2024",))
        self.assertEqual(saved.tags.values("label"), ("Original Label",))
        self.assertEqual(saved.tags.values("isrc"), (CODE,))
        self.assertEqual(saved.tags.audio.pictures[0].data, cover.data)

    def test_historical_source_aliases_remain_local_and_neutral_source_takes_precedence(self):
        historical = "spotify:track:" + "0" * 22
        neutral = "file:///original.flac"
        for name, tag in (("legacy.flac", "SPOTIFY_URL"), ("legacy.mp3", "SPOTIFYURL")):
            with self.subTest(name=name):
                path = self.audio_fixture(name)
                tags = AudioTags(path)
                tags.set_text(tag, (historical,))
                tags.set_text(mb.RECORDING_ID, (REC,))
                tags.save()
                before = path.read_bytes()
                audio = MetadataFile(path)
                self.assertEqual(audio.query().source_url, historical)
                client = FixtureClient({("recording", REC): EXTENDED})
                provider = mb.MusicBrainzProvider(client)
                self.assertEqual(provider.search(audio.query(), mb.RECORDING_FIELDS).identifier, REC)
                self.assertEqual([(entity, identifier) for entity, identifier, _ in client.calls],
                                 [("recording", REC)])
                self.assertNotIn(historical, str(client.calls))
                self.assertEqual(path.read_bytes(), before)
                audio.tags.set_text("TRACKREC_SOURCE_URL", (neutral,))
                audio.tags.save()
                self.assertEqual(MetadataFile(path).query().source_url, neutral)
                self.assertEqual(MetadataFile(path).tags.values(tag), (historical,))

    def test_cli_reports_a_finished_track_while_the_next_lookup_is_pending(self):
        for name, identifier in (("first.flac", REC), ("second.flac", OTHER)):
            tags = AudioTags(self.audio_fixture(name))
            tags.set_text(mb.RECORDING_ID, (identifier,))
            tags.save()
        self.env["PYTHONPATH"] = os.pathsep.join(map(str, (self.scratch, ROOT / "bin")))
        (self.scratch / "sitecustomize.py").write_text(
            "import sys\n"
            "import trackrec_musicbrainz as mb\n"
            "def fixture(self, url):\n"
            f"    if url.startswith(mb.API + '/recording/{OTHER}?'):\n"
            "        sys.stdin.read(1)\n"
            "        return None\n"
            f"    assert url.startswith(mb.API + '/recording/{REC}?')\n"
            f"    return {dict(EXTENDED, length=550)!r}\n"
            "mb.MusicBrainzClient.request = fixture\n"
        )
        with subprocess.Popen(
            [ROOT / "bin/trackrec", "enrich", "--provider", "musicbrainz", self.input],
            env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            ready, _, _ = select.select([process.stdout], [], [], 5)
            line = process.stdout.readline() if ready else b""
            _, stderr = process.communicate(input=b"\n", timeout=10)
        self.assertIn(f"[exact] MusicBrainz recording {REC}".encode(), line)
        self.assertIn(b"[missing]", stderr)
        self.assertEqual(process.returncode, 1)

    def test_installed_public_cli_selects_musicbrainz_without_using_spotify(self):
        if not all(importlib.util.find_spec(name) for name in ("dbus", "gi")):
            self.skipTest("requires installer dependencies")
        self.env["XDG_RUNTIME_DIR"] = str(self.scratch)
        self.command(ROOT / "install.sh", "--with-enrich", check=True)
        config = self.home / ".config/trackrec/trackrec.conf"
        config.write_text(f"TRACKREC_OUTDIR={quote(str(self.input))}\nTRACKREC_ENRICH_PROVIDER=musicbrainz\n")
        config.with_name(".env").write_text('SPOTIFY_CLIENT_ID="invalid optional Spotify config\n')
        path = self.audio_fixture("fixture with spaces.flac")
        tags = AudioTags(path)
        tags.set_text(mb.RECORDING_ID, (REC,))
        source = "spotify:track:" + "0" * 22
        tags.set_text("SPOTIFY_URL", (source,))
        tags.set_text("SPOTIFY_TRACK_ID", ("0" * 22,))
        tags.set_text("SPOTIFY_LABEL", ("Existing label",))
        tags.set_text("TRACKREC_METADATA", (json.dumps({
            "fields": {"SPOTIFY_LABEL": ["spotify", "0" * 22]},
            "providers": {"spotify": {"id": "0" * 22, "unavailable": ["genre"]}},
        }),))
        cover = Cover(png(42), "image/png")
        tags.set_cover(cover)
        tags.save()
        before = path.read_bytes()
        sound = self.hashes(path)
        index = self.input / ".spotify_index"
        index.write_text(source + "\n")
        working = self.input / ".stem-work"
        working.mkdir()
        (working / "unfinished.flac").write_bytes(b"unfinished test file")
        (self.input / "active.part").write_bytes(b"unfinished test file")

        script = self.scratch / "offline.py"
        script.write_text(
            "import json, os, runpy, sys\n"
            "sys.argv = sys.argv[1:]\n"
            "sys.path.insert(0, os.path.dirname(sys.argv[0]))\n"
            "import trackrec_musicbrainz as mb\n"
            "def fixture(self, url):\n"
            f"    assert url.startswith(mb.API + '/recording/{REC}?')\n"
            f"    return {EXTENDED!r}\n"
            "mb.MusicBrainzClient.request = fixture\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        self.stub("python3", f"""
if [[ "$1" == -B && "${{2:-}}" == -u && "${{3:-}}" == */trackrec-enrich-musicbrainz.py ]]; then
    exec {quote(sys.executable)} -B -u {quote(str(script))} "${{@:3}}"
fi
[[ "${{2:-}}" != */trackrec-enrich-spot.py ]] || exit 99
exec {quote(sys.executable)} "$@"
""")
        cli = self.home / ".local/bin/trackrec"
        dry = self.command(cli, "enrich", "--dump", "--quiet", check=True)
        self.assertEqual(json.loads(dry.stdout)["confidence"], "exact")
        self.assertEqual(path.read_bytes(), before)
        config.write_text(f"TRACKREC_OUTDIR={quote(str(self.input))}\nTRACKREC_ENRICH_PROVIDER=spotify\n")
        result = self.command(cli, "enrich", "--provider=musicbrainz", self.input, "--write", check=True)
        self.assertIn("Done: ok=1 fail=0", result.stdout)
        saved = MetadataFile(path)
        self.assertEqual(saved.tags.values("isrc"), (CODE,))
        self.assertEqual(saved.tags.values("SPOTIFY_TRACK_ID"), ("0" * 22,))
        self.assertEqual(saved.tags.values("SPOTIFY_LABEL"), ("Existing label",))
        self.assertEqual(saved.written["SPOTIFY_LABEL"], ["spotify", "0" * 22])
        self.assertEqual(saved.unavailable("spotify", "0" * 22), {"genre"})
        self.assertEqual(saved.query().source_url, source)
        self.assertEqual(saved.tags.audio.pictures[0].data, cover.data)
        self.assertEqual(index.read_text(), source + "\n")
        self.assertEqual(self.hashes(path), sound)
        invalid = self.command(cli, "enrich", "--provider", "unknown", path)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("Unknown metadata provider", invalid.stderr)
