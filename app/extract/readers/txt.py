"""Plain text, one chunk per line."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from app.extract.readers.base import read_text


def read(path: Path) -> Iterator[str]:
    for line in read_text(path).splitlines():
        if "@" in line:
            yield line
