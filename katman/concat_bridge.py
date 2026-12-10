# SPDX-License-Identifier: GPL-3.0-only
"""Open a Layer recording in the separate upstream Concat desktop editor."""

import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

from .common import load_project, probe
from .studio_model import clip_duration, from_project, validate

# Concat v0.2.14, document edition 1 (concat-doc/src/file and time.rs).
CONCAT_VERSION = "0.2.14"
TICKS_PER_SECOND = 705_600_000
LEGACY = "Open this recording with layer ui --legacy-editor to keep those edits."


def data_folder():
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "katman"


def ticks(seconds):
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Invalid recording time.")
    value = round(seconds * TICKS_PER_SECOND)
    if value > 2**63 - 1:
        raise ValueError("The recording time is too large.")
    return value


def rate(value):
    fraction = Fraction(str(value)).limit_denominator(1001)
    return {"num": fraction.numerator, "den": fraction.denominator}


def import_media(folder, source, fps):
    path = (folder / source["file"]).resolve()
    if not path.is_file():
        raise ValueError(f"Missing recording source: {path.name}")
    kind = source["type"]
    info = probe(path)
    stream = next((row for row in info["streams"] if row["codec_type"] == kind), None)
    if stream is None:
        raise ValueError(f"{path.name} has no {kind} stream.")
    media = {
        "path": str(path), "name": source["name"], "kind": kind,
        "has_sound": kind == "audio",
    }
    seconds = info.get("format", {}).get("duration")
    if seconds not in (None, "N/A"):
        media["length"] = ticks(float(seconds))
    if kind == "video":
        frame_rate = stream.get("avg_frame_rate", "0/0")
        media["rate"] = rate(fps if frame_rate in ("0/0", "0/1") else frame_rate)
        media["size"] = {key: stream[key] for key in ("width", "height")}
        media["video_codec"] = stream.get("codec_name", "")
        color = {"smpte2084": "pq", "arib-std-b67": "hlg"}.get(stream.get("color_transfer"))
        if color:
            media["color"] = color
    else:
        codec = stream.get("codec_name", "")
        media.update(audio_codec=codec, streams=[{
            "index": stream["index"], "codec": codec,
            "channels": stream.get("channels", 0), "sample_rate": int(stream.get("sample_rate", 0)),
        }])
    return media


def picture(clip, media, frame):
    width, height = frame["width"], frame["height"]
    source_width, source_height = media["size"]["width"], media["size"]["height"]
    left, top = clip.get("crop_x", 0), clip.get("crop_y", 0)
    crop_width, crop_height = clip.get("crop_w", 1), clip.get("crop_h", 1)
    fit_width, fit_height = source_width * crop_width, source_height * crop_height
    fit = min(width / fit_width, height / fit_height)
    w, h = clip.get("w", source_width), clip.get("h", source_height)
    if w <= 0 or h <= 0:
        raise ValueError("Invalid video placement.")
    return {
        "offset_x": (clip.get("x", 0) + w / 2) / width - 0.5,
        "offset_y": (clip.get("y", 0) + h / 2) / height - 0.5,
        "stretch_x": w / (fit_width * fit),
        "stretch_y": h / (fit_height * fit),
        "opacity": clip.get("opacity", 1),
        "rotation": clip.get("rotation", 0),
        "flip_h": clip.get("flip_x", False),
        "flip_v": clip.get("flip_y", False),
        "crop": {"left": left, "top": top,
                 "right": max(0, 1 - left - crop_width), "bottom": max(0, 1 - top - crop_height)},
    }


