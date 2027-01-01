# SPDX-License-Identifier: GPL-3.0-only
"""Small, line-based settings exchange with the native Alt+Z overlay."""
import json
from pathlib import Path

from .common import CONFIG, SETTINGS_FILE, atomic_json
from .configuration import validate_config


def exchange(arguments):
    marker = CONFIG / "independent-replay"
    if SETTINGS_FILE.is_symlink() or marker.is_symlink():
        raise ValueError("Edit linked settings at their source.")
    raw = json.loads(SETTINGS_FILE.read_text()) if SETTINGS_FILE.exists() else {}
    settings = validate_config(raw)
    library = settings["library"]
    if any(c in library for c in "\r\n\0"):
        raise ValueError("Unsupported library path.")
    independent = marker.is_file()
    flags = "".join("1" if value else "0" for value in (
        settings["auto_replay"], settings["shortcuts_enabled"], independent))
    if not arguments:
        return flags + "\n" + library
    if len(arguments) != 4:
        raise ValueError("Expected current and updated Layer settings.")
    old, old_library, new, path = arguments
    if old != flags or old_library != library:
        raise ValueError("Settings changed. Reopen the menu.")
    if len(new) != 3 or set(new) - set("01"):
        raise ValueError("Invalid settings.")
    if (not path.strip() or any(c in path for c in "\r\n\0")
            or not (path.startswith("~/") or Path(path).is_absolute())):
        raise ValueError("Use an absolute folder or ~/Videos.")
    updated = dict(raw, library=path, auto_replay=new[0] == "1",
                   shortcuts_enabled=new[1] == "1")
    validate_config(updated)
    change = independent != (new[2] == "1")
    if change:
        if independent:
            if marker.stat().st_size:
                raise ValueError("Replay marker contains data.")
            marker.unlink()
        else:
            marker.touch(mode=0o600, exist_ok=False)
    try:
        atomic_json(SETTINGS_FILE, updated)
    except OSError:
        if change:
            if independent:
                marker.touch(mode=0o600, exist_ok=False)
            elif marker.is_file() and not marker.stat().st_size:
                marker.unlink()
        raise
    return "OK"
