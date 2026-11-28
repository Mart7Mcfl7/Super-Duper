#!/usr/bin/env bash
# Launch the Duplicate File Finder using the project's own virtualenv.
# Works from any directory: ./run.sh  or  "/path/to/Dupe project/run.sh"
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/.venv/bin/python"

if [[ ! -x "$PY" ]]; then
    echo "Virtualenv not found at $DIR/.venv" >&2
    echo "Create it with:  python -m venv .venv && .venv/bin/pip install PySide6 blake3" >&2
    exit 1
fi

cd "$DIR"
exec "$PY" gui.py "$@"
