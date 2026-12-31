"""OCR for scanned PDF pages (RapidOCR – PP-OCR models on ONNX Runtime, CPU).

A PDF page is sent to OCR when its text layer is (almost) empty, or when it is mostly
image with little text, e.g. a typed header above a scanned letter. The page is rendered
with pdfium and read by RapidOCR, whose detection and recognition models ship inside the
pip wheel: nothing is downloaded at runtime and the default image works offline.

The recognised text then follows exactly the same path as any other text: chunking, the
indirect-injection scan and RBAC metadata. Instructions hidden inside an image get no
free pass.

Bounds for hostile input: a page renders to at most ``MAX_PIXELS`` pixels whatever size it
declares, and at most ``OcrOptions.max_pages`` pages are read per document.

Concurrency: pdfium is not thread-safe (no two calls may run at once, even on different
documents), and the API parses uploads in a thread pool. Every pdfium call in this module
runs under ``_pdfium_lock``, which also means one scanned document is OCR'd at a time.
"""

from __future__ import annotations

import importlib.util
import itertools
import logging
import threading
from dataclasses import dataclass

logger = logging.getLogger(__name__)

MAX_PIXELS = 25_000_000  # about A3 at 300 dpi; caps memory and time for absurd page sizes
MIN_TEXT_CHARS = 25  # less extractable text than this: the page is treated as scanned
MOSTLY_IMAGE_TEXT_CHARS = 200  # ...or less than this while images cover most of the page
MOSTLY_IMAGE_COVERAGE = 0.5


@dataclass(frozen=True)
class OcrOptions:
    enabled: bool = True
    max_pages: int = 50
    dpi: int = 200
    min_line_confidence: float = 0.5  # recognised lines scoring below this are dropped


@dataclass
class OcrPage:
    page: int  # 1-based
    text: str
    confidence: float  # mean recognition score of the kept lines (0 when nothing was read)
    lines: int


_engine = None
_pdfium_lock = threading.RLock()


def ocr_available() -> bool:
    return all(importlib.util.find_spec(m) is not None for m in ("rapidocr", "pypdfium2"))


def _get_engine():
    global _engine
    if _engine is None:
        with _pdfium_lock:
            if _engine is None:
                from rapidocr import RapidOCR

                _engine = RapidOCR(params={"Global.log_level": "warning"})
    return _engine


def needs_ocr(text_chars: int, image_coverage: float) -> bool:
    return text_chars < MIN_TEXT_CHARS or (
        text_chars < MOSTLY_IMAGE_TEXT_CHARS and image_coverage >= MOSTLY_IMAGE_COVERAGE
    )


def _image_coverage(page) -> float:
    """Fraction of the page covered by image objects (bounding boxes clipped to the page)."""
    import pypdfium2.raw as pdfium_c

    width, height = page.get_size()
    if width <= 0 or height <= 0:
        return 0.0
    area = 0.0
    for obj in page.get_objects(filter=(pdfium_c.FPDF_PAGEOBJ_IMAGE,), max_depth=4):
        left, bottom, right, top = obj.get_bounds()
        w = max(0.0, min(right, width) - max(left, 0.0))
        h = max(0.0, min(top, height) - max(bottom, 0.0))
        area += w * h
    return min(1.0, area / (width * height))


def select_pages(data: bytes, text_chars_by_page: dict[int, int]) -> list[int]:
    """Pages (1-based) that should be OCR'd, given how much text each candidate page already has."""
    import pypdfium2 as pdfium

    with _pdfium_lock:
        return _select_pages(pdfium.PdfDocument(data), text_chars_by_page)


def _select_pages(pdf, text_chars_by_page: dict[int, int]) -> list[int]:
    try:
        selected = []
        for page_no, chars in sorted(text_chars_by_page.items()):
            if chars < MIN_TEXT_CHARS:
                selected.append(page_no)
                continue
            page = pdf[page_no - 1]
            try:
                if needs_ocr(chars, _image_coverage(page)):
                    selected.append(page_no)
            finally:
                page.close()
        return selected
    finally:
        pdf.close()


def lines_from_ocr(boxes, txts, scores, min_confidence: float) -> tuple[str, float, int]:
    """Group recognised text boxes into lines in reading order (top to bottom, then left to right).

    Boxes whose vertical centres are within ~60 % of a line height belong to the same line
    (this tolerates the slight rotation of real scans). A new paragraph starts where the gap
    between lines is clearly larger than the page's normal line pitch (the lower quartile of
    all gaps); with fewer than three gaps, more than ~1.8 line heights counts as a break.
    """
    items = []
    for box, txt, score in zip(boxes, txts, scores, strict=False):
        txt = (txt or "").strip()
        if not txt or score < min_confidence:
            continue
        ys = [float(p[1]) for p in box]
        xs = [float(p[0]) for p in box]
        items.append((sum(ys) / len(ys), max(ys) - min(ys), min(xs), txt, float(score)))
    if not items:
        return "", 0.0, 0
    items.sort(key=lambda it: (it[0], it[2]))
    lines: list[list] = []  # [y_centre, height, [(x, text)]]
    for y, h, x, txt, _ in items:
        if lines and abs(y - lines[-1][0]) <= 0.6 * max(h, lines[-1][1]):
            lines[-1][2].append((x, txt))
        else:
            lines.append([y, h, [(x, txt)]])
    gaps = sorted(b[0] - a[0] for a, b in itertools.pairwise(lines))
    pitch = gaps[(len(gaps) - 1) // 4] if len(gaps) >= 3 else None
    out: list[str] = []
    prev_y = prev_h = None
    for y, h, parts in lines:
        if prev_y is not None:
            gap = y - prev_y
            if (gap > 1.4 * pitch) if pitch else (gap > 1.8 * max(h, prev_h)):
                out.append("")
        out.append("  ".join(t for _, t in sorted(parts)))
        prev_y, prev_h = y, h
    confidence = sum(it[4] for it in items) / len(items)
    return "\n".join(out), confidence, len(lines)


def ocr_pdf_pages(data: bytes, pages: list[int], options: OcrOptions) -> list[OcrPage]:
    """Render and OCR the given 1-based pages. Pages that fail are skipped (logged), never fatal."""
    import pypdfium2 as pdfium

    engine = _get_engine()
    with _pdfium_lock:
        return _ocr_pages(pdfium.PdfDocument(data), pages, options, engine)


def _ocr_pages(pdf, pages: list[int], options: OcrOptions, engine) -> list[OcrPage]:
    results: list[OcrPage] = []
    try:
        for page_no in pages:
            page = pdf[page_no - 1]
            try:
                width, height = page.get_size()
                if width <= 0 or height <= 0:
                    continue
                scale = options.dpi / 72
                if width * height * scale * scale > MAX_PIXELS:
                    scale = (MAX_PIXELS / (width * height)) ** 0.5
                bitmap = page.render(scale=scale)
                try:  # the array is a view of pdfium's buffer: keep the bitmap open while it is read
                    result = engine(bitmap.to_numpy())
                finally:
                    bitmap.close()
                if result.boxes is None or result.txts is None:
                    results.append(OcrPage(page_no, "", 0.0, 0))
                    continue
                text, confidence, n_lines = lines_from_ocr(
                    result.boxes, result.txts, result.scores, options.min_line_confidence
                )
                results.append(OcrPage(page_no, text, confidence, n_lines))
            except Exception as exc:  # a broken page must not sink the whole document
                logger.warning("OCR failed on page %d: %s", page_no, exc)
            finally:
                page.close()
    finally:
        pdf.close()
    return results
