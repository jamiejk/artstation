#!/usr/bin/env bash
# PEN CONTROL - plotter server launcher (Linux).
# Falls back to `sg dialout` when the caller lacks serial-device group access.
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
launcher="$project_dir/scripts/pencontrol_server.py"

run_launcher() {
    cd "$project_dir"
    exec python3 "$launcher"
}

if id -nG | tr ' ' '\n' | grep -qx dialout; then
    run_launcher
fi

if command -v sg >/dev/null 2>&1; then
    exec sg dialout -c "cd '$project_dir' && python3 '$launcher'"
fi

run_launcher
