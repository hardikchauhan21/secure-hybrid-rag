"""Document parsers.

Each parser turns a file into a list of :class:`Section` objects that preserve
structure (headings, page numbers, spreadsheet sheets and table rows). Structure
is what lets the chunker produce chunks with meaningful *contextual headers*
(``Q3 Report › Revenue``) and lets the UI cite ``page 3`` or ``sheet Budget``.

PDF parsing strategy (``PDF_PARSER``):

* ``docling``    – IBM Docling layout-aware conversion to Markdown (tables, reading order).
* ``llamaparse`` – LlamaIndex cloud parser (requires ``LLAMA_CLOUD_API_KEY``).
* ``pypdf``      – fast pure-python text extraction, page by page. Pages without a usable
  text layer (scans, photos of documents) are read with OCR (``app/ingestion/ocr.py``).
* ``auto``       – Docling if installed, else LlamaParse if a key is set, else pypdf.
  Any failure in an advanced parser falls back to pypdf so ingestion never breaks.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from app.ingestion.ocr import (
    MIN_TEXT_CHARS,
    MOSTLY_IMAGE_TEXT_CHARS,
    OcrOptions,
    OcrPage,
    ocr_available,
    ocr_pdf_pages,
    select_pages,
)

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {".pdf", ".md", ".markdown", ".txt", ".docx", ".xlsx", ".csv"}
_ZIP_MAX_UNCOMPRESSED = 200 * 1024 * 1024
_ZIP_MAX_ENTRIES = 5000
_ZIP_MAX_RATIO = 150


class UnsupportedDocument(ValueError):
    pass


@dataclass
class Section:
    text: str
    heading: str = ""
    page: int | None = None
    sheet: str | None = None
    kind: str = "text"  # "text" | "table"
    header: list[str] = field(default_factory=list)
    rows: list[str] = field(default_factory=list)
    cells: list[list[str]] = field(default_factory=list)  # table rows as raw cell values, aligned with header
    ocr_confidence: float | None = None  # set when the text was read from an image


@dataclass
class ParsedDocument:
    title: str
    sections: list[Section]
    parser: str
    warnings: list[str] = field(default_factory=list)

    @property
    def char_count(self) -> int:
        return sum(len(s.text) + sum(len(r) for r in s.rows) for s in self.sections)


# --------------------------------------------------------------------------- validation
def validate_upload(filename: str, data: bytes, max_bytes: int) -> str:
    """Validate extension, size and magic bytes. Returns the normalised extension."""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise UnsupportedDocument(f"Unsupported file type {ext or '(none)'}; allowed: {sorted(SUPPORTED_EXTENSIONS)}")
    if not data:
        raise UnsupportedDocument("File is empty")
    if len(data) > max_bytes:
        raise UnsupportedDocument(f"File exceeds the {max_bytes // (1024 * 1024)} MB limit")
    if ext == ".pdf" and not data.lstrip()[:5].startswith(b"%PDF-"):
        raise UnsupportedDocument("File content is not a valid PDF")
    if ext in {".docx", ".xlsx"}:
        if not data.startswith(b"PK\x03\x04"):
            raise UnsupportedDocument(f"File content is not a valid {ext} (OOXML zip) document")
        _check_zip_safety(data)
    if ext in {".md", ".markdown", ".txt", ".csv"} and b"\x00" in data[:4096]:
        raise UnsupportedDocument("Text file appears to be binary")
    return ext


def _check_zip_safety(data: bytes) -> None:
    """Reject zip bombs: too many entries, too large, or absurd compression ratio."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise UnsupportedDocument("Corrupted OOXML document") from exc
    if len(infos) > _ZIP_MAX_ENTRIES:
        raise UnsupportedDocument("Archive has too many entries")
    total = sum(i.file_size for i in infos)
    compressed = max(1, sum(i.compress_size for i in infos))
    if total > _ZIP_MAX_UNCOMPRESSED or total / compressed > _ZIP_MAX_RATIO:
        raise UnsupportedDocument("Archive expands to a suspicious size (possible zip bomb)")


