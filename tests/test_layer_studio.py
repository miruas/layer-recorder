import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from katman import studio_service, ui


class LayerStudio(unittest.TestCase):
    def test_archive_filters_invalid_projects_and_reports_independent_audio(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            movie = folder / "Sober" / "test"
            movie.mkdir(parents=True)
            recording = movie / "project.katman"
            data = {
                "format": "katman", "version": 1, "name": "Sober",
                "created": "2026-12-09T20:18:28", "duration": 60,
                "sources": [{"type": "video"}, {"type": "audio"}, {"type": "audio"}],
            }
            recording.write_text(json.dumps(data), encoding="utf-8")
            stale = folder / "old"
            stale.mkdir()
            (stale / "project.katman").write_text("truncated", encoding="utf-8")
            with patch.object(studio_service, "load_settings", return_value={"library": str(folder)}):
                result = studio_service.recordings()
            self.assertEqual(result["folder"], str(folder))
            self.assertEqual(len(result["rows"]), 1)
            self.assertEqual(result["rows"][0]["path"], str(recording))
            self.assertEqual(result["rows"][0]["details"], "1:00 · 2 audio")

    def test_normal_launcher_execs_only_the_integrated_editor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "bin" / "layer-editor"
            binary.parent.mkdir()
            binary.touch(mode=0o700)
            recording = root / "project.katman"
            with patch.object(ui, "APP", root), patch.object(ui, "RUNTIME", root), patch.object(ui.os, "execve") as launch:
                ui.main(recording)
            launch.assert_called_once()
            executable, argv, environment = launch.call_args.args
            self.assertEqual(executable, str(binary))
            self.assertEqual(argv, [str(binary), "--project", str(recording)])
            self.assertEqual(environment["LAYER_STUDIO_ROOT"], str(root))
            self.assertEqual(environment["LAYER_STUDIO_SOCKET"], str(root / "layer-editor.sock"))
