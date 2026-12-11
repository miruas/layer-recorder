#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
set -eu

cd "$(dirname "$0")"
python=${LAYER_INSTALL_PYTHON:-python3}
case "${1:-}" in
    -h|--help|--uninstall) exec "$python" install.py "$@" ;;
esac

missing=
for tool in "$python" git cargo clang cmake meson ninja pkg-config ffmpeg ffprobe; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        missing="$missing $tool"
    fi
done
if [ -n "$missing" ]; then
    printf 'Missing tools:%s\nSee docs/INSTALLATION.md for system packages.\n' "$missing" >&2
    exit 1
fi
"$python" -c 'import sys; sys.version_info >= (3, 12) or sys.exit("Layer requires Python 3.12 or newer.")'

if [ ! -x .venv/bin/python ]; then
    "$python" -m venv .venv
fi
.venv/bin/python -m pip install --editable .
exec .venv/bin/python install.py --build "$@"
