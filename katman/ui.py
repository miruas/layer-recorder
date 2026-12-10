# SPDX-License-Identifier: GPL-3.0-only
"""Start the integrated Layer desktop or the explicit legacy editor."""

import os
import sys
from pathlib import Path

from .common import APP, RUNTIME


def main(path=None, *, legacy=False):
    binary = APP / "bin" / ("layer-studio" if legacy else "layer-editor")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        component = "editor" if legacy else "layer-editor"
        raise RuntimeError(f"Layer’s editor is missing. Run python tools/build-native.py {component}.")
    command = [str(binary)]
    environment = os.environ.copy()
    environment["LAYER_PYTHON"] = sys.executable
    if legacy:
        command += ["--root", str(APP)]
        environment.update(LANG="C.UTF-8", LC_ALL="C.UTF-8")
    else:
        # The compiled Concat-based window calls back into this checkout
        # for recording-library and capture actions.
        environment["LAYER_STUDIO_ROOT"] = str(APP)
        environment["LAYER_STUDIO_SOCKET"] = str(RUNTIME / "layer-editor.sock")
    if path:
        command += ["--project", str(Path(path).expanduser().absolute())]
    os.execve(str(binary), command, environment)
