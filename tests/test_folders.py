# SPDX-License-Identifier: GPL-3.0-only
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from layer_core import folders, studio_service
from layer_core.configuration import load_settings, validate_config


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
            self.change("create", "TEAM CLIPS")
        self.change("group_by_app", "Hide app groups")
        self.assertNotIn("App / Discord", studio_service.recordings()["groups"])
        self.change("assign", folders.UNFILED, self.project)
        self.change("remove", "Team clips")
        self.assertEqual(studio_service.recordings()["collections"], ["No folder"])

    def test_batch_rename_and_remove_keep_projects_and_media(self):
        paths = []
        for i in range(3):
            project = self.library / str(i) / "project.katman"
            project.parent.mkdir()
            project.write_text(json.dumps(dict(self.data, id=str(i))))
            (project.parent / "capture.mkv").write_bytes(b"media")
            paths.append(str(project))
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.library.rglob("*") if p.is_file()}
        before = snapshot()
        self.change("create", "Games")
        self.change("create", "Keep")
        self.change("assign", "Keep", paths[2])
        folders.organize(self.config, json.dumps(["assign", "Games", paths[:2]]))
        with self.assertRaises(ValueError):
            self.change("rename", "keep", "Games")
        self.change("rename", "Maç", "Games")
        self.assertEqual(folders.read_index(self.config)[1]["items"],
                         {"id:0": "Maç", "id:1": "Maç", "id:2": "Keep"})
        self.change("remove", "Maç")
        self.assertEqual(folders.read_index(self.config)[1], {"folders": ["Keep"], "items": {"id:2": "Keep"}})
        self.assertEqual(len(studio_service.recordings()["rows"]), 4)
        self.assertEqual(snapshot(), before)

    def test_batch_rejects_partial_assignment(self):
        self.change("create", "Games")
        for targets in [[], [str(self.project), 2], [str(self.project), str(self.config)]]:
            with self.assertRaises(ValueError):
                folders.organize(self.config, json.dumps(["assign", "Games", targets]))
            self.assertEqual(folders.read_index(self.config)[1]["items"], {})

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

    def test_archive_metadata_and_undo_trash(self):
        before = self.project.read_bytes()
        for key, value in (("title", "Last round"), ("notes", "#clip with friends"),
                           ("favorite", ""), ("archive", "trash")):
            self.change(key, value, self.project)
        listing = studio_service.recordings()
        self.assertIn("Trash", listing["groups"])
        row = listing["rows"][0]
        self.assertTrue(row["trashed"])
        self.assertEqual(row["name"], "Last round")
        self.assertEqual(row["notes"], "#clip with friends")
        self.change("archive", "restore", self.project)
        listing = studio_service.recordings()
        self.assertIn("Favorites", listing["groups"])
        self.assertNotIn("Trash", listing["groups"])
        self.assertEqual(self.project.read_bytes(), before)

    def test_large_library_cache_and_sort(self):
        for i in range(40):
            path = self.library / str(i) / "project.katman"
            path.parent.mkdir()
            path.write_text(json.dumps(dict(self.data, id=str(i), duration=i)))
        self.change("sort", "Longest")
        self.assertEqual(studio_service.recordings()["rows"][0]["seconds"], 39)
        cache = next((self.root / "cache").glob("archive-*.json"))
        before = cache.stat().st_mtime_ns
        studio_service.recordings()
        self.assertEqual(cache.stat().st_mtime_ns, before)
        self.project.write_text(json.dumps(dict(self.data, duration=200)))
        self.assertEqual(studio_service.recordings()["rows"][0]["seconds"], 200)
        self.change("sort", "Largest")
        self.assertIn("MiB", studio_service.recordings()["rows"][0]["details"])

        media = self.project.parent / "capture.mkv"
        media.write_bytes(b"123456")
        with patch.object(Path, "read_text", autospec=True, side_effect=self.checked_read()):
            self.assertEqual(studio_service.recordings()["rows"][0]["size"], 6)

    def checked_read(self):
        original = Path.read_text
        def read(path, *args, **kwargs):
            self.assertNotEqual(path.name, "project.katman")
            return original(path, *args, **kwargs)
        return read

    def test_largest_does_not_count_shared_media_twice(self):
        self.change("sort", "Largest")
        (self.project.parent / "capture.mkv").write_bytes(b"abc")
        self.data["sources"].append({"type": "audio", "file": "capture.mkv"})
        self.project.write_text(json.dumps(self.data))
        self.assertEqual(studio_service.recordings()["rows"][0]["size"], 3)

    def test_nested_rename_and_safe_cover_eviction(self):
        self.change("create", "Games")
        self.change("child", "Team", "Games")
        self.change("assign", "Games / Team", self.project)
        self.change("rename", "Matches", "Games")
        self.assertEqual(folders.read_index(self.config)[1]["items"]["id:abc"], "Matches / Team")
        folder = self.root / "cache/archive-covers-v2"
        folder.mkdir(parents=True)
        original = folder / "photo.jpg"
        original.write_bytes(b"original")
        (folder / ("a" * 64 + ".jpg")).write_bytes(b"cache")
        studio_service.prune_covers(0)
        self.assertEqual(list(folder.glob("*.jpg")), [original])
