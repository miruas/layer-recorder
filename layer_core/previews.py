# SPDX-License-Identifier: GPL-3.0-only
"""A short-lived, serialized queue for archive covers and hover contact sheets."""
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from .common import CACHE, RUNTIME, SETTINGS_FILE, atomic_json
from .configuration import load_settings
from .preview_load import GamePause, LoadGate

QUEUE = RUNTIME / "preview-queue"
FRAME = 160 * 90 * 3
SCALE = ("scale=160:90:force_original_aspect_ratio=decrease:force_divisible_by=2,"
         "pad=160:90:(ow-iw)/2:(oh-ih)/2,setsar=1")
FFMPEG = ["ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1"]
JPEG = ["-frames:v", "1", "-an", "-threads", "1", "-c:v", "mjpeg", "-q:v", "6", "-f", "image2pipe", "-"]


def folder(mode, owner):
    if mode == "disk":
        return CACHE / "archive-previews-v1"
    runtime = RUNTIME if os.environ.get("XDG_RUNTIME_DIR") else Path("/dev/shm") / f"layer-{os.getuid()}"
    return runtime / ("archive-previews" if mode == "ram" else f"archive-menu-{owner}")


def projects(library):
    for directory, dirs, files in os.walk(library):
        path = Path(directory)
        if len(path.relative_to(library).parts) >= 4:
            dirs.clear()
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        if "project.katman" in files:
            yield path / "project.katman"


def stamp(info):
    return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def videos(data):
    return [source["file"] for source in data["sources"]
            if isinstance(source, dict) and source.get("type") == "video" and isinstance(source.get("file"), str)]


def target(project, entry, directory, frame):
    """Use the same lightweight key in the index and worker. A remux invalidates both."""
    for name in entry["videos"]:
        try:
            media = project.parent / name
            if not media.resolve().is_relative_to(project.parent.resolve()):
                continue
            info = media.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
            fingerprint = (str(project.absolute()), entry["stamp"], name, stamp(info), frame)
            digest = hashlib.sha256(os.fsencode(repr(fingerprint))).hexdigest()
            return str(directory / f"{digest}.jpg"), name
        except (OSError, ValueError, RuntimeError, TypeError):
            continue
    return "", None


def video_input(media, *seek):
    return FFMPEG + ["-protocol_whitelist", "file", "-format_whitelist",
                     "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2", *seek, "-i", str(media), "-map", "0:v:0"]


