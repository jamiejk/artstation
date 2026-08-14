"""PEN CONTROL server package.

The FastAPI application object lives in :mod:`server.server`.  It is
re-exported lazily (PEP 562) so that ``uvicorn server:app`` works from the
repository root (package import) as well as from inside the ``server/``
directory (flat import of ``server/server.py``, the deployment layout), and
so that ``pip install .`` exposes a proper importable package.
"""

from __future__ import annotations

__all__ = ["app"]


def __getattr__(name: str):
    if name == "app":
        from . import server

        return server.app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
