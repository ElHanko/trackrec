from importlib.util import find_spec
from shlex import quote
import shutil
import unittest

from support import CommandTest, ROOT


INSTALL_DEPS = all(find_spec(name) for name in ("dbus", "gi", "mutagen")) and all(
    shutil.which(name) for name in ("ffmpeg", "ffprobe", "pactl")
)


class ConfigInstallTest(CommandTest):
    def setUp(self):
        super().setUp()
        isolated = self.scratch / "home with ' spaces & $"
        self.home.rename(isolated)
        self.home = isolated
        self.env["HOME"] = str(isolated)
        self.config = self.home / ".config/trackrec/trackrec.conf"
        self.config.parent.mkdir(parents=True)
        self.app = self.home / ".local/lib/trackrec"
        self.cli = self.home / ".local/bin/trackrec"

    def test_shell_commands_read_quoted_home_and_special_characters(self):
        folder = self.home / "records #1 ' $100"
        folder.mkdir()
        audio = folder / "local song.flac"
        audio.touch()
        self.config.write_text('TRACKREC_OUTDIR = ' + quote('$HOME/' + folder.name) + ' # comment\n')
        result = self.command(ROOT / "bin/trackrec", "normalize", check=True)
        self.assertIn(str(audio), result.stdout)

    @unittest.skipUnless(INSTALL_DEPS, "requires installer dependencies")
    def test_upgrade_retires_known_spotify_backends_without_migrating_settings(self):
        self.config.write_text("TRACKREC_SAMPLE_RATE=48000\nTRACKREC_ENRICH_PROVIDER=spotify # legacy\n"
                               "TRACKREC_ENRICH_WRITE=1\nTRACKREC_ENRICH_DJ=1\n")
        credentials = self.config.with_name(".env")
        credentials.write_text('SPOTIFY_CLIENT_SECRET="broken fixture\n')
        credentials.chmod(0o640)
        original_stamp = credentials.stat()
        previous = credentials.read_bytes()
        self.app.mkdir(parents=True)
        self.cli.parent.mkdir(parents=True)
        old_worktree = self.scratch / "old-adapter.py"
        old_worktree.write_text('#!/usr/bin/env python3\nraise SystemExit("old adapter was run")\n')
        old_worktree.chmod(0o755)
        locations = (
            self.app / "trackrec-enrich-spot", self.app / "trackrec-enrich-spot.py",
            self.app / "spotify_apply_tags.py", self.cli.parent / "spotify_apply_tags.py",
            self.cli.parent / "trackrec-enrich-spot", self.cli.parent / "trackrec-enrich-spot.py",
        )
        for options in ((), ("--with-enrich", "--link")):
            with self.subTest(options=options):
                old_dispatcher = self.cli.parent / "trackrec-enrich"
                old_dispatcher.symlink_to(old_worktree)
                for path in locations:
                    path.unlink(missing_ok=True)
                    path.symlink_to(old_worktree)
                self.command(ROOT / "install.sh", *options, check=True)
                self.assertFalse(old_dispatcher.exists() or old_dispatcher.is_symlink())
                for path in locations:
                    result = self.command(path, self.input, "--write")
                    self.assertEqual(result.returncode, 3, result.stderr)
                    self.assertIn("deprecated and disabled", result.stderr)
                self.assertIn("TRACKREC_ENRICH_PROVIDER=spotify # legacy", self.config.read_text())
                self.assertIn("TRACKREC_ENRICH_WRITE=1\nTRACKREC_ENRICH_DJ=1", self.config.read_text())
                self.assertEqual(credentials.read_bytes(), previous)
                current_stamp = credentials.stat()
                self.assertEqual((current_stamp.st_ino, current_stamp.st_mode, current_stamp.st_mtime_ns),
                                 (original_stamp.st_ino, original_stamp.st_mode, original_stamp.st_mtime_ns))
                self.assertIn("old adapter was run", old_worktree.read_text())
        self.command(self.cli, "uninstall", check=True)
        self.assertTrue(all(not path.exists() and not path.is_symlink() for path in locations))
        self.assertEqual(credentials.read_bytes(), previous)

    @unittest.skipUnless(INSTALL_DEPS, "requires installer dependencies")
    def test_invalid_configuration_stops_install_before_creating_wrappers(self):
        self.config.write_text('TRACKREC_OUTDIR="unterminated\n')
        result = self.command(ROOT / "install.sh")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("invalid value for TRACKREC_OUTDIR", result.stderr)
        self.assertFalse(self.cli.exists())
        self.assertFalse(self.app.exists())

    @unittest.skipUnless(INSTALL_DEPS, "requires installer dependencies")
    def test_copy_link_optional_upgrade_and_uninstall(self):
        self.config.write_text('# retain this comment\nTRACKREC_PLAYER=vlc\nTRACKREC_SAMPLE_RATE=48000\n')
        self.command(ROOT / "install.sh", check=True)
        self.command(self.cli, "help", check=True)
        self.assertFalse((self.app / "trackrec").is_symlink())
        self.command(ROOT / "install.sh", "--with-enrich", "--link", check=True)
        self.assertTrue((self.app / "trackrec").is_symlink())
        self.command(self.cli, "enrich", "--help", check=True)
        env_file = self.config.with_name(".env")
        self.assertFalse(env_file.exists())
        self.assertIn("TRACKREC_ENRICH_PROVIDER=''", self.config.read_text())
        self.assertIn("TRACKREC_ENRICH_WRITE=0", self.config.read_text())
        result = self.command(self.cli, "enrich", self.input, "--write")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("No metadata provider selected", result.stderr)
        env_file.write_text("# preserve optional credentials\n")

        self.command(ROOT / "install.sh", check=True)
        self.assertEqual(self.command(self.cli, "enrich", "--help").returncode, 2)
        self.assertFalse((self.app / "trackrec").is_symlink())
        self.assertFalse((self.app / "trackrec-enrich-musicbrainz.py").exists())
        self.assertIn("deprecated and disabled", self.command(self.app / "trackrec-enrich-spot.py").stderr)
        self.assertEqual(self.config.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertIn('# retain this comment\nTRACKREC_PLAYER=vlc\nTRACKREC_SAMPLE_RATE=48000', self.config.read_text())
        self.assertIn("TRACKREC_TUI_ENABLE_ENRICH=0", self.config.read_text())
        self.command(self.cli, "uninstall", check=True)
        self.assertFalse(self.cli.exists())
        self.assertFalse(self.app.exists())
        self.assertTrue(self.config.is_file())
        self.assertEqual(env_file.read_text(), "# preserve optional credentials\n")

    @unittest.skipUnless(INSTALL_DEPS, "requires installer dependencies")
    def test_base_link_installation_does_not_dispatch_to_checkout_enrichment(self):
        self.config.write_text("TRACKREC_SAMPLE_RATE=48000\nTRACKREC_ENRICH_PROVIDER=musicbrainz\n")
        self.command(ROOT / "install.sh", "--link", check=True)
        result = self.command(self.cli, "enrich", "--help")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("is not installed", result.stderr)
        self.assertIn("TRACKREC_ENRICH_PROVIDER=musicbrainz", self.config.read_text())

    @unittest.skipUnless(INSTALL_DEPS and shutil.which("desktop-file-validate"), "requires installer and desktop validators")
    def test_desktop_entries_with_spaces_are_valid(self):
        self.command(ROOT / "scripts/install-xfce-menu.sh", check=True)
        directory = self.home / ".local/share/applications"
        base_entries = sorted(directory.glob("trackrec-*.desktop"))
        self.assertEqual(len(base_entries), 7)
        self.command("desktop-file-validate", *base_entries, check=True)

        self.command(ROOT / "install.sh", "--with-enrich", check=True)
        self.command(ROOT / "scripts/install-xfce-menu.sh", check=True)
        entries = sorted(directory.glob("trackrec-*.desktop"))
        self.assertEqual(len(entries), 8)
        self.command("desktop-file-validate", *entries, check=True)
        self.assertIn('Exec="', (directory / "trackrec-tui.desktop").read_text())
