"""CSV, one chunk per cell, with encoding and delimiter sniffing."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from pathlib import Path

from app.extract.readers.base import read_text

# Some of these exports are semicolon-separated (the French Excel convention).
_DELIMITERS = ",;\t|"


def read(path: Path) -> Iterator[str]:
    text = read_text(path)
    sample = text[:8192]
    try:
        dialect: type[csv.Dialect] | csv.Dialect = csv.Sniffer().sniff(sample, _DELIMITERS)
    except csv.Error:
        dialect = csv.excel

    # Some scraped rows are enormous; the default field limit rejects them.
    csv.field_size_limit(10_000_000)
    reader = csv.reader(io.StringIO(text, newline=""), dialect)
    while True:
        try:
            row = next(reader)
        except StopIteration:
            return
        except csv.Error:
            # A malformed row costs that row, not the file.
            continue
        for cell in row:
            if cell and "@" in cell:
                yield cell
