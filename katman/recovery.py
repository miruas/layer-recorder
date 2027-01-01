# SPDX-License-Identifier: GPL-3.0-only
"""Recover completed disk segments without touching the active recorder."""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import uuid

from .common import atomic_json
from .folders import application

SEGMENT = re.compile(r"(\d{1,18})-(\d{1,18})-(\d{8,16})\.mkv")


def location(cfg, cache):
    return Path(cfg["recording_cache"]).expanduser() if cfg["recording_cache"] else cache


def describe(path):
    try:
        free = shutil.disk_usage(path).free / 2**30
        return f"{free:.1f} GiB free   {path}"
    except OSError:
        return f"Unavailable   {path}"


@contextmanager
def exclusive(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Expected private Layer storage.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def regular(path):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size > 0


def segments(folder):
    for child in folder.iterdir():
        if re.fullmatch("[a-f0-9]{12}", child.name) and not child.is_symlink() and child.is_dir():
            for path in child.iterdir():
                match = SEGMENT.fullmatch(path.name)
                if match and regular(path):
                    yield path, tuple(map(int, match.groups()))


def pending(cfg, cache):
    for root in dict.fromkeys((location(cfg, cache), cache)):
        try:
            for folder in sorted(root.glob(".layer-recording-*")):
                try:
                    with exclusive(folder):
                        if regular(folder / "pending.json") and next(segments(folder), None):
                            return folder
                except OSError:
                    continue
        except OSError:
            continue
    return None


def remux(folder, group, dest, kind):
    rows = sorted(group, key=lambda entry: entry[1][2])
    with tempfile.NamedTemporaryFile(dir=folder, mode="w") as listing:
        for path, _ in rows:
            listing.write(f"file '{path.parent.name}/{path.name}'\n")
        listing.flush()
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n",
                        "-protocol_whitelist", "file", "-format_whitelist", "concat,matroska,webm",
                        "-f", "concat", "-safe", "1", "-i", listing.name,
                        "-map", "0:v:0" if kind == "video" else "0:a:0",
                        "-c", "copy", str(dest)], check=True, timeout=1800)
    with dest.open("rb") as media:
        os.fsync(media.fileno())
    duration = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
        "format=duration", "-of", "csv=p=0", str(dest)], timeout=30))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Invalid recovered stream duration.")
    return rows[0][1][0] / 1e6, duration


def restore(cfg, cache):
    folder = pending(cfg, cache)
    if folder is None:
        raise ValueError("No interrupted recording with completed segments found.")
    with exclusive(folder):
        marker = folder / "pending.json"
        if not regular(marker) or marker.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("Invalid recovery metadata.")
        session = json.loads(marker.read_text())
        start = float(session["recording_start"])
        if not math.isfinite(start) or start < 0:
            raise ValueError("Invalid recording start.")
        library = Path(cfg["library"]).expanduser()
        library.mkdir(parents=True, exist_ok=True)
        groups = {}
        for path, timing in segments(folder):
            groups.setdefault(path.parent.name, []).append((path, timing))
        size = sum(p.stat().st_size for rows in groups.values() for p, _ in rows)
        if shutil.disk_usage(library).free < size + 512 * 2**20:
            raise ValueError("Free space in the recording library before recovering.")
        identity = uuid.uuid4().hex
        result = library / ("Recovered-" + identity)
        with tempfile.TemporaryDirectory(dir=library, prefix=".recover-") as tmp:
            stage = Path(tmp)
            (stage / "media").mkdir()
            sources, duration = [], 0.
            for source in session["sources"]:
                key, kind = source["id"], source["type"]
                if key not in groups or kind not in ("video", "audio"):
                    continue
                relative = f"media/{key}.mkv"
                first, length = remux(folder, groups.pop(key), stage / relative, kind)
                if first + length <= start:
                    continue
                source.update(file=relative, timeline_start=max(0, first-start),
                              trim_in=max(0, start-first), media_duration=length)
                sources.append(source)
                duration = max(duration, first + length - start)
            if not any(s["type"] == "video" for s in sources):
                raise ValueError("No completed video segment. Original files were kept.")
            spans = []
            for a, b in session["recording_spans"]:
                left = max(0., a-start)
                right = duration if b is None else min(duration, b-start)
                if right > left:
                    spans.append(dict(start=left, end=right, enabled_ids=[s["id"] for s in sources]))
            if not spans:
                raise ValueError("No unpaused footage was written to disk.")
            project = dict(format="katman", version=1, kind="recording", id=identity,
                           name="Recovered recording", application=application(session),
                           created=session.get("created", datetime.now().isoformat()), sources=sources,
                           duration=duration, source_duration=duration, sections=spans,
                           recorded_duration=sum(s["end"]-s["start"] for s in spans),
                           pause_mode="non-destructive-timeline",
                           warnings=["Recovered from disk. The last incomplete segment may be missing."])
            atomic_json(stage / "project.katman", project)
            with (stage / "project.katman").open("rb") as manifest:
                os.fsync(manifest.fileno())
            for directory in (stage / "media", stage, library):
                if directory == library:
                    stage.rename(result)
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        marker.rename(folder / "recovered.json")
        return result / "project.katman"
