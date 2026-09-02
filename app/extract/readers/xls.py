"""Legacy Excel workbooks (.xls, BIFF8), one chunk per cell.

This reader exists because of defect 1: the original script routed ``.xls`` to
``openpyxl.load_workbook``, which raises ``InvalidFileException`` on the old
format.  The failure was swallowed by a blanket ``except``, so
``american companies.xls`` (714 KB) contributed zero addresses and nobody knew.
``xlrd`` 2.x reads exactly this format and nothing else.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path


def read(path: Path) -> Iterator[str]:
    import xlrd

    book = xlrd.open_workbook(str(path))
    try:
        for sheet in book.sheets():
            for row_index in range(sheet.nrows):
                for value in sheet.row_values(row_index):
                    if isinstance(value, str) and "@" in value:
                        yield value
    finally:
        book.release_resources()
