"""Ingest a corpus described by a ``manifest.json`` (defaults to the sample corpus).

Usage: python -m scripts.ingest_corpus [--dir DIR]
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from app.config import get_settings
from app.freshness import parse_date
from app.ingestion.parsers import UnsupportedDocument
from app.ingestion.pipeline import DuplicateDocument
from app.services import Services, build_services

BACKEND = Path(__file__).resolve().parent.parent
DEFAULT_DIR = BACKEND / "data" / "sample_corpus"
logger = logging.getLogger(__name__)


def ingest_manifest(services: Services, corpus_dir: Path, uploaded_by: str = "seed") -> dict:
    manifest = json.loads((corpus_dir / "manifest.json").read_text())
    stats = {"ingested": 0, "skipped": 0, "failed": 0, "chunks": 0, "flagged": 0}
    for item in manifest:
        path = corpus_dir / item["path"]
        try:
            res = services.ingestion.ingest(path.name, path.read_bytes(), department=item["department"],
                                            classification=item["classification"], uploaded_by=uploaded_by,
                                            effective_at=parse_date(item.get("effective_date")),
                                            review_by=parse_date(item.get("review_by")))
        except DuplicateDocument:
            stats["skipped"] += 1
            continue
        except UnsupportedDocument as exc:  # e.g. the scanned sample PDF on an install without OCR
            logger.warning("could not ingest %s: %s", item["path"], exc)
            stats["failed"] += 1
            continue
        stats["ingested"] += 1
        stats["chunks"] += res.num_chunks
        stats["flagged"] += res.flagged_chunks
    return stats


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args()
    if not (args.dir / "manifest.json").exists():
        from scripts.generate_sample_corpus import generate

        generate(args.dir)
    services = build_services(get_settings())
    print(ingest_manifest(services, args.dir))


if __name__ == "__main__":
    main()
