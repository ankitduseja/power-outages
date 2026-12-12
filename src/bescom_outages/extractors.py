"""Format-resilient text/table extractors for .xlsx, .xls, .pdf, .docx, and HTML."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser
import io
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile


class UnsupportedFormatError(Exception):
    """Raised when a BESCOM document format cannot be extracted."""


@dataclass
class ExtractedDocument:
    extension: str
    text_chunks: list[str] = field(default_factory=list)
    raw_bytes: bytes = field(default=b"", repr=False)
    mime_type: str = "application/octet-stream"
    needs_vision_pdf: bool = False
    estimated_rows: int = 0
    warnings: list[str] = field(default_factory=list)


def _excel_serial_to_str(val: str) -> str:
    """Convert raw Excel serial date or fractional time numbers to YYYY-MM-DD / HH:MM."""
    s = val.strip()
    if not s:
        return ""
    try:
        f = float(s)
    except ValueError:
        return s
    # Excel date serial (approx 2020-2035 -> 43831..49674)
    if 43500 <= f <= 51000 and abs(f - round(f)) < 1e-6:
        dt = datetime(1899, 12, 30) + timedelta(days=int(round(f)))
        return dt.strftime("%Y-%m-%d")
    # Excel time fraction (0 < f < 1)
    if 0.0 < f < 1.0:
        total_minutes = int(round(f * 24 * 60))
        if total_minutes >= 24 * 60:
            total_minutes = 23 * 60 + 59
        return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}"
    return s


def _chunk_table_rows(
    sheet_name: str,
    rows: list[list[str]],
    rows_per_chunk: int = 35,
) -> list[str]:
    """Group table rows into readable pipe-delimited chunks, repeating headers in each chunk."""
    non_empty = [
        [re.sub(r"\s+", " ", str(c or "")).strip() for c in r]
        for r in rows
        if any(str(c or "").strip() for c in r)
    ]
    if not non_empty:
        return []

    # First up-to-4 rows usually contain sheet title + multi-row column headers
    header_count = min(4, len(non_empty))
    header_lines = [f"SHEET: {sheet_name}"] + [
        " | ".join(r).strip(" |") for r in non_empty[:header_count]
    ]
    data_rows = non_empty[header_count:]
    if not data_rows:
        return ["\n".join(header_lines)]

    chunks: list[str] = []
    for i in range(0, len(data_rows), rows_per_chunk):
        batch = data_rows[i : i + rows_per_chunk]
        body = [" | ".join(r).strip(" |") for r in batch]
        chunks.append("\n".join(header_lines + ["---"] + body))
    return chunks


def extract_xlsx(raw: bytes, rows_per_chunk: int = 35) -> ExtractedDocument:
    """Extract all worksheets from an .xlsx workbook (openpyxl or stdlib XML fallback)."""
    warnings: list[str] = []
    chunks: list[str] = []
    total_rows = 0

    try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        for name in wb.sheetnames:
            ws = wb[name]
            rows: list[list[str]] = []
            for row in ws.iter_rows(values_only=True):
                formatted: list[str] = []
                for cell in row:
                    if cell is None:
                        formatted.append("")
                    elif isinstance(cell, datetime):
                        formatted.append(cell.strftime("%Y-%m-%d"))
                    elif hasattr(cell, "strftime"):
                        formatted.append(cell.strftime("%H:%M"))
                    else:
                        formatted.append(_excel_serial_to_str(str(cell)))
                if any(formatted):
                    rows.append(formatted)
            total_rows += len(rows)
            chunks.extend(_chunk_table_rows(name, rows, rows_per_chunk=rows_per_chunk))
        wb.close()
        return ExtractedDocument(
            extension=".xlsx",
            text_chunks=chunks,
            raw_bytes=raw,
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            estimated_rows=total_rows,
            warnings=warnings,
        )
    except ImportError:
        pass
    except Exception as exc:
        warnings.append(f"openpyxl fallback triggered: {exc}")

    # Pure stdlib zipfile + XML extractor
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            for si in root.findall("s:si", ns):
                shared_strings.append("".join(t.text or "" for t in si.findall(".//s:t", ns)))

        sheet_files = sorted(
            n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        for idx, sh in enumerate(sheet_files, start=1):
            root = ET.fromstring(zf.read(sh))
            rows = []
            for row in root.findall(".//s:row", ns):
                vals: list[str] = []
                for c in row.findall("s:c", ns):
                    ctype = c.attrib.get("t")
                    v_el = c.find("s:v", ns)
                    val = v_el.text if v_el is not None and v_el.text is not None else ""
                    if ctype == "s" and val.isdigit():
                        s_idx = int(val)
                        val = shared_strings[s_idx] if s_idx < len(shared_strings) else val
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c.findall(".//s:t", ns))
                    else:
                        val = _excel_serial_to_str(val)
                    vals.append(val)
                if any(v.strip() for v in vals):
                    rows.append(vals)
            total_rows += len(rows)
            chunks.extend(_chunk_table_rows(f"sheet{idx}", rows, rows_per_chunk=rows_per_chunk))

    return ExtractedDocument(
        extension=".xlsx",
        text_chunks=chunks,
        raw_bytes=raw,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        estimated_rows=total_rows,
        warnings=warnings,
    )


def extract_xls(raw: bytes, rows_per_chunk: int = 35) -> ExtractedDocument:
    """Extract legacy binary .xls workbooks via xlrd."""
    try:
        import xlrd  # type: ignore
    except ImportError as exc:
        raise UnsupportedFormatError("xlrd is required to parse legacy .xls files") from exc

    wb = xlrd.open_workbook(file_contents=raw)
    chunks: list[str] = []
    total_rows = 0
    for sh in wb.sheets():
        rows: list[list[str]] = []
        for r_idx in range(sh.nrows):
            vals: list[str] = []
            for c_idx in range(sh.ncols):
                cell = sh.cell(r_idx, c_idx)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    tup = xlrd.xldate_as_tuple(cell.value, wb.datemode)
                    if tup[:3] == (0, 0, 0):
                        vals.append(f"{tup[3]:02d}:{tup[4]:02d}")
                    else:
                        vals.append(f"{tup[0]:04d}-{tup[1]:02d}-{tup[2]:02d}")
                elif cell.ctype == xlrd.XL_CELL_NUMBER:
                    vals.append(_excel_serial_to_str(str(cell.value)))
                else:
                    vals.append(str(cell.value or ""))
            if any(v.strip() for v in vals):
                rows.append(vals)
        total_rows += len(rows)
        chunks.extend(_chunk_table_rows(sh.name, rows, rows_per_chunk=rows_per_chunk))

    return ExtractedDocument(
        extension=".xls",
        text_chunks=chunks,
        raw_bytes=raw,
        mime_type="application/vnd.ms-excel",
        estimated_rows=total_rows,
    )


def _chunk_plain_text(text: str, max_chars: int = 14000) -> list[str]:
    """Chunk multi-page PDF/document text while preserving header context."""
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []

    # Preserve top few lines (title/column header) as context for every chunk
    header = "\n".join(lines[:5])
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0

    for ln in lines:
        if cur and cur_len + len(ln) + 1 > max_chars:
            chunks.append("\n".join(cur))
            cur = [header, "---", ln]
            cur_len = len(header) + len(ln) + 5
        else:
            cur.append(ln)
            cur_len += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def extract_pdf(raw: bytes, max_chars_per_chunk: int = 14000) -> ExtractedDocument:
    """Extract PDF text via pypdf or pdftotext, flagging scanned PDFs for Gemini native PDF vision."""
    warnings: list[str] = []
    extracted_text = ""
    page_count = 1

    # 1. Try pypdf
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(raw))
        page_count = max(1, len(reader.pages))
        parts = [(p.extract_text() or "") for p in reader.pages]
        extracted_text = "\n\f\n".join(parts)
    except ImportError:
        pass
    except Exception as exc:
        warnings.append(f"pypdf error: {exc}")

    # 2. Fallback to pdftotext -layout (often better for BESCOM wide tables!)
    if shutil.which("pdftotext") and (not extracted_text.strip() or len(extracted_text.strip()) < 200):
        try:
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
                tmp.write(raw)
                tmp.flush()
                proc = subprocess.run(
                    ["pdftotext", "-layout", tmp.name, "-"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=True,
                )
                if len(proc.stdout.strip()) > len(extracted_text.strip()):
                    extracted_text = proc.stdout
                    page_count = max(1, extracted_text.count("\f") + 1)
        except Exception as exc:
            warnings.append(f"pdftotext fallback error: {exc}")

    # Detect scanned/image-only PDFs where text extraction yields almost nothing
    non_ws_chars = len(re.sub(r"\s+", "", extracted_text))
    chars_per_page = non_ws_chars / max(1, page_count)
    needs_vision = non_ws_chars < 150 or (len(raw) > 25_000 and chars_per_page < 80)

    # Compact wide `pdftotext -layout` horizontal padding into compact pipe-delimited columns
    compact_lines = [
        re.sub(r" {3,}", " | ", ln.strip())
        for ln in extracted_text.splitlines()
        if ln.strip()
    ]
    compact_text = "\n".join(compact_lines)
    chunks = [] if needs_vision else _chunk_plain_text(compact_text, max_chars=max_chars_per_chunk)
    est_rows = len(re.findall(r"\b\d{1,2}[-./]\d{1,2}[-./]20\d{2}\b", compact_text))

    return ExtractedDocument(
        extension=".pdf",
        text_chunks=chunks,
        raw_bytes=raw,
        mime_type="application/pdf",
        needs_vision_pdf=needs_vision,
        estimated_rows=est_rows,
        warnings=warnings,
    )


def extract_docx(raw: bytes, max_chars_per_chunk: int = 16000) -> ExtractedDocument:
    """Extract tables and paragraphs from .docx (python-docx or stdlib XML fallback)."""
    lines: list[str] = []
    warnings: list[str] = []
    used_python_docx = False
    try:
        import docx  # type: ignore

        doc = docx.Document(io.BytesIO(raw))
        for p in doc.paragraphs:
            if p.text.strip():
                lines.append(p.text.strip())
        for table in doc.tables:
            for row in table.rows:
                vals = [re.sub(r"\s+", " ", c.text).strip() for c in row.cells]
                if any(vals):
                    lines.append(" | ".join(vals))
        used_python_docx = True
    except ImportError:
        pass
    except Exception as exc:
        warnings.append(f"python-docx fallback triggered: {exc}")

    if not used_python_docx:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        # Extract table rows first, then standalone paragraphs
        for tr in root.findall(".//w:tr", ns):
            cells = []
            for tc in tr.findall("w:tc", ns):
                txt = "".join(t.text or "" for t in tc.findall(".//w:t", ns))
                cells.append(re.sub(r"\s+", " ", txt).strip())
            if any(cells):
                lines.append(" | ".join(cells))
        if not lines:
            for p in root.findall(".//w:p", ns):
                txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                if txt:
                    lines.append(txt)

    text = "\n".join(lines)
    return ExtractedDocument(
        extension=".docx",
        text_chunks=_chunk_plain_text(text, max_chars=max_chars_per_chunk),
        raw_bytes=raw,
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        estimated_rows=len(lines),
        warnings=warnings,
    )


class _SimpleHTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self.lines: list[str] = []
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip = True
        elif tag in ("tr", "p", "div", "li", "br"):
            self._flush()
        elif tag in ("td", "th"):
            self._buf.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = False
        elif tag in ("tr", "p", "div", "li"):
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._buf.append(data)

    def _flush(self) -> None:
        line = re.sub(r"\s+", " ", "".join(self._buf)).strip(" |")
        if line:
            self.lines.append(line)
        self._buf = []


def extract_html(raw: bytes, max_chars_per_chunk: int = 16000) -> ExtractedDocument:
    html = raw.decode("utf-8", errors="ignore")
    parser = _SimpleHTMLTextExtractor()
    parser.feed(html)
    parser._flush()
    text = "\n".join(parser.lines)
    return ExtractedDocument(
        extension=".html",
        text_chunks=_chunk_plain_text(text, max_chars=max_chars_per_chunk),
        raw_bytes=raw,
        mime_type="text/html",
        estimated_rows=len(parser.lines),
    )


def extract_document(raw: bytes, extension: str) -> ExtractedDocument:
    """Dispatch extraction based on file extension."""
    ext = (extension or "").lower().strip()
    if ext == ".xlsx":
        return extract_xlsx(raw)
    if ext == ".xls":
        return extract_xls(raw)
    if ext == ".pdf":
        return extract_pdf(raw)
    if ext == ".docx":
        return extract_docx(raw)
    if ext in (".html", ".htm"):
        return extract_html(raw)
    if ext == ".csv":
        text = raw.decode("utf-8", errors="ignore")
        return ExtractedDocument(
            extension=".csv",
            text_chunks=_chunk_plain_text(text),
            raw_bytes=raw,
            mime_type="text/csv",
            estimated_rows=len(text.splitlines()),
        )
    raise UnsupportedFormatError(f"Unsupported BESCOM document extension: {ext or '(none)'}")
