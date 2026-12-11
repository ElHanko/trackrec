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

    def test_enrichment_loads_only_private_credentials_and_keeps_secret_out_of_child_arguments(self):
        scripts = ("trackrec-enrich-spot", "trackrec_config.py", "trackrec-config.sh")
        for script in scripts:
            shutil.copy2(ROOT / "bin" / script, self.scratch)
        audio = self.input / "fixture.flac"
        audio.touch()
        (self.scratch / ".env").write_text("SPOTIFY_CLIENT_ID=wrong\n")
        self.config.with_name(".env").write_text("export SPOTIFY_CLIENT_ID='private id'\n")
        (self.scratch / "trackrec-enrich-spot.py").write_text('''
import os, sys
assert os.getenv("SPOTIFY_CLIENT_ID") == "private id"
assert os.getenv("SPOTIFY_CLIENT_SECRET") == "fixture value"
assert "fixture value" not in sys.argv
assert sys.argv[2:] == ["--max-retries", "3", "--sleep", "0.2"]
''')
        self.command(self.scratch / scripts[0], audio, "--spotify-client-secret", "fixture value",
                     "--max-retries", "3", "--sleep", "0.2", check=True)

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
        env_file.write_text("# preserve optional credentials\n")

        self.command(ROOT / "install.sh", check=True)
        self.assertEqual(self.command(self.cli, "enrich", "--help").returncode, 2)
        self.assertFalse((self.app / "trackrec").is_symlink())
        self.assertFalse((self.app / "trackrec-enrich-spot.py").exists())
        self.assertEqual(self.config.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertIn('# retain this comment\nTRACKREC_PLAYER=vlc\nTRACKREC_SAMPLE_RATE=48000', self.config.read_text())
        self.assertIn("TRACKREC_TUI_ENABLE_ENRICH=0", self.config.read_text())
        self.command(self.cli, "uninstall", check=True)
        self.assertFalse(self.cli.exists())
        self.assertFalse(self.app.exists())
        self.assertTrue(self.config.is_file())
        self.assertEqual(env_file.read_text(), "# preserve optional credentials\n")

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
