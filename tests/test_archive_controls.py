# SPDX-License-Identifier: GPL-3.0-only
import unittest
from unittest.mock import patch
from layer_core import studio_service, identity


class ArchiveControls(unittest.TestCase):
    def test_configurable_presets(self):
        labels = studio_service.preset_labels
        self.assertEqual(labels(dict(replay_short=45, replay_long=90)), ["45 s", "1:30"])
        self.assertEqual(labels(dict(replay_short=60, replay_long=300)), ["1 min", "5 min"])

    @patch("layer_core.__main__.ensure_daemon")
    @patch("layer_core.studio_service.request")
    def test_explicit_actions_do_not_toggle_after_shortcuts(self, request, ensure):
        request.return_value = dict(recording=False, paused=False, replay=False)
        self.assertIn("already stopped", studio_service.capture("record-stop"))
        request.assert_called_once_with("set-capture-state", kind="record", enabled=False)
        studio_service.capture("pause")
        request.assert_called_with("set-paused", enabled=True)
        studio_service.capture("resume")
        request.assert_called_with("set-paused", enabled=False)
        studio_service.capture("mark")
        request.assert_called_with("mark")
        studio_service.capture("replay-start")
        request.assert_called_with("set-capture-state", kind="replay", enabled=True)

    @patch("layer_core.platform_capture.desktop_provider", return_value="hyprland")
    @patch("layer_core.identity._hyprland_client", side_effect=AssertionError)
    def test_native_focus_uses_same_aliases_and_ignores_internal_windows(self, *_):
        def label(name):
            return identity.focused_application(remember=False, live_only=True,
                                                hypr_window={"class": name})
        self.assertEqual(label("vesktop"), "Discord")
        self.assertIsNone(label("layer"))
        self.assertIsNone(label(""))
