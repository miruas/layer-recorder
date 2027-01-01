# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the patched native overlay process check with synthetic argv files."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "build/native/gsr-ui/source"


@unittest.skipUnless((SOURCE / "src/Process.cpp").exists() and shutil.which("c++"),
                     "Prepare the Layer overlay and install a C++ compiler")
class OverlayDetection(unittest.TestCase):
    def test_only_capture_inputs_count_as_recorders(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        probe = folder / "check"
        subprocess.run(["c++", "-I", SOURCE, "-x", "c++", "-", "-o", probe], check=True,
                       input=b'#include "src/Process.cpp"\n'
                             b'int main(int, char **args) { return gsr::capture_command(args[1]) ? 0 : 1; }')
        for args, expected in (([], False), (["--info"], False), (["--list-monitors"], False),
                               (["--list-capture-options", "screen"], False),
                               (["-w", "screen"], True), (["-a", "device"], True)):
            with self.subTest(args=args):
                cmdline = folder / "cmdline"
                cmdline.write_bytes("\0".join(["gpu-screen-recorder", *args, ""]).encode())
                self.assertEqual(subprocess.run([probe, cmdline]).returncode, 0 if expected else 1)
