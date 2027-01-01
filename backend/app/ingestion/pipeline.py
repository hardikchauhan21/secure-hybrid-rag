"""Ingestion pipeline: validate → dedupe → parse → chunk → scan → embed/index → register."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from app.db import Database
from app.freshness import mentions_replacement, replacement_target, version_changes
from app.guardrails.injection import InjectionDetector
from app.ingestion.chunker import Chunk, chunk_document
from app.ingestion.ocr import OcrOptions
from app.ingestion.parsers import ParsedDocument, parse_document, validate_upload
from app.privacy import guess_document_type
from app.retrieval.vectorstore import QdrantStore
from app.security.rbac import DEPARTMENTS, Classification

logger = logging.getLogger(__name__)


class VersionConflict(ValueError):
    """A version operation that doesn't fit the document's current state (HTTP 409)."""


def _series(doc: dict) -> str:
    return doc.get("series_id") or doc["id"]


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
    version: int = 1
    replaced: str | None = None  # the previous version's id
    changes: dict | None = None  # what changed from the previous version
    suggested_replaces: dict | None = None  # {"id", "title", "version"}: a document this one says it replaces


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
        replaces: str | None = None,
        change_note: str | None = None,
        effective_at: float | None = None,
        review_by: float | None = None,
        doc_type: str | None = None,
    ) -> IngestResult:
        """Index a new document, or with ``replaces`` a new version of a current one.

        A new version takes the previous version's place in the index (only current versions are searchable);
        the previous version keeps its row and file, so it can be restored, and the new row stores what changed.
        """
        if department not in DEPARTMENTS:
            raise ValueError(f"Unknown department '{department}'")
        level = Classification.parse(classification)
        safe_name = Path(filename).name  # strip any client-supplied path components
        ext = validate_upload(safe_name, data, self.max_bytes)
        sha = hashlib.sha256(data).hexdigest()
        previous = None
        if replaces:
            previous = self.db.get_document(replaces)
            if previous is None:
                raise ValueError("The document to replace does not exist")
            if previous["status"] != "current":
                raise VersionConflict("Only the current version can be replaced")
            if previous["department"] != department:
                raise ValueError("A new version stays in the same department")
        existing = self.db.find_document_by_hash(sha, department)
        if existing:
            if previous and existing["status"] == "superseded" and _series(existing) == _series(previous):
                raise VersionConflict(f"This file is identical to version {existing['version']}: restore that "
                                      "version instead")
            raise DuplicateDocument(existing)

        parsed, chunks, tables, flagged, warnings = self._prepare(safe_name, data, title)
        doc_id = hashlib.sha256(f"{department}:{sha}".encode()).hexdigest()[:32]
        changes = None
        if previous:
            changes = version_changes(self.store.document_text(previous["id"]), "\n".join(c.text for c in chunks))
        suggestion = None
        text = "\n".join(c.text for c in chunks if not c.metadata.get("injection_flag"))  # not quarantined text
        if not previous and mentions_replacement(text):
            # "This memo supersedes the travel policy": suggest making it the policy's next version. The phrase is
            # checked first, so an ordinary upload never reads the document list (the scale test: 20,000 uploads)
            same_department = [d for d in self.db.list_documents() if d["department"] == department]
            suggestion = replacement_target(text, same_department)
        self._index(doc_id, parsed.title, safe_name, department, level, chunks)
        added = False
        try:
            self.db.add_document(
                id=doc_id, title=parsed.title, filename=safe_name, department=department,
                classification=level.label, sha256=sha, size_bytes=len(data), num_chunks=len(chunks),
                parser=parsed.parser, uploaded_by=uploaded_by,
                series_id=_series(previous) if previous else doc_id,
                version=(previous["version"] + 1) if previous else 1,
                status="pending" if previous else "current",
                change_note=(change_note or "").strip()[:500] or None,
                changes=json.dumps(changes) if changes else None,
                effective_at=effective_at, review_by=review_by,
                suggested_replaces=suggestion["id"] if suggestion else None,
                # a new version keeps the type set on the document unless one is given
                doc_type=doc_type or (previous or {}).get("doc_type") or guess_document_type(parsed.title, safe_name),
            )
            added = True
            if tables:
                self.db.add_tables(doc_id, tables)
            if previous:
                self.db.make_current(doc_id, previous["id"])
        except Exception:
            self.store.delete_document(doc_id)  # keep DB and index consistent
            if added:
                self.db.delete_document(doc_id)
            self.db.bump_corpus(department)
            raise
        if previous:  # the old version leaves the index only once the new one is in
            self.store.delete_document(previous["id"])
        self.db.bump_corpus(department)  # after the index changed: cached answers from before are not served
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        (self.upload_dir / f"{doc_id}{ext}").write_bytes(data)
        logger.info("ingested %s (%s/%s): %d chunks via %s%s", safe_name, department, level.label,
                    len(chunks), parsed.parser, f", version {previous['version'] + 1}" if previous else "")
        return IngestResult(doc_id, parsed.title, department, level.label, len(chunks), parsed.parser,
                            flagged, warnings, version=(previous["version"] + 1) if previous else 1,
                            replaced=previous["id"] if previous else None, changes=changes,
                            suggested_replaces={k: suggestion[k] for k in ("id", "title", "version")}
                            if suggestion else None)

    def supersede(self, doc_id: str, old_id: str) -> dict:
        """Make a document uploaded on its own the next version of another (it said it replaces it): the old one
        is superseded and leaves the index, and the pair gets a "what changed" like any new version."""
        new, old = self.db.get_document(doc_id), self.db.get_document(old_id)
        if new is None or old is None or doc_id == old_id:
            raise ValueError("Document not found")
        if new["status"] != "current" or old["status"] != "current":
            raise VersionConflict("Only current documents can be linked as versions")
        if new["department"] != old["department"]:
            raise ValueError("A new version stays in the same department")
        if _series(new) == _series(old):
            raise VersionConflict("These are already versions of the same document")
        if len(self.db.document_versions(doc_id)) > 1:
            raise VersionConflict("This document already has versions of its own")
        changes = version_changes(self.store.document_text(old_id), self.store.document_text(doc_id))
        self.db.join_series(doc_id, _series(old), old["version"] + 1, json.dumps(changes))
        self.db.make_current(doc_id, old_id)
        self.store.delete_document(old_id)
        self.db.bump_corpus(new["department"])
        return self.db.get_document(doc_id)

    def restore(self, doc_id: str) -> dict:
        """Make an earlier version current again: re-index it from its stored file, take the current one out."""
        row = self.db.get_document(doc_id)
        if row is None:
            raise ValueError("Version not found")
        if row["status"] == "current":
            raise VersionConflict("This version is already the current one")
        current = next((v for v in self.db.document_versions(doc_id) if v["status"] == "current"), None)
        files = sorted(self.upload_dir.glob(f"{doc_id}.*"))
        if not files:
            raise VersionConflict("The file of this version is no longer stored, so it can't be restored")
        # a redacted version keeps only its redacted text (see app.redaction): parse that, not the original's format
        name = files[0].name if files[0].name.endswith(".redacted.md") else row["filename"]
        _, chunks, tables, _, _ = self._prepare(name, files[0].read_bytes(), row["title"])
        self._index(doc_id, row["title"], row["filename"], row["department"],
                    Classification.parse(row["classification"]), chunks)
        try:
            if tables:
                self.db.add_tables(doc_id, tables)
            self.db.make_current(doc_id, current["id"] if current else None)
        except Exception:
            self.store.delete_document(doc_id)
            self.db.bump_corpus(row["department"])
            raise
        if current:
            self.store.delete_document(current["id"])
        self.db.bump_corpus(row["department"])
        return self.db.get_document(doc_id)

    def _prepare(self, safe_name: str, data: bytes, title: str | None):
        """Parse, chunk, scan for injection and extract calculation tables."""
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
        return parsed, chunks, tables, flagged, warnings

    def _index(self, doc_id: str, title: str, filename: str, department: str, level: Classification,
               chunks: list[Chunk]) -> None:
        meta = {
            "doc_id": doc_id,
            "title": title,
            "filename": filename,
            "department": department,
            "classification": level.label,
            "classification_level": int(level),
        }
        self.store.upsert_chunks(meta, chunks)

    def reclassify(self, doc_id: str, classification: str) -> None:
        """Change the classification of the current version in place: the index payload and the row."""
        row = self.db.get_document(doc_id)
        if row is None or row["status"] != "current":
            raise VersionConflict("Only the current version can be reclassified")
        level = Classification.parse(classification)
        self.store.set_document_payload(doc_id, {"classification": level.label, "classification_level": int(level)})
        self.db.set_document_classification(doc_id, level.label)
        self.db.bump_corpus(row["department"])

    def delete_version(self, version: dict) -> None:
        """Delete one superseded version; the rest of the series stays."""
        if version.get("status") == "current":
            raise ValueError("Only superseded versions can be deleted on their own")
        try:
            self.store.delete_document(version["id"])
            self.db.delete_document(version["id"])
            for f in self.upload_dir.glob(f"{version['id']}.*"):
                f.unlink(missing_ok=True)
        finally:
            self.db.bump_corpus(version.get("department") or "*")

    def delete(self, doc_id: str) -> None:
        """Delete the document with every version: index, rows, tables and stored files."""
        versions = self.db.document_versions(doc_id) or [{"id": doc_id}]
        try:
            for v in versions:
                self.store.delete_document(v["id"])
                self.db.delete_document(v["id"])
                for f in self.upload_dir.glob(f"{v['id']}.*"):
                    f.unlink(missing_ok=True)
        finally:
            self.db.bump_corpus(*({v["department"] for v in versions if v.get("department")} or {"*"}))
