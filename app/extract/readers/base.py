"""Reader protocol, extension registry, and shared text-decoding helpers."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

#: Tried in order.  The original script opened everything as utf-8 and let a
#: UnicodeDecodeError be swallowed by a blanket except, silently losing whole
#: files.  These sources are French and Arabic-region exports, so cp1252 and
#: latin-1 are realistic.
ENCODINGS = ("utf-8", "utf-8-sig", "cp1252", "latin-1")


class UnsupportedFormat(Exception):
    """Raised for an extension with no registered reader.

    Raised rather than skipped: a silently ignored file is how
    ``emails-emploi.docx`` went unnoticed.
    """


class Reader(Protocol):
    """Yields chunks of text from a source file.  Chunk boundaries do not matter
    to the matcher, so readers may emit per page, per cell or per line."""

    def __call__(self, path: Path) -> Iterator[str]: ...


READERS: dict[str, Reader] = {}


def register(extension: str, reader: Reader) -> None:
    READERS[extension.lower()] = reader


def supported_extensions() -> frozenset[str]:
    return frozenset(READERS)


def read_file(path: Path) -> Iterator[str]:
    """Dispatch on extension.  Raises :class:`UnsupportedFormat` if unknown."""
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        raise UnsupportedFormat(f"no reader for {path.suffix!r} ({path.name})")
    yield from reader(path)


def decode_bytes(raw: bytes) -> str:
    """Decode with the fallback chain; latin-1 always succeeds, so this cannot
    raise and cannot lose a file to an encoding guess."""
    for encoding in ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def read_text(path: Path) -> str:
    return decode_bytes(path.read_bytes())
