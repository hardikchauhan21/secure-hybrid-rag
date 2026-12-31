"""Ingestion pipeline: validate → dedupe → parse → chunk → scan → embed/index → register."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path

from app.db import Database
from app.guardrails.injection import InjectionDetector
from app.ingestion.chunker import Chunk, chunk_document
from app.ingestion.ocr import OcrOptions
from app.ingestion.parsers import ParsedDocument, parse_document, validate_upload
from app.retrieval.vectorstore import QdrantStore
from app.security.rbac import DEPARTMENTS, Classification

logger = logging.getLogger(__name__)


class DuplicateDocument(ValueError):
    def __init__(self, existing: dict):
        super().__init__(f"Document already ingested as '{existing['title']}'")
        self.existing = existing


@dataclass
class IngestResult:
    doc_id: str
    title: str
    department: str
    classification: str
    num_chunks: int
    parser: str
    flagged_chunks: int = 0
    warnings: list[str] = field(default_factory=list)


MAX_TABLE_CELLS = 500_000  # larger tables stay searchable, they are just not used for calculations


def calculation_tables(parsed: ParsedDocument, chunks: list[Chunk]) -> tuple[list[dict], list[str]]:
    """Tables to keep as cells for exact calculations, and warnings for the ones left out.

    A table with any quarantined chunk is left out entirely: its rows must not reach an answer through
    the calculator when the same rows are excluded from retrieval.
    """
    flagged = {c.metadata.get("sheet") for c in chunks if c.metadata.get("injection_flag")}
    tables: list[dict] = []
    notes: list[str] = []
    names: set[str] = set()
    for section in parsed.sections:
        if section.kind != "table" or not section.cells:
            continue
        name = section.sheet or section.heading or "Table"
        if name in names:
            name = f"{name} ({len(names) + 1})"
        names.add(name)
        if section.sheet in flagged:
            notes.append(f"Table '{name}' has quarantined rows, so it is not used for calculations.")
        elif len(section.cells) * max(1, len(section.header)) > MAX_TABLE_CELLS:
            notes.append(f"Table '{name}' is too large for calculations (over {MAX_TABLE_CELLS:,} cells).")
        else:
            tables.append({"sheet": name, "header": section.header, "rows": section.cells})
    return tables, notes


class IngestionService:
    def __init__(
        self,
        db: Database,
        store: QdrantStore,
        detector: InjectionDetector,
        *,
        upload_dir: Path,
        chunk_size: int,
        chunk_overlap: int,
        max_upload_mb: int,
        pdf_parser: str = "auto",
        llama_key: str | None = None,
        ocr: OcrOptions | None = None,
    ):
        self.db = db
        self.store = store
        self.detector = detector
        self.upload_dir = upload_dir
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.max_bytes = max_upload_mb * 1024 * 1024
        self.pdf_parser = pdf_parser
        self.llama_key = llama_key
        self.ocr = ocr if ocr is not None else OcrOptions()

    def ingest(
        self,
        filename: str,
        data: bytes,
        *,
        department: str,
        classification: str,
        uploaded_by: str,
        title: str | None = None,
    ) -> IngestResult:
        if department not in DEPARTMENTS:
            raise ValueError(f"Unknown department '{department}'")
        level = Classification.parse(classification)
        safe_name = Path(filename).name  # strip any client-supplied path components
        ext = validate_upload(safe_name, data, self.max_bytes)
        sha = hashlib.sha256(data).hexdigest()
        existing = self.db.find_document_by_hash(sha, department)
        if existing:
            raise DuplicateDocument(existing)

        parsed = parse_document(safe_name, data, pdf_strategy=self.pdf_parser, llama_key=self.llama_key,
                                ocr=self.ocr)
        if title:
            parsed.title = title.strip()[:200]
        chunks = chunk_document(parsed, self.chunk_size, self.chunk_overlap)

        warnings: list[str] = list(parsed.warnings)
        flagged = 0
        for chunk in chunks:
            verdict = self.detector.scan_document_chunk(chunk.text)
            if verdict.blocked:
                flagged += 1
                chunk.metadata["injection_flag"] = True
        if flagged:
            warnings.append(
                f"{flagged} chunk(s) contain prompt-injection patterns; they are quarantined at retrieval time."
            )
        tables, notes = calculation_tables(parsed, chunks)
        warnings += notes

        doc_id = hashlib.sha256(f"{department}:{sha}".encode()).hexdigest()[:32]
        meta = {
            "doc_id": doc_id,
            "title": parsed.title,
            "filename": safe_name,
            "department": department,
            "classification": level.label,
            "classification_level": int(level),
        }
        self.store.upsert_chunks(meta, chunks)
        added = False
        try:
            self.db.add_document(
                id=doc_id, title=parsed.title, filename=safe_name, department=department,
                classification=level.label, sha256=sha, size_bytes=len(data), num_chunks=len(chunks),
                parser=parsed.parser, uploaded_by=uploaded_by,
            )
            added = True
            if tables:
                self.db.add_tables(doc_id, tables)
        except Exception:
            self.store.delete_document(doc_id)  # keep DB and index consistent
            if added:
                self.db.delete_document(doc_id)
            raise
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        (self.upload_dir / f"{doc_id}{ext}").write_bytes(data)
        logger.info("ingested %s (%s/%s): %d chunks via %s", safe_name, department, level.label,
                    len(chunks), parsed.parser)
        return IngestResult(doc_id, parsed.title, department, level.label, len(chunks), parsed.parser,
                            flagged, warnings)

    def delete(self, doc_id: str) -> None:
        self.store.delete_document(doc_id)
        self.db.delete_document(doc_id)
        for f in self.upload_dir.glob(f"{doc_id}.*"):
            f.unlink(missing_ok=True)
