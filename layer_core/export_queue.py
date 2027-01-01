# SPDX-License-Identifier: GPL-3.0-only
"""One low-priority worker per batch, using the installed Concat renderer."""
import fcntl
import json
import os
from pathlib import Path
import select
import ctypes
import subprocess
import sys
import tempfile

from .common import APP, RUNTIME, SETTINGS_FILE, atomic_json
from .configuration import load_settings
from .concat_bridge import prepare
from .folders import default_output

STATE = RUNTIME / "exports.json"


def summary():
    try:
        data = json.loads(STATE.read_text())
        return data["message"]
    except (ValueError, OSError, KeyError, TypeError):
        return ""


def enqueue(paths):
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise ValueError("Select recordings to export.")
    cfg = load_settings(SETTINGS_FILE)
    library = Path(cfg["library"]).expanduser().resolve()
    jobs = []
    for raw in dict.fromkeys(paths):
        path = Path(raw).resolve(strict=True)
        if path.name != "project.katman" or not path.is_relative_to(library) or not path.is_file():
            raise ValueError("Only recordings from this library can be queued.")
        jobs.append(str(path))
    with (RUNTIME / "exports.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A batch is already running. Refresh to check its progress.") from None
        atomic_json(STATE, {"message": f"Queued {len(jobs)} exports. Refresh for progress."})
        with tempfile.TemporaryFile() as request:
            request.write(json.dumps([jobs, cfg["exports"], cfg["export_layout"]]).encode())
            request.seek(0)
            subprocess.Popen([sys.executable, "-m", "layer_core.export_queue"], cwd=APP,
                             stdin=request, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             pass_fds=(lock.fileno(),), start_new_session=True)


def render(project, dest):
    # Local stdin/stdout only. The editor exposes the same renderer without a window.
    env = os.environ.copy()
    env.pop("LAYER_STUDIO_SOCKET", None)
    env["CONCAT_MCP_ROOTS"] = os.pathsep.join(map(str, (project, dest.parent)))
    proc = subprocess.Popen([APP / "bin/layer-editor", "--mcp", "headless"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, text=True)

    def send(message):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        proc.stdin.flush()

    def rpc(seq, method, params):
        send(dict(id=seq, method=method, params=params))
        while True:
            if not select.select([proc.stdout], [], [], 180)[0]:
                raise RuntimeError("Renderer timed out.")
            raw = proc.stdout.readline()
            if not raw:
                raise RuntimeError("Renderer stopped unexpectedly.")
            reply = json.loads(raw)
            if reply.get("id") != seq:
                continue
            if "error" in reply:
                raise RuntimeError(reply["error"].get("message", "Renderer error"))
            response = reply["result"]
            if response.get("isError"):
                raise RuntimeError(response["content"][0]["text"])
            return response.get("structuredContent", {})

    def tool(seq, name, **params):
        return rpc(seq, "tools/call", dict(name=name, arguments=params))

    try:
        rpc(1, "initialize", dict(protocolVersion="2025-06-18", capabilities={},
                                  clientInfo=dict(name="Layer", version="1")))
        send(dict(method="notifications/initialized"))
        tool(2, "project_open", path=str(project))
        job = tool(3, "export_start", path=str(project), output=str(dest))["job"]
        seq = 4
        while True:
            state = tool(seq, "export_wait", job=job)
            if state["state"] == "done":
                return
            if state["state"] != "running":
                raise RuntimeError(state.get("error") or state["state"])
            seq += 1
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def publish(result, target):
    # Both paths are on the destination filesystem. Never expose a partial
    # copy, even on exFAT volumes without hard links.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        os.link(result, target)
        return
    # Linux AT_FDCWD and RENAME_NOREPLACE.
    if rename(-100, os.fsencode(result), -100, os.fsencode(target), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


def run(jobs, exports, layout):
    os.nice(10)
    config = dict(exports=exports, export_layout=layout)
    outputs, errors = [], []
    total = len(jobs)
    for count, source in enumerate(jobs, 1):
        atomic_json(STATE, dict(message=f"Exporting {count} of {total}. Refresh for progress.",
                                outputs=outputs, errors=errors))
        try:
            project = prepare(source)
            target = Path(default_output(source, config))
            with tempfile.TemporaryDirectory(dir=target.parent, prefix=".layer-export-") as tmp:
                result = Path(tmp) / "video.mp4"
                render(project, result)
                if not result.stat().st_size:
                    raise ValueError("Empty export.")
                try:
                    publish(result, target)
                except FileExistsError:
                    raise ValueError("Export destination is already taken.") from None
            outputs.append(str(target))
        except Exception as exc:
            errors.append(dict(source=source, error=str(exc)[:500]))
    message = f"Exported {len(outputs)} of {total}."
    if errors:
        first = errors[0]["error"]
        if "is open in a Concat window" in first:
            message += " Close the open project in Layer and retry."
        else:
            message += " " + first[:120]
    atomic_json(STATE, dict(message=message, outputs=outputs, errors=errors))


if __name__ == "__main__":
    run(*json.load(sys.stdin))
