# SPDX-License-Identifier: GPL-3.0-only
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from layer_core import profiles
from layer_core.configuration import load_settings


class ProfileControls(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'settings.json'
        self.path.write_text('{"fps": 50}')

    def test_live_changes_and_case_insensitive_updates(self):
        focus = profiles.FocusProfiles(self.path)
        self.assertFalse(focus.matches('Game'))
        profiles.update(self.path, 'profile', 'Game', '45,10000,1')
        self.assertTrue(focus.matches('GAME'))
        self.assertFalse(focus.matches(None))
        with patch('layer_core.profiles.load_settings', side_effect=AssertionError):
            self.assertTrue(focus.matches('Game'))
        profiles.update(self.path, 'mic-defaults', '10', '')
        data = profiles.controls(load_settings(self.path), ['game', 'App'])
        self.assertEqual(data['profiles'], ['New profile', 'App', 'Game'])
        self.assertEqual(data['profile_auto'], [-1, -1, 1])
        self.assertEqual(data['mic_options'], [1, 0])
        profiles.update(self.path, 'profile', 'game', ',3000,0')
        self.assertFalse(focus.matches('Game'))
        profiles.update(self.path, 'profile-remove', 'GAME', '')
        cfg = load_settings(self.path)
        self.assertEqual(cfg['application_profiles'], {})
        self.assertEqual(cfg['fps'], 50)

    def test_invalid_edits_are_atomic(self):
        for value in ('241,,0', '1,900,1', ',,0', '1234,,1'):
            with self.assertRaises(ValueError):
                profiles.update(self.path, 'profile', 'Game', value)
            self.assertEqual(json.loads(self.path.read_text()), {'fps': 50})

    def test_level_without_live_input(self):
        run = subprocess.run
        def tone(args, **kwargs):
            i = args.index('pulse')
            args[i:i+3] = ['lavfi', '-i', 'sine=frequency=440']
            return run(args, **kwargs)
        with patch('layer_core.profiles.subprocess.run', side_effect=tone):
            self.assertIn('Signal detected', profiles.mic_test())
        with patch('layer_core.profiles.subprocess.run', side_effect=subprocess.TimeoutExpired('ffmpeg', 8)):
            with self.assertRaises(ValueError):
                profiles.mic_test()
