import json
import shlex
import stat
import unittest

from support import CommandTest, FFMPEG, FFPROBE, ROOT


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg and ffprobe are required for audio fixtures")
class NormalizeTest(CommandTest):
    def normalize(self, *args):
        return self.command(ROOT / "bin/trackrec", "normalize", *args)

    def assert_no_temporary_output(self):
        self.assertEqual(list(self.input.glob(".trackrec-normalize.*")), [])

    def test_dry_run_with_replace_uses_manual_targets_and_creates_no_file(self):
        source = self.audio(self.input / "short.flac")
        original = source.read_bytes()
        for name in ("ffmpeg", "ffprobe", "mktemp"):
            self.stub(name, "exit 7")
        result = self.normalize(
            source, "--replace", "--preset", "safe",
            "--target-i", "-9", "--target-tp", "-1.0", "--target-lra", "6",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("loudnorm=I=-9:TP=-1.0:LRA=6", result.stdout)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(list(self.input.iterdir()), [source])

    def test_short_flac_is_replaced_at_input_rate_with_original_permissions(self):
        source = self.audio(self.input / "short fixture.flac")
        source.chmod(0o640)
        before = source.stat()

        result = self.normalize(source, "--write", "--replace")

        self.assertEqual(result.returncode, 0, result.stderr)
        after = source.stat()
        self.assertNotEqual(before.st_ino, after.st_ino)
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o640)
        self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))
        probe = json.loads(self.command(
            FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", source,
            check=True,
        ).stdout)
        self.assertEqual(probe["streams"][0]["sample_rate"], "44100")
        self.assertAlmostEqual(float(probe["streams"][0]["duration"]), 2, places=2)
        self.assertEqual(probe["format"]["tags"]["title"], "TrackRec fixture")
        self.assert_no_temporary_output()

    def test_failed_write_or_validation_preserves_original(self):
        source = self.audio(self.input / "original.flac")
        original = source.read_bytes()
        for cmd, body, message in (
            ("ffmpeg", 'printf partial > "${@: -1}"; exit 7', "FFmpeg failed"),
            ("ffmpeg", "exit 0", "output validation failed"),
            ("ffprobe", f'[[ "$*" == *-count_packets* ]] && exit 7\nexec {shlex.quote(FFPROBE)} "$@"',
             "output validation failed"),
            ("mktemp", "exit 7", "could not create a temporary output"),
            ("cp", "exit 7", "could not preserve input permissions"),
            ("mv", "exit 7", "could not replace input"),
        ):
            with self.subTest(command=cmd, message=message):
                stub = self.stub(cmd, body)
                try:
                    result = self.normalize(source, "--write", "--replace")
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertIn("ok=0 fail=1", result.stdout)
                    self.assertEqual(source.read_bytes(), original)
                    self.assert_no_temporary_output()
                finally:
                    stub.unlink()

    def test_existing_copy_and_dangling_symlink_are_not_overwritten(self):
        source = self.audio(self.input / "track.flac")
        original = source.read_bytes()
        destination = self.input / "track.normalized.flac"
        destination.write_bytes(b"existing output")

        result = self.normalize(source, "--write")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(destination.read_bytes(), b"existing output")

        destination.unlink()
        missing = self.input / "missing.flac"
        destination.symlink_to(missing)
        result = self.normalize(source, "--write")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(destination.readlink(), missing)
        self.assertFalse(missing.exists())
        self.assertEqual(source.read_bytes(), original)
        self.assert_no_temporary_output()

    def test_replace_refuses_a_symlink(self):
        source = self.audio(self.input / "track.flac")
        original = source.read_bytes()
        link = self.input / "alias.flac"
        link.symlink_to(source)

        result = self.normalize(link, "--write", "--replace")

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(link.readlink(), source)
        self.assertEqual(source.read_bytes(), original)
        self.assert_no_temporary_output()

    def test_replace_refuses_to_drop_extra_audio_streams(self):
        source = self.input / "multitrack.m4a"
        self.command(
            FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2",
            "-map", "0:a", "-map", "0:a", "-c:a", "aac", source, check=True,
        )
        original = source.read_bytes()

        result = self.normalize(source, "--write", "--replace")

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("single audio stream", result.stderr)
        self.assertEqual(source.read_bytes(), original)
        self.assert_no_temporary_output()

    def test_copy_does_not_clobber_a_destination_created_while_encoding(self):
        source = self.audio(self.input / "track.flac")
        destination = self.input / "track.normalized.flac"
        self.stub(
            "ffmpeg", f'{self.real_ffmpeg()} "$@" || exit $?\n'
            f"printf 'concurrent result' > {shlex.quote(str(destination))}",
        )

        result = self.normalize(source, "--write")

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(destination.read_bytes(), b"concurrent result")
        self.assert_no_temporary_output()

    def test_replace_refuses_an_input_changed_while_encoding(self):
        source = self.audio(self.input / "track.flac")
        original = source.read_bytes()
        self.stub(
            "ffmpeg", f'{self.real_ffmpeg()} "$@" || exit $?\n'
            f"printf 'source edit' >> {shlex.quote(str(source))}",
        )

        result = self.normalize(source, "--write", "--replace")

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("input changed", result.stderr)
        self.assertEqual(source.read_bytes(), original + b"source edit")
        self.assert_no_temporary_output()

    def test_batch_counts_an_invalid_file_without_losing_a_valid_copy(self):
        invalid = self.input / "invalid.flac"
        invalid.write_bytes(b"not audio")
        source = self.audio(self.input / "track.flac", rate=48000)
        original = source.read_bytes()

        result = self.normalize(self.input, "--write")

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ok=1 fail=1", result.stdout)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(invalid.read_bytes(), b"not audio")
        output = self.input / "track.normalized.flac"
        probe = self.command(
            FFPROBE, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate",
            "-of", "csv=p=0", output, check=True,
        )
        self.assertEqual(probe.stdout.strip(), "48000")
        self.assert_no_temporary_output()

    def test_directory_scan_skips_copies_with_a_source_and_stem_work(self):
        source = self.audio(self.input / "fixture.flac")
        copy = self.input / "fixture.DJ.flac"
        copy.write_bytes(source.read_bytes())
        remix = self.input / "fixture.DJ.remix.flac"
        remix.write_bytes(source.read_bytes())
        work = self.input / ".stem-work"
        work.mkdir()
        (work / "bass.flac").write_bytes(source.read_bytes())

        result = self.normalize(self.input, "--suffix", "DJ")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Input : {source}", result.stdout)
        self.assertIn(f"Input : {remix}", result.stdout)
        self.assertNotIn(f"Input : {copy}", result.stdout)
        self.assertNotIn("bass.flac", result.stdout)
        explicit = self.normalize(copy, "--suffix", "DJ")
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertIn(f"Input : {copy}", explicit.stdout)

    def test_batch_reports_directory_scan_failure(self):
        source = self.audio(self.input / "track.flac")
        self.stub("find", f"printf '%s\\0' {shlex.quote(str(source))}\nexit 7")

        result = self.normalize(self.input, "--write")

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ok=1 fail=1", result.stdout)
        self.assertIn("could not scan", result.stderr)
