"""One reader per source format, resolved by file extension.

Readers are registered rather than branched on, so adding a format is a new
module plus one line here - not an edit to the extraction loop.  This is the
structure that fixes defects 1 and 2 in the original script, where ``.xls`` fell
into the ``.xlsx`` branch and failed, and ``.docx`` was simply absent.
"""

from __future__ import annotations

from app.extract.readers import csv_, docx_, pdf, txt, xls, xlsx
from app.extract.readers.base import READERS, Reader, UnsupportedFormat, read_file, register

register(".pdf", pdf.read)
register(".txt", txt.read)
register(".csv", csv_.read)
register(".xlsx", xlsx.read)
register(".xlsm", xlsx.read)
register(".xls", xls.read)
register(".docx", docx_.read)

__all__ = ["READERS", "Reader", "UnsupportedFormat", "read_file", "register"]
