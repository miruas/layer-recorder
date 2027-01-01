#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the actual recorder with the native test suite's generated video."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from test_native_core import NativeCore


def report(**values):
    print(json.dumps(values), flush=True)


def exercise(case, seconds):
    # Fake GSR, empty PipeWire inventory and a dedicated control socket.
    case.setUp()
    try:
        status = case.call("toggle-record")
        start = time.monotonic()
        deadline = start + seconds
        while True:
            if status["errors"] or not status["recording"]:
                raise RuntimeError(status["errors"] or "Recording stopped early.")
            rss = Path(f"/proc/{case.process.pid}/status").read_text().split("VmRSS:")[1].split()[0]
            report(state="running", elapsed=round(time.monotonic() - start, 2),
                   recorder_rss_kib=int(rss), media_cache_bytes=status["cache_bytes"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(300, remaining))
            status = case.call("status")
        # A large session can take longer to remux than a control request.
        case.request_timeout = 600
        result = case.call("toggle-record")
        project, data = case.project(result["saved"])
        media = project.parent / data["sources"][0]["file"]
        duration = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                         "format=duration", "-of", "csv=p=0", media]))
        case.assertAlmostEqual(data["recorded_duration"], seconds, delta=3)
        case.assertAlmostEqual(duration, seconds, delta=4)
        report(state="passed", requested=seconds, recording=data["recorded_duration"], media=duration)
    finally:
        case.tearDown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=60)
    args = parser.parse_args()
    if not 10 <= args.seconds <= 43200:
        parser.error("Choose 10 to 43200 seconds.")
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "SWAYSOCK", "HYPRLAND_INSTANCE_SIGNATURE", "LAYER_GSR_CONFIG"):
        os.environ.pop(key, None)
    os.nice(10)
    exercise(NativeCore(), args.seconds)
