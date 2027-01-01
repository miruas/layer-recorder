# SPDX-License-Identifier: GPL-3.0-only
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from layer_core import overlay_settings as overlay


class OverlaySettings(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.file = self.root / "settings.json"
        self.marker = self.root / "independent-replay"
        self.enterContext(patch.multiple(overlay, SETTINGS_FILE=self.file, CONFIG=self.root))

    def test_round_trip_and_preserve_other_settings(self):
        self.file.write_text('{"fps": 45, "capture_codec": "hevc"}')
        old = overlay.exchange([]).splitlines()
        self.assertEqual(overlay.exchange([*old, "101", "/mnt/SSD/My clips"]), "OK")
        self.assertEqual(overlay.exchange([]), "101\n/mnt/SSD/My clips")
        self.assertTrue(self.marker.exists())
        self.assertEqual(json.loads(self.file.read_text())["fps"], 45)
        with self.assertRaises(ValueError):
            overlay.exchange([*old, "000", "/old"])
        overlay.exchange(["101", "/mnt/SSD/My clips", "010", "~/Clips"])
        self.assertFalse(self.marker.exists())

    def test_bad_inputs_and_failed_write_leave_state_intact(self):
        old = overlay.exchange([]).splitlines()
        for path in ("", "relative", "   ", "/a\nb"):
            with self.assertRaises(ValueError):
                overlay.exchange([*old, "001", path])
        with patch.object(overlay, "atomic_json", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                overlay.exchange([*old, "101", "/clips"])
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.file.exists())

    def test_do_not_remove_existing_marker_data(self):
        self.marker.write_text("keep")
        with self.assertRaises(ValueError):
            overlay.exchange([*overlay.exchange([]).splitlines(), "000", "/clips"])
        self.assertEqual(self.marker.read_text(), "keep")
