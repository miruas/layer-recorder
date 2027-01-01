# SPDX-License-Identifier: GPL-3.0-only
"""Commands issued by the bundled Alt+Z menu and its global hotkeys."""
from .common import request, settings

DURATIONS = {"save": "buffer", "save-1": "replay_short", "save-5": "replay_long"}


def dispatch(action):
    if action in DURATIONS:
        return request("save-replay", seconds=settings()[DURATIONS[action]])
    if action in ("toggle-record", "toggle-replay", "toggle-pause"):
        return request(action)
    if action in ("game-start", "game-stop"):
        return request("game-replay", enabled=action == "game-start")
    if action in ("start-record", "stop-record", "start-replay", "stop-replay"):
        operation, kind = action.split("-")
        return request("set-capture-state", kind=kind, enabled=operation == "start")
    raise ValueError("Unknown Layer overlay action.")
