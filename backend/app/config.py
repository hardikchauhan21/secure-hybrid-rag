"""Application settings, loaded from environment variables (and an optional .env file).

Every setting has a safe default for local development. Production deployments
(``APP_ENV=production``) refuse to start with insecure defaults such as the
development JWT secret or seeded demo users.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEV_JWT_SECRET = "dev-only-insecure-secret-change-me-0123456789"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- application -------------------------------------------------------
    app_name: str = "Enterprise Agentic RAG Copilot"
    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173", "http://localhost:8080"])
    # The company's own email / web domains (JSON list, e.g. ["helix.example"]). A document that says
    # "forward it to security@helix.example" is then not treated as data exfiltration.
    trusted_domains: list[str] = Field(default_factory=list)

    # --- storage -----------------------------------------------------------
    data_dir: Path = BACKEND_DIR / "data" / "runtime"
    sqlite_path: Path | None = None  # defaults to data_dir / "copilot.db"
    upload_dir: Path | None = None  # defaults to data_dir / "uploads"

    # --- auth --------------------------------------------------------------
    jwt_secret: str = DEV_JWT_SECRET
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 60
    cookie_secure: bool | None = None  # Secure + __Host- cookie prefix; defaults to True in production
    seed_demo_users: bool = True
    demo_password: str = "demo1234"
    max_login_attempts: int = 5
    login_lockout_seconds: int = 300

    # --- LLM ---------------------------------------------------------------
    # "local" = any keyless OpenAI-compatible server on your own hardware (Ollama, llama.cpp, vLLM, LM Studio):
    # no API cost, and prompts / retrieved documents never leave the machine.
    llm_provider: Literal["offline", "groq", "openai", "local"] = "offline"
    llm_model: str | None = None  # provider default when unset
    llm_fast_model: str | None = None  # small model for routing / grading
    llm_temperature: float = 0.1
    llm_max_tokens: int = 700
    llm_timeout_seconds: float = 30.0
    groq_api_key: str | None = None
    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    local_llm_base_url: str = "http://localhost:11434/v1"  # Ollama default; llama.cpp server: http://host:8080/v1
    local_llm_api_key: str | None = None  # only for servers started with an API key (e.g. vLLM --api-key)

    # --- embeddings / vector store ----------------------------------------
    embedding_provider: Literal["fastembed", "hash"] = "fastembed"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    # Optional cross-encoder (e.g. Xenova/ms-marco-MiniLM-L-6-v2). Off by default: on this corpus it gave no
    # accuracy gain on dev data and tripled offline latency (docs/IMPROVEMENT_LOG.md, iteration 9).
    reranker_model: str | None = None
    qdrant_url: str | None = None  # e.g. http://qdrant:6333 ; None -> embedded local mode
    qdrant_api_key: str | None = None
    qdrant_path: Path | None = None  # local persistence dir; ":memory:" used when both unset in tests
    qdrant_collection: str = "enterprise_docs"

    # --- ingestion ---------------------------------------------------------
    pdf_parser: Literal["auto", "docling", "llamaparse", "pypdf"] = "auto"
    ocr_enabled: bool = True  # OCR scanned PDF pages in the pypdf path (Docling runs its own OCR)
    ocr_max_pages: int = 50
    ocr_dpi: int = 200
    llama_cloud_api_key: str | None = None
    chunk_size_words: int = 180
    chunk_overlap_words: int = 35
    max_upload_mb: int = 25
    seed_sample_corpus: bool = False  # ingest the synthetic demo corpus on first start

    # --- retrieval / agent --------------------------------------------------
    retrieval_top_k: int = 6
    retrieval_candidates: int = 24
    min_relevance_score: float = 0.25
    extractive_min_score: float = 0.4  # offline answerer confidence floor, calibrated by scripts/evaluate.py --sweep
    max_query_rewrites: int = 1
    history_turns: int = 4

    # --- web search ---------------------------------------------------------
    web_search_provider: Literal["tavily", "offline", "disabled"] = "offline"
    tavily_api_key: str | None = None
    web_max_results: int = 4

    # --- guardrails --------------------------------------------------------
    injection_threshold: float = 0.6
    injection_ml_only_threshold: float = 0.65  # ML-only evidence needs more confidence to block (see EVALUATION.md)
    max_query_chars: int = 2000
    redact_contact_pii_in_output: bool = False  # emails/phones; high-risk PII & secrets are always redacted
    min_grounding_score: float = 0.35
    # Reject LLM answers that refuse, cite figures absent from the sources, or score below
    # min_grounding_score, and use the extractive answer instead (see Generator.verify).
    verify_llm_answers: bool = True
    # Answer "biggest / total / average / how many" questions about spreadsheets by calculating over every row
    # (app/agent/calc.py), instead of quoting a sentence or trusting an LLM's arithmetic.
    table_calculations: bool = True

    # --- rate limiting -----------------------------------------------------
    rate_limit_per_minute: int = 30
    login_rate_limit_per_minute: int = 20  # per client IP
    login_rate_limit_per_account: int = 10  # per account, per 5 minutes (stuffing from many IPs)
    redis_url: str | None = None  # e.g. redis://redis:6379/0 -> limits shared by all replicas

    # --- observability -----------------------------------------------------
    langsmith_tracing: bool = False

    @model_validator(mode="after")
    def _derive_and_validate(self) -> Settings:
        if self.sqlite_path is None:
            self.sqlite_path = self.data_dir / "copilot.db"
        if self.upload_dir is None:
            self.upload_dir = self.data_dir / "uploads"
        if self.cookie_secure is None:
            self.cookie_secure = self.app_env == "production"
        if self.app_env == "production":
            if self.jwt_secret == DEV_JWT_SECRET or len(self.jwt_secret) < 32:
                raise ValueError("JWT_SECRET must be set to a random value of >= 32 chars in production")
            if self.seed_demo_users and self.demo_password == "demo1234":
                raise ValueError("Refusing to seed demo users with the default password in production")
        if self.llm_provider == "groq" and not self.groq_api_key:
            raise ValueError("LLM_PROVIDER=groq requires GROQ_API_KEY")
        if self.llm_provider == "openai" and not self.openai_api_key:
            raise ValueError("LLM_PROVIDER=openai requires OPENAI_API_KEY")
        if self.web_search_provider == "tavily" and not self.tavily_api_key:
            raise ValueError("WEB_SEARCH_PROVIDER=tavily requires TAVILY_API_KEY")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
