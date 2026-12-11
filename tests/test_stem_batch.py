import json
import shutil
import struct
import unittest

from support import CommandTest, FFMPEG, FFPROBE, ROOT


DOCKER_STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shutil
import sys

args = sys.argv[1:]
with Path(os.environ["DOCKER_CALLS"]).open("a") as log:
    print(json.dumps(args), file=log)
if args[:2] == ["image", "inspect"]:
    raise SystemExit(int(args[2] == os.environ.get("TEST_MISSING_IMAGE")))
if args[0] == "build":
    raise SystemExit(0)
if args[0] != "run":
    raise SystemExit("Unexpected Docker operation")
if "python3" in args:
    raise SystemExit(0)

mount = next(
    args[index + 1].split(":/output")[0]
    for index, value in enumerate(args) if value == "-v" and ":/output" in args[index + 1]
)
mount = Path(mount)
failure = os.environ.get("TEST_DOCKER_FAILURE")
if "ffprobe" in args:
    file = mount / Path(args[-1]).name
    phase = "existing-probe" if mount == Path(os.environ["TEST_OUTPUT"]) else "new-probe"
    if file.name == "archive":
        phase = "wav-probe"
    if failure == phase:
        raise SystemExit(7)
    ffprobe_args = args[args.index("ffprobe") + 2:-1]
    os.execv(os.environ["TEST_FFPROBE"], ["ffprobe", *ffprobe_args, str(file)])
elif "--model_file_dir" in args:
    if failure == "separator" or f"/input/{failure}" in args:
        raise SystemExit(7)
    names = json.loads(args[args.index("--custom_output_names") + 1])
    for role, name in names.items():
        if failure != "missing-role" or role != "bass":
            shutil.copyfile(os.environ["TEST_COMPONENT"], mount / f"{name}.flac")
    if failure == "missing-role":
        shutil.copyfile(os.environ["TEST_COMPONENT"], mount / "decoy bass.flac")
elif "create" in args:
    file = mount / Path(args[-1]).name
    if failure == "stemgen":
        file.write_bytes(b"partial output")
        raise SystemExit(7)
    shutil.copyfile(os.environ["TEST_RESULT"], file)
else:
    raise SystemExit("Unrecognised run")
