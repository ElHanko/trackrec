from contextlib import redirect_stderr, redirect_stdout
from email.utils import formatdate
import importlib.util
import io
import json
import os
from shlex import quote
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from support import CommandTest, FFMPEG, ROOT


HAS_MUTAGEN = importlib.util.find_spec("mutagen") is not None
if HAS_MUTAGEN:
    with patch.object(sys, "path", [str(ROOT / "bin"), *sys.path]):
        from trackrec_metadata import AuthenticationError, MetadataFile, RateLimited, TemporaryProviderError
        spec = importlib.util.spec_from_file_location("spotify_backend", ROOT / "bin/trackrec-enrich-spot.py")
        spotify = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(spotify)


TRACK = "0" * 22
ALBUM = "A" * 22
ARTIST = "B" * 22
TRACK_DOCUMENT = {
    "id": TRACK, "name": "Provider Title (Extended Mix)", "duration_ms": 550,
    "artists": [{"id": ARTIST, "name": "Provider Artist"}],
    "album": {"id": ALBUM, "name": "Fixture Release", "release_date": "2025-02-19",
              "release_date_precision": "day", "total_tracks": 12, "album_type": "album",
              "images": [{"url": "https://fixture.invalid/front.png"}]},
    "external_ids": {"isrc": "DEC011234567"}, "explicit": False,
    "popularity": 0, "disc_number": 1, "track_number": 2,
}


def json_response(data):
    return io.BytesIO(json.dumps(data).encode())


def http_error(status, headers=None):
    return HTTPError("https://fixture.invalid/metadata", status, "", headers or {},
                     io.BytesIO(b"private synthetic response"))