def check_edits(model):
    if model.get("annotations") or model.get("subtitles"):
        raise ValueError(f"This recording has Layer captions or drawings. {LEGACY}")
    defaults = {"contrast": 1, "saturation": 1, "gamma": 1}
    unsupported = ("reverse", "freeze", "blackout", "lut", "stabilization", "denoise",
                   "normalize", "brightness", "temperature", "tint", "sharpness",
                   "border_width", "speed_keys")
    for track in model["tracks"]:
        for clip in track["clips"]:
            fade_is_sliced = (clip.get("fade_in") or clip.get("fade_out")) and (
                clip.get("effect_offset", 0) or
                not math.isclose(clip.get("effect_length", clip_duration(clip)), clip_duration(clip))
            )
            video_fade = track["kind"] == "video" and (clip.get("fade_in") or clip.get("fade_out"))
            if (any(clip.get(field) for field in unsupported)
                    or any(clip.get(key, value) != value for key, value in defaults.items())
                    or any(clip.get("keys", {}).values()) or fade_is_sliced or video_fade):
                raise ValueError(f"This recording has a Layer-specific clip effect. {LEGACY}")


def order_key(index):
    # Lexically ordered, valid Concat lane keys. The final nonzero digit keeps
    # the key canonical, including at multiples of ten.
    return f"{index:06d}i"


def project_files(path, project):
    """Translate the recording arrangement, referencing the original media."""
    model = from_project(project)
    validate(model, project)
    check_edits(model)
    name = project.get("name") or path.parent.name
    frame = {"width": int(model["width"]), "height": int(model["height"]), "rate": rate(model["fps"])}
    media, lanes, items = {}, {}, {}
    source_ids = {}
    sources = {source["id"]: source for source in project["sources"]}
    counter = 1
    for track in model["tracks"]:
        # Layer allows overlaps within a track. Concat keeps those clips on
        # separate lanes so none is dropped by its document validation.
        occupied = []
        for clip in sorted(track["clips"], key=lambda clip: clip["start"]):
            kind = track["kind"]
            source_id = clip["source_id"]
            if source_id not in source_ids:
                counter += 1
                source_ids[source_id] = f"m{counter}"
                media[source_ids[source_id]] = import_media(path.parent, sources[source_id], model["fps"])
            media_id = source_ids[source_id]
            asset = media[media_id]
            start = ticks(clip["start"])
            speed = clip.get("speed", 1)
            length = ticks(clip["length"] / speed)
            source_in = ticks(clip["in"])
            # A rounded Layer manifest may be a fraction of a frame longer
            # than FFprobe's exact extent. Keep the actual recorded packets.
            if "length" in asset:
                available = (asset["length"] - source_in) / speed
                if length - available > TICKS_PER_SECOND / model["fps"]:
                    raise ValueError(f"Clip exceeds {asset['name']}. {LEGACY}")
                length = min(length, math.floor(available))
            if length <= 0:
                raise ValueError(f"Empty clip in {asset['name']}.")
            slot = next((i for i, (_, end) in enumerate(occupied) if end <= start), None)
            if slot is None:
                counter += 1
                lane = f"t{counter}"
                lanes[lane] = {"sequence": "tl1", "order": order_key(len(lanes)),
                               "visible": track.get("visible", True), "muted": track.get("mute", False)}
                occupied.append((lane, start + length))
            else:
                lane, _ = occupied[slot]
                occupied[slot] = (lane, start + length)
            counter += 1
            item = {
                "lane": lane, "start": start, "len": length, "name": clip.get("name", asset["name"]),
                "content": {"media": {"media": media_id, "time": {"linear": {
                    "src_in": source_in, "speed": rate(speed),
                }}}},
                "sound": {
                    "volume": clip.get("gain", 1), "muted": kind == "video" or clip.get("mute", False),
                    "fade_in": ticks(clip.get("fade_in", 0)), "fade_out": ticks(clip.get("fade_out", 0)),
                },
            }
            if kind == "video":
                item["picture"] = picture(clip, asset, frame)
                if clip.get("mute"):
                    item["picture"]["opacity"] = 0
            items[f"c{counter}"] = item

    manifest = {"concat": CONCAT_VERSION, "name": name, "video": {
        "width": frame["width"], "height": frame["height"],
        "rateNum": frame["rate"]["num"], "rateDen": frame["rate"]["den"],
    }}
    document = {"concat-project": 1, "mint": {"0": counter}, "view": {
        "showing": "tl1", "tabs": ["tl1"]}, "media": media, "lanes": lanes, "items": items,
        "sequences": {"tl1": {"name": name, "frame": frame}},
    }
    return manifest, document


