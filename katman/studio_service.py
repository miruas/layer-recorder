# SPDX-License-Identifier: GPL-3.0-only
"""Local recording-library and capture operations used by the Layer window."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .common import CACHE, SETTINGS_FILE, atomic_json, load_project, request, settings
from .concat_bridge import prepare
from .configuration import DEFAULTS, LAYOUTS, load_settings
from . import folders, recovery


def recordings():
    cfg = {**DEFAULTS, **load_settings(SETTINGS_FILE)}
    library = Path(cfg["library"]).expanduser()
    _, index = folders.read_index(SETTINGS_FILE)
    names = index["folders"]
    positions = {name: i+1 for i, name in enumerate(names)}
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
            assigned = index["items"].get(folders.reference(path, data))
            result.append({
                "application": folders.application(data),
                "collection": positions.get(assigned, 0),
                "path": str(path.absolute()),
                "name": name if isinstance(name, str) and name else path.parent.name,
                "created": created if isinstance(created, str) else "",
                "details": f"{seconds // 60}:{seconds % 60:02d} · {audio} audio",
            })
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            continue
    result.sort(key=lambda row: (row["created"], row["path"]), reverse=True)
    groups = ["All recordings"] + ["Folder / " + name for name in names]
    if cfg["group_by_app"]:
        groups += sorted({"App / " + row["application"] for row in result}, key=str.casefold)
    pending = recovery.pending(cfg, CACHE)
    return {"storage": recovery.describe(recovery.location(cfg, CACHE)),
            "recovery": "Interrupted recording found. Restore completed segments to the library." if pending else "",
            "folder": str(library), "rows": result, "groups": groups,
            "collections": [folders.UNFILED, *names],
            "exports": str(Path(cfg["exports"]).expanduser()),
            "layouts": [LAYOUTS.index(cfg["recording_layout"]), LAYOUTS.index(cfg["export_layout"]),
                        int(not cfg["group_by_app"]), int(cfg["cover_frame"] == "last")]}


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


def recording_cover(project):
    """Decode only the opening frame or a short, downscaled tail."""
    project = Path(project)
    if not project.is_file() or project.stat().st_size > 32 * 1024 * 1024:
        return None
    path, data = load_project(project)
    for source in data["sources"]:
        if source["type"] == "video":
            media = (path.parent / source["file"]).resolve()
            if media.is_file():
                break
    else:
        return None

    stat = media.stat()
    last = load_settings(SETTINGS_FILE).get("cover_frame") == "last"
    fingerprint = (last, str(media), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    key = hashlib.sha256(os.fsencode(repr(fingerprint))).hexdigest()
    folder = CACHE / "archive-covers-v2"
    cover = folder / f"{key}.jpg"
    if cover.is_file():
        return str(cover)

    frame = subprocess.run([
        "ffmpeg", "-v", "error", "-nostdin", "-threads", "2", "-filter_threads", "1",
        "-protocol_whitelist", "file", "-format_whitelist", "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2",
        *(["-sseof", "-1"] if last else []),
        "-i", str(media), "-map", "0:v:0", "-frames:v", "1",
        "-vf", "scale=160:90:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1" + (",reverse" if last else ""),
        "-c:v", "mjpeg", "-q:v", "9", "-threads", "1", "-f", "image2pipe", "pipe:1",
    ], capture_output=True, check=True, timeout=8).stdout
    if not frame:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".jpg", delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(frame)
            temp.close()
            temporary.replace(cover)
        finally:
            temporary.unlink(missing_ok=True)
    return str(cover)


def recording_covers(projects):
    """Keep rows aligned even if a recording disappears during scrolling."""
    covers = []
    for project in projects:
        try:
            covers.append(recording_cover(project))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
            covers.append(None)
    return covers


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
    elif operation == "cover" and len(args) == 1:
        output = recording_cover(args[0])
    elif operation == "covers" and 1 <= len(args) <= 4:
        output = recording_covers(args)
    elif operation == "default-output" and len(args) == 2:
        output = folders.default_output(args[1], load_settings(SETTINGS_FILE), audio=args[0] == "audio")
    elif operation == "prepare-open" and len(args) == 1:
        output = {**folders.destination(args[0], load_settings(SETTINGS_FILE)), "path": str(prepare(args[0]))}
    elif operation == "recover" and not args:
        recovery.restore(load_settings(SETTINGS_FILE), CACHE)
        output = recordings()
    elif operation == "reset-spool" and not args:
        folders.update_setting(SETTINGS_FILE, "recording_cache", "")
        output = recordings()
    elif operation == "spool" and len(args) == 1:
        path = Path(args[0]).resolve(strict=True)
        if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
            raise ValueError("Choose a writable temporary recording folder.")
        with tempfile.TemporaryDirectory(dir=path, prefix=".layer-check-") as probe:
            with recovery.exclusive(Path(probe)):
                pass
        folders.update_setting(SETTINGS_FILE, "recording_cache", str(path))
        output = recordings()
    elif operation == "exports" and len(args) == 1:
        path = Path(args[0]).resolve(strict=True)
        if not path.is_dir():
            raise ValueError("Choose an export folder.")
        folders.update_setting(SETTINGS_FILE, "exports", str(path))
        output = recordings()
    elif operation == "organize" and len(args) <= 1:
        folders.organize(SETTINGS_FILE, args[0] if args else sys.stdin.read())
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