def sheet(gate, media, start, duration, out):
    # Short clips often contain only one keyframe. Decode them in a single pass.
    tile = "tpad=stop_mode=clone:stop=20,tile=5x4"
    if duration <= 10:
        filters = f"fps=20/{max(0.1, duration)}:start_time=0,{SCALE},{tile}"
        gate.run(video_input(media, "-ss", str(start)) + ["-vf", filters] + JPEG, out)
        return

    # Bound reads on hour-long recordings. Seek to one nearby keyframe per cell.
    # Keep the 864 kB of uncompressed samples off the recording disk.
    with os.fdopen(os.memfd_create("layer-frames"), "w+b") as frames:
        for i in range(20):
            position = start + duration * i / 20
            before = frames.tell()
            seek = ["-ss", str(position)]
            if i or not start:
                seek.append("-noaccurate_seek")
            gate.run(video_input(media, *seek) +
                     ["-vf", SCALE, "-frames:v", "1", "-an", "-threads", "1",
                      "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], frames)
            if frames.tell() - before != FRAME:
                break
        frames.seek(0)
        gate.run(FFMPEG + ["-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "160x90",
                           "-i", "-", "-vf", tile] + JPEG, out, source=frames)


def created_ns(created, fallback):
    try:
        return int(datetime.fromisoformat(created).timestamp() * 1_000_000_000)
    except (ValueError, TypeError, OverflowError, OSError):
        return fallback


def manifest(project):
    info = project.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 32 * 1024**2:
        raise ValueError("Invalid recording manifest")
    data = json.loads(project.read_bytes())
    if not isinstance(data, dict) or data.get("format") != "katman" or data.get("version") != 1:
        raise ValueError("Unsupported recording")
    return data, info


def paths(names, cfg, owner):
    """Resolve only visible covers, after the recording list is on screen."""
    directory = folder(cfg["preview_mode"], owner)
    result = []
    for name in names:
        try:
            path = Path(name)
            data, info = manifest(path)
            entry = dict(stamp=stamp(info), videos=videos(data))
            cover, _ = target(path, entry, directory, cfg["cover_frame"])
            result.append(cover or None)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            result.append(None)
    return result


def allocated(path):
    info = path.lstat()
    return max(info.st_size, info.st_blocks * 512)


MIB = 1024**2
DISK_RESERVE = 1024 * MIB
WARNING = RUNTIME / "preview-warning.json"


def disk_warning(used, limit, free):
    """One notification per threshold crossing, with an archive fallback."""
    if free < DISK_RESERVE:
        message = "Previews paused. Less than 1 GiB free on the cache disk."
    elif limit is not None and used >= limit * 0.90:
        message = f"Preview cache near its {limit // MIB} MiB limit. Oldest previews go first."
    else:
        if WARNING.exists():
            prior = WARNING.read_text()
            if limit is None or used < limit * 0.85 or f"{limit // MIB} MiB" not in prior:
                WARNING.unlink(missing_ok=True)
        return
    try:
        if json.loads(WARNING.read_text()) == message:
            return
    except (ValueError, OSError):
        pass
    atomic_json(WARNING, message)
    try:
        subprocess.run(["notify-send", "-a", "Layer", "Layer previews", message],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass


class CacheFull(Exception):
    """The next older recording would displace a newer recording."""


class Budget:
    """Account for each cover and optional sheet as a single eviction unit."""
    def __init__(self, directory, limit, animated):
        self.directory = directory
        self.limit = limit
        self.animated = animated
        self.used = 0
        self.entries = {}
        for path in directory.glob("*.jpg"):
            if not re.fullmatch(r"[0-9a-f]{64}(?:\.sheet)?\.jpg", path.name):
                continue
            if path.is_symlink():
                continue
            cover = directory / (path.name[:64] + ".jpg")
            if path != cover and (not animated or not cover.is_file()):
                path.unlink(missing_ok=True)
                continue
            if path == cover and path.is_file():
                sheet = cover.with_suffix(".sheet.jpg")
                size = allocated(cover)
                if animated and sheet.is_file():
                    size += allocated(sheet)
                self.entries[cover] = (cover.stat().st_mtime_ns, size)
                self.used += size
        # A full cache must not repeatedly decode evicted older clips on
        # each refresh. Reset the boundary when capacity or contents change.
        self.boundary = directory / ".full.json"
        self.full = False
        self.oldest = None
        try:
            self.full = limit is not None and json.loads(self.boundary.read_text()) == self.signature()
        except (ValueError, OSError):
            pass
        if limit is not None and self.used > limit:
            self.evict(self.used - limit)
        if self.full:
            self.update_boundary()

    def signature(self):
        return [self.limit, self.animated, self.used, len(self.entries)]

    def update_boundary(self):
        self.oldest = min((date for date, _ in self.entries.values()), default=None)

    def finish(self):
        if self.full:
            try:
                if json.loads(self.boundary.read_text()) == self.signature():
                    return
            except (ValueError, OSError):
                pass
            atomic_json(self.boundary, self.signature())
        else:
            self.boundary.unlink(missing_ok=True)

    def evict(self, needed, before=None, keep=None):
        victims = []
        for path, (date, size) in sorted(self.entries.items(), key=lambda item: item[1][0]):
            if path == keep:
                continue
            if before is not None and date > before:
                break
            victims.append(path)
            needed -= size
            if needed <= 0:
                break
        self.full = True
        if needed > 0:
            self.update_boundary()
            raise CacheFull
        for path in victims:
            path.unlink(missing_ok=True)
            path.with_suffix(".sheet.jpg").unlink(missing_ok=True)
            self.used -= self.entries.pop(path)[1]

    def publish(self, cover, date, thumb, atlas):
        strip = cover.with_suffix(".sheet.jpg")
        size = allocated(thumb) + (allocated(atlas) if atlas else 0)
        previous = self.entries.get(cover, (0, 0))[1]
        needed = self.used + size - previous - self.limit if self.limit is not None else 0
        if needed > 0:
            self.evict(needed, before=date, keep=cover)
        # Preserve capture order across restarts, even when old clips are rebuilt.
        if thumb != cover:
            os.utime(thumb, ns=(date, date), follow_symlinks=False)
        if atlas:
            atlas.replace(strip)
        if thumb != cover:
            thumb.replace(cover)
        self.entries[cover] = (date, size)
        self.used += size - previous
        if self.full:
            self.update_boundary()


def prune(directory, limit):
    return Budget(directory, limit, animated=True).used


def render(project, budget, frame, gate):
    data, info = manifest(project)
    entry = dict(stamp=stamp(info), videos=videos(data))
    directory = budget.directory
    cover, name = target(project, entry, directory, frame)
    if not cover:
        return
    cover = Path(cover)
    strip = cover.with_suffix(".sheet.jpg")
    if cover.is_symlink() or strip.is_symlink():
        return
    if cover.is_file() and (not budget.animated or strip.is_file()):
        return
    date = created_ns(data.get("created"), info.st_mtime_ns)
    if budget.oldest is not None and date < budget.oldest:
        return
    source = next(s for s in data["sources"] if s["type"] == "video" and s["file"] == name)
    start, duration = float(source.get("trim_in", 0)), float(data["duration"])
    if not math.isfinite(start + duration) or start < 0 or duration <= 0:
        return
    available = float(source.get("media_duration") or 0) - start
    if available > 0:
        duration = min(duration, available)
    media = (project.parent / name).resolve()
    if not media.is_relative_to(project.parent.resolve()):
        return
    gate.wait()
    if not gate.current():
        raise InterruptedError
    with tempfile.TemporaryDirectory(dir=directory, prefix=".render-") as temp:
        thumb = cover
        if not thumb.is_file():
            thumb = Path(temp) / "cover.jpg"
            last = frame == "last"
            with thumb.open("wb") as out:
                seek = ["-sseof", "-1"] if last else ["-ss", str(start)]
                gate.run(video_input(media, *seek) +
                         ["-vf", SCALE + (",reverse" if last else "")] + JPEG, out)
            if not thumb.stat().st_size:
                return
        atlas = None
        if budget.animated:
            atlas = Path(temp) / "sheet.jpg"
            with atlas.open("wb") as out:
                sheet(gate, media, start, duration, out)
            if not 0 < atlas.stat().st_size <= 1024**2:
                return
        if (gate.current() and stamp(project.lstat()) == entry["stamp"]
                and target(project, entry, directory, frame)[0] == str(cover)):
            budget.publish(cover, date, thumb, atlas)


def preference(cfg):
    return (cfg["preview_mode"], cfg["library"], cfg["cover_frame"], cfg["preview_style"],
            cfg["preview_disk_mib"], cfg["preview_ram_mib"], cfg["preview_smart_scale"])


def chronology(root, directory, frame):
    # Existing releases used render times. Migrate once, before applying a new
    # limit. New covers carry their recording's timestamp at publication.
    marker = directory / ".capture-dates"
    migrate = not marker.exists() and any(directory.glob("*.jpg"))
    dates = {}
    for path in projects(root):
        try:
            data, info = manifest(path)
            date = created_ns(data.get("created"), info.st_mtime_ns)
            dates[path] = date
            if migrate:
                entry = dict(stamp=stamp(info), videos=videos(data))
                cover, _ = target(path, entry, directory, frame)
                if cover and Path(cover).is_file():
                    os.utime(cover, ns=(date, date), follow_symlinks=False)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError):
            continue
    if not marker.exists():
        marker.touch(mode=0o600, exist_ok=False)
    return dates


class Batch:
    def __init__(self, cfg, owner):
        self.settings = preference(cfg)
        mode, library, self.frame, style, disk, ram, smart = self.settings
        self.disk = mode == "disk"
        disk_limit = None if smart else disk * MIB
        self.root = Path(library).expanduser()
        self.owner = owner if mode == "menu" else None
        self.directory = directory = folder(mode, owner)
        self.pending = {}
        self.scanned = False
        self.gate = LoadGate(self.current)
        self.gate.pause = GamePause(cfg)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise OSError("Unsafe preview cache")
        if mode != "disk":
            for stale in directory.parent.glob("archive-menu-*"):
                pid = stale.name.removeprefix("archive-menu-")
                if pid.isdigit() and not Path("/proc", pid).exists() and not stale.is_symlink():
                    shutil.rmtree(stale, ignore_errors=True)
        self.dates = None
        if not (directory / ".capture-dates").exists():
            self.dates = chronology(self.root, directory, self.frame)
        self.budget = Budget(directory, disk_limit if self.disk else ram * MIB, style == "animated")
        if self.disk:
            disk_warning(self.budget.used, disk_limit, shutil.disk_usage(directory).free)
        else:
            WARNING.unlink(missing_ok=True)
        # Apply reduced limits to the inactive cache too.
        for other, limit in (("disk", disk_limit), ("ram", ram * MIB)):
            path = folder(other, owner)
            if path != directory and path.is_dir() and not path.is_symlink() and path.stat().st_uid == os.getuid():
                if not (path / ".capture-dates").exists():
                    chronology(self.root, path, self.frame)
                Budget(path, limit, style == "animated").finish()

    def current(self):
        if self.owner and not Path("/proc", str(self.owner)).exists():
            return False
        cfg = load_settings(SETTINGS_FILE)
        self.gate.pause.update(cfg)
        return preference(cfg) == self.settings

    def close(self):
        self.gate.gpu.close()
        if self.directory.is_dir():
            self.budget.finish()

    def enqueue(self, event, arg, visible):
        if event in ("startup", "archive"):
            if self.scanned:
                return
            self.scanned = True
            dates = self.dates if self.dates is not None else chronology(self.root, self.directory, self.frame)
            self.dates = None
            # The last entry is processed first. Keep any live window order
            # ahead of the fallback order used before the archive opens.
            queue = dict.fromkeys(sorted(dates, key=lambda p: (dates[p], p)))
            for path in self.pending:
                queue.pop(path, None)
                queue[path] = None
            self.pending = queue
            return
        if event == "ordered":
            self.scanned = True
        root = self.root.resolve()
        for name in reversed(visible if event in ("ordered", "visible") else [arg]):
            path = Path(name)
            try:
                if path.name == "project.katman" and path.resolve().is_relative_to(root):
                    self.pending.pop(path, None)
                    self.pending[path] = None
            except (OSError, ValueError, RuntimeError):
                continue

    def step(self):
        if not self.pending:
            return False
        path, _ = self.pending.popitem()
        try:
            free = shutil.disk_usage(self.directory).free
            if self.disk and free < DISK_RESERVE:
                disk_warning(self.budget.used, self.budget.limit, free)
                return False
            if free < 16 * MIB:
                return False
            before = self.budget.used
            render(path, self.budget, self.frame, self.gate)
            if self.disk and self.budget.used != before:
                disk_warning(self.budget.used, self.budget.limit, free)
        except InterruptedError:
            self.pending.clear()
        except CacheFull:
            # Other rows may be newer even if the list is sorted by name.
            if self.disk:
                disk_warning(self.budget.used, self.budget.limit, shutil.disk_usage(self.directory).free)
        except (OSError, ValueError, KeyError, RuntimeError, TypeError, AttributeError, OverflowError,
                subprocess.SubprocessError):
            pass  # A corrupt or removed recording must not stall the archive.
        return True


def run_queue():
    batch = None
    try:
        while True:
            for job in QUEUE.glob("*.json"):
                claimed = QUEUE / ".claimed"
                job.replace(claimed)
                event, arg, visible = json.loads(claimed.read_text())
                claimed.unlink()
                cfg = load_settings(SETTINGS_FILE)
                owner = None
                if cfg["preview_mode"] == "menu":
                    if event not in ("archive", "visible", "ordered") or not Path("/proc", arg).exists():
                        continue
                    owner = int(arg)
                if not batch or batch.settings != preference(cfg) or batch.owner != owner:
                    if batch:
                        batch.close()
                    batch = Batch(cfg, owner)
                batch.enqueue(event, arg, visible)
            if not batch or not batch.step():
                break
    finally:
        if batch:
            batch.close()


def main(event, arg, *visible):
    if event not in ("startup", "saved", "archive", "visible", "ordered"):
        raise ValueError("Unknown preview request")
    if event in ("startup", "saved") and load_settings(SETTINGS_FILE)["preview_mode"] == "menu":
        return
    os.nice(15)
    if shutil.which("ionice"):
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], stderr=subprocess.DEVNULL)
    QUEUE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if QUEUE.is_symlink() or QUEUE.stat().st_uid != os.getuid():
        raise OSError("Unsafe preview queue")
    key = hashlib.sha256(os.fsencode(arg)).hexdigest() if event == "saved" else event
    atomic_json(QUEUE / f"{key}.json", [event, arg, visible])
    with (QUEUE / ".lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            run_queue()
            fcntl.flock(lock, fcntl.LOCK_UN)
            # A request may have arrived between the final scan and unlock.
            if not any(QUEUE.glob("*.json")):
                return


if __name__ == "__main__":
    if sys.argv[1] == "ordered":
        order = json.load(sys.stdin)
        if isinstance(order, list) and all(isinstance(path, str) for path in order):
            main("ordered", sys.argv[2], *order)
    else:
        main(*sys.argv[1:])
