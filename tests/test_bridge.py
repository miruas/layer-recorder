# SPDX-License-Identifier: GPL-3.0-only
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from layer_core import bridge


class BridgeActions(unittest.TestCase):
    @patch("layer_core.__main__.ensure_daemon")
    @patch("layer_core.bridge.request")
    def test_independent_replay_does_not_follow_overlay_stop(self, request, ensure):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, "CONFIG", Path(tmp)):
            marker = Path(tmp) / "independent-replay"
            marker.touch()
            bridge.mirror("replay-on")
            request.assert_not_called()
            request.return_value = {"gsr_mode": "replay", "recording": False}
            bridge.mirror("replay-off")
            request.assert_called_once_with("status")
            request.return_value["recording"] = True
            bridge.mirror("replay-off")
            request.assert_called_with("gsr-action", command="record-off")
            marker.unlink()
            bridge.mirror("replay-off")
            request.assert_called_with("gsr-action", command="replay-off")

    def test_atomic_settings_write_uses_private_unique_temp(self):
        from layer_core.common import atomic_json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            other = Path(tmp) / "other"
            other.write_text("keep")
            path.with_suffix(".json.tmp").symlink_to(other)
            atomic_json(path, {"fps": 60})
            self.assertEqual(other.read_text(), "keep")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(TypeError):
                atomic_json(path, {"invalid": object()})
            self.assertFalse(list(Path(tmp).glob(".layer-*")))
            self.assertIn("60", path.read_text())

    @patch('layer_core.__main__.subprocess.Popen')
    @patch('layer_core.bridge.request')
    @patch('layer_core.__main__.ensure_daemon')
    @patch('layer_core.bridge.settings', return_value={'replay_short': 60, 'replay_long': 300})
    def test_save_durations_and_explicit_states(self, settings, ensure, request, notify):
        request.return_value = 'project.katman'
        bridge.mirror('save-1')
        request.assert_called_with('gsr-action',command='save-1',seconds=60)
        bridge.mirror('save-5')
        request.assert_called_with('gsr-action',command='save-5',seconds=300)
        self.assertEqual(settings.call_count, 2)
        request.return_value = {'recording': False}
        bridge.mirror('record-off')
        request.assert_called_with('gsr-action',command='record-off')
        count=ensure.call_count
        with self.assertRaises(ValueError):
            bridge.mirror('invalid')
        self.assertEqual(ensure.call_count, count)
        notify.assert_not_called()


if __name__ == '__main__':
    unittest.main()