def prepare(path):
    path, project = load_project(path)
    base = data_folder() / "concat-projects"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(b"concat-project-v1\0" + os.fsencode(path)).hexdigest()[:20]
    target = base / key
    if target.is_dir():
        if not (target / "project.concat").is_file():
            raise ValueError(f"The Concat project is incomplete: {target}")
        return target
    manifest, document = project_files(path, project)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=base) as temporary:
        temporary = Path(temporary)
        for filename, value in [("concat.json", manifest), ("project.concat", document)]:
            (temporary / filename).write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        try:
            temporary.rename(target)
        except OSError:
            if not (target / "project.concat").is_file():
                raise
    return target


def editor_command():
    override = os.environ.get("LAYER_CONCAT")
    installed = data_folder() / "concat-editor" / CONCAT_VERSION / "AppRun"
    if override:
        editor = os.path.expanduser(override)
    elif installed.is_file():
        editor = str(installed)
    else:
        editor = "concat"
    if Path("/.flatpak-info").is_file():
        return ["flatpak-spawn", "--host", editor]
    if not shutil.which(editor):
        raise ValueError("Concat is missing. Run layer install-concat or set LAYER_CONCAT to its executable.")
    return [editor]


def open_editor(path):
    command = editor_command()
    project = prepare(path)
    # Reap immediate launch errors and let the editor survive Layer's window.
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen([*command, "--project", str(project)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=errors, start_new_session=True)
        try:
            status = process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            return
        if status:
            errors.seek(0)
            message = errors.read(4096).decode("utf-8", errors="replace").strip()
            raise ValueError(message or f"Concat exited with status {status}.")


def install_editor():
    """Install the pinned upstream AppImage in Layer's user data directory."""
    import platform
    import urllib.request

    checksums = {
        "x86_64": "962a36402351b4d8c2d87f280094ec28628c184ccf36810fefb08138f34e26e8",
        "aarch64": "5dd66e5442e65921a1f9c2de71d6ea1bf09696d4052ec17e01f25d28b5cf3b7e",
    }
    machine = platform.machine()
    if machine not in checksums:
        raise ValueError(f"No pinned Concat package for {machine}. Set LAYER_CONCAT to an installed build.")
    folder = data_folder() / "concat-editor"
    target = folder / CONCAT_VERSION
    if (target / "AppRun").is_file():
        return target
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    asset = f"Concat-{CONCAT_VERSION}-{machine}.AppImage"
    url = f"https://github.com/jub0t/Concat/releases/download/v{CONCAT_VERSION}/{asset}"
    with tempfile.TemporaryDirectory(prefix=".install-", dir=folder) as temporary:
        temporary = Path(temporary)
        package = temporary / asset
        digest = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=30) as response, package.open("xb") as output:
            for block in iter(lambda: response.read(1024 * 1024), b""):
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != checksums[machine]:
            raise ValueError("The Concat package checksum did not match.")
        package.chmod(0o700)
        subprocess.run([package, "--appimage-extract"], cwd=temporary, stdout=subprocess.DEVNULL,
                       check=True, timeout=60)
        unpacked = temporary / "squashfs-root"
        if not (unpacked / "AppRun").is_file():
            raise ValueError("The Concat package does not contain its launch executable.")
        try:
            unpacked.rename(target)
        except OSError:
            if not (target / "AppRun").is_file():
                raise
    return target


if __name__ == "__main__":
    import sys

    try:
        open_editor(sys.argv[1])
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
