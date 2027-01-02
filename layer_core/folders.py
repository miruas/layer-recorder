# SPDX-License-Identifier: GPL-3.0-only
"""Physical export destinations and the small, independent virtual folder index."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re

from .common import atomic_json, load_project
from .configuration import LAYOUTS, load_settings, validate_config

LAYOUT_NAMES = ("One folder", "By app", "By date", "App / date")
SORTS = ("Newest", "Oldest", "Application", "Longest", "Largest", "Name")
UNFILED = "No folder"


def application(data):
    name = data.get("application") or data.get("name")
    if not isinstance(name, str):
        return "Desktop"
    name = re.sub(r'[\\/<>:"|?*\x00-\x1f]', '_', name).strip(' .')[:56]
    if name.lower() in {"discord", "discordcanary", "discordptb", "com.discordapp.discord",
                        "vesktop", "dev.vencord.vesktop"}:
        return "Discord"
    return name or "Desktop"


def destination(project, config):
    path = Path(project).expanduser().resolve()
    if path.suffix == ".katman" or (path.is_dir() and (path / "project.katman").is_file()):
        path, data = load_project(path)
    else:
        data = {"name": path.name if path.is_dir() else path.parent.name}
    app = application(data)
    try:
        created = datetime.fromisoformat(data["created"])
    except (KeyError, TypeError, ValueError):
        created = datetime.fromtimestamp(path.stat().st_mtime)
    folder = Path(config["exports"]).expanduser()
    layout = config["export_layout"]
    for part in {"flat": (), "application": (app,), "date": (created.date().isoformat(),),
                 "application-date": (app, created.date().isoformat())}[layout]:
        folder /= part
        if folder.is_symlink():
            raise ValueError("Export subfolder is a symbolic link.")
    return {"folder": str(folder), "name": f"{app}_{created:%Y-%m-%d_%H-%M-%S}"}


def default_output(project, config, *, audio=False):
    dest = destination(project, config)
    folder = Path(dest["folder"])
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, 10001):
        suffix = "" if number == 1 else f"-{number}"
        path = folder / (dest["name"] + suffix + (".m4a" if audio else ".mp4"))
        if not os.path.lexists(path):
            return str(path)
    raise ValueError("Choose a different export name.")


def reference(path, data):
    identity = data.get("id")
    if isinstance(identity, str) and identity:
        return "id:" + identity
    return "path:" + hashlib.sha256(os.fsencode(path.resolve())).hexdigest()


def read_index(settings_file):
    path = settings_file.with_name(settings_file.name + ".folders.json")
    index = json.loads(path.read_text()) if path.exists() else {"folders": [], "items": {}}
    if (not isinstance(index, dict) or not isinstance(index.get("folders"), list)
            or not all(isinstance(x, str) for x in index["folders"])
            or not isinstance(index.get("items"), dict)
            or index.get("sort", "Newest") not in SORTS
            or not isinstance(index.get("metadata", {}), dict)
            or not all(isinstance(meta, dict) for meta in index.get("metadata", {}).values())):
        raise ValueError("Invalid Layer folder index.")
    return path, index


def update_setting(file, key, value):
    values = json.loads(file.read_text()) if file.is_file() else {}
    values[key] = value
    validate_config(values)
    atomic_json(file, values)


def organize(settings_file, command):
    key, value, target = json.loads(command)
    targets = target if key in ("assign", "archive") and isinstance(target, list) else [target]
    if not targets or not all(isinstance(v, str) for v in (key, value, *targets)):
        raise ValueError("Invalid folder operation.")
    if key in ("profile", "profile-remove", "mic-defaults"):
        from .profiles import update
        return update(settings_file, key, value, target)
    if key == "preview_limits":
        if not all(re.fullmatch(r"[0-9]{1,5}", text.strip()) for text in (value, target)):
            raise ValueError("Enter both cache limits in whole MiB.")
        raw = json.loads(settings_file.read_text()) if settings_file.is_file() else {}
        raw.update(preview_disk_mib=int(value), preview_ram_mib=int(target))
        validate_config(raw)
        return atomic_json(settings_file, raw)
    options = {"preview_smart_scale": {"on": True, "off": False},
               "preview_style": {"Animate on hover": "animated", "Still image": "still"},
               "recording_layout": dict(zip(LAYOUT_NAMES, LAYOUTS)),
               "export_layout": dict(zip(LAYOUT_NAMES, LAYOUTS)),
               "group_by_app": {"Group by app": True, "Hide app groups": False},
               "preview_mode": {"After saving · Disk": "disk", "At startup · RAM": "ram",
                                "On archive open · RAM": "menu"},
               "cover_frame": {"First frame": "first", "Last frame": "last"}}
    if key in options:
        return update_setting(settings_file, key, options[key][value])
    path, index = read_index(settings_file)
    folders, items = index["folders"], index["items"]
    value = value.strip()
    if key == "child":
        if target not in folders or not value or "/" in value:
            raise ValueError("Select a virtual folder and give its subfolder a name.")
        value = target + " / " + value
        key = "create"
    if key in ("create", "rename"):
        if key == "rename" and target not in folders:
            raise ValueError("Unknown virtual folder.")
        names = [f for f in folders if key == "create" or f != target]
        if (not value or len(value) > 64 or any(ord(c) < 32 for c in value)
                or value.casefold() in {f.casefold() for f in [UNFILED, *names]}):
            raise ValueError("Use a unique folder name of 1 to 64 characters.")
        if key == "create":
            folders.append(value)
        else:
            changed = {f: value + f[len(target):] for f in folders
                       if f == target or f.startswith(target + " / ")}
            renamed = [changed.get(f, f) for f in folders]
            if len(set(f.casefold() for f in renamed)) != len(renamed) or any(len(f) > 64 for f in renamed):
                raise ValueError("Rename would duplicate a folder or make a subfolder name too long.")
            index["folders"] = renamed
            index["items"] = {ref: changed.get(name, name) for ref, name in items.items()}
    elif key == "remove" and value in folders:
        folders.remove(value)
        index["items"] = {ref: name for ref, name in items.items() if name != value}
    elif key == "sort" and value in SORTS:
        index["sort"] = value
    elif ((key == "assign" and value in [UNFILED, *folders])
          or key in ("title", "notes", "favorite") or (key == "archive" and value in ("trash", "restore"))):
        library = Path(load_settings(settings_file)["library"]).expanduser().resolve()
        # Validate the entire batch before committing a single index replacement.
        for item in dict.fromkeys(targets):
            project = Path(item).resolve(strict=True)
            if not project.is_relative_to(library) or project.name != "project.katman" or not project.is_file():
                raise ValueError("Choose a project from the current library.")
            _, data = load_project(project)
            ref = reference(project, data)
            if key != "assign":
                meta = index.setdefault("metadata", {}).setdefault(ref, {})
                if key == "archive":
                    meta["trashed"] = value == "trash"
                elif key == "favorite":
                    meta["favorite"] = not meta.get("favorite", False)
                else:
                    if len(value) > (128 if key == "title" else 1024) or any(ord(c) < 32 for c in value):
                        raise ValueError("Shorten the entry and remove control characters.")
                    meta[key] = value
            elif value == UNFILED:
                items.pop(ref, None)
            else:
                items[ref] = value
    else:
        raise ValueError("Unknown virtual folder.")
    atomic_json(path, index)
