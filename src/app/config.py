"""Load .env into the environment.

A deliberate 30 lines instead of a python-dotenv dependency. Real environment
variables always win, so a deployed container's config is never overridden by a
.env file that happened to get copied into the image.
"""

from __future__ import annotations

import os
from pathlib import Path

# src/app/config.py -> src/app -> src -> repo root
REPO_ROOT = Path(__file__).resolve().parents[2]


def load_env(path: Path = None) -> list:
    """Read KEY=VALUE lines from .env. Returns the names actually set."""
    env_path = path or REPO_ROOT / ".env"
    if not env_path.exists():
        return []

    applied = []
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or key in os.environ:
            continue  # a real env var beats the file
        os.environ[key] = value
        applied.append(key)
    return applied
