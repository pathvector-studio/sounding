"""The running version (single source: the repo root ``VERSION``, see RELEASING.md)."""

from __future__ import annotations

import os
from pathlib import Path


def app_version() -> str:
    """``SOUNDING_VERSION`` if set, else the ``VERSION`` file next to the package or at the repo
    root (the Docker image copies it next to the package), else "dev"."""
    env = os.environ.get("SOUNDING_VERSION", "").strip()
    if env:
        return env
    here = Path(__file__).resolve()
    for base in (here.parents[1], here.parents[2]):  # <app>/VERSION, <repo>/VERSION
        try:
            text = (base / "VERSION").read_text(encoding="utf-8").strip()
        except (OSError, IndexError, UnicodeDecodeError):
            continue
        if text and len(text) <= 40 and text.isprintable():
            return text
    return "dev"
