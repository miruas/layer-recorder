# SPDX-License-Identifier: GPL-3.0-only
import unittest
from unittest.mock import patch

from layer_core import overlay_control


class OverlayControl(unittest.TestCase):
    def setUp(self):
        self.request = self.enterContext(patch.object(overlay_control, "request"))
        self.enterContext(patch.object(overlay_control, "settings",
                                      return_value=dict(buffer=300, replay_short=15, replay_long=120)))

    def test_one_command_per_action(self):
        for kind in ("record", "replay"):
            for op in ("start", "stop"):
                self.request.reset_mock()
                overlay_control.dispatch(f"{op}-{kind}")
                self.request.assert_called_once_with("set-capture-state", kind=kind, enabled=op == "start")
        for name in ("toggle-record", "toggle-replay", "toggle-pause"):
            self.request.reset_mock()
            overlay_control.dispatch(name)
            self.request.assert_called_once_with(name)

    def test_save_uses_layer_buffer_and_durations(self):
        for name, seconds in (("save", 300), ("save-1", 15), ("save-5", 120)):
            self.request.reset_mock()
            overlay_control.dispatch(name)
            self.request.assert_called_once_with("save-replay", seconds=seconds)

    def test_no_arbitrary_commands(self):
        with self.assertRaises(ValueError):
            overlay_control.dispatch("shutdown")
        self.request.assert_not_called()
