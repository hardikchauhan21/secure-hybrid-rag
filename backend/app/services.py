"""Composition root: builds every service once from ``Settings``."""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass

from app.agent.calc import TableCalculator
from app.agent.components import (
    Contextualizer,
    ExtractiveParams,
    Generator,
    Grader,
    InjectionJudge,
    Rewriter,
    Router,
)
from app.agent.graph import CopilotAgent
from app.answer_cache import AnswerCache
from app.audit_anchor import AuditAnchors, build_anchors
from app.config import Settings
from app.db import Database
from app.guardrails.injection import InjectionDetector
from app.guardrails.output import OutputGuard
from app.ingestion.ocr import OcrOptions
from app.ingestion.pipeline import IngestionService
from app.llm.client import OpenAICompatibleLLM, build_llm
from app.multilingual import Multilingual
from app.retrieval.embeddings import build_embedder
from app.retrieval.reranker import build_reranker
from app.retrieval.vectorstore import QdrantStore
from app.security.auth import AuthService
from app.security.oidc import SsoService
from app.security.passwords import hash_password
from app.tools.web_search import build_web_search

logger = logging.getLogger(__name__)

DEMO_USERS = [
    # email, name, role, departments, clearance
    ("admin@helix.example", "Ada Admin", "admin", ["company"], "restricted"),
    ("alice@helix.example", "Alice Finance", "manager", ["finance"], "confidential"),
    ("bob@helix.example", "Bob People", "manager", ["hr"], "restricted"),
    ("carol@helix.example", "Carol Engineer", "employee", ["engineering"], "internal"),
    ("dave@helix.example", "Dave Sales", "employee", ["sales"], "confidential"),
    ("erin@helix.example", "Erin Intern", "employee", [], "internal"),
    ("dpo@helix.example", "Dana Privacy", "dpo", ["legal"], "internal"),
]

# Sensitive terms that must never reach users outside their scope (see OutputGuard).
DEFAULT_RESTRICTED_TERMS = [
    ("Project Falcon", "finance", "confidential"),
    ("Brightwave Analytics", "finance", "confidential"),
    ("Orion Platform", "engineering", "internal"),
]


@dataclass
class Services:
    settings: Settings
    db: Database
    store: QdrantStore
    llm: OpenAICompatibleLLM | None
    detector: InjectionDetector
    auth: AuthService
    ingestion: IngestionService
    agent: CopilotAgent
    web_search_name: str
    sso: SsoService | None = None
    cache: AnswerCache | None = None
    anchors: AuditAnchors | None = None


def seed(db: Database, settings: Settings) -> None:
    if settings.seed_demo_users:
        for email, name, role, depts, clearance in DEMO_USERS:
            if db.get_user_by_email(email) is None:
                db.create_user(email, name, hash_password(settings.demo_password), role, depts, clearance)
    if not db.list_restricted_terms():
        for term, dept, cls in DEFAULT_RESTRICTED_TERMS:
            db.add_restricted_term(term, dept, cls)


def audit_key_for(settings: Settings) -> bytes:
    """The audit-chain key, derived from the server secret so it never lives in the database itself."""
    return hmac.new(settings.jwt_secret.encode(), b"audit-log-chain", hashlib.sha256).digest()


