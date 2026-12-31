"""Structure-aware chunking.

* Prose is split on paragraph → sentence → word boundaries, packed up to
  ``chunk_size`` words with ``overlap`` words carried over between chunks.
* Tables are chunked by *rows*, and every table chunk repeats the sheet name and
  column header so a chunk is interpretable on its own.
* Every chunk gets a *contextual header* (``Title › Section``) which is embedded
  together with the body. This is a cheap form of "contextual retrieval" that
  markedly improves recall for short, ambiguous chunks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.ingestion.parsers import ParsedDocument, Section

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")


@dataclass
class Chunk:
    text: str
    context_header: str
    index: int = 0
    metadata: dict = field(default_factory=dict)

    @property
    def embed_text(self) -> str:
        return f"{self.context_header}\n{self.text}" if self.context_header else self.text


def _word_count(text: str) -> int:
    return len(text.split())


def _split_long(paragraph: str, size: int) -> list[str]:
    """Split a paragraph that exceeds ``size`` words into sentence/word pieces."""
    pieces: list[str] = []
    for sentence in _SENTENCE_RE.split(paragraph):
        words = sentence.split()
        if len(words) <= size:
            pieces.append(sentence.strip())
        else:
            pieces.extend(" ".join(words[i : i + size]) for i in range(0, len(words), size))
    return [p for p in pieces if p]


def chunk_text(text: str, size: int, overlap: int) -> list[str]:
    if size <= 0:
        raise ValueError("chunk size must be positive")
    overlap = max(0, min(overlap, size // 2))
    units: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        units.extend(_split_long(para, size) if _word_count(para) > size else [para])

    chunks: list[str] = []
    current: list[str] = []
    current_words = 0
    for unit in units:
        n = _word_count(unit)
        if current and current_words + n > size:
            chunks.append("\n\n".join(current))
            tail_words = " ".join(current).split()[-overlap:] if overlap else []
            current = [" ".join(tail_words)] if tail_words else []
            current_words = len(tail_words)
        current.append(unit)
        current_words += n
    if current:
        body = "\n\n".join(current)
        # Avoid emitting a final chunk that is nothing but overlap from the previous one.
        if not chunks or not chunks[-1].endswith(body):
            chunks.append(body)
    return chunks


def _chunk_table(section: Section, size: int) -> list[str]:
    prefix = f"Table: {section.sheet or section.heading}\nColumns: {', '.join(section.header)}\n"
    budget = max(20, size - _word_count(prefix))
    chunks: list[str] = []
    batch: list[str] = []
    words = 0
    for row in section.rows:
        n = _word_count(row)
        if batch and words + n > budget:
            chunks.append(prefix + "\n".join(batch))
            batch, words = [], 0
        batch.append(row)
        words += n
    if batch:
        chunks.append(prefix + "\n".join(batch))
    return chunks


def chunk_document(doc: ParsedDocument, size: int = 180, overlap: int = 35) -> list[Chunk]:
    chunks: list[Chunk] = []
    for section in doc.sections:
        header = " › ".join(p for p in (doc.title, section.heading) if p)
        base_meta = {"section": section.heading or None, "page": section.page, "sheet": section.sheet}
        if section.ocr_confidence is not None:
            base_meta["ocr_confidence"] = section.ocr_confidence
        if section.kind == "table":
            bodies = [section.text, *_chunk_table(section, size)]
        else:
            bodies = chunk_text(section.text, size, overlap)
        for body in bodies:
            chunks.append(Chunk(text=body, context_header=header, metadata=dict(base_meta)))
    for i, chunk in enumerate(chunks):
        chunk.index = i
    return chunks
