# SPDX-License-Identifier: GPL-3.0-only
import fcntl
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from layer_core import export_queue as queue


class ExportQueue(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(queue, "STATE", self.root / "exports.json"))
        self.enterContext(patch.object(queue, "RUNTIME", self.root))
        self.enterContext(patch.object(queue.os, "nice"))
        self.enterContext(patch.object(queue, "load_settings", return_value={"library": str(self.root / "library")}))

    def test_no_overwrite_even_when_target_appears_during_render(self):
        target = self.root / "output.mp4"
        target.write_bytes(b"old")
        result = self.root / "result.mp4"
        result.write_bytes(b"new")
        with self.assertRaises(FileExistsError):
            queue.publish(result, target)
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual(result.read_bytes(), b"new")

    def test_batch_continues_and_removes_incomplete_files(self):
        def render(source, dest):
            dest.write_bytes(b"media")
            if source == "bad":
                raise OSError("disk full")
        self.enterContext(patch.object(queue, "prepare", side_effect=lambda p: p))
        self.enterContext(patch.object(queue, "render", side_effect=render))
        self.enterContext(patch.object(queue, "default_output", side_effect=lambda p, cfg: self.root / (p + ".mp4")))
        queue.run(["bad", "good"], str(self.root), "flat")
        self.assertEqual(queue.summary(), "Exported 1 of 2. disk full")
        self.assertFalse((self.root / "bad.mp4").exists())
        self.assertFalse(list(self.root.glob(".layer-export-*")))
        self.assertEqual((self.root / "good.mp4").read_bytes(), b"media")
        self.assertEqual(json.loads(queue.STATE.read_text())["errors"][0]["source"], "bad")

    def test_open_project_message_does_not_truncate_to_a_cache_path(self):
        detail = "cache/" * 30 + " is open in a Concat window (process 42)"
        self.enterContext(patch.object(queue, "prepare", side_effect=RuntimeError(detail)))
        queue.run(["clip"], str(self.root), "flat")
        self.assertEqual(queue.summary(), "Exported 0 of 1. Close the open project in Layer and retry.")

    def test_reject_outside_library_and_concurrent_batch(self):
        project = self.root / "project.katman"
        project.touch()
        with self.assertRaisesRegex(ValueError, "library"):
            queue.enqueue([str(project)])
        child = self.root / "library" / project.name
        child.parent.mkdir()
        project.rename(child)
        with (self.root / "exports.lock").open("a") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "already running"):
                queue.enqueue([str(child)])
