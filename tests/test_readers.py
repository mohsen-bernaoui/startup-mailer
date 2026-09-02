"""One test per source format.

None of the readers had a test, which is how ``.xls`` silently contributed zero
addresses for the entire life of the original script - `openpyxl` cannot read the
legacy format, and the exception was swallowed. Each format here is generated,
read back, and checked for the address it contains.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from app.extract.readers import UnsupportedFormat, read_file
from app.extract.readers.base import decode_bytes, supported_extensions

ADDRESS = "rh@acmetel.com.tn"


def _text(path: Path) -> str:
    return "\n".join(read_file(path))


class TestRegistry:
    def test_every_format_in_the_corpus_has_a_reader(self) -> None:
        assert supported_extensions() >= {".pdf", ".txt", ".csv", ".xlsx", ".xls", ".docx"}

    def test_an_unknown_extension_raises_rather_than_being_skipped(self, tmp_path: Path) -> None:
        """A silently ignored file is how ``emails-emploi.docx`` went unnoticed."""
        path = tmp_path / "contacts.rtf"
        path.write_text("rh@x.tn", encoding="utf-8")
        with pytest.raises(UnsupportedFormat):
            list(read_file(path))


class TestTextAndCsv:
    def test_plain_text(self, tmp_path: Path) -> None:
        path = tmp_path / "c.txt"
        path.write_text(f"Contact: {ADDRESS}\nnothing here\n", encoding="utf-8")
        assert ADDRESS in _text(path)

    @pytest.mark.parametrize("encoding", ["utf-8", "cp1252", "latin-1"])
    def test_text_survives_a_non_utf8_encoding(self, tmp_path: Path, encoding: str) -> None:
        """These exports are French; opening everything as utf-8 and swallowing
        the error lost whole files."""
        path = tmp_path / "c.txt"
        path.write_bytes(f"Société: {ADDRESS}\n".encode(encoding))
        assert ADDRESS in _text(path)

    def test_comma_separated(self, tmp_path: Path) -> None:
        path = tmp_path / "c.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["company", "email"])
            writer.writerow(["Acmetel", ADDRESS])
        assert ADDRESS in _text(path)

    def test_semicolon_separated(self, tmp_path: Path) -> None:
        """The French Excel convention, and common in this corpus."""
        path = tmp_path / "c.csv"
        path.write_text(f"company;email\nAcmetel;{ADDRESS}\n", encoding="utf-8")
        assert ADDRESS in _text(path)

    def test_a_malformed_row_costs_only_that_row(self, tmp_path: Path) -> None:
        path = tmp_path / "c.csv"
        path.write_text(f'a,b\n"unclosed,quote\nAcmetel,{ADDRESS}\n', encoding="utf-8")
        assert ADDRESS in _text(path)


class TestSpreadsheets:
    def test_xlsx(self, tmp_path: Path) -> None:
        openpyxl = pytest.importorskip("openpyxl")
        path = tmp_path / "c.xlsx"
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.append(["Acmetel", ADDRESS])
        book.save(path)
        assert ADDRESS in _text(path)

    def test_xlsx_reads_every_sheet(self, tmp_path: Path) -> None:
        openpyxl = pytest.importorskip("openpyxl")
        path = tmp_path / "c.xlsx"
        book = openpyxl.Workbook()
        book.active.append(["first sheet"])
        book.create_sheet("Second").append([ADDRESS])
        book.save(path)
        assert ADDRESS in _text(path)

    def test_legacy_xls_is_readable(self, tmp_path: Path) -> None:
        """The defect that cost 2,148 addresses: ``.xls`` was handed to openpyxl,
        which rejects the format, and the failure was swallowed."""
        xlwt = pytest.importorskip("xlwt", reason="xlwt only needed to author a .xls fixture")
        path = tmp_path / "c.xls"
        book = xlwt.Workbook()
        sheet = book.add_sheet("Sheet1")
        sheet.write(0, 0, "Acmetel")
        sheet.write(0, 1, ADDRESS)
        book.save(str(path))
        assert ADDRESS in _text(path)


class TestDocx:
    def test_paragraphs_and_tables(self, tmp_path: Path) -> None:
        docx = pytest.importorskip("docx")
        path = tmp_path / "c.docx"
        document = docx.Document()
        document.add_paragraph(f"Write to {ADDRESS}")
        table = document.add_table(rows=1, cols=1)
        table.cell(0, 0).text = "jobs@other.tn"
        document.save(path)
        text = _text(path)
        assert ADDRESS in text
        assert "jobs@other.tn" in text

    def test_hyperlink_only_addresses(self, tmp_path: Path) -> None:
        """In Word the visible text is often a person's name and the address
        lives only in the relationship."""
        docx = pytest.importorskip("docx")
        from docx.opc.constants import RELATIONSHIP_TYPE

        path = tmp_path / "c.docx"
        document = docx.Document()
        paragraph = document.add_paragraph("Contact the recruiter")
        paragraph.part.relate_to(
            f"mailto:{ADDRESS}", RELATIONSHIP_TYPE.HYPERLINK, is_external=True
        )
        document.save(path)
        assert ADDRESS in _text(path)


class TestDecoding:
    def test_latin1_always_succeeds(self) -> None:
        """The fallback chain must never raise: a file lost to an encoding guess
        is a file silently missing from the corpus."""
        assert decode_bytes(b"\xff\xfe\x00 caf\xe9") is not None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("café".encode(), "café"),
            ("café".encode("cp1252"), "café"),
            (b"\xef\xbb\xbfplain", "plain"),
        ],
    )
    def test_decodes_common_encodings(self, raw: bytes, expected: str) -> None:
        assert expected in decode_bytes(raw)
