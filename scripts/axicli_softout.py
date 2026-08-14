#!/usr/bin/env python3
"""Cross-platform launcher for the vendored AxiDraw soft-out fork.

Replaces the old ``scripts/axicli-softout`` bash wrapper so soft-out plots
work identically on Linux, macOS, and Windows: the vendored tree is placed
first on ``sys.path`` and ``python -m axicli`` runs with the caller's argv.
"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path


def main() -> int:
    project_dir = Path(__file__).resolve().parent.parent
    vendor = project_dir / "vendor" / "axidraw-softout"
    sys.path.insert(0, str(vendor))
    os.environ["PYTHONPATH"] = (
        str(vendor) + os.pathsep + os.environ.get("PYTHONPATH", "")
    )
    runpy.run_module("axicli", run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
