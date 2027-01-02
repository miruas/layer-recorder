# SPDX-License-Identifier: GPL-3.0-only
"""Start the integrated Layer desktop or the explicit legacy editor."""

import os
import subprocess
import sys
from pathlib import Path

from .common import APP, RUNTIME, SOCKET
from .platform_capture import hyprland_available


def focus_editor():
    if not hyprland_available():
        return False
    selector = 'class:^io[.]github[.]miruas[.]Layer$'
    commands = [
        ['hyprctl', 'dispatch', f'hl.dsp.focus({{window="{selector}"}})'],
        ['hyprctl', 'dispatch', 'focuswindow', selector],
    ]
    for command in commands:
        try:
            process = subprocess.run(command, capture_output=True, text=True, timeout=1)
        except (OSError, subprocess.SubprocessError):
            return False
        if process.returncode == 0 and process.stdout.strip() == 'ok':
            return True
    return False


def main(path=None, *, legacy=False):
    binary = APP / "bin" / ("layer-studio" if legacy else "layer-editor")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        component = "editor" if legacy else "layer-editor"
        raise RuntimeError(f"Layer’s editor is missing. Run python tools/build-native.py {component}.")
    if not legacy and not path and focus_editor():
        return
    command = [str(binary)]
    environment = os.environ.copy()
    environment["LAYER_PYTHON"] = sys.executable
    if legacy:
        command += ["--root", str(APP)]
        environment.update(LANG="C.UTF-8", LC_ALL="C.UTF-8")
    else:
        # The compiled Concat-based window calls back into this checkout
        # for recording-library and capture actions.
        environment["LAYER_CONTROL_SOCKET"] = str(SOCKET)
        environment["LAYER_STUDIO_ROOT"] = str(APP)
        environment["LAYER_STUDIO_SOCKET"] = str(RUNTIME / "layer-editor.sock")
    if path:
        command += ["--project", str(Path(path).expanduser().absolute())]
    os.execve(str(binary), command, environment)
