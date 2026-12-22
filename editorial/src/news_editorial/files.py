"""Writing a file so that an interruption leaves the old one or the new one, never half of either."""

from __future__ import annotations

import os
from pathlib import Path


def write_atomic(path: Path, text: str) -> Path:
    """The text reaches the disk under a temporary name before it takes the real one. A run resumes from
    the files it finds, so a file cut short by a power cut would fail every retry in the same way."""
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)
    return path