# --------------------------------------------------------------------------- helpers
def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _title_from_filename(filename: str) -> str:
    """``fy2027_budget.xlsx`` → ``FY2027 Budget``; ``q3_report`` → ``Q3 Report``."""
    words = re.sub(r"[_\-]+", " ", Path(filename).stem).split()
    out = [w.upper() if any(c.isdigit() for c in w) and any(c.isalpha() for c in w) else w.capitalize() for w in words]
    return " ".join(out) or "Untitled"


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def markdown_sections(text: str, page: int | None = None) -> tuple[str | None, list[Section]]:
    """Split markdown into sections keyed by their heading path (``H1 › H2``)."""
    title: str | None = None
    stack: list[str] = []
    sections: list[Section] = []
    buf: list[str] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if body:
            sections.append(Section(text=body, heading=" › ".join(stack), page=page))
        buf.clear()

    for line in text.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            flush()
            level, heading = len(m.group(1)), m.group(2).strip()
            if level == 1 and title is None:
                title = heading
            stack[:] = [*stack[:level - 1], heading]
        else:
            buf.append(line)
    flush()
    return title, sections


def _table_section(name: str, header: list[str], rows: list[list[str]]) -> Section | None:
    header = [h.strip() or f"column_{i + 1}" for i, h in enumerate(header)]
    rendered: list[str] = []
    raw: list[list[str]] = []
    for row in rows:
        values = [(v or "").strip() for v in row[: len(header)]]
        cells = [f"{h}: {v}" for h, v in zip(header, values, strict=False) if v]
        if cells:
            rendered.append("; ".join(cells))
            raw.append(values + [""] * (len(header) - len(values)))
    if not rendered:
        return None
    summary = f"Table '{name}' with {len(rendered)} rows and columns: {', '.join(header)}."
    return Section(text=summary, heading=name, sheet=name, kind="table", header=header, rows=rendered, cells=raw)


def _cell_str(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:,.2f}".rstrip("0").rstrip(".") if value != int(value) else f"{int(value):,}"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return str(value).strip()


# --------------------------------------------------------------------------- parsers
def parse_text(filename: str, data: bytes) -> ParsedDocument:
    text = _decode_text(data)
    title, sections = markdown_sections(text)
    return ParsedDocument(title=title or _title_from_filename(filename), sections=sections, parser="markdown")


