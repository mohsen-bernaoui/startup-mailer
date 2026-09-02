"""Modern Excel workbooks (.xlsx / .xlsm), one chunk per cell.

Cell-level chunks keep addresses from different cells from being concatenated,
which is why spreadsheet sources produce far less damage than PDFs.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path


def read(path: Path) -> Iterator[str]:
    import openpyxl

    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows(values_only=True):
                for cell in row:
                    if isinstance(cell, str) and "@" in cell:
                        yield cell
                    elif cell is not None and not isinstance(cell, str):
                        text = str(cell)
                        if "@" in text:
                            yield text
                # Hyperlinked cells often hold the address in the target only.
    finally:
        workbook.close()
