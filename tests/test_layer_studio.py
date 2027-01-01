import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from layer_core import studio_service, ui


class LayerStudio(unittest.TestCase):
    def test_cover_batch_preserves_positions_when_one_recording_fails(self):
        with patch.object(studio_service, "recording_cover",
                          side_effect=["a.png", FileNotFoundError(), None, "d.png"]):
            self.assertEqual(studio_service.recording_covers(["a", "b", "c", "d"]),
                             ["a.png", None, None, "d.png"])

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

    def test_archive_keeps_other_recordings_when_optional_metadata_is_invalid(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            base = {
                "format": "katman", "version": 1, "name": "Good",
                "created": "2026-12-09T20:18:28", "duration": 60,
                "sources": [{"type": "video"}],
            }
            inputs = {
                "good": base,
                "bad-timestamp": dict(base, created=None),
                "bad-name": dict(base, name=42),
            }
            original = {}
            for name, data in inputs.items():
                path = folder / name / "project.katman"
                path.parent.mkdir()
                path.write_text(json.dumps(data), encoding="utf-8")
                original[path] = path.read_bytes()
            with patch.object(studio_service, "load_settings", return_value={"library": str(folder)}):
                rows = studio_service.recordings()["rows"]
            self.assertEqual(len(rows), 3)
            self.assertEqual(Path(rows[-1]["path"]).parent.name, "bad-timestamp")
            self.assertEqual(rows[-1]["created"], "")
            by_folder = {Path(row["path"]).parent.name: row for row in rows}
            self.assertEqual(by_folder["bad-name"]["name"], "bad-name")
            self.assertEqual(by_folder["good"]["name"], "Good")
            self.assertEqual(by_folder["good"]["created"], base["created"])
            for path, contents in original.items():
                self.assertEqual(path.read_bytes(), contents)

    def test_archive_skips_json_that_is_not_a_project_object(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            path = folder / "project.katman"
            path.write_text("[]", encoding="utf-8")
            with patch.object(studio_service, "load_settings", return_value={"library": str(folder)}):
                self.assertEqual(studio_service.recordings()["rows"], [])
            self.assertEqual(path.read_text(encoding="utf-8"), "[]")

    def test_archive_cover_reuses_the_cache_and_tracks_video_changes(self):
        from subprocess import CompletedProcess

        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            video = folder / "capture.mkv"
            video.write_bytes(b"original video")
            project = folder / "project.katman"
            project.write_text(json.dumps({
                "format": "katman", "version": 1,
                "sources": [{"type": "video", "file": video.name}],
            }), encoding="utf-8")
            with patch.object(studio_service, "CACHE", folder / "cache"), patch.object(
                studio_service.subprocess, "run", return_value=CompletedProcess([], 0, b"cover")
            ) as ffmpeg:
                original = studio_service.recording_cover(project)
                self.assertEqual(studio_service.recording_cover(project), original)
                ffmpeg.assert_called_once()
                video.write_bytes(b"replacement video")
                replacement = studio_service.recording_cover(project)
                self.assertNotEqual(replacement, original)
                self.assertEqual(ffmpeg.call_count, 2)
                video.unlink()
                self.assertIsNone(studio_service.recording_cover(project))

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

    def test_hyprland_launcher_reports_focus_only_when_a_window_is_found(self):
        from subprocess import CompletedProcess

        with patch.object(ui, "hyprland_available", return_value=True):
            for response, focused in (("ok", True), ("warning: window not found", False)):
                with self.subTest(response=response), patch.object(
                    ui.subprocess, "run", return_value=CompletedProcess([], 0, response, "")
                ) as run:
                    self.assertIs(ui.focus_editor(), focused)
                    self.assertEqual(run.call_count, 1 if focused else 2)