@unittest.skipUnless(HAS_MUTAGEN and FFMPEG, "requires Mutagen and FFmpeg")
class SpotifyTest(CommandTest):
    def fixture(self, name, *tags):
        path = self.input / name
        self.command(FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                     "sine=frequency=439:duration=0.55", "-metadata", "title=Local track",
                     *(arg for tag in tags for arg in ("-metadata", tag)), path, check=True)
        return path

    def run_backend(self, *args, responses=None, credentials=True):
        calls = []

        def offline(request, timeout):
            url = request.full_url
            calls.append(url)
            if responses is None or url not in responses:
                raise AssertionError(f"unexpected test request: {url}")
            data = responses[url]
            if isinstance(data, int):
                raise http_error(data)
            return json_response(data)

        output, error = io.StringIO(), io.StringIO()
        credential = "fixture" if credentials else ""
        with (patch.object(spotify, "urlopen", side_effect=offline),
              patch.object(sys, "argv", ["trackrec-enrich-spot.py", "--sleep", "0", *map(str, args)]),
              patch.dict(os.environ, SPOTIFY_CLIENT_ID=credential, SPOTIFY_CLIENT_SECRET=credential),
              redirect_stdout(output), redirect_stderr(error)):
            code = spotify.main()
        return code, output.getvalue(), error.getvalue(), calls

    def responses(self, track=None):
        return {
            spotify.TOKEN_URL: {"access_token": "fixture-token", "expires_in": 3600},
            f"{spotify.API}/tracks/{TRACK}": TRACK_DOCUMENT if track is None else track,
            f"{spotify.API}/albums/{ALBUM}": {"label": "Fixture Label", "external_ids": {"upc": "012345678901"}},
            f"{spotify.API}/artists/{ARTIST}": {"genres": []},
            f"{spotify.API}/audio-features/{TRACK}": {"tempo": 125.75, "key": 9, "mode": 0},
        }

    def test_historical_tags_enrich_and_later_options_fill_missing_fields(self):
        for name, tag in (("old recording.flac", "SPOTIFY_URL"), ("legacy.mp3", "SpotifyURL")):
            with self.subTest(name=name):
                path = self.fixture(name, f"{tag}=spotify:track:{TRACK}")
                before = path.read_bytes()
                code, _, error, calls = self.run_backend(path, responses=self.responses())
                self.assertEqual(code, 0, error)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(calls.count(spotify.TOKEN_URL), 1)

                code, _, error, calls = self.run_backend(path, "--write", responses=self.responses())
                self.assertEqual(code, 0, error)
                saved = MetadataFile(path)
                self.assertEqual(saved.tags.values("SPOTIFY_TRACK_ID"), (TRACK,))
                self.assertEqual(saved.tags.values("SPOTIFY_TITLE"), (TRACK_DOCUMENT["name"],))
                self.assertEqual(saved.tags.values("title"), ("Local track",))
                self.assertEqual(saved.tags.values("date"), ())
                self.assertIn("SPOTIFY_ARTIST_GENRES", saved.unavailable("spotify", TRACK))
                self.assertNotIn(f"{spotify.API}/audio-features/{TRACK}", calls)

                code, _, error, calls = self.run_backend(path, "--write", credentials=False)
                self.assertEqual((code, calls), (0, []), error)
                responses = self.responses()
                del responses[f"{spotify.API}/albums/{ALBUM}"]
                del responses[f"{spotify.API}/artists/{ARTIST}"]
                code, _, error, calls = self.run_backend(path, "--write", "--set-date", "--dj", responses=responses)
                self.assertEqual(code, 0, error)
                saved = MetadataFile(path)
                self.assertEqual(saved.tags.values("date"), ("2025-02-19",))
                self.assertEqual(saved.tags.values("bpm"), ("126" if name.endswith(".mp3") else "125.75",))
                self.assertEqual(saved.tags.values("initialkey"), ("Am",))
                self.assertIn(f"{spotify.API}/audio-features/{TRACK}", calls)

                code, output, error, calls = self.run_backend(path, "--dump", "--quiet", responses=self.responses())
                self.assertEqual(code, 0, error)
                self.assertEqual(json.loads(output)["track_id"], TRACK)
                self.assertIn(f"{spotify.API}/tracks/{TRACK}", calls)

    def test_foreign_invalid_and_conflicting_references_never_lookup(self):
        for number, tags in enumerate((
            (f"SPOTIFY_URL=https://fixture.invalid/track/{TRACK}",),
            ("SPOTIFY_URL=spotify:track:bad",),
            ("TRACKREC_SOURCE_URL=file:///fixture.flac", f"SPOTIFY_URL=spotify:track:{TRACK}"),
            (f"SPOTIFY_URL=spotify:track:{TRACK}", f"SPOTIFY_TRACK_ID={'1' * 22}"),
        )):
            with self.subTest(tags=tags):
                path = self.fixture(f"fixture-{number}.flac", *tags)
                original = path.read_bytes()
                code, _, _, calls = self.run_backend(path, "--write")
                self.assertEqual((code, calls), (1, []))
                self.assertEqual(path.read_bytes(), original)

    def test_missing_and_relinked_track_results_leave_the_file_unchanged(self):
        path = self.fixture("fixture.flac", f"TRACKREC_SOURCE_URL=spotify:track:{TRACK}")
        original = path.read_bytes()
        for response, confidence in ((404, "missing"), ({**TRACK_DOCUMENT, "id": "1" * 22}, "likely")):
            code, _, error, _ = self.run_backend(path, "--write", "--force", responses=self.responses(response))
            self.assertEqual(code, 1, error)
            self.assertIn(confidence, error)
            self.assertEqual(path.read_bytes(), original)

    def test_missing_credentials_only_fail_when_lookup_is_needed(self):
        path = self.fixture("fixture.flac", f"TRACKREC_SOURCE_URL=spotify:track:{TRACK}")
        code, _, error, calls = self.run_backend(path, credentials=False)
        self.assertEqual((code, calls), (3, []))
        self.assertIn("SPOTIFY_CLIENT_ID", error)

    def test_request_options_apply_and_retry_after_is_respected(self):
        request = Request("https://fixture.invalid/metadata")
        provider = spotify.SpotifyProvider("fixture", "fixture", max_retries=0, pacing=0, quiet=True)
        with (patch.object(spotify, "urlopen", side_effect=http_error(429)) as network,
              patch.object(spotify.time, "sleep") as sleep, self.assertRaises(RateLimited)):
            provider.request(request)
        network.assert_called_once()
        sleep.assert_not_called()

        provider = spotify.SpotifyProvider("fixture", "fixture", max_retries=3, pacing=0.25, quiet=True)
        future = formatdate(10003, usegmt=True)
        with (patch.object(spotify, "urlopen", side_effect=[
                  http_error(429, {"Retry-After": future}), URLError("synthetic"), http_error(503),
                  json_response({"name": "fixture"}),
              ]) as network,
              patch.object(spotify.time, "time", return_value=10000),
              patch.object(spotify.time, "sleep") as sleep):
            self.assertEqual(provider.request(request), {"name": "fixture"})
        self.assertEqual(network.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [3, 2, 4, 0.25])

        with (patch.object(spotify, "urlopen", side_effect=http_error(429, {"Retry-After": "120"})) as network,
              patch.object(spotify.time, "sleep") as sleep, self.assertRaises(RateLimited) as limit):
            provider.request(request)
        self.assertEqual(limit.exception.retry_after, 120)
        network.assert_called_once()
        sleep.assert_not_called()

    def test_optional_auth_retries_once_but_other_failures_remain_distinct(self):
        provider = spotify.SpotifyProvider("fixture", "fixture", max_retries=0, pacing=0, quiet=True)
        with patch.object(spotify, "urlopen", side_effect=[
            json_response({"access_token": "old-token"}), json_response(TRACK_DOCUMENT), http_error(401),
            json_response({"access_token": "new-token"}), json_response({"genres": ["House"]}), http_error(403),
        ]) as network:
            match = provider.lookup(TRACK, frozenset({"genre", "bpm"}))
        self.assertEqual(match.fields, {"genre": "House", "bpm": None})
        self.assertEqual(network.call_count, 6)
        self.assertEqual(network.call_args.args[0].get_header("Authorization"), "Bearer new-token")

        fields = frozenset({"bpm"})
        for status, expected in ((503, TemporaryProviderError), (401, AuthenticationError)):
            with self.subTest(expected=expected):
                provider = spotify.SpotifyProvider("fixture", "fixture", max_retries=0, pacing=0, quiet=True)
                responses = [json_response({"access_token": "old-token"}), json_response(TRACK_DOCUMENT),
                             http_error(status)]
                if status == 401:
                    responses.extend([json_response({"access_token": "new-token"}), http_error(401)])
                with patch.object(spotify, "urlopen", side_effect=responses) as network, self.assertRaises(expected):
                    provider.lookup(TRACK, fields)
                self.assertEqual(network.call_count, 5 if expected is AuthenticationError else 3)

    def test_installed_public_cli_streams_the_directory_and_uses_the_adapter(self):
        if not all(importlib.util.find_spec(name) for name in ("dbus", "gi")):
            self.skipTest("requires installer Python dependencies")
        path = self.fixture("track with spaces.mp3", f"TRACKREC_SOURCE_URL=spotify:track:{TRACK}")
        work = self.input / ".stem-work"
        work.mkdir()
        (work / "active.mp3").write_bytes(b"unfinished test file")
        (self.input / "active.part").write_bytes(b"unfinished test file")
        index = self.input / ".spotify_index"
        index.write_text(f"spotify:track:{TRACK}\n")
        original_index = index.read_bytes()
        self.env.update(SPOTIFY_CLIENT_ID="fixture", SPOTIFY_CLIENT_SECRET="fixture",
                        XDG_RUNTIME_DIR=str(self.scratch))
        self.command(ROOT / "install.sh", "--with-enrich", check=True)
        script = self.scratch / "offline.py"
        script.write_text(
            "import io, json, os, runpy, sys, urllib.request\n"
            "from urllib.error import HTTPError\n"
            f"responses = {self.responses()!r}\n"
            "def open_fixture(request, timeout):\n"
            "    data = responses[request.full_url]\n"
            "    if isinstance(data, int):\n"
            "        raise HTTPError(request.full_url, data, '', {}, io.BytesIO())\n"
            "    return io.BytesIO(json.dumps(data).encode())\n"
            "urllib.request.urlopen = open_fixture\n"
            "sys.argv = sys.argv[1:]\n"
            "sys.path.insert(0, os.path.dirname(sys.argv[0]))\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        self.stub("python3", f"""
if [[ "$1" == -B && "${{2:-}}" == */trackrec-enrich-spot.py ]]; then
    exec {quote(sys.executable)} -B {quote(str(script))} "${{@:2}}"
fi
exec {quote(sys.executable)} "$@"
""")
        cli = self.home / ".local/bin/trackrec"
        result = self.command(cli, "enrich", self.input, "--write", "--sleep", "0", "--max-retries", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ok=1 fail=0", result.stdout)
        self.assertEqual(MetadataFile(path).tags.values("SPOTIFY_TRACK_ID"), (TRACK,))
        self.assertEqual(index.read_bytes(), original_index)
