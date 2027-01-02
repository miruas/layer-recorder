# SPDX-License-Identifier: GPL-3.0-only
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from layer_core import configuration, folders, preview_load, previews


class PreviewLoad(unittest.TestCase):
    def test_gpu_cpu_memory_and_recovery(self):
        with patch.object(preview_load, "cpu_sample", return_value=(0, 0)) as cpu, \
                patch.object(preview_load, "GpuLoad") as gpu, \
                patch.object(preview_load, "available_kib", return_value=2**21) as memory:
            gate = preview_load.LoadGate(lambda: True)
            gpu.return_value.peak.side_effect = [99, 60, 60, 20, 20, 20, 20, 20]
            cpu.side_effect = [(100, 90), (200, 180), (300, 270), (400, 271),
                               (500, 360), (600, 450), (700, 540), (800, 630)]
            self.assertEqual([gate.check() for _ in range(6)], [False, False, True, False, False, True])
            memory.return_value = 500 * 1024
            self.assertFalse(gate.check())
            gate.current = lambda: False
            with self.assertRaises(InterruptedError):
                gate.check()

    def test_running_child_is_suspended_then_resumed(self):
        gate = preview_load.LoadGate(lambda: True)
        gate.next_check = 0
        with patch.object(gate, "check", return_value=False), patch.object(gate, "wait"), \
                patch.object(subprocess, "Popen") as spawn:
            child = spawn.return_value.__enter__.return_value
            child.poll.side_effect = [None, 0, 0]
            child.wait.side_effect = subprocess.TimeoutExpired("ffmpeg", 1)
            child.returncode = 0
            gate.run(["ffmpeg"], subprocess.DEVNULL)
            self.assertEqual([c.args[0] for c in child.send_signal.call_args_list],
                             [signal.SIGSTOP, signal.SIGCONT])

    def test_preferences(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            self.assertEqual(configuration.load_settings(path)["preview_mode"], "disk")
            for label, value in zip(("After saving · Disk", "At startup · RAM", "On archive open · RAM"),
                                    configuration.PREVIEW_MODES):
                folders.organize(path, json.dumps(["preview_mode", label, ""]))
                self.assertEqual(configuration.load_settings(path)["preview_mode"], value)
            with self.assertRaises(ValueError):
                configuration.validate_config({"preview_mode": "instant"})

    def test_evict_pairs_only(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            for name in ("other.jpg", "a"*64 + ".jpg", "a"*64 + ".sheet.jpg"):
                (folder / name).write_bytes(b"x")
            self.assertEqual(previews.prune(folder, 0), 0)
            self.assertEqual(list(folder.iterdir()), [folder / "other.jpg"])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class ArchivePreviews(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "library" / "game" / "project.katman"
        self.project.parent.mkdir(parents=True)
        self.video = self.project.with_name("video.mkv")
        self.config = self.root / "settings.json"
        self.env = dict(os.environ, LAYER_CONFIG=str(self.config), XDG_RUNTIME_DIR=str(self.root / "run"),
                        XDG_CONFIG_HOME=str(self.root / "config"), XDG_CACHE_HOME=str(self.root / "cache"))
        self.set_mode("disk")
        self.disk = self.root / "cache/katman/archive-previews-v1"
        self.ram = self.root / "run/katman/archive-previews"
        self.menu = self.ram.with_name(f"archive-menu-{os.getpid()}")

    def set_mode(self, mode):
        self.config.write_text(json.dumps({"library": str(self.root / "library"), "preview_mode": mode}))

    def clip(self, duration):
        self.project.write_text(json.dumps(dict(format="katman", version=1, duration=duration,
                                                sources=[dict(type="video", file=self.video.name)])))
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc2=s=160x90:r=10:d={duration}", "-c:v", "libx264",
                        "-g", "10", str(self.video)], check=True)

    def worker(self, event, arg=""):
        # Keep cache and timing tests independent of load on a shared CI GPU.
        program = """
import sys
from unittest.mock import patch
from layer_core import previews
def idle(gate):
    gate.cool = 2
    gate.next_check = float("inf")
    return True
with patch.object(previews.LoadGate, "check", idle):
    previews.main(*sys.argv[1:])
"""
        subprocess.run([sys.executable, "-c", program, event, str(arg)], env=self.env, check=True, timeout=30)

    def test_mode_lifetimes_and_reuse(self):
        self.clip(2)
        self.set_mode("menu")
        self.worker("startup")
        self.worker("saved", self.project)
        self.assertFalse(self.menu.exists())
        self.worker("archive", os.getpid())
        self.assertEqual(len(list(self.menu.glob("*.jpg"))), 2)
        self.assertFalse(self.disk.exists())
        self.set_mode("ram")
        self.worker("startup")
        self.assertEqual(len(list(self.ram.glob("*.jpg"))), 2)
        self.assertFalse(self.disk.exists())
        self.set_mode("disk")
        self.worker("saved", self.project)
        files = {p: p.stat().st_mtime_ns for p in self.disk.glob("*.jpg")}
        self.assertEqual(len(files), 2)
        self.worker("startup")
        self.assertEqual({p: p.stat().st_mtime_ns for p in self.disk.glob("*.jpg")}, files)
        self.video.touch()
        self.worker("saved", self.project)
        self.assertEqual(len(list(self.disk.glob("*.jpg"))), 4)

    def test_long_clip_and_failed_decode(self):
        self.clip(16)
        self.worker("saved", self.project)
        sheet = next(self.disk.glob("*.sheet.jpg"))
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(sheet), "-pix_fmt", "rgb24",
                                       "-f", "rawvideo", "-"])
        self.assertEqual(len(raw), previews.FRAME * 20)
        # Compare the same scanlines in the first and last cells.
        first = b"".join(raw[y*2400:y*2400+480] for y in range(90))
        last = b"".join(raw[y*2400+1920:(y+1)*2400] for y in range(270, 360))
        self.assertNotEqual(first, last)
        self.video.write_bytes(b"broken")
        self.worker("saved", self.project)
        self.assertEqual(len(list(self.disk.glob("*.jpg"))), 2)

    def test_still_has_no_sheet_and_switching_reuses_cover(self):
        self.clip(2)
        cfg = json.loads(self.config.read_text())
        cfg["preview_style"] = "still"
        self.config.write_text(json.dumps(cfg))
        self.worker("saved", self.project)
        cover, = self.disk.glob("*.jpg")
        self.assertFalse(cover.name.endswith(".sheet.jpg"))
        inode = cover.stat().st_ino
        self.set_mode("disk")
        self.worker("startup")
        self.assertTrue(cover.with_suffix(".sheet.jpg").exists())
        self.assertEqual(cover.stat().st_ino, inode)
        self.config.write_text(json.dumps(cfg))
        self.worker("startup")
        self.assertEqual(list(self.disk.glob("*.jpg")), [cover])
