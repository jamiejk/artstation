#!/usr/bin/env python3
"""Cross-platform launcher for the PEN CONTROL plotter server.

Handles first run (virtual environment + dependencies), then starts uvicorn
on port 8765.  This is the shared entry behind scripts/start_plotter_server.sh
(Linux), scripts/start_plotter_server.command (macOS double-click), and
scripts/start_plotter_server.ps1 (Windows).

The server itself creates ~/plotter/.env with a random PLOTTER_TOKEN on first
run, so a fresh install needs no manual configuration to get started.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
VENV_DIR = PROJECT_DIR / "venv"
VENV_PY = VENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
REQUIREMENTS = PROJECT_DIR / "requirements.txt"
DEPS_MARKER = VENV_DIR / ".deps-ready"


def _venv_python_running() -> bool:
    return Path(sys.executable).resolve() == VENV_PY.resolve()


def ensure_venv_and_deps() -> None:
    if not VENV_PY.exists():
        print(f"Creating virtual environment: {VENV_DIR}")
        subprocess.check_call([sys.executable, "-m", "venv", str(VENV_DIR)])
    if not _venv_python_running():
        args = [str(VENV_PY), str(Path(__file__).resolve()), *sys.argv[1:]]
        if os.name == "nt":
            raise SystemExit(subprocess.call(args))
        os.execv(args[0], args)
    deps_stale = not DEPS_MARKER.exists() or (
        REQUIREMENTS.exists()
        and REQUIREMENTS.stat().st_mtime > DEPS_MARKER.stat().st_mtime
    )
    if deps_stale:
        print("Installing dependencies (first run only)...")
        subprocess.check_call(
            [str(VENV_PY), "-m", "pip", "install", "-r", str(REQUIREMENTS)]
        )
        DEPS_MARKER.write_text("ok\n", encoding="utf-8")


def main() -> None:
    ensure_venv_and_deps()
    sys.path.insert(0, str(PROJECT_DIR))
    os.chdir(PROJECT_DIR)
    import uvicorn

    from server.server import app

    host = os.environ.get("PLOTTER_HTTP_HOST", "0.0.0.0")
    port = int(os.environ.get("PLOTTER_HTTP_PORT", "8765"))
    print(f"PEN CONTROL plotter server starting on http://127.0.0.1:{port}/control")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