def parse_csv(filename: str, data: bytes) -> ParsedDocument:
    text = _decode_text(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows:
        raise UnsupportedDocument("CSV file has no rows")
    title = _title_from_filename(filename)
    section = _table_section(title, rows[0], rows[1:])
    return ParsedDocument(title=title, sections=[section] if section else [], parser="csv")


def parse_xlsx(filename: str, data: bytes) -> ParsedDocument:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    sections: list[Section] = []
    try:
        for ws in wb.worksheets:
            rows = [[_cell_str(c) for c in row] for row in ws.iter_rows(values_only=True)]
            rows = [r for r in rows if any(r)]
            if len(rows) < 2:
                continue
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            section = _table_section(ws.title, rows[0], rows[1:])
            if section:
                sections.append(section)
    finally:
        wb.close()
    return ParsedDocument(title=_title_from_filename(filename), sections=sections, parser="openpyxl")


def parse_docx(filename: str, data: bytes) -> ParsedDocument:
    import docx

    document = docx.Document(io.BytesIO(data))
    lines: list[str] = []
    for para in document.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style = (para.style.name or "").lower() if para.style is not None else ""
        if style == "title":
            lines.append(f"# {text}")
        elif style.startswith("heading"):
            digits = "".join(ch for ch in style if ch.isdigit())
            level = min(int(digits) + 1 if digits else 2, 6)
            lines.append(f"{'#' * level} {text}")
        else:
            lines.append(text)
        lines.append("")
    title, sections = markdown_sections("\n".join(lines))
    for i, table in enumerate(document.tables):
        rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
        if len(rows) >= 2:
            sec = _table_section(f"Table {i + 1}", rows[0], rows[1:])
            if sec:
                sections.append(sec)
    core_title = (document.core_properties.title or "").strip()
    return ParsedDocument(
        title=core_title or title or _title_from_filename(filename), sections=sections, parser="python-docx"
    )


_BLOCK_START_RE = re.compile(r"^\s*(#{1,6}\s|[-*\u2022]\s|\d+[.)]\s|\|)")


def reflow_lines(text: str) -> str:
    """Join visually wrapped lines (PDF extraction) back into paragraphs.

    A line is merged into the previous one unless the previous line ends a
    sentence or the line starts a new block (heading, bullet, numbered item, table row).
    """
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append("")
            continue
        prev = out[-1] if out else ""
        if prev and not prev.lstrip().startswith("#") and not _BLOCK_START_RE.match(stripped) \
                and not prev.rstrip().endswith((".", "!", "?", ":")):
            out[-1] = prev.rstrip() + " " + stripped
        else:
            out.append(stripped)
    return "\n".join(out)


def _ocr_scanned_pages(data: bytes, raw_pages: list[str], ocr: OcrOptions) -> tuple[dict[int, OcrPage], list[str]]:
    """OCR the pages whose text layer is missing or nearly empty. Returns (pages by number, warnings)."""
    candidates = {n: len(t) for n, t in enumerate(raw_pages, start=1) if len(t) < MOSTLY_IMAGE_TEXT_CHARS}
    if not candidates:
        return {}, []
    if not ocr_available():
        if any(chars < MIN_TEXT_CHARS for chars in candidates.values()):
            return {}, ["Scanned page(s) found, but OCR is not installed (pip install rapidocr pypdfium2)"]
        return {}, []
    warnings: list[str] = []
    try:
        todo = select_pages(data, candidates)
        if len(todo) > ocr.max_pages:
            warnings.append(f"{len(todo) - ocr.max_pages} scanned page(s) beyond the OCR limit of "
                            f"{ocr.max_pages} pages were skipped")
            todo = todo[: ocr.max_pages]
        pages = {p.page: p for p in ocr_pdf_pages(data, todo, ocr)} if todo else {}
    except Exception as exc:  # OCR problems degrade to "no OCR", never to a failed upload
        logger.warning("OCR failed: %s", exc)
        return {}, [f"OCR failed ({type(exc).__name__}); scanned pages were not read"]
    low = sorted(n for n, p in pages.items() if p.text and p.confidence < 0.8)
    if low:
        warnings.append(f"Low OCR confidence on page(s) {low}: check the extracted text")
    return pages, warnings


def _parse_pdf_pypdf(filename: str, data: bytes, ocr: OcrOptions | None = None) -> ParsedDocument:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:  # pragma: no cover - depends on file
            raise UnsupportedDocument("Encrypted PDFs are not supported") from exc
    raw_pages = [(page.extract_text() or "").strip() for page in reader.pages]
    ocr_pages, warnings = ({}, []) if ocr is None or not ocr.enabled else _ocr_scanned_pages(data, raw_pages, ocr)
    sections: list[Section] = []
    for page_no, raw in enumerate(raw_pages, start=1):
        scanned = ocr_pages.get(page_no)
        # the rendered page includes its text layer, so OCR output covers any typed text as well
        use_ocr = scanned is not None and len(scanned.text) > len(raw)
        text = reflow_lines(scanned.text if use_ocr else raw)
        if text:
            _, page_sections = markdown_sections(text, page=page_no)
            if use_ocr:
                for section in page_sections:
                    section.ocr_confidence = round(scanned.confidence, 3)
            sections.extend(page_sections)
    meta_title = ""
    try:
        meta_title = (reader.metadata.title or "").strip() if reader.metadata else ""
    except Exception:  # pragma: no cover - malformed metadata
        meta_title = ""
    if not sections:
        hint = " ".join(warnings) or "the PDF has no text layer and OCR found no text"
        raise UnsupportedDocument(f"No extractable text in PDF: {hint}")
    used_ocr = any(s.ocr_confidence is not None for s in sections)
    return ParsedDocument(title=meta_title or _title_from_filename(filename), sections=sections,
                          parser="pypdf+ocr" if used_ocr else "pypdf", warnings=warnings)


def _parse_pdf_docling(filename: str, data: bytes) -> ParsedDocument:
    import tempfile

    from docling.document_converter import DocumentConverter  # optional dependency

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / Path(filename).name
        path.write_bytes(data)
        result = DocumentConverter().convert(str(path))
        markdown = result.document.export_to_markdown()
    title, sections = markdown_sections(markdown)
    if not sections:
        raise UnsupportedDocument("Docling produced no text")
    return ParsedDocument(title=title or _title_from_filename(filename), sections=sections, parser="docling")


def _parse_pdf_llamaparse(filename: str, data: bytes, api_key: str) -> ParsedDocument:
    base = "https://api.cloud.llamaindex.ai/api/parsing"
    headers = {"Authorization": f"Bearer {api_key}"}
    with httpx.Client(timeout=60) as client:
        resp = client.post(f"{base}/upload", headers=headers, files={"file": (filename, data, "application/pdf")})
        resp.raise_for_status()
        job_id = resp.json()["id"]
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            status = client.get(f"{base}/job/{job_id}", headers=headers).json().get("status")
            if status == "SUCCESS":
                break
            if status in {"ERROR", "CANCELED"}:
                raise UnsupportedDocument(f"LlamaParse job failed: {status}")
            time.sleep(2)
        else:
            raise UnsupportedDocument("LlamaParse timed out")
        markdown = client.get(f"{base}/job/{job_id}/result/markdown", headers=headers).json()["markdown"]
    title, sections = markdown_sections(markdown)
    return ParsedDocument(title=title or _title_from_filename(filename), sections=sections, parser="llamaparse")


def docling_available() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("docling") is not None
    except Exception:  # pragma: no cover
        return False


def parse_pdf(filename: str, data: bytes, strategy: str = "auto", llama_key: str | None = None,
              ocr: OcrOptions | None = None) -> ParsedDocument:
    attempts: list[str] = []
    if strategy in {"docling", "auto"} and docling_available():
        attempts.append("docling")
    if strategy in {"llamaparse", "auto"} and llama_key:
        attempts.append("llamaparse")
    for name in attempts:
        try:
            if name == "docling":
                return _parse_pdf_docling(filename, data)
            return _parse_pdf_llamaparse(filename, data, llama_key or "")
        except Exception as exc:
            logger.warning("PDF parser %s failed for %s (%s); falling back", name, filename, exc)
    return _parse_pdf_pypdf(filename, data, ocr if ocr is not None else OcrOptions())


def parse_document(
    filename: str, data: bytes, *, pdf_strategy: str = "auto", llama_key: str | None = None,
    ocr: OcrOptions | None = None,
) -> ParsedDocument:
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        doc = parse_pdf(filename, data, pdf_strategy, llama_key, ocr)
    elif ext in {".md", ".markdown", ".txt"}:
        doc = parse_text(filename, data)
    elif ext == ".csv":
        doc = parse_csv(filename, data)
    elif ext == ".xlsx":
        doc = parse_xlsx(filename, data)
    elif ext == ".docx":
        doc = parse_docx(filename, data)
    else:
        raise UnsupportedDocument(f"Unsupported file type {ext}")
    if not doc.sections:
        raise UnsupportedDocument("Document contains no extractable content")
    return doc
