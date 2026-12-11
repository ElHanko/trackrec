import importlib.util
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch
import zlib

from support import CommandTest, FFMPEG, ROOT


HAS_MUTAGEN = importlib.util.find_spec("mutagen") is not None
if HAS_MUTAGEN:
    with patch.object(sys, "path", [str(ROOT / "bin"), *sys.path]):
        from trackrec_metadata import MetadataFile, MetadataProvider, ProviderError, TrackMatch
        from trackrec_tags import AudioTags, Cover, picture_block
    from mutagen import id3, MutagenError
    from mutagen.flac import FLAC
    from mutagen.mp3 import MP3
    from mutagen.mp4 import MP4


def png(red):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes((0, red, 64, 128)))) + chunk(b"IEND", b""))


@unittest.skipUnless(HAS_MUTAGEN and FFMPEG, "requires Mutagen and FFmpeg")
class MetadataTest(CommandTest):
    def fixture(self, name, codec, *options):
        path = self.input / name
        self.command(FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                     "sine=frequency=438:sample_rate=48000:duration=0.55",
                     "-c:a", codec, *options, path, check=True)
        return path

    def stream_hashes(self, path):
        return tuple(self.command(
            FFMPEG, "-nostdin", "-v", "error", "-xerror", "-i", path, "-map", "0:a:0",
            "-c:a", codec, "-f", "hash", "-hash", "sha256", "-", check=True,
        ).stdout.strip() for codec in ("copy", "pcm_s32le"))

    @staticmethod
    def covers(tags):
        if tags.kind is FLAC:
            return [picture.data for picture in tags.audio.pictures]
        if tags.kind is MP3:
            return [picture.data for picture in tags.audio.tags.getall("APIC")]
        if tags.kind is MP4:
            return [bytes(value) for value in tags.audio.tags.get("covr", ())]
        return [picture_block(value).data for value in tags.audio.tags["metadata_block_picture"]]

    def test_native_tags_keep_audio_and_unmanaged_metadata_in_each_format(self):
        cover = Cover(png(10), "image/png")
        replacement = Cover(png(80), "image/png")
        values = {
            "title": "Provider title (Extended Mix)", "artist": "Künstler",
            "albumartist": "Various Artists", "album": "Release",
            "date": "2025-02-19", "tracknumber": "4/12", "discnumber": "2",
            "genre": "House", "isrc": "DEC011234567", "bpm": "127.8",
            "initialkey": "Am", "cover": replacement, "FIXTURE_RELEASE_ID": "release-09",
        }

        class FixtureProvider(MetadataProvider):
            name = "fixture"

            def search(self, query, fields):
                if query.fields["title"] != ("Local title (Extended Mix)",):
                    return TrackMatch("likely")
                return self.lookup("recording-04", fields)

            def lookup(self, identifier, fields):
                return TrackMatch("exact", identifier, {key: values[key] for key in fields})

        provider = FixtureProvider()
        fields = frozenset(values)
        formats = (
            ("flac", "fixture.flac", (), None),
            ("libmp3lame", "v23.mp3", ("-id3v2_version", "3"), 3),
            ("libmp3lame", "v24.mp3", ("-id3v2_version", "4"), 4),
            ("libvorbis", "fixture.ogg", (), None),
            ("libopus", "fixture.opus", (), None),
            ("libopus", "opus.ogg", ("-f", "opus"), None),
            ("aac", "fixture.m4a", (), None),
            ("alac", "alac.m4a", (), None),
        )
        for codec, name, options, version in formats:
            with self.subTest(codec=codec, name=name):
                path = self.fixture(name, codec, *options)
                tags = AudioTags(path)
                tags.set_text("title", ("Local title (Extended Mix)",))
                tags.set_text("PRIVATE_NOTE", ("Behalten",))
                tags.set_cover(cover)
                if version:
                    tags.audio.tags.add(id3.PRIV(owner="fixture", data=b"unmanaged frame"))
                tags.save()
                path.chmod(0o640)
                sound = self.stream_hashes(path)
                original = path.read_bytes()

                audio = MetadataFile(path)
                match = provider.search(audio.query(), fields)
                self.assertGreater(audio.apply(provider.name, match, fields), 0)
                self.assertEqual(path.read_bytes(), original)
                audio.apply(provider.name, match, fields, write=True)

                saved = MetadataFile(path)
                self.assertEqual(saved.tags.values("title"), ("Local title (Extended Mix)",))
                self.assertEqual(saved.tags.values("PRIVATE_NOTE"), ("Behalten",))
                self.assertEqual(self.covers(saved.tags), [cover.data])
                self.assertEqual(saved.query().provider_ids, {"fixture": "recording-04"})
                self.assertNotIn("title", saved.written)
                self.assertNotIn("cover", saved.written)
                self.assertEqual(saved.written["album"], ["fixture", "recording-04"])
                for key in fields - {"cover", "title", "bpm"}:
                    self.assertEqual(saved.tags.values(key), (values[key],), key)
                self.assertEqual(saved.tags.values("bpm"), ("128" if saved.tags.shared_date else "127.8",))
                if version:
                    self.assertEqual(saved.tags.audio.tags.version[1], version)
                    self.assertEqual(saved.tags.audio.tags.getall("PRIV")[0].data, b"unmanaged frame")

                forced = TrackMatch("exact", "recording-04", {
                    "title": values["title"], "cover": replacement, "album": None,
                })
                saved.apply(provider.name, forced, frozenset(forced.fields), write=True, force=True)
                final = MetadataFile(path)
                self.assertEqual(final.tags.values("title"), (values["title"],))
                self.assertEqual(final.tags.values("album"), ("Release",))
                self.assertEqual(final.tags.values("PRIVATE_NOTE"), ("Behalten",))
                self.assertEqual(self.covers(final.tags), [replacement.data])
                self.assertEqual(self.stream_hashes(path), sound)
                self.assertEqual(path.stat().st_mode & 0o777, 0o640)
                self.assertFalse(list(self.input.glob(".trackrec-tags-*.part")))

    def test_there_must_be_an_exact_match_even_with_force(self):
        path = self.fixture("fixture.flac", "flac")
        original = path.read_bytes()
        for confidence, identifier in (("likely", "release"), ("ambiguous", "release"),
                                       ("missing", ""), ("exact", "different-release")):
            with self.subTest(confidence=confidence):
                audio = MetadataFile(path)
                match = TrackMatch(confidence, identifier, {"title": "Radio Edit"})
                with self.assertRaises(ProviderError):
                    audio.apply("fixture", match, frozenset({"title"}), write=True, force=True,
                                expected_identifier="release")
                self.assertEqual(path.read_bytes(), original)

    def test_force_replaces_the_front_cover_and_keeps_other_pictures(self):
        path = self.fixture("fixture.mp3", "libmp3lame")
        front = Cover(png(20), "image/png")
        back = Cover(png(80), "image/png")
        replacement = Cover(png(140), "image/png")
        tags = AudioTags(path)
        tags.set_cover(front)
        tags.audio.tags.add(id3.APIC(encoding=3, mime=back.mime, type=id3.PictureType.COVER_BACK,
                                    desc="Back cover", data=back.data))
        tags.save()

        match = TrackMatch("exact", "id", {"cover": replacement})
        MetadataFile(path).apply("fixture", match, frozenset({"cover"}), write=True, force=True)
        frames = AudioTags(path).audio.tags.getall("APIC")
        self.assertEqual({frame.type: frame.data for frame in frames},
                         {id3.PictureType.COVER_FRONT: replacement.data, id3.PictureType.COVER_BACK: back.data})

    def test_availability_is_field_and_identifier_specific(self):
        path = self.fixture("fixture.flac", "flac")
        fields = frozenset({"genre", "album", "date"})
        first = TrackMatch("exact", "fixture-a", {"genre": None, "album": "EP"})
        MetadataFile(path).apply("fixture", first, fields, write=True)
        saved = MetadataFile(path)
        self.assertEqual(saved.pending("fixture", "fixture-a", fields), {"date"})
        self.assertEqual(saved.pending("fixture", "fixture-b", fields), {"genre", "date"})
        self.assertEqual(saved.pending("fixture", "fixture-a", fields, force=True), fields)

        second = TrackMatch("exact", "fixture-a", {"genre": "House", "album": None, "date": "2023-02-28"})
        saved.apply("fixture", second, fields, write=True, force=True)
        final = MetadataFile(path)
        self.assertEqual(final.tags.values("genre"), ("House",))
        self.assertEqual(final.tags.values("album"), ("EP",))
        self.assertEqual(final.tags.values("date"), ("2023-02-28",))
        self.assertEqual(final.unavailable("fixture", "fixture-a"), {"album"})
        self.assertEqual(final.pending("fixture", "fixture-a", fields), set())

    def test_shared_date_slot_can_refine_an_enriched_year(self):
        for name, codec in (("fixture.mp3", "libmp3lame"), ("fixture.m4a", "aac")):
            with self.subTest(name=name):
                path = self.fixture(name, codec)
                year = frozenset({"year"})
                date = frozenset({"date"})
                MetadataFile(path).apply("fixture", TrackMatch("exact", "id", {"year": "2025"}),
                                         year, write=True)
                saved = MetadataFile(path)
                self.assertEqual(saved.pending("fixture", "id", date), date)
                saved.apply("fixture", TrackMatch("exact", "id", {"date": "2025-04-02"}), date, write=True)
                current = MetadataFile(path)
                self.assertEqual(current.tags.values("date"), ("2025-04-02",))
                current.apply("fixture", TrackMatch("exact", "id", {"year": "2025"}), year, write=True, force=True)
                self.assertEqual(MetadataFile(path).tags.values("date"), ("2025-04-02",))

    def test_staged_failure_and_concurrent_input_change_preserve_the_input(self):
        path = self.fixture("fixture.flac", "flac")
        original = path.read_bytes()
        tags = AudioTags(path)
        tags.set_text("title", ("New title",))

        def partial_write(destination):
            Path(destination).write_bytes(b"partial output")
            raise MutagenError("synthetic write failure")

        with patch.object(tags.audio, "save", side_effect=partial_write), self.assertRaises(MutagenError):
            tags.save()
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(self.input.glob(".trackrec-tags-*.part")))

        def concurrent_edit(destination):
            path.write_bytes(b"concurrent replacement")
            original_save(destination)

        original_save = tags.audio.save
        with patch.object(tags.audio, "save", side_effect=concurrent_edit):
            with self.assertRaisesRegex(ValueError, "changed during enrichment"):
                tags.save()
        self.assertEqual(path.read_bytes(), b"concurrent replacement")
        self.assertFalse(list(self.input.glob(".trackrec-tags-*.part")))
