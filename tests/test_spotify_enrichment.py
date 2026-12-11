from shlex import quote
import shutil
import sys

from support import CommandTest, ROOT


class SpotifyRetirementTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.config = self.home / ".config/trackrec/trackrec.conf"
        self.config.parent.mkdir(parents=True)
        self.credentials = self.config.with_name(".env")
        self.credentials.write_text('SPOTIFY_CLIENT_SECRET="invalid fixture\n')
        self.env.update(SPOTIFY_CLIENT_ID="fixture-id", SPOTIFY_CLIENT_SECRET="fixture-secret")
        self.network = self.scratch / "network-attempt"
        (self.scratch / "sitecustomize.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "def audit(event, args):\n"
            '    if event in {"socket.connect", "socket.getaddrinfo", "urllib.Request"}:\n'
            f"        Path({str(self.network)!r}).touch()\n"
            '        raise AssertionError("unexpected external request")\n'
            "sys.addaudithook(audit)\n"
        )
        self.env["PYTHONPATH"] = str(self.scratch)
        self.started = self.scratch / "backend-started"
        for name in ("trackrec-enrich", "trackrec-config.sh", "trackrec_config.py"):
            shutil.copy2(ROOT / "bin" / name, self.bin / name)
        self.stub("trackrec-enrich-spot", f"touch -- {quote(str(self.started))}\nexit 99")
        (self.bin / "trackrec-enrich-musicbrainz.py").write_text(
            f"from pathlib import Path\nPath({str(self.started)!r}).touch()\nraise SystemExit(99)\n"
        )

    def tearDown(self):
        self.assertFalse(self.started.exists(), "an enrichment backend was unexpectedly started")
        self.assertFalse(self.network.exists(), "an external request was attempted")

    def test_direct_legacy_entry_points_refuse_to_run_with_credentials(self):
        shell = ROOT / "bin/trackrec-enrich-spot"
        backend = ROOT / "bin/trackrec-enrich-spot.py"
        for command in ((shell,), (backend,), (sys.executable, "-B", backend)):
            with self.subTest(command=command):
                result = self.command(*command, "--spotify-client-secret", "fixture-secret", "--write")
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("deprecated and disabled", result.stderr)
                self.assertNotIn("fixture-secret", result.stderr + result.stdout)

    def test_empty_provider_never_uses_a_default_backend(self):
        for config in ("", "TRACKREC_ENRICH_PROVIDER=''\n", "TRACKREC_ENRICH_DJ=1\n"):
            with self.subTest(config=config):
                self.config.write_text(config)
                result = self.command(self.bin / "trackrec-enrich", self.input, "--write", "--force", "--dump")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("No metadata provider selected", result.stderr)
                self.assertIn("--provider musicbrainz", result.stderr)

    def test_legacy_config_rejects_spotify_without_activating_musicbrainz(self):
        self.config.write_text(
            "# existing selection\nTRACKREC_PLAYER=spotify\n"
            "TRACKREC_ENRICH_PROVIDER=spotify\nTRACKREC_ENRICH_WRITE=1\nTRACKREC_ENRICH_DJ=1\n"
        )
        before = self.config.read_bytes(), self.credentials.read_bytes()
        result = self.command(self.bin / "trackrec-enrich", self.input)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("deprecated and disabled", result.stderr)
        self.assertEqual((self.config.read_bytes(), self.credentials.read_bytes()), before)

    def test_explicit_spotify_is_refused_even_when_musicbrainz_is_configured(self):
        self.config.write_text("TRACKREC_ENRICH_PROVIDER=musicbrainz\n")
        for flags in (("--provider", "spotify"), ("--provider=spotify",)):
            with self.subTest(flags=flags):
                result = self.command(self.bin / "trackrec-enrich", *flags, self.input, "--dump")
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("deprecated and disabled", result.stderr)

    def test_linked_cli_ignores_a_stale_dispatcher_next_to_the_link(self):
        cli = self.bin / "trackrec"
        cli.symlink_to(ROOT / "bin/trackrec")
        self.stub("trackrec-enrich", f"touch -- {quote(str(self.started))}\nexit 99")
        result = self.command(cli, "enrich", "--provider", "spotify", self.input)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("deprecated and disabled", result.stderr)

    def test_legacy_credential_flags_are_rejected_without_disclosing_their_values(self):
        self.config.write_text("TRACKREC_ENRICH_PROVIDER=musicbrainz\n")
        for option in ("--spotify-client-id", "--spotify-client-secret"):
            for flags in ((option, "fixture-secret"), (f"{option}=fixture-secret",)):
                with self.subTest(flags=flags):
                    result = self.command(self.bin / "trackrec-enrich", self.input, *flags)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("Remove Spotify credential options", result.stderr)
                    self.assertNotIn("fixture-secret", result.stdout + result.stderr)

    def test_retired_config_command_cannot_read_or_export_credentials(self):
        self.credentials.write_text("SPOTIFY_CLIENT_ID=fixture-id\nSPOTIFY_CLIENT_SECRET=fixture-secret\n")
        result = self.command(sys.executable, "-B", ROOT / "bin/trackrec_config.py", "credentials", self.credentials)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("unknown configuration command", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("fixture-secret", result.stderr)

    def test_help_requires_no_provider_or_valid_configuration(self):
        self.config.write_text('TRACKREC_ENRICH_PROVIDER="unterminated\n')
        result = self.command(self.bin / "trackrec-enrich", "--help", check=True)
        self.assertIn("--provider musicbrainz", result.stdout)
        self.assertIn("no provider is contacted", result.stdout)
        self.assertIn("deprecated and disabled", result.stdout)

    def test_explicit_empty_selection_cannot_activate_a_configured_provider(self):
        self.config.write_text("TRACKREC_ENRICH_PROVIDER=musicbrainz\n")
        for flags in (("--provider=",), ("--provider", "")):
            with self.subTest(flags=flags):
                result = self.command(self.bin / "trackrec-enrich", *flags, self.input)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("No metadata provider selected", result.stderr)

    def test_retired_entry_points_never_change_recording_bytes_or_the_index(self):
        audio = self.input / "fixture.flac"
        audio.write_bytes(b"untouched test recording")
        index = self.input / ".spotify_index"
        index.write_text(f"spotify:track:{'0' * 22}\n")
        before = {path: path.read_bytes() for path in (audio, index)}
        for name in ("trackrec-enrich-spot", "trackrec-enrich-spot.py"):
            result = self.command(ROOT / "bin" / name, self.input, "--write", "--force")
            self.assertEqual(result.returncode, 3, result.stderr)
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
