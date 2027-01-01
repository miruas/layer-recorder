# SPDX-License-Identifier: GPL-3.0-only
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from layer_core import recovery
from layer_core.configuration import validate_config


class Recovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.config = validate_config({"recording_cache": str(self.base), "library": str(self.base / "out")})
        self.folder = self.base / ".layer-recording-test"
        self.folder.mkdir(mode=0o700)
        self.video = self.folder / "0123456789ab"
        self.audio = self.folder / "0123456789ac"
        self.video.mkdir()
        self.audio.mkdir()
        self.marker = self.folder / "pending.json"
        self.marker.write_text(json.dumps(dict(recording_start=1, recording_spans=[[1, None]],
            sources=[dict(id=self.video.name, type="video", name="Screen"),
                     dict(id=self.audio.name, type="audio", name="Microphone")])))

    def test_refuse_untrusted_storage(self):
        for bad in (None, "relative", "x\n", 1):
            with self.assertRaises(ValueError):
                validate_config({"recording_cache": bad})
        (self.video / "0-2000000-00000000.mkv").symlink_to(self.marker)
        self.assertIsNone(recovery.pending(self.config, self.base))

    def test_low_disk_never_drops_pending_recording(self):
        piece = self.video / "0-2000000-00000000.mkv"
        piece.write_bytes(b"original")
        with patch("layer_core.recovery.shutil.disk_usage") as usage:
            usage.return_value.free = 1
            with self.assertRaisesRegex(ValueError, "Free space"):
                recovery.restore(self.config, self.base)
        self.assertTrue(self.marker.is_file())
        self.assertEqual(piece.read_bytes(), b"original")
        self.assertFalse(list(self.base.rglob("project.katman")))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg needed")
    def test_independent_audio_offset_and_video_trim(self):
        for source, path in [("color=blue:s=64x64:r=10:d=3", self.video / "0-3000000-00000000.mkv"),
                             ("anullsrc=r=48000:cl=mono:d=1", self.audio / "1500000-2500000-00000000.mkv")]:
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, str(path)], check=True)
        project = json.loads(recovery.restore(self.config, self.base).read_text())
        video, audio = project["sources"]
        self.assertEqual(video["trim_in"], 1)
        self.assertEqual(audio["timeline_start"], .5)
        self.assertAlmostEqual(project["duration"], 2, places=1)
        self.assertIsNone(recovery.pending(self.config, self.base))
