# SPDX-License-Identifier: GPL-3.0-only
"""Local recording-library and capture operations used by the Layer window."""

import json
import os
import subprocess
import sys
from pathlib import Path

from .common import SETTINGS_FILE, atomic_json, request, settings
from .concat_bridge import prepare
from .configuration import load_settings


def recordings():
    library = Path(load_settings(SETTINGS_FILE)["library"]).expanduser()
    result = []
    for directory, dirs, files in os.walk(library):
        if len(Path(directory).relative_to(library).parts) >= 4:
            dirs.clear()
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        if "project.katman" not in files:
            continue
        path = Path(directory) / "project.katman"
        try:
            if path.stat().st_size > 32 * 1024 * 1024:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("format") != "katman" or data.get("version") != 1:
                continue
            duration = data.get("recorded_duration")
            seconds = max(0, int(data["duration"] if duration is None else duration))
            created = data.get("created")
            name = data.get("name")
            audio = sum(source["type"] == "audio" for source in data["sources"])
            result.append({
                "path": str(path.absolute()),
                "name": name if isinstance(name, str) and name else path.parent.name,
                "created": created if isinstance(created, str) else "",
                "details": f"{seconds // 60}:{seconds % 60:02d} · {audio} audio",
            })
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            continue
    result.sort(key=lambda row: (row["created"], row["path"]), reverse=True)
    return {"folder": str(library), "rows": result}


def set_library(path):
    folder = Path(path).resolve(strict=True)
    if not folder.is_dir():
        raise ValueError("Choose a recording folder.")
    raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) if SETTINGS_FILE.is_file() else {}
    if not isinstance(raw, dict):
        raise ValueError("Layer’s settings file is invalid.")
    raw["library"] = str(folder)
    atomic_json(SETTINGS_FILE, raw)
    return recordings()


def capture(action):
    from .__main__ import ensure_daemon

    config = settings()
    actions = {"record": "toggle-record", "replay": "toggle-replay",
               "save-1": "save-replay", "save-5": "save-replay"}
    extra = {}
    if action.startswith("save-"):
        extra["seconds"] = config["replay_short" if action == "save-1" else "replay_long"]
    ensure_daemon()
    result = request(actions[action], **extra)
    if action == "record":
        return "Recording started." if result.get("recording") else "Recording saved."
    if action == "replay":
        return "Replay enabled." if result.get("replay") else "Replay disabled."
    return "Replay saved."


def main():
    operation, *args = sys.argv[1:]
    if operation == "recordings" and not args:
        output = recordings()
    elif operation == "prepare" and len(args) == 1:
        output = str(prepare(args[0]))
    elif operation == "library" and len(args) == 1:
        output = set_library(args[0])
    elif operation in ("record", "replay", "save-1", "save-5") and not args:
        output = capture(operation)
    elif operation == "capture-settings" and not args:
        from .gsr_control import run
        run("show-recording-settings")
        output = ""
    else:
        raise ValueError("Unsupported Layer action.")
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
