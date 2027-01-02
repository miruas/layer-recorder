# SPDX-License-Identifier: GPL-3.0-only
"""Application overrides, focus detection and opt-in microphone defaults."""
import json
import re
import subprocess

from .common import atomic_json
from .configuration import load_settings, validate_config


def controls(cfg, applications):
    profiles = cfg["application_profiles"]
    names = {name.casefold(): name for name in applications if name and len(name) <= 80}
    names.update({name.casefold(): name for name in profiles})
    ordered = sorted(names.values(), key=str.casefold)
    values = [profiles.get(name, {}) for name in ordered]
    return {
        "profiles": ["New profile", *ordered],
        "profile_fps": ["", *(str(v.get("fps", "")) for v in values)],
        "profile_rates": ["", *(str(v.get("bitrate", "")) for v in values)],
        "profile_pause": [0, *(int(v.get("pause_previews", False)) for v in values)],
        "profile_auto": [-1, *(int(v.get("on_focus", False)) if v else -1 for v in values)],
        "mic_options": [int(cfg["mic_denoise"]), int(cfg["mic_normalize"])],
    }


def update(path, action, name, payload):
    if path.is_symlink():
        raise ValueError("Edit linked settings at their source.")
    raw = json.loads(path.read_text()) if path.exists() else {}
    config = validate_config(raw)
    if action == "mic-defaults":
        if not re.fullmatch("[01]{2}", name):
            raise ValueError("Invalid microphone options.")
        raw.update(mic_denoise=name[0] == "1", mic_normalize=name[1] == "1")
    else:
        profiles = config["application_profiles"].copy()
        name = name.strip()
        key = next((k for k in profiles if k.casefold() == name.casefold()), name)
        if action == "profile-remove":
            if key not in profiles:
                raise ValueError("Profile no longer exists. Refresh the archive.")
            del profiles[key]
        elif action == "profile":
            if not re.fullmatch(r"[0-9]{0,3},[0-9]{0,6},[01](?:,[01])?", payload):
                raise ValueError("Use whole numbers for FPS and kbps.")
            fps, bitrate, auto, *pause = payload.split(",")
            options = {}
            if fps:
                options["fps"] = int(fps)
            if bitrate:
                options["bitrate"] = int(bitrate)
            if auto == "1":
                options["on_focus"] = True
            if (pause[0] == "1" if pause else profiles.get(key, {}).get("pause_previews")):
                options["pause_previews"] = True
            profiles[key] = options
        else:
            raise ValueError("Unknown profile action.")
        raw["application_profiles"] = profiles
    validate_config(raw)
    atomic_json(path, raw)


class FocusProfiles:
    """Reuse the existing desktop identity poll. Read JSON only after a change."""
    def __init__(self, path):
        self.path = path
        self.stamp = None
        self.enabled = set()

    def matches(self, application):
        try:
            stat = self.path.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if self.stamp != stamp:
                profiles = load_settings(self.path)["application_profiles"]
                self.enabled = {k.casefold() for k, v in profiles.items() if v.get("on_focus")}
                self.stamp = stamp
        except (OSError, ValueError):
            return False
        return bool(application and application.casefold() in self.enabled)


def mic_test():
    # Raw RMS and peak measurement on the default input. No sample is persisted.
    try:
        result = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-f", "pulse",
                                 "-i", "default", "-t", "3", "-af", "volumedetect",
                                 "-f", "null", "-"], capture_output=True, timeout=8, text=True)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Could not test the default microphone. Check audio permissions.") from None
    levels = dict(re.findall(r"(max|mean)_volume: (-?[0-9.]+) dB", result.stderr))
    if result.returncode or not {"max", "mean"} <= levels.keys():
        raise ValueError("No default microphone signal. Check the input device.")
    peak = float(levels["max"])
    hint = "Lower input gain." if peak >= -1 else "Check mute or input gain." if peak < -40 else "Signal detected."
    return f"Mic peak {peak:.1f} dBFS, average {levels['mean']} dBFS. {hint}"
