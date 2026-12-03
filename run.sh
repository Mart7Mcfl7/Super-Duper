#!/usr/bin/env bash
# Launch Super Duper. On first run it offers to create its own virtualenv and
# install the required packages (pip only: no sudo, no system packages).
# Works from any directory: ./run.sh  or  "/path/to/Super-Duper/run.sh"
# Set SUPERDUPER_YES=1 to answer "yes" to the questions (e.g. in scripts).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$DIR/.venv"
PY="$VENV/bin/python"

say() { printf '%s\n' "$*" >&2; }

ask() {  # ask "question": yes when answered Y/Enter, or SUPERDUPER_YES=1; no without a terminal
    if [[ "${SUPERDUPER_YES:-}" == "1" ]]; then return 0; fi
    if [[ -t 0 && -t 2 ]]; then
        local answer
        read -r -p "$1 [Y/n] " answer
        [[ -z "$answer" || "$answer" =~ ^[Yy] ]]
    else
        return 1
    fi
}

MANUAL="    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"

if [[ ! -x "$PY" ]]; then
    command -v python3 >/dev/null 2>&1 || { say "python3 was not found. Install Python 3 first, then run this again."; exit 1; }
    say "First run: Super Duper needs its own Python environment (.venv) with PySide6 and blake3."
    if ask "Create it now?"; then
        existed=0; [[ -e "$VENV" ]] && existed=1
        if ! python3 -m venv "$VENV"; then
            [[ "$existed" == 0 ]] && rm -rf "$VENV"
            say "Could not create the virtual environment. On Debian/Ubuntu the venv module may be a separate package: sudo apt install python3-venv"
            exit 1
        fi
    else
        say "To set it up yourself, run this in $DIR:"
        say "$MANUAL"
        exit 1
    fi
fi

if ! "$PY" -c "import PySide6, PySide6.QtMultimedia, blake3" >/dev/null 2>&1; then
    say "Required packages are missing from .venv (PySide6, PySide6-Addons, blake3)."
    if ask "Install them now (pip install -r requirements.txt)?"; then
        "$PY" -m pip install -r "$DIR/requirements.txt" || { say "pip failed (see above). Check your internet connection, then run ./run.sh again."; exit 1; }
    else
        say "Install them with:"
        say "    $VENV/bin/pip install -r $DIR/requirements.txt"
        exit 1
    fi
fi

cd "$DIR"
exec "$PY" gui.py "$@"
