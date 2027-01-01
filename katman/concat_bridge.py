# SPDX-License-Identifier: GPL-3.0-only
"""Translate a recording into the document format of Layer’s integrated editor."""

import hashlib
import json
import math
import os
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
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


def project_files(path, project, mic_filters=()):
    """Translate the recording arrangement, referencing the original media."""
    model = from_project(project, group_recording=True)
    validate(model, project)
    check_edits(model)
    name = project.get("name")
    if not isinstance(name, str) or not name.strip():
        name = path.parent.name
    frame = {"width": int(model["width"]), "height": int(model["height"]), "rate": rate(model["fps"])}
    media, lanes, items = {}, {}, {}
    # The old Layer editor saved clips separately, including any capture delay.
    # Its simple one-video arrangement still has an unambiguous audio anchor.
    video_clips = [clip for track in model["tracks"] if track["kind"] == "video"
                   for clip in track["clips"]]
    if project.get("studio") and len(video_clips) == 1:
        video_clips[0].update(layer_capture_group=1, layer_capture_anchor=True)
        for track in model["tracks"]:
            if track["kind"] == "audio":
                for clip in track["clips"]:
                    clip["layer_capture_group"] = 1
    source_ids = {}
    sources = {source["id"]: source for source in project["sources"]}
    counter = 1
    tracks = model["tracks"]
    if not project.get("studio"):
        # Concat treats the bottom lane as the main lane when linkage ripples.
        tracks = sorted(tracks, key=lambda track: track["kind"] != "video")
    # Probe only sources used in the cut. Bound concurrent ffprobe processes
    # and keep document IDs independent of their completion order.
    used = list(dict.fromkeys(clip["source_id"] for track in tracks for clip in track["clips"]))

    def inspect(source_id):
        return import_media(path.parent, sources[source_id], model["fps"])

    if len(used) > 1:
        with ThreadPoolExecutor(max_workers=3) as pool:
            assets = dict(zip(used, pool.map(inspect, used), strict=True))
    else:
        assets = {key: inspect(key) for key in used}

    for track in tracks:
        # Layer allows overlaps within a track. Concat keeps those clips on
        # separate lanes so none is dropped by its document validation.
        occupied = []
        for clip in sorted(track["clips"], key=lambda clip: clip["start"]):
            kind = track["kind"]
            source_id = clip["source_id"]
            if source_id not in source_ids:
                counter += 1
                source_ids[source_id] = f"m{counter}"
                media[source_ids[source_id]] = assets[source_id]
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
            if kind == "audio" and sources[source_id].get("kind") == "microphone" and mic_filters:
                item["filters"] = []
                for package in mic_filters:
                    counter += 1
                    item["filters"].append({"id": f"fx{counter}", "package": package})
            counter += 1
            if "layer_capture_group" in clip:
                item["layer_capture_group"] = clip["layer_capture_group"]
            if clip.get("layer_capture_anchor"):
                item["layer_capture_anchor"] = True
            if kind == "video":
                item["picture"] = picture(clip, asset, frame)
                if clip.get("mute"):
                    item["picture"]["opacity"] = 0
            items[f"c{counter}"] = item

    capture_color = next((asset["color"] for asset in media.values() if "color" in asset), None)
    if capture_color:
        frame["color"] = capture_color
    manifest = {"concat": CONCAT_VERSION, "name": name, "video": {
        "width": frame["width"], "height": frame["height"],
        "rateNum": frame["rate"]["num"], "rateDen": frame["rate"]["den"],
    }}
    document = {"concat-project": 1, "mint": {"0": counter}, "view": {
        "showing": "tl1", "tabs": ["tl1"]}, "media": media, "lanes": lanes, "items": items,
        "sequences": {"tl1": {"name": name, "frame": frame}},
    }
    markers = project.get("markers", [])
    if isinstance(markers, list) and markers:
        duration = float(project.get("recorded_duration") or project["duration"])
        entries = []
        for instant in markers[:10000]:
            if type(instant) in (int, float) and 0 <= instant < duration:
                counter += 1
                entries.append({"id": f"mr{counter}", "at": ticks(instant),
                                "name": f"Marker {len(entries) + 1}"})
        document["sequences"]["tl1"]["markers"] = entries
        document["mint"]["0"] = counter
    return manifest, document


def can_reopen(folder):
    # Match the filenames accepted by Concat; its loader validates and recovers them.
    return (
        any((folder / name).is_file() for name in ("concat.json", "wolfcut.json"))
        and any((folder / name).is_file() for name in ("project.concat", "project.concat.new"))
    )


def prepare(path):
    path = Path(path).expanduser().resolve()
    folder = path if path.is_dir() else path.parent
    concat_files = {"concat.json", "wolfcut.json", "project.concat", "project.concat.new"}
    if path.name in concat_files or (path.is_dir() and can_reopen(folder)):
        if not can_reopen(folder):
            raise ValueError(f"The Concat project is incomplete: {folder}")
        return folder
    path, project = load_project(path)
    base = data_folder() / "concat-projects"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(b"concat-project-v1\0" + os.fsencode(path)).hexdigest()[:20]
    target = base / key
    if target.is_dir():
        if not can_reopen(target):
            raise ValueError(f"The Concat project is incomplete: {target}")
        return target
    from .configuration import load_settings
    from .common import SETTINGS_FILE
    cfg = load_settings(SETTINGS_FILE)
    mic_filters = [package for setting, package in (("mic_denoise", "concat.denoise"),
                   ("mic_normalize", "concat.loudness")) if cfg[setting]]
    manifest, document = project_files(path, project, mic_filters)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=base) as temporary:
        temporary = Path(temporary)
        for filename, value in [("concat.json", manifest), ("project.concat", document)]:
            (temporary / filename).write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        try:
            temporary.rename(target)
        except OSError:
            if not can_reopen(target):
                raise
    return target
