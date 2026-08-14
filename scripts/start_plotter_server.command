#!/usr/bin/env bash
# PEN CONTROL - plotter server launcher (macOS).
# Double-click this file to start the server; first time, right-click -> Open.
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "$project_dir/scripts/pencontrol_server.py"
