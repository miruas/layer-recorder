# SPDX-License-Identifier: GPL-3.0-only
"""Local recording-library and capture operations used by the Layer window."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .common import CACHE, SETTINGS_FILE, atomic_json, load_project, request, settings
from .concat_bridge import prepare
from .configuration import DEFAULTS, LAYOUTS, PREVIEW_MODES, load_settings
from . import folders, recovery, export_queue, profiles, previews


def valid_entry(entry):
    return (type(entry.get("seconds")) is int and
            all(isinstance(entry.get(k), str) for k in ("ref", "application", "name", "created", "details")))


def preset_labels(config):
    def label(seconds):
        minutes, rest = divmod(seconds, 60)
        if not rest:
            return f"{minutes} min"
        return f"{minutes}:{rest:02d}" if minutes else f"{rest} s"
    return [label(config[key]) for key in ("replay_short", "replay_long")]


def recordings():
    cfg = {**DEFAULTS, **load_settings(SETTINGS_FILE)}
    library = Path(cfg["library"]).expanduser()
    _, index = folders.read_index(SETTINGS_FILE)
    names = index["folders"]
    positions = {name: i+1 for i, name in enumerate(names)}
    order = index.get("sort", "Newest")
    cache_path = CACHE / ("archive-" + hashlib.sha256(os.fsencode(library)).hexdigest() + ".json")
    old, current = {}, {}
    try:
        if cache_path.stat().st_size < 32 * 1024 * 1024:
            saved = json.loads(cache_path.read_text())
            if isinstance(saved, dict):
                old = saved
    except (ValueError, OSError):
        pass
    result = []
    preview_dir = previews.folder(cfg["preview_mode"], os.getppid())
    for path in previews.projects(library):
        try:
            st = path.lstat()
            if st.st_size > 32 * 1024 * 1024 or not stat.S_ISREG(st.st_mode):
                continue
            stamp = previews.stamp(st)
            key = str(path.absolute())
            entry = old.get(key)
            if (not isinstance(entry, dict) or entry.get("stamp") != stamp or not valid_entry(entry)
                    or not isinstance(entry.get("videos"), list)
                    or (order == "Largest" and not isinstance(entry.get("media_files"), list))):
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("format") != "katman" or data.get("version") != 1:
                    continue
                duration = data.get("recorded_duration")
                seconds = max(0, int(data["duration"] if duration is None else duration))
                created = data.get("created")
                name = data.get("name")
                audio = sum(source["type"] == "audio" for source in data["sources"])
                entry = dict(stamp=stamp, videos=previews.videos(data), ref=folders.reference(path, data),
                             application=folders.application(data), seconds=seconds,
                             name=name if isinstance(name, str) and name else path.parent.name,
                             created=created if isinstance(created, str) else "",
                             details=f"{seconds // 60}:{seconds % 60:02d} · {audio} audio")
                # Keep filenames in the cache, never file sizes. A remux or
                # recovery can replace media without changing the manifest.
                if order == "Largest":
                    entry["media_files"] = list(dict.fromkeys(
                        source["file"] for source in data["sources"]
                        if isinstance(source.get("file"), str)))
            current[key] = entry
            ref = entry["ref"]
            meta = index.get("metadata", {}).get(ref, {})
            row = dict(entry, path=key, collection=positions.get(index["items"].get(ref), 0),
                       name=meta.get("title") or entry["name"], notes=meta.get("notes", ""),
                       favorite=bool(meta.get("favorite")), trashed=bool(meta.get("trashed")))
            if order == "Largest":
                total = 0
                parent = path.parent.resolve()
                seen = set()
                for name in entry["media_files"]:
                    try:
                        file = (parent / name).resolve()
                        if not file.is_relative_to(parent):
                            continue
                        info = file.stat()
                        inode = (info.st_dev, info.st_ino)
                        if stat.S_ISREG(info.st_mode) and inode not in seen:
                            total += info.st_size
                            seen.add(inode)
                    except (OSError, ValueError, RuntimeError, TypeError):
                        continue
                row.update(size=total, details=f"{total / 2**20:.1f} MiB · {row['details']}")
            row["cover_path"], _ = previews.target(path, entry, preview_dir, cfg["cover_frame"])
            row.pop("videos", None)
            row.pop("media_files", None)
            result.append(row)
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            continue
    if current != old and (len(current) >= 40 or old):
        try:
            atomic_json(cache_path, current)
        except OSError:
            pass
    result.sort(key=lambda row: (row["created"], row["path"]), reverse=order != "Oldest")
    if order in ("Longest", "Largest"):
        result.sort(key=lambda row: row["size" if order == "Largest" else "seconds"], reverse=True)
    elif order in ("Name", "Application"):
        result.sort(key=lambda row: row[order.lower()].casefold())
    groups = ["All recordings"] + ["Folder / " + name for name in names]
    if cfg["group_by_app"]:
        groups += sorted({"App / " + row["application"] for row in result}, key=str.casefold)
    if any(row["favorite"] and not row["trashed"] for row in result):
        groups.append("Favorites")
    if any(row["trashed"] for row in result):
        groups.append("Trash")
    pending = recovery.pending(cfg, CACHE)
    try:
        presets = preset_labels(settings())
    except (OSError, ValueError, RuntimeError):
        presets = preset_labels(cfg)
    return {"presets": presets, **profiles.controls(cfg, (row["application"] for row in result)),
            "exporting": export_queue.summary(), "sort_index": folders.SORTS.index(order), "storage": recovery.describe(recovery.location(cfg, CACHE)),
            "recovery": "Interrupted recording found. Restore completed segments to the library." if pending else "",
            "folder": str(library), "rows": result, "groups": groups,
            "collections": [folders.UNFILED, *names],
            "exports": str(Path(cfg["exports"]).expanduser()),
            "layouts": [LAYOUTS.index(cfg["recording_layout"]), LAYOUTS.index(cfg["export_layout"]),
                        int(not cfg["group_by_app"]), int(cfg["cover_frame"] == "last"),
                        PREVIEW_MODES.index(cfg["preview_mode"])]}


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
    """Compatibility endpoint for pre-contact-sheet editors."""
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
    cfg = load_settings(SETTINGS_FILE)
    last = cfg.get("cover_frame") == "last"
    if cfg.get("preview_mode", "disk") != "disk":
        return None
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


def prune_covers(limit=64 * 1024 * 1024):
    """Occasionally evict older Layer JPEGs without walking the cache on each scroll."""
    folder = CACHE / "archive-covers-v2"
    checked = folder / ".checked"
    if not folder.is_dir() or folder.is_symlink():
        return
    try:
        if checked.exists() and time.time() - checked.stat().st_mtime < 3600:
            return
        if checked.is_symlink():
            return
        checked.touch(mode=0o600)
        files = []
        for file in folder.glob("*.jpg"):
            if len(file.stem) == 64 and all(c in "0123456789abcdef" for c in file.stem):
                st = file.lstat()
                files.append((st.st_mtime_ns, st.st_size, file))
        total = 0
        for _, size, path in sorted(files, reverse=True):
            total += size
            if total > limit:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def recording_covers(projects):
    """Keep rows aligned even if a recording disappears during scrolling."""
    prune_covers()
    covers = []
    for project in projects:
        try:
            covers.append(recording_cover(project))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
            covers.append(None)
    return covers


def capture(action):
    from .__main__ import ensure_daemon

    ensure_daemon()
    if action in ("save-1", "save-5"):
        key = "replay_short" if action == "save-1" else "replay_long"
        request("save-replay", seconds=settings()[key])
        return "Replay saved."
    if action == "mark":
        request("mark")
        return "Marker added."
    if action in ("pause", "resume"):
        result = request("set-paused", enabled=action == "pause")
        return "Recording paused." if result["paused"] else "Recording resumed." if result["recording"] else "Recording stopped."
    kind, switch = action.split("-")
    result = request("set-capture-state", kind=kind, enabled=switch == "start")
    if kind == "record":
        if result["recording"]:
            return "Recording started."
        return "Recording saved." if result.get("saved") else "Recording already stopped."
    return "Replay enabled." if result["replay"] else "Replay disabled."


def main():
    operation, *args = sys.argv[1:]
    if operation == "recordings" and not args:
        output = recordings()
    elif operation == "visible" and 1 <= len(args) <= 32:
        previews.request_archive(args)
        output = ""
    elif operation == "cover" and len(args) == 1:
        output = recording_cover(args[0])
    elif operation == "covers" and 1 <= len(args) <= 4:
        output = recording_covers(args)
    elif operation == "default-output" and len(args) == 2:
        output = folders.default_output(args[1], load_settings(SETTINGS_FILE), audio=args[0] == "audio")
    elif operation == "prepare-open" and len(args) == 1:
        output = {**folders.destination(args[0], load_settings(SETTINGS_FILE)), "path": str(prepare(args[0]))}
    elif operation == "queue" and not args:
        export_queue.enqueue(json.load(sys.stdin))
        output = recordings()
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
    elif operation == "mic-test" and not args:
        output = profiles.mic_test()
    elif operation == "organize" and len(args) <= 1:
        folders.organize(SETTINGS_FILE, args[0] if args else sys.stdin.read())
        output = recordings()
    elif operation == "prepare" and len(args) == 1:
        output = str(prepare(args[0]))
    elif operation == "library" and len(args) == 1:
        output = set_library(args[0])
    elif operation in ("record-start", "record-stop", "pause", "resume", "mark",
                       "replay-start", "replay-stop", "save-1", "save-5") and not args:
        output = capture(operation)
    elif operation == "capture-settings" and not args:
        from .gsr_control import run
        run("show-recording-settings")
        output = ""
    else:
        raise ValueError("Unsupported Layer action.")
    if (isinstance(output, dict) and "rows" in output
            and any(row["cover_path"] and not Path(row["cover_path"]).is_file() for row in output["rows"])):
        try:
            previews.request_archive()
        except OSError:
            pass  # The archive remains usable if the cache is unavailable.
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