def build_services(settings: Settings, *, embedder=None, llm=None, web_search=None) -> Services:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.database_url or settings.sqlite_path, audit_key=audit_key_for(settings),
                  pool_size=settings.database_pool_size)
    with db.exclusive("seed"):  # replicas starting together create the demo users once
        seed(db, settings)

    embedder = embedder or build_embedder(settings.embedding_provider, settings.embedding_model)
    qdrant_path = None
    if not settings.qdrant_url:
        qdrant_path = str(settings.qdrant_path or settings.data_dir / "qdrant") if settings.app_env != "test" else None
    store = QdrantStore(embedder, settings.qdrant_collection, url=settings.qdrant_url,
                        api_key=settings.qdrant_api_key, path=qdrant_path)

    llm = llm if llm is not None else build_llm(settings)
    # cross-encoder only alongside a neural embedder (the hash fallback means "no model downloads")
    reranker = build_reranker(settings.reranker_model, "hash" if embedder.name.startswith("hash") else "fastembed")
    detector = InjectionDetector(settings.injection_threshold,
                                 ml_only_threshold=settings.injection_ml_only_threshold, embedder=embedder,
                                 trusted_domains=settings.trusted_domains)
    web = web_search or build_web_search(settings.web_search_provider, settings.tavily_api_key)

    cache = AnswerCache(
        db, embedder, ttl_hours=settings.answer_cache_ttl_hours, min_similarity=settings.answer_cache_min_similarity,
        sharing=settings.answer_cache_sharing, max_entries=settings.answer_cache_max_entries,
        fingerprint={k: getattr(settings, k) for k in (
            "llm_provider", "llm_model", "embedding_provider", "embedding_model", "reranker_model", "retrieval_top_k",
            "retrieval_candidates", "min_relevance_score", "extractive_min_score", "min_grounding_score",
            "verify_llm_answers", "table_calculations", "max_query_rewrites", "redact_contact_pii_in_output",
            "translation", "translation_languages", "answer_translation_languages", "translation_beams")},
    ) if settings.answer_cache else None
    agent = CopilotAgent(
        store=store,
        detector=detector,
        output_guard=OutputGuard(redact_low_risk_pii=settings.redact_contact_pii_in_output),
        router=Router(llm),
        grader=Grader(llm, embedder.name, settings.min_relevance_score, reranker=reranker),
        rewriter=Rewriter(llm),
        contextualizer=Contextualizer(llm),
        generator=Generator(llm, settings.llm_temperature, settings.llm_max_tokens, embedder=embedder,
                            extractive=ExtractiveParams(min_score=settings.extractive_min_score,
                                                        strict_coverage=settings.strict_answers_min_coverage,
                                                        strict_similarity=settings.strict_answers_min_similarity),
                            reranker=reranker,
                            verify_llm_answers=settings.verify_llm_answers,
                            min_grounding=settings.min_grounding_score),
        judge=InjectionJudge(llm),
        web_search=web,
        restricted_terms=db.list_restricted_terms,
        calculator=TableCalculator(db.get_tables) if settings.table_calculations else None,
        top_k=settings.retrieval_top_k,
        candidates=settings.retrieval_candidates,
        max_rewrites=settings.max_query_rewrites,
        max_query_chars=settings.max_query_chars,
        web_max_results=settings.web_max_results,
        min_grounding=settings.min_grounding_score,
        answer_cache=cache,
        cache_llm_followups=settings.answer_cache_llm_followups,
        multilingual=Multilingual(settings.translation_languages,
                                  answer_languages=settings.answer_translation_languages,
                                  beams=settings.translation_beams, local_only=settings.translation_offline,
                                  glossary=settings.translation_glossary,
                                  glossary_file=settings.translation_glossary_file,
                                  llm=llm if settings.translation_engine == "llm" else None,
                                  engine=settings.translation_engine)
        if settings.translation else None,
        conflict_llm=llm if settings.conflict_judge else None,
        strict_answers=settings.strict_answers,
        strict_answers_min_chunks=settings.strict_answers_min_chunks,
        # hashed vectors don't measure meaning: with them only shared words bring a pair to the judge
        conflict_embed=embedder.embed_documents if settings.conflict_judge and llm is not None
        and settings.embedding_provider != "hash" else None,
    )
    ingestion = IngestionService(
        db, store, detector, upload_dir=settings.upload_dir, chunk_size=settings.chunk_size_words,
        chunk_overlap=settings.chunk_overlap_words, max_upload_mb=settings.max_upload_mb,
        pdf_parser=settings.pdf_parser, llama_key=settings.llama_cloud_api_key,
        ocr=OcrOptions(enabled=settings.ocr_enabled, max_pages=settings.ocr_max_pages, dpi=settings.ocr_dpi),
    )
    logger.info("services ready: llm=%s embedder=%s web=%s", llm.name if llm else "offline", embedder.name,
                getattr(web, "name", "?"))
    if settings.saml_enabled:
        from app.security.saml import SamlService

        sso = SamlService(settings, db)
    else:
        sso = SsoService(settings, db) if settings.sso_enabled else None
    return Services(settings, db, store, llm, detector, AuthService(db, settings), ingestion, agent,
                    getattr(web, "name", "?"), sso=sso, cache=cache, anchors=build_anchors(settings, db))
