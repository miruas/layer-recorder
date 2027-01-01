# SPDX-License-Identifier: GPL-3.0-only
import unittest
from layer_core.configuration import apply_profile, validate_config


class ApplicationProfiles(unittest.TestCase):
    def test_override_preserves_other_options_and_original(self):
        config = validate_config(dict(capture_quality="high", capture_advanced={"bitrate_mode": "qp"},
                                      application_profiles={"Discord": {"fps": 30, "bitrate": 7000}}))
        self.assertIs(apply_profile(config, "Desktop"), config)
        capture = apply_profile(config, "discord")
        self.assertEqual((capture["fps"], capture["bitrate"], capture["capture_quality"]), (30, 7000, "custom"))
        self.assertEqual(capture["capture_advanced"]["bitrate_mode"], "cbr")
        self.assertEqual(config["capture_advanced"]["bitrate_mode"], "qp")

    def test_limit_overrides(self):
        for profile in ({"fps": True}, {"bitrate": 0}, {"gsr_binary": "example"}, {"library": "/tmp"}):
            with self.assertRaises(ValueError):
                validate_config(dict(application_profiles={"Discord": profile}))


class ReplayDuration(unittest.TestCase):
    def test_custom_seconds(self):
        from unittest.mock import patch
        from layer_core import __main__ as cli
        self.enterContext(patch.object(cli, "ensure_daemon"))
        self.enterContext(patch("builtins.print"))
        request = self.enterContext(patch.object(cli, "request", return_value="project.katman"))
        with patch("sys.argv", ["layer", "save", "45"]):
            cli.main()
        request.assert_called_once_with("save-replay", seconds=45)
