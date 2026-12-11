"""Tests for document extractors (.xlsx, .docx, .html, .pdf, unsupported)."""

from __future__ import annotations

import io
import unittest
import zipfile

from bescom_outages.extractors import (
    UnsupportedFormatError,
    extract_document,
    extract_docx,
    extract_html,
    extract_pdf,
    extract_xlsx,
)


def _make_minimal_xlsx() -> bytes:
    """Create a valid minimal .xlsx workbook in memory using stdlib zipfile."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>Station</t></si>"
            "<si><t>Date</t></si>"
            "<si><t>From</t></si>"
            "<si><t>To</t></si>"
            "<si><t>66/11kV Indiranagar MUSS</t></si>"
            "</sst>",
        )
        # 46367 = 2026-12-11, 0.4166666667 = 10:00, 0.6666666667 = 16:00
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1">'
            '<c r="A1" t="s"><v>0</v></c>'
            '<c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="s"><v>2</v></c>'
            '<c r="D1" t="s"><v>3</v></c>'
            "</row>"
            '<row r="2">'
            '<c r="A2" t="s"><v>4</v></c>'
            '<c r="B2"><v>46367</v></c>'
            '<c r="C2"><v>0.4166666667</v></c>'
            '<c r="D2"><v>0.6666666667</v></c>'
            "</row>"
            "</sheetData>"
            "</worksheet>",
        )
    return buf.getvalue()


def _make_minimal_docx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:tbl><w:tr>"
            "<w:tc><w:p><w:r><w:t>66/11kV Jayanagar</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>2026-12-12</w:t></w:r></w:p></w:tc>"
            "</w:tr></w:tbl></w:body></w:document>",
        )
    return buf.getvalue()


class TestExtractors(unittest.TestCase):
    def test_xlsx_serial_dates_and_times(self) -> None:
        doc = extract_xlsx(_make_minimal_xlsx())
        self.assertEqual(doc.extension, ".xlsx")
        self.assertEqual(len(doc.text_chunks), 1)
        text = doc.text_chunks[0]
        self.assertIn("66/11kV Indiranagar MUSS", text)
        self.assertIn("2026-12-11", text)
        self.assertIn("10:00", text)
        self.assertIn("16:00", text)

    def test_docx_table_extraction(self) -> None:
        doc = extract_docx(_make_minimal_docx())
        self.assertEqual(doc.extension, ".docx")
        self.assertTrue(any("66/11kV Jayanagar" in c for c in doc.text_chunks))

    def test_html_table_extraction(self) -> None:
        html = b"<html><body><table><tr><td>66/11kV Koramangala</td><td>10:00-15:00</td></tr></table></body></html>"
        doc = extract_html(html)
        self.assertTrue(any("Koramangala" in c for c in doc.text_chunks))

    def test_scanned_pdf_flagged_for_vision(self) -> None:
        fake_scanned_pdf = b"%PDF-1.4\n" + (b"\x00" * 30_000) + b"\n%%EOF"
        doc = extract_pdf(fake_scanned_pdf)
        self.assertTrue(doc.needs_vision_pdf)

    def test_unsupported_extension_raises(self) -> None:
        with self.assertRaises(UnsupportedFormatError):
            extract_document(b"hello", ".rar")


if __name__ == "__main__":
    unittest.main()
