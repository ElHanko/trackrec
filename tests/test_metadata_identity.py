import importlib.util
import unittest

from support import ROOT


spec = importlib.util.spec_from_file_location("trackrec_identity", ROOT / "bin/trackrec_identity.py")
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)


class IdentityTest(unittest.TestCase):
    def test_spotify_references_require_a_supported_host_path_and_identifier(self):
        track = "Ab0" * 7 + "Z"
        for value in (
            f"spotify:track:{track}",
            f"https://open.spotify.com/track/{track}?si=fixture",
            f"https://OPEN.SPOTIFY.COM/intl-de/track/{track}/",
            f"http://open.spotify.com/embed/track/{track}",
        ):
            with self.subTest(value=value):
                self.assertEqual(identity.spotify_track_id(value), track)
        for value in (
            f"https://example.invalid/track/{track}",
            f"https://open.spotify.com.example.invalid/track/{track}",
            f"https://open.spotify.com@example.invalid/track/{track}",
            f"https://fixture@open.spotify.com/track/{track}",
            f"ftp://open.spotify.com/track/{track}",
            f"https://open.spotify.com/album/track/{track}",
            f"https://open.spotify.com/track/{track}/extra",
            f"spotify:track:extra:{track}",
            f"spotify:album:{track}",
            f"https://open.spoti\nfy.com/track/{track}",
            "https://[invalid",
            "spotify:track:tooShort",
        ):
            with self.subTest(value=value):
                self.assertIsNone(identity.spotify_track_id(value))
