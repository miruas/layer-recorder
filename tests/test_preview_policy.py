# SPDX-License-Identifier: GPL-3.0-only
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from layer_core import configuration, folders, preview_load, previews, profiles, studio_service


class PreviewPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = self.root / "settings.json"
        self.library = self.root / "library"
        self.library.mkdir()
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.settings.write_text(json.dumps({"library": str(self.library)}))
        for module in (studio_service, previews):
            self.enterContext(patch.object(module, "SETTINGS_FILE", self.settings))
            self.enterContext(patch.object(module, "CACHE", self.cache))
        self.enterContext(patch.object(previews, "RUNTIME", self.root / "run"))
        self.enterContext(patch.object(previews, "WARNING", self.root / "warning.json"))

    def change(self, action, value, extra=""):
        folders.organize(self.settings, json.dumps([action, value, extra]))

    def test_settings_and_atomic_limits(self):
        self.change("preview_limits", "24", "4")
        self.change("preview_style", "Still image")
        self.change("preview_smart_scale", "on")
        cfg = configuration.load_settings(self.settings)
        self.assertEqual(cfg["preview_style"], "still")
        self.assertTrue(cfg["preview_smart_scale"])
        self.assertEqual(studio_service.recordings()["layouts"][5:], [1, 24, 4, 1])
        for args in [("0", "1"), ("32", "-1"), ("2", "4097"), ("2", "1.5")]:
            with self.assertRaises(ValueError):
                self.change("preview_limits", *args)
        self.assertEqual(configuration.load_settings(self.settings), cfg)
        for key, invalid in [("preview_style", "gif"), ("preview_ram_mib", True),
                             ("preview_disk_mib", 65537), ("preview_smart_scale", 1)]:
            with self.assertRaises(ValueError):
                configuration.validate_config({key: invalid})

    def test_profile_pauses_without_focus_and_does_not_change_capture(self):
        profiles.update(self.settings, "profile", "Example", ",,0,1")
        cfg = configuration.load_settings(self.settings)
        self.assertEqual(profiles.controls(cfg, [])["profile_pause"], [0, 1])
        self.assertEqual(configuration.apply_profile(cfg, "example"), cfg)
        gate = preview_load.GamePause(cfg)
        with patch.object(preview_load, "running_names", return_value=["example"]) as detect:
            self.assertTrue(gate())
            self.assertTrue(gate())
            detect.assert_called_once()
            gate.update(configuration.DEFAULTS)
            self.assertFalse(gate())
            detect.assert_called_once()

    def test_all_list_orders_and_filter_reorder_pending_jobs_without_media(self):
        for index, name in enumerate(["Zed", "Ada", "Jack"]):
            directory = self.library / str(index)
            directory.mkdir()
            (directory / "project.katman").write_text(json.dumps({
                "format": "katman", "version": 1, "duration": [2, 8, 1][index],
                "name": name, "application": name[::-1], "created": f"2026-01-0{index+1}",
                "sources": [{"type": "video", "file": "clip.mkv"}]}))
        batch = previews.Batch(configuration.load_settings(self.settings), None)
        self.addCleanup(batch.close)
        batch.enqueue("startup", "", [])
        with patch.object(previews, "target", side_effect=AssertionError("blocked on media")):
            for order in folders.SORTS:
                self.change("sort", order)
                paths = [row["path"] for row in studio_service.recordings()["rows"]]
                self.assertEqual(len(paths), 3)
                batch.enqueue("ordered", "1", paths)
                self.assertEqual(list(reversed(batch.pending)), list(map(Path, paths)))
        batch.enqueue("ordered", "1", [paths[-1]])
        self.assertEqual(batch.pending.popitem()[0], Path(paths[-1]))

    def test_eviction_uses_capture_date_and_smart_scale_retains_all(self):
        def put(budget, number, date):
            cover = self.cache / (str(number)*64 + ".jpg")
            temp = self.root / "tmp"
            temp.write_bytes(b"frame")
            budget.publish(cover, date * 10**9, temp, None)
            return cover
        unlimited = previews.Budget(self.cache, None, False)
        newest = put(unlimited, 1, 40)
        oldest = put(unlimited, 2, 10)
        middle = put(unlimited, 3, 30)
        self.assertEqual(len(unlimited.entries), 3)
        limit = 3 * previews.allocated(oldest)
        capped = previews.Budget(self.cache, limit, False)
        put(capped, 4, 50)
        self.assertFalse(oldest.exists())
        self.assertTrue(middle.exists() and newest.exists())
        with self.assertRaises(previews.CacheFull):
            put(capped, 5, 20)
        capped.finish()
        self.assertEqual(previews.Budget(self.cache, limit, False).oldest, 30 * 10**9)
        self.assertIsNone(previews.Budget(self.cache, None, False).oldest)

    def test_single_notification_until_usage_drops_and_free_space_guard(self):
        free = 2 * previews.DISK_RESERVE
        with patch.object(previews.subprocess, "run") as notify:
            for used in (89, 90, 97, 87, 94):
                previews.disk_warning(used, 100, free)
            notify.assert_called_once()
            self.assertTrue(previews.WARNING.exists())
            previews.disk_warning(80, 100, free)
            self.assertFalse(previews.WARNING.exists())
            previews.disk_warning(98, 100, free)
            previews.disk_warning(999, None, free)
            self.assertEqual(notify.call_count, 2)
            self.assertFalse(previews.WARNING.exists())
            previews.disk_warning(0, None, 1)
            self.assertIn("1 GiB", previews.WARNING.read_text())
