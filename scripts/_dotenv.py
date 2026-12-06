"""Minimal ``.env`` loader for the scripts (no runtime dependency).

Reads ``KEY=VALUE`` lines from ``.env`` in the repository root. Blank lines,
``#`` comments and an optional ``export`` prefix are allowed; one pair of
matching quotes around a value is removed. Variables that are already set in
the environment win, so ``E3DC_HOST=... python3 scripts/...`` still works.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def load_dotenv(path: Path = ENV_FILE) -> None:
    """Put the variables from ``path`` into ``os.environ`` unless already set."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key and value:
            os.environ.setdefault(key, value)
