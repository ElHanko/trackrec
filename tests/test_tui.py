import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from support import ROOT


@unittest.skipUnless(importlib.util.find_spec("textual"), "requires Textual")
class TuiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="trackrec-tui-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.config = self.directory / "trackrec.conf"
        self.config.write_text('TRACKREC_OUTDIR="~/music"\nTRACKREC_TUI_ENABLE_ENRICH=1 # optional flag\n'
                               'TRACKREC_STEM_MODE=local\nTRACKREC_STEM_CMD=fixture\n')
        env = patch.dict(os.environ, XDG_RUNTIME_DIR=scratch.name, PYTHONDONTWRITEBYTECODE="1")
        env.start()
        self.addCleanup(env.stop)
        loader = importlib.machinery.SourceFileLoader("trackrec_tui_test", str(ROOT / "bin/trackrec-tui"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.module = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(ROOT / "bin"), *sys.path]), patch.object(sys, "dont_write_bytecode", True):
            loader.exec_module(self.module)
        self.module.CONFIG_FILE = self.config

    async def test_edit_and_save_keeps_hidden_setting_and_literal_path(self):
        from textual.widgets import Input

        app = self.module.TrackrecTUI()
        value = "~/music & # ' \" $cash"
        async with app.run_test() as pilot:
            await pilot.press("c", "e")
            app.screen.query_one(Input).value = value
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("s", "q")
            self.assertEqual(self.module.load_config(self.config)["TRACKREC_OUTDIR"], value)
            self.assertEqual(self.module.load_config(self.config)["TRACKREC_TUI_ENABLE_ENRICH"], "1")
            self.assertIn("TRACKREC_TUI_ENABLE_ENRICH=1 # optional flag", self.config.read_text())

    async def test_quit_waits_for_post_processing_and_log_is_bounded(self):
        marker = self.directory / "finish"
        helper = self.directory / "stem-helper"
        helper.write_text('#!/bin/sh\nwhile [ ! -e "${0%/*}/finish" ]; do sleep 0.02; done\n')
        helper.chmod(0o755)
        self.addCleanup(marker.touch, exist_ok=True)
        self.module.TRACKREC_STEM = helper
        app = self.module.TrackrecTUI()
        async with app.run_test() as pilot:
            for line in range(50):
                app.log_line(str(line))
            self.assertEqual(list(app.log_lines), [str(line) for line in range(40, 50)])
            await pilot.press("m", "q")
            self.assertIsNone(app.process.returncode)
            self.assertIn("wait for stem to finish before quitting", app.log_lines)
            marker.touch()
            await app.read_output_task
            await pilot.press("q")

    async def test_stem_shortcut_blocks_an_existing_local_configuration(self):
        helper = self.directory / "stem-helper"
        marker = self.directory / "ran"
        helper.write_text('#!/bin/sh\ntouch "${0%/*}/ran"\n')
        helper.chmod(0o755)
        self.config.write_text(f'TRACKREC_OUTDIR="{self.directory}"\n'
                               f'TRACKREC_STEM_CMD="{helper}"\n'
                               'TRACKREC_STEM_MODE=local\n')
        app = self.module.TrackrecTUI()
        with patch.dict(os.environ, TRACKREC_ALLOW_UNQUALIFIED_STEMS="0"):
            async with app.run_test() as pilot:
                await pilot.press("m")
                await app.read_output_task
                self.assertTrue(any("outside the qualified release scope" in line for line in app.log_lines))
                self.assertFalse(marker.exists())

    async def test_enrichment_uses_existing_command_and_configured_flags(self):
        outdir = self.directory / "fixture music"
        self.config.write_text(f'TRACKREC_OUTDIR="{outdir}"\nTRACKREC_TUI_ENABLE_ENRICH=1\n'
                               "TRACKREC_ENRICH_PROVIDER=musicbrainz\n"
                               "TRACKREC_ENRICH_WRITE=1\nTRACKREC_ENRICH_SET_DATE=1\nTRACKREC_ENRICH_FORCE=1\n")
        helper = self.directory / "enrich-helper"
        helper.write_text("#!/usr/bin/env python3\nimport json, sys\nfrom pathlib import Path\n"
                          "Path(__file__).with_suffix('.json').write_text(json.dumps(sys.argv[1:]))\n")
        helper.chmod(0o755)
        self.module.TRACKREC_ENRICH = helper
        app = self.module.TrackrecTUI()
        async with app.run_test() as pilot:
            await pilot.press("e")
            await app.read_output_task
            self.assertEqual(json.loads(helper.with_suffix(".json").read_text()),
                             [str(outdir), "--provider", "musicbrainz", "--write", "--force", "--set-date"])

    async def test_enrichment_passes_the_explicit_musicbrainz_selection(self):
        outdir = self.directory / "fixture music"
        self.config.write_text(f'TRACKREC_OUTDIR="{outdir}"\nTRACKREC_TUI_ENABLE_ENRICH=1\n'
                               "TRACKREC_ENRICH_PROVIDER=musicbrainz\n"
                               "TRACKREC_ENRICH_SET_GENRE=1\nTRACKREC_ENRICH_DJ=1\n")
        helper = self.directory / "enrich-helper"
        helper.write_text("#!/usr/bin/env python3\nimport json, sys\nfrom pathlib import Path\n"
                          "Path(__file__).with_suffix('.json').write_text(json.dumps(sys.argv[1:]))\n")
        helper.chmod(0o755)
        self.module.TRACKREC_ENRICH = helper
        app = self.module.TrackrecTUI()
        async with app.run_test() as pilot:
            await pilot.press("e")
            await app.read_output_task
            self.assertEqual(json.loads(helper.with_suffix(".json").read_text()),
                             [str(outdir), "--provider", "musicbrainz", "--set-genre"])

    async def test_enrichment_requires_selection_and_lets_older_configs_add_it(self):
        from textual.widgets import Input

        app = self.module.TrackrecTUI()
        async with app.run_test() as pilot:
            with patch.object(self.module.asyncio, "create_subprocess_exec") as spawn:
                await pilot.press("e")
                spawn.assert_not_called()
            self.assertIn("Set TRACKREC_ENRICH_PROVIDER=musicbrainz in Config.", app.log_lines)
            self.assertNotIn("TRACKREC_ENRICH_PROVIDER", self.config.read_text())
            await pilot.press("c")
            app.config_index = app.config_keys.index("TRACKREC_ENRICH_PROVIDER")
            await pilot.press("e")
            app.screen.query_one(Input).value = "musicbrainz"
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("s", "q")
        self.assertIn("TRACKREC_ENRICH_PROVIDER=musicbrainz", self.config.read_text())

    async def test_legacy_spotify_selection_stays_offline_and_can_be_kept_in_the_config(self):
        with self.config.open("a") as config:
            config.write("TRACKREC_ENRICH_PROVIDER=spotify\nTRACKREC_ENRICH_DJ=1 # legacy\n")
        previous = self.config.read_bytes()
        app = self.module.TrackrecTUI()
        async with app.run_test() as pilot:
            with patch.object(self.module.asyncio, "create_subprocess_exec") as spawn:
                await pilot.press("e")
                spawn.assert_not_called()
            self.assertIn("Spotify Web API enrichment is deprecated and disabled.", app.log_lines)
            self.assertNotIn("TRACKREC_ENRICH_DJ", app.config_keys)
            await pilot.press("c", "s", "q")
        self.assertEqual(self.config.read_bytes(), previous)