"""


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg and ffprobe are required for audio fixtures")
class StemBatchTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.output = self.scratch / "output"
        self.output.mkdir()
        self.batch = self.scratch / "stem-batch.sh"
        shutil.copy2(ROOT / "scripts/stem-batch.sh", self.batch)
        docker = self.bin / "docker"
        docker.write_text(DOCKER_STUB, encoding="utf-8")
        docker.chmod(0o755)
        self.calls_file = self.scratch / "docker.jsonl"
        self.result = self.scratch / "five-tracks.mp4"
        self.component = self.audio(self.scratch / "component.flac")
        self.make_mp4(self.result, streams=5)
        self.env.update(
            BUILD="0", GPU_PROFILE="modern", DOCKER_CALLS=str(self.calls_file),
            TEST_OUTPUT=str(self.output), TEST_COMPONENT=str(self.component),
            TEST_RESULT=str(self.result), TEST_FFPROBE=FFPROBE,
        )

    def make_mp4(self, path, streams):
        self.command(
            FFMPEG, "-nostdin", "-v", "error", "-i", self.component,
            *(["-map", "0:a:0"] * streams), "-c:a", "aac", path, check=True,
        )
        return path

    def stems(self):
        return self.command(self.batch, "--input-dir", self.input, "--output-dir", self.output)

    def test_build_zero_requires_local_images_for_both_profiles(self):
        self.audio(self.input / "fixture.flac")
        for profile, image in (("pascal", "audio-separator:pascal-cu118"),
                               ("modern", "audio-separator:modern-cu124"),
                               ("modern", "aclmb/stemgen:v0.4.0-cuda")):
            with self.subTest(profile=profile, image=image):
                self.env.update(GPU_PROFILE=profile, TEST_MISSING_IMAGE=image)
                self.calls_file.unlink(missing_ok=True)
                result = self.stems()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(image, result.stderr)
                self.assertTrue(all(call[:2] == ["image", "inspect"] for call in self.docker_calls()))

    def test_explicit_build_selects_the_versioned_recipe_for_each_profile(self):
        build_dir = self.scratch / ".build"
        shutil.copytree(ROOT / "scripts/.build", build_dir)
        self.audio(self.input / "fixture.flac")
        for profile, recipe, version in (("pascal", "pascal", "0.44.1"),
                                         ("modern", "modern-cu124", "0.44.2")):
            with self.subTest(profile=profile):
                path = build_dir / recipe / "Dockerfile"
                before = path.read_bytes()
                self.env.update(GPU_PROFILE=profile, BUILD="1")
                result = self.stems()
                self.assertEqual(result.returncode, 0, result.stderr)
                build = next(call for call in self.docker_calls() if call[0] == "build")
                self.assertEqual(build[-1], str(path.parent))
                self.assertIn(f"AUDIO_SEPARATOR_VERSION={version}", build)
                self.assertEqual(path.read_bytes(), before)
                self.calls_file.unlink()
                (self.output / "fixture.stem.mp4").unlink()

    def docker_calls(self):
        return [json.loads(row) for row in self.calls_file.read_text(encoding="utf-8").splitlines()]

    def assert_no_temporary_outputs(self):
        self.assertEqual(list(self.output.glob(".trackrec-stem.*")), [])
        work = self.input / ".stem-work"
        self.assertEqual(list(work.iterdir()), [])

    def test_exact_role_paths_are_independent_of_words_in_the_source_name(self):
        source = self.audio(self.input / "[Bass Drums Other Vocals].flac")

        result = self.stems()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ok=1 skipped=0 fail=0", result.stdout)
        args = next(call for call in self.docker_calls() if "create" in call)
        for flag, name in (("drum", "drums"), ("bass", "bass"), ("other", "other"), ("vocal", "vocals")):
            self.assertEqual(args[args.index(f"--{flag}") + 1], f"/stems/{name}.flac")
        output = self.output / f"{source.stem}.stem.mp4"
        self.assertEqual(output.read_bytes(), self.result.read_bytes())
        self.assert_no_temporary_outputs()

    def test_existing_valid_result_is_skipped(self):
        self.audio(self.input / "track.flac")
        dest = self.output / "track.stem.mp4"
        shutil.copyfile(self.result, dest)
        before = dest.stat().st_ino

        result = self.stems()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ok=0 skipped=1 fail=0", result.stdout)
        self.assertEqual(dest.stat().st_ino, before)
        self.assertFalse(any("create" in call for call in self.docker_calls()))

    def test_failed_probe_keeps_a_valid_existing_result(self):
        self.audio(self.input / "track.flac")
        dest = self.output / "track.stem.mp4"
        shutil.copyfile(self.result, dest)
        self.env["TEST_DOCKER_FAILURE"] = "existing-probe"

        result = self.stems()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ok=0 skipped=0 fail=1", result.stdout)
        self.assertIn("bleibt erhalten", result.stderr)
        self.assertEqual(dest.read_bytes(), self.result.read_bytes())
        self.assertFalse(any("--model_file_dir" in call for call in self.docker_calls()))
        self.assert_no_temporary_outputs()

    def test_failed_replacement_preserves_the_previous_result(self):
        self.audio(self.input / "track.flac")
        dest = self.make_mp4(self.output / "track.stem.mp4", streams=4)
        before = dest.read_bytes()
        inode = dest.stat().st_ino
        for failure, message in (
            ("separator", "Separation fehlgeschlagen"),
            ("missing-role", "Stem fehlt oder ist leer (bass)"),
            ("stemgen", "Stemgen fehlgeschlagen"),
            ("new-probe", "Neue Stem-Datei konnte nicht"),
            ("invalid-result", "Neue Stem-Datei konnte nicht"),
            ("mktemp", "Arbeitsverzeichnis konnte nicht"),
            ("mv", "Vorhandene Stem-Datei konnte nicht ersetzt"),
        ):
            with self.subTest(failure=failure):
                self.env["TEST_DOCKER_FAILURE"] = failure
                self.env["TEST_RESULT"] = str(dest if failure == "invalid-result" else self.result)
                stub = self.stub(failure, "exit 7") if failure in ("mktemp", "mv") else None
                try:
                    result = self.stems()
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertIn("ok=0 skipped=0 fail=1", result.stdout)
                    self.assertEqual(dest.read_bytes(), before)
                    self.assertEqual(dest.stat().st_ino, inode)
                    self.assert_no_temporary_outputs()
                finally:
                    if stub:
                        stub.unlink()

    def test_validated_result_replaces_a_structurally_invalid_result(self):
        self.audio(self.input / "track.flac")
        dest = self.make_mp4(self.output / "track.stem.mp4", streams=4)
        before = dest.stat().st_ino

        result = self.stems()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(dest.stat().st_ino, before)
        self.assertEqual(dest.read_bytes(), self.result.read_bytes())
        self.assert_no_temporary_outputs()

    def test_same_title_in_different_formats_reports_collision_without_hiding_success(self):
        self.audio(self.input / "shared.flac")
        self.audio(self.input / "shared.mp3")
        self.audio(self.input / "independent.flac")
        dest = self.output / "shared.stem.mp4"
        shutil.copyfile(self.result, dest)

        result = self.stems()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ok=1 skipped=0 fail=2", result.stdout)
        self.assertIn("dasselbe Stem-Ziel", result.stderr)
        self.assertEqual(dest.read_bytes(), self.result.read_bytes())
        self.assertEqual((self.output / "independent.stem.mp4").read_bytes(), self.result.read_bytes())
        self.assert_no_temporary_outputs()

    def test_symlink_result_is_never_used_as_a_write_target(self):
        self.audio(self.input / "track.flac")
        dest = self.output / "track.stem.mp4"
        dest.symlink_to(self.result)

        result = self.stems()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(dest.readlink(), self.result)
        self.assertFalse(any("create" in call for call in self.docker_calls()))

    def test_keep_wav_setting_and_successful_default_archiving(self):
        for keep in ("0", "1"):
            with self.subTest(keep=keep):
                source = self.audio(self.input / f"track-{keep}.wav")
                original = source.read_bytes()
                self.env["KEEP_WAV"] = keep
                result = self.stems()
                self.assertEqual(result.returncode, 0, result.stderr)
                archive = self.output / f"track-{keep}.flac"
                if keep == "0":
                    self.assertFalse(source.exists())
                    self.assertTrue(archive.is_file())
                    probe = self.command(
                        FFPROBE, "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                        archive, check=True,
                    )
                    self.assertEqual(probe.stdout.strip(), "flac")
                else:
                    self.assertEqual(source.read_bytes(), original)
                    self.assertFalse(archive.exists())
                self.assert_no_temporary_outputs()

    def test_a_wav_and_any_existing_archive_survive_conversion_failures(self):
        for failure in ("ffmpeg", "wav-probe", "existing-archive"):
            with self.subTest(failure=failure):
                source = self.audio(self.input / f"{failure}.wav")
                original = source.read_bytes()
                archive = self.output / f"{failure}.flac"
                if failure == "existing-archive":
                    self.command(FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                                 "sine=frequency=880:duration=2", archive, check=True)
                    existing = archive.read_bytes()
                self.env["TEST_DOCKER_FAILURE"] = failure
                stub = self.stub("ffmpeg", 'printf partial > "${@: -1}"; exit 7') if failure == "ffmpeg" else None
                try:
                    result = self.stems()
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("WAV bleibt erhalten", result.stderr)
                    self.assertEqual(source.read_bytes(), original)
                    if failure == "existing-archive":
                        self.assertEqual(archive.read_bytes(), existing)
                    else:
                        self.assertFalse(archive.exists())
                    self.assert_no_temporary_outputs()
                finally:
                    if stub:
                        stub.unlink()

    def test_float_wav_is_kept_when_conversion_changes_samples(self):
        source = self.input / "float.wav"
        self.command(
            FFMPEG, "-v", "error", "-f", "lavfi", "-i",
            "aevalsrc=0.1*sin(1000*t):s=44100:d=2", "-c:a", "pcm_f32le", source,
            check=True,
        )
        original = source.read_bytes()
        result = self.stems()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ändert Audiosamples", result.stdout)
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse((self.output / "float.flac").exists())
        self.assertTrue((self.output / "float.stem.mp4").is_file())
        self.assert_no_temporary_outputs()

    def test_integer_wav_is_kept_when_float_hashing_would_hide_quantization(self):
        source = self.input / "64-bit.wav"
        # A low bit in a large signed sample disappears in Float64. Construct
        # the PCM WAV directly since FFmpeg has no raw s64le input muxer.
        payload = struct.pack("<q", (1 << 61) + 1) * 88200
        original = (b"RIFF" + struct.pack("<I", 36 + len(payload)) + b"WAVEfmt "
                    + struct.pack("<IHHIIHH", 16, 1, 1, 44100, 352800, 8, 64)
                    + b"data" + struct.pack("<I", len(payload)) + payload)
        source.write_bytes(original)
        result = self.stems()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse((self.output / "64-bit.flac").exists())

    def test_archiving_can_resume_with_a_valid_stem_without_a_gpu_run(self):
        source = self.audio(self.input / "resume.wav")
        for failure in ("wav-probe", ""):
            self.env["TEST_DOCKER_FAILURE"] = failure
            result = self.stems()
            self.assertEqual(result.returncode, 1 if failure else 0, result.stderr)
            self.assertEqual(source.exists(), bool(failure))
            if failure:
                stem = self.output / "resume.stem.mp4"
                inode = stem.stat().st_ino
                self.calls_file.unlink()
        self.assertEqual(stem.stat().st_ino, inode)
        self.assertTrue((self.output / "resume.flac").is_file())
        self.assertTrue(all("--entrypoint" in call and "ffprobe" in call
                            for call in self.docker_calls() if call[0] == "run"))

    def test_resume_reuses_an_identical_archive_if_source_removal_failed(self):
        source = self.audio(self.input / "resume.wav")
        self.env["WAV_TO_KEEP"] = str(source)
        stub = self.stub("rm", '[[ "${@: -1}" == "$WAV_TO_KEEP" ]] && exit 7\nexec /usr/bin/rm "$@"')
        first = self.stems()
        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertTrue(source.is_file())
        archive = self.output / "resume.flac"
        original = archive.read_bytes()
        archive_inode = archive.stat().st_ino
        stub.unlink()
        self.calls_file.unlink()
        result = self.stems()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(source.exists())
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(archive.stat().st_ino, archive_inode)
        self.assertFalse(any("create" in call for call in self.docker_calls()))
