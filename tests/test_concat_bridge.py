import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from layer_core.concat_bridge import CONCAT_VERSION, TICKS_PER_SECOND, prepare


class ConcatBridge(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.recording = root / "recording"
        self.recording.mkdir()
        (self.recording / "screen.mkv").touch()
        (self.recording / "mic.mkv").touch()
        self.path = self.recording / "project.katman"
        self.project = {
            "format": "katman", "version": 1, "name": "Recording", "fps": 60, "duration": 10,
            "sources": [
                {"id": "screen", "name": "Screen", "type": "video", "file": "screen.mkv",
                 "width": 1920, "height": 1080, "media_duration": 11, "trim_in": 0.125},
                {"id": "mic", "name": "Microphone", "type": "audio", "file": "mic.mkv",
                 "timeline_start": 0.5, "media_duration": 11, "trim_in": 0.75, "gain": 0.7},
            ],
        }
        self.path.write_text(json.dumps(self.project))
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"XDG_DATA_HOME": str(root / "data")}).start()
        self.probe = patch("layer_core.concat_bridge.probe", side_effect=self.probe_media).start()

    def test_microphone_defaults_only_on_first_import(self):
        self.project["sources"][1]["kind"] = "microphone"
        self.project["sources"].append(dict(self.project["sources"][1], id="app", kind="application", name="Voice chat"))
        self.path.write_text(json.dumps(self.project))
        cfg = self.recording / "settings.json"
        cfg.write_text('{"mic_denoise":true,"mic_normalize":true}')
        with patch("layer_core.common.SETTINGS_FILE", cfg):
            path = prepare(self.path) / "project.concat"
            items = {item["name"]: item for item in json.loads(path.read_text())["items"].values()}
            self.assertEqual([f["package"] for f in items["Microphone"]["filters"]],
                             ["concat.denoise", "concat.loudness"])
            self.assertFalse(items["Voice chat"].get("filters"))
            original = path.read_bytes()
            cfg.write_text("{}")
            self.assertEqual((prepare(self.path) / "project.concat").read_bytes(), original)


    def test_markers_on_saved_timeline(self):
        self.project["markers"] = [-1, 0, 2.5, 10, "invalid"]
        self.path.write_text(json.dumps(self.project))
        document = json.loads((prepare(self.path) / "project.concat").read_text())
        marks = document["sequences"]["tl1"]["markers"]
        self.assertEqual([m["at"] for m in marks], [0, int(2.5 * TICKS_PER_SECOND)])
        self.assertEqual(marks[-1]["id"], "mr" + str(document["mint"]["0"]))

    @staticmethod
    def probe_media(path):
        if path.name == "screen.mkv":
            stream = {"codec_type": "video", "codec_name": "hevc", "width": 1920,
                      "height": 1080, "avg_frame_rate": "60/1"}
        else:
            stream = {"codec_type": "audio", "codec_name": "opus", "index": 0,
                      "channels": 2, "sample_rate": "48000"}
        return {"format": {"duration": "11"}, "streams": [stream]}

    def test_import_preserves_sync_tracks_and_reopens_the_existing_concat_edit(self):
        original = self.path.read_bytes()
        folder = prepare(self.path)
        document = folder / "project.concat"
        movie = json.loads(document.read_text())
        self.assertEqual(movie["view"]["showing"], "tl1")
        self.assertEqual(json.loads((folder / "concat.json").read_text())["concat"], CONCAT_VERSION)
        items = {item["name"]: item for item in movie["items"].values()}
        self.assertEqual(len(movie["lanes"]), 2)
        self.assertEqual(len(items), 2)
        self.assertTrue(items["Screen"]["layer_capture_anchor"])
        self.assertEqual(items["Microphone"]["layer_capture_group"],
                         items["Screen"]["layer_capture_group"])
        self.assertEqual(items["Screen"]["len"], 10 * TICKS_PER_SECOND)
        self.assertEqual(items["Microphone"]["len"] + items["Microphone"]["start"], 10 * TICKS_PER_SECOND)
        self.assertEqual(items["Screen"]["content"]["media"]["time"]["linear"]["src_in"],
                         TICKS_PER_SECOND // 8)
        self.assertEqual(items["Microphone"]["start"], TICKS_PER_SECOND // 2)
        self.assertEqual(items["Microphone"]["content"]["media"]["time"]["linear"]["src_in"],
                         TICKS_PER_SECOND // 4)
        self.assertEqual(items["Microphone"]["sound"]["volume"], 0.7)
        self.assertEqual({value["path"] for value in movie["media"].values()},
                         {str(self.recording / filename) for filename in ("screen.mkv", "mic.mkv")})
        document.write_text("Already edited in Concat")
        self.probe.reset_mock()
        self.assertEqual(prepare(self.recording), folder)
        self.probe.assert_not_called()
        self.assertEqual(document.read_text(), "Already edited in Concat")
        self.assertEqual(self.path.read_bytes(), original)

    def test_probe_once_per_used_source_across_sections(self):
        self.project["sources"].append(dict(self.project["sources"][1], id="unused", file="absent.mkv"))
        self.project["sections"] = [
            {"start": start, "end": start + 3, "enabled_ids": ["screen", "mic"]}
            for start in (0, 5)
        ]
        self.path.write_text(json.dumps(self.project))
        document = json.loads((prepare(self.path) / "project.concat").read_text())
        self.assertCountEqual([call.args[0].name for call in self.probe.call_args_list],
                              ["screen.mkv", "mic.mkv"])
        self.assertEqual([media["kind"] for media in document["media"].values()], ["video", "audio"])
        self.assertEqual(len(document["items"]), 4)

    def test_import_keeps_hdr_and_source_gain_in_explicit_sections(self):
        self.project["sections"] = [{"start": 0, "end": 10, "enabled_ids": ["screen", "mic"]}]
        self.path.write_text(json.dumps(self.project))

        def hdr_probe(path):
            result = self.probe_media(path)
            if path.name == "screen.mkv":
                result["streams"][0]["color_transfer"] = "smpte2084"
            return result

        self.probe.side_effect = hdr_probe
        folder = prepare(self.path)
        document = json.loads((folder / "project.concat").read_text())
        self.assertEqual(document["sequences"]["tl1"]["frame"]["color"], "pq")
        audio = next(item for item in document["items"].values() if item["name"] == "Microphone")
        self.assertEqual(audio["sound"]["volume"], 0.7)

    def test_reopen_native_project_folder_or_file_without_loading_media(self):
        folder = prepare(self.path)
        self.probe.reset_mock()
        for native_path in (folder, folder / "concat.json", folder / "project.concat"):
            self.assertEqual(prepare(native_path), folder)
        self.probe.assert_not_called()

    def test_existing_document_without_manifest_is_rejected_without_reimport(self):
        folder = prepare(self.path)
        (folder / "concat.json").unlink()
        document = folder / "project.concat"
        original = document.read_bytes()
        self.probe.reset_mock()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            prepare(self.path)
        self.probe.assert_not_called()
        self.assertEqual(document.read_bytes(), original)
        self.assertEqual({file.name for file in folder.iterdir()}, {"project.concat"})

    def test_pending_document_is_preserved_for_concat_recovery(self):
        folder = prepare(self.path)
        document = folder / "project.concat"
        pending = folder / "project.concat.new"
        document.rename(pending)
        original = pending.read_bytes()
        manifest = folder / "concat.json"
        self.probe.reset_mock()
        for name in ("concat.json", "wolfcut.json"):
            with self.subTest(manifest=name):
                current = folder / name
                if current != manifest:
                    manifest.rename(current)
                self.assertEqual(prepare(self.path), folder)
                self.assertFalse(document.exists())
                self.assertEqual(pending.read_bytes(), original)
        self.probe.assert_not_called()

    def test_rejects_untranslated_privacy_edits(self):
        self.project["sections"] = [{"start": 0, "end": 10, "enabled_ids": ["screen"],
                                     "blackout_ids": ["screen"]}]
        self.path.write_text(json.dumps(self.project))
        with self.assertRaisesRegex(ValueError, "--legacy-editor"):
            prepare(self.path)
        self.probe.assert_not_called()
