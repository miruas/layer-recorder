# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from katman import folders, studio_service
from katman.configuration import load_settings, validate_config


class LibraryFolders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "settings.json"
        self.library = self.root / "Raw"
        self.exports = self.root / "Published"
        self.config.write_text(json.dumps({"library": str(self.library), "exports": str(self.exports)}))
        self.enterContext(patch.object(studio_service, "SETTINGS_FILE", self.config))
        self.enterContext(patch.object(studio_service, "CACHE", self.root / "cache"))
        self.project = self.library / "test" / "project.katman"
        self.project.parent.mkdir(parents=True)
        self.data = {"format":"katman", "version":1, "id":"abc", "duration":2,
                     "application":"com.discordapp.Discord", "name":"Call",
                     "created":"2026-12-30T21:34:56", "sources":[{"type":"video", "file":"capture.mkv"}]}
        self.project.write_text(json.dumps(self.data))

    def change(self, key, value, path=""):
        folders.organize(self.config, json.dumps([key, value, str(path)]))

    def test_reference_only_assignment_and_application_grouping(self):
        before = self.project.stat()
        self.change("create", "Team clips")
        self.change("assign", "Team clips", self.project)
        listing = studio_service.recordings()
        self.assertEqual(listing["groups"], ["All recordings", "Folder / Team clips", "App / Discord"])
        self.assertEqual(listing["rows"][0]["collection"], 1)
        self.assertEqual(before.st_mtime_ns, self.project.stat().st_mtime_ns)
        self.assertFalse(list(self.root.rglob("Team clips")))
        with self.assertRaises(ValueError):
            self.change("remove", "Team clips")
        self.change("group_by_app", "Hide app groups")
        self.assertNotIn("App / Discord", studio_service.recordings()["groups"])
        self.change("assign", folders.UNFILED, self.project)
        self.change("remove", "Team clips")
        self.assertEqual(studio_service.recordings()["collections"], ["No folder"])

    def test_layouts_and_collisions(self):
        for name, suffix in zip(folders.LAYOUT_NAMES, ["", "Discord", "2026-12-30", "Discord/2026-12-30"]):
            self.change("export_layout", name)
            config = load_settings(self.config)
            path = Path(folders.default_output(self.project, config))
            self.assertEqual(path.parent, self.exports / suffix)
            path.write_bytes(b"preserve")
            self.assertNotEqual(folders.default_output(self.project, config), str(path))
            self.assertEqual(path.read_bytes(), b"preserve")
            self.assertEqual(config["recording_layout"], "application")
            self.assertTrue(folders.default_output(self.project, config, audio=True).endswith(".m4a"))

    def test_reject_bad_paths_and_options(self):
        for cfg in [{"exports":"relative"}, {"cover_frame":"unknown"}, {"recording_layout":"invalid"},
                    {"group_by_app":1}, {"export_layout":"invalid"}]:
            with self.assertRaises(ValueError):
                validate_config(cfg)
        self.change("export_layout", "By app")
        self.exports.mkdir()
        (self.exports / "Discord").symlink_to(self.library)
        with self.assertRaises(ValueError):
            folders.default_output(self.project, load_settings(self.config))
        self.assertEqual(folders.application({"application":".."}), "Desktop")

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_first_and_last_are_tiny_different_frames(self):
        video = self.project.parent / "capture.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=red:s=320x180:r=12:d=1", "-f", "lavfi", "-i",
                        "color=blue:s=320x180:r=12:d=1", "-filter_complex",
                        "concat=n=2:v=1:a=0", "-c:v", "ffv1", str(video)], check=True)
        for mode in ("First frame", "Last frame"):
            self.change("cover_frame", mode)
            cover = Path(studio_service.recording_cover(self.project))
            self.assertLess(cover.stat().st_size, 4096)
            rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(cover),
                "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
            self.assertEqual(rgb[0] > rgb[2], mode == "First frame")
