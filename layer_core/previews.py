# SPDX-License-Identifier: GPL-3.0-only
"""A short-lived, serialized queue for archive covers and hover contact sheets."""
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

from .common import APP, CACHE, RUNTIME, SETTINGS_FILE, atomic_json, load_project
from .configuration import load_settings
from .preview_load import LoadGate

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


def render(project, directory, frame, gate):
    info = project.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 32 * 1024 * 1024:
        return
    path, data = load_project(project)
    entry = dict(stamp=stamp(info), videos=videos(data))
    cover, name = target(project, entry, directory, frame)
    if not cover:
        return
    cover = Path(cover)
    strip = cover.with_suffix(".sheet.jpg")
    if cover.is_file() and strip.is_file():
        return
    source = next(s for s in data["sources"] if s["type"] == "video" and s["file"] == name)
    start, duration = float(source.get("trim_in", 0)), float(data["duration"])
    if not math.isfinite(start + duration) or start < 0 or duration <= 0:
        return
    available = float(source.get("media_duration") or 0) - start
    if available > 0:
        duration = min(duration, available)
    media = (path.parent / name).resolve()
    if not media.is_relative_to(path.parent):
        return
    gate.wait()
    with tempfile.TemporaryDirectory(dir=directory, prefix=".render-") as temp:
        thumb, atlas = Path(temp) / "cover.jpg", Path(temp) / "sheet.jpg"
        last = frame == "last"
        with thumb.open("wb") as out:
            seek = ["-sseof", "-1"] if last else ["-ss", str(start)]
            gate.run(video_input(media, *seek) +
                     ["-vf", SCALE + (",reverse" if last else "")] + JPEG, out)
        if not thumb.stat().st_size:
            return
        with atlas.open("wb") as out:
            sheet(gate, media, start, duration, out)
        if (0 < atlas.stat().st_size <= 1024**2 and gate.current()
                and stamp(project.lstat()) == entry["stamp"]
                and target(project, entry, directory, frame)[0] == str(cover)):
            atlas.replace(strip)
            thumb.replace(cover)  # Publish the visible cover last.
            return (strip.stat().st_blocks + cover.stat().st_blocks) * 512


def prune(directory, limit):
    """Evict both files together. Never touch files outside our cache naming scheme."""
    pairs = {}
    for path in directory.glob("*.jpg"):
        if not re.fullmatch(r"[0-9a-f]{64}(?:\.sheet)?\.jpg", path.name):
            continue
        info = path.lstat()
        pairs.setdefault(path.name[:64], []).append((info.st_mtime_ns, info.st_blocks * 512, path))
    used = 0
    for pair in sorted(pairs.values(), key=max, reverse=True):
        size = sum(item[1] for item in pair)
        if len(pair) == 2 and used + size <= limit:
            used += size
        else:
            for _, _, path in pair:
                path.unlink(missing_ok=True)
    return used


def request_archive(visible=()):
    event = "visible" if visible else "archive"
    subprocess.Popen([sys.executable, "-m", "layer_core.previews", event, str(os.getppid()), *visible],
                     cwd=APP, start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def preference(cfg):
    return cfg["preview_mode"], cfg["library"], cfg["cover_frame"]


class Batch:
    def __init__(self, cfg, owner):
        self.settings = preference(cfg)
        mode, library, self.frame = self.settings
        self.root = Path(library).expanduser()
        self.owner = owner if mode == "menu" else None
        self.directory = directory = folder(mode, owner)
        self.pending = {}
        self.urgent = {}
        self.limit = (512 if mode == "disk" else 96) * 1024**2
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise OSError("Unsafe preview cache")
        if mode != "disk":
            for stale in directory.parent.glob("archive-menu-*"):
                pid = stale.name.removeprefix("archive-menu-")
                if pid.isdigit() and not Path("/proc", pid).exists() and not stale.is_symlink():
                    shutil.rmtree(stale, ignore_errors=True)
        self.used = prune(directory, self.limit)
        self.gate = LoadGate(self.current)

    def current(self):
        return ((not self.owner or Path("/proc", str(self.owner)).exists())
                and preference(load_settings(SETTINGS_FILE)) == self.settings)

    def close(self):
        self.gate.gpu.close()
        if self.used > self.limit:
            prune(self.directory, self.limit)

    def enqueue(self, event, arg, visible):
        if event in ("startup", "archive"):
            if self.used < self.limit - 1024**2 and not self.pending:
                self.pending = dict.fromkeys(sorted(projects(self.root)))
            return
        for name in reversed(visible if event == "visible" else [arg]):
            path = Path(name)
            if path.name == "project.katman" and path.resolve().is_relative_to(self.root.resolve()):
                self.pending.pop(path, None)
                self.urgent.pop(path, None)
                self.urgent[path] = None

    def step(self):
        if self.used >= self.limit - 1024**2:
            self.pending.clear()  # Leave the last MiB for saves and visible rows.
        if not self.urgent and not self.pending:
            return False
        path, _ = (self.urgent or self.pending).popitem()
        try:
            self.gate.wait()
            if shutil.disk_usage(self.directory).free < 16 * 1024**2:
                return False
            self.used += render(path, self.directory, self.frame, self.gate) or 0
            if self.used > self.limit:
                self.used = prune(self.directory, self.limit)
        except InterruptedError:
            self.pending.clear()
            self.urgent.clear()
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
                    if event not in ("archive", "visible") or not Path("/proc", arg).exists():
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
    if event not in ("startup", "saved", "archive", "visible"):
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
    main(*sys.argv[1:])
