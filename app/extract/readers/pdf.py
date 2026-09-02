"""PDF text, one chunk per page.

Uses ``pypdf``, the maintained successor to the abandoned ``PyPDF2`` the original
script imported.  Page extraction is where the concatenation damage originates -
table cells arrive with no separator between them - so the repair rules in
:mod:`app.extract.repair` exist to clean up after this reader specifically.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path


def read(path: Path) -> Iterator[str]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    reader = PdfReader(str(path))
    for number, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text()
        except (PdfReadError, KeyError, ValueError, TypeError) as exc:
            # One malformed page must not cost us the other 40.  The page number
            # rides along so a bad extraction can be traced back.
            yield f"[page {number} unreadable: {type(exc).__name__}]"
            continue
        if text:
            yield text
