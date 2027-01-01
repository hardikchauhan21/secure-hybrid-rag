"""Application settings, loaded from environment variables (and an optional .env file).

Every setting has a safe default for local development. Production deployments
(``APP_ENV=production``) refuse to start with insecure defaults such as the
development JWT secret or seeded demo users.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.security.rbac import DEPARTMENTS

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEV_JWT_SECRET = "dev-only-insecure-secret-change-me-0123456789"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class GroupGrant(BaseModel):
    """What membership of one identity-provider group grants. A user's grants are merged: departments are
    added up, and the highest role and clearance win."""

    model_config = ConfigDict(extra="forbid")

    departments: list[str] = Field(default_factory=list)
    role: Literal["employee", "manager", "dpo", "admin"] | None = None
    clearance: Literal["public", "internal", "confidential", "restricted"] | None = None

    @field_validator("departments")
    @classmethod
    def _known_departments(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(DEPARTMENTS))
        if unknown:
            raise ValueError(f"unknown departments {unknown}; known: {list(DEPARTMENTS)}")
        return value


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
    # postgresql://user:password@host:5432/db : several API servers share one database (docs/DEPLOYMENT.md);
    # takes the place of sqlite_path. Needs `pip install "psycopg[binary]"`.
    database_url: str | None = None
    database_pool_size: int = Field(10, ge=1, le=200)  # connections per API process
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
    # "admins_only" keeps a break-glass admin login when single sign-on is the normal way in.
    password_login: Literal["enabled", "admins_only", "disabled"] = "enabled"

    # --- single sign-on (OpenID Connect) --------------------------------------
    # Off unless OIDC_ISSUER is set. See docs/SSO.md for Keycloak, Okta, Entra ID and Google.
    oidc_issuer: str | None = None  # exactly as in the ID tokens' "iss", e.g. https://idp.example.com/realms/helix
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None  # unset = public client (PKCE only)
    oidc_redirect_uri: str | None = None  # https://copilot.example.com/api/auth/oidc/callback, registered at the IdP
    oidc_discovery_url: str | None = None  # defaults to <issuer>/.well-known/openid-configuration
    oidc_provider_name: str = "SSO"  # sign-in button: "Sign in with <name>"
    oidc_scopes: str = "openid email profile"
    oidc_groups_claim: str = "groups"  # claim name or dotted path, e.g. realm_access.roles
    # JSON: IdP group -> grant. A user in no mapped group can't sign in (fail closed). Example:
    # {"finance": {"departments": ["finance"]}, "managers": {"role": "manager"},
    #  "clearance-confidential": {"clearance": "confidential"}}
    oidc_group_mapping: dict[str, GroupGrant] = Field(default_factory=dict)
    oidc_default_clearance: Literal["public", "internal", "confidential", "restricted"] = "internal"
    # Accounts are keyed by (issuer, subject), never by email. Linking an IdP account to an existing local
    # account with the same email is opt-in, and needs email_verified=true.
    oidc_link_by_email: bool = False
    oidc_require_verified_email: bool = True  # Entra ID sends no email_verified: see docs/SSO.md
    oidc_allowed_email_domains: list[str] = Field(default_factory=list)  # JSON list; empty = any
    oidc_post_login_redirect: str = "/"
    oidc_post_logout_redirect_uri: str | None = None  # defaults to the origin of oidc_redirect_uri
    oidc_allow_http: bool = False  # development only: an IdP or redirect URI without TLS
    # --- single sign-on (SAML 2.0), instead of OpenID Connect: one IdP at a time. docs/SSO.md#saml ---------
    # Groups map through OIDC_GROUP_MAPPING, as for OpenID Connect; email domains, linking and SCIM work the same.
    saml_idp_entity_id: str | None = None  # the IdP's entityID (the assertions' Issuer); set = SAML on
    # its metadata URL (https): SSO URL and signing certificates are read from it, and a rotated key is picked up
    saml_idp_metadata_url: str | None = None
    saml_idp_sso_url: str | None = None  # or explicitly: its SingleSignOnService URL (HTTP-Redirect binding)
    saml_idp_certificate: str | None = None  # and its PEM signing certificate(s): pinned, metadata ignored
    saml_sp_entity_id: str | None = None  # ours, e.g. https://copilot.example.com/api/auth/saml/metadata
    saml_acs_url: str | None = None  # https://copilot.example.com/api/auth/saml/acs, registered at the IdP
    # Single logout (HTTP-Redirect): the IdP's SingleLogoutService URL (else from its metadata), and ours
    # (default: the ACS URL ending in /slo instead of /acs). No IdP URL = signing out ends the copilot session only.
    saml_idp_slo_url: str | None = None
    saml_slo_url: str | None = None
    # Our key pair (PEM): set both to sign AuthnRequests and logout messages, and to accept encrypted assertions.
    # The certificate is published in /api/auth/saml/metadata for the IdP's signing and encryption settings.
    saml_sp_private_key: str | None = None
    saml_sp_certificate: str | None = None
    saml_require_encrypted_assertions: bool = False  # refuse an assertion the IdP didn't encrypt
    saml_groups_attribute: str = "groups"
    saml_group_basename: bool = True  # "/finance" or "cn=finance" style paths: use the last part ("finance")
    saml_email_attribute: str = "email"
    saml_name_attribute: str = "displayName"
    saml_first_name_attribute: str = "firstName"
    saml_last_name_attribute: str = "lastName"
    # SAML has no email_verified claim: true = trust the IdP for the address it asserts (needed to link accounts)
    saml_email_verified: bool = True
    # SCIM 2.0 provisioning (docs/SSO.md#scim): the IdP creates, updates and deactivates accounts at /scim/v2.
    # Unset = off. A long random secret, given to the IdP as its bearer token.
    scim_token: str | None = Field(None, min_length=32)
    # SCIM Groups set access: membership maps through OIDC_GROUP_MAPPING at once, not at the next sign-in
    scim_group_access: bool = False
    scim_manage_admins: bool = False  # may SCIM link (and so deactivate) an existing admin account?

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
    # Strict answers (offline answerer): among thousands of on-topic documents some sentence always resembles the
    # question. A sentence is then served only if it holds the question's distinctive words (weighted by how rare
    # each word is in what the asker can read) or is semantically very close. "auto": on once the asker can read
    # at least STRICT_ANSWERS_MIN_CHUNKS chunks; a small corpus keeps paraphrase answers.
    strict_answers: Literal["auto", "on", "off"] = "auto"
    strict_answers_min_chunks: int = Field(default=1000, ge=1)
    strict_answers_min_coverage: float = Field(default=0.6, ge=0, le=1)
    strict_answers_min_similarity: float = Field(default=0.8, ge=0, le=1)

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
    # With an LLM configured, it judges disagreements between cited documents that the rules can't decide
    # (reworded, no figures). One short call per undecided same-topic pair, at most 4 per answer.
    conflict_judge: bool = True
    # Sources older than this (by the date on the document, else the upload date) are flagged as possibly out of
    # date in answers; 0 turns the age check off. A review date set on a document always applies.
    document_stale_days: int = Field(365, ge=0, le=3650)
    # Temporary access: people ask for a department they can't read; a manager of it (or an admin) approves for
    # a limited time. Restricted data is never opened this way.
    access_requests: bool = True
    access_grant_default_days: int = Field(7, ge=1, le=365)
    access_grant_max_days: int = Field(30, ge=1, le=365)
    # --- data retention (defaults; admins change them on the Privacy page). 0 keeps forever. ---------------
    retention_chat_days: int = Field(365, ge=0, le=36500)            # conversations inactive this long
    retention_access_request_days: int = Field(730, ge=0, le=36500)  # closed access requests
    retention_audit_days: int = Field(0, ge=0, le=36500)             # audit log (pruned from its start)
    retention_document_days: int = Field(0, ge=0, le=36500)          # documents not re-uploaded this long
    retention_superseded_days: int = Field(0, ge=0, le=36500)        # old versions, counted from replacement
    retention_scheduler: bool = True  # apply the policy once a day in the background
    # Separation of duties: only the data protection officer (role "dpo") may change retention, place holds,
    # export or erase other people's data; admins lose manage_privacy.
    privacy_officer_only: bool = False
    # Answer cache (docs/ANSWER_CACHE.md): repeated and reworded first questions reuse a checked answer computed
    # for the same readable scope; invalidated by document changes. "user" keeps entries per person.
    answer_cache: bool = True
    answer_cache_ttl_hours: float = Field(default=24, gt=0, le=24 * 90)
    answer_cache_min_similarity: float = Field(default=0.8, ge=0.5, le=1.0)
    answer_cache_sharing: Literal["scope", "user"] = "scope"
    answer_cache_max_entries: int = Field(default=20000, ge=100)
    # With an LLM: answer a follow-up that was rewritten into a standalone question from that question alone (not
    # the conversation), so its answer can be stored and reused. Follow-ups left unchanged keep the conversation.
    answer_cache_llm_followups: bool = False
    # Questions in other languages (docs/MULTILINGUAL.md): translated to English locally (OPUS-MT on ONNX Runtime,
    # downloaded from Hugging Face on first use), answered by the English pipeline, the answer translated back
    # only where the English→X model is reliable.
    translation: bool = True
    # "hi,es", "hi es" or a JSON list
    translation_languages: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["hi", "es"])
    answer_translation_languages: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["es"])  # not en→hi
    translation_beams: int = Field(4, ge=1, le=8)
    translation_offline: bool = False  # only use models already downloaded (HF_HOME); never fetch
    # "local": OPUS-MT translates questions. "llm": the configured LLM does, with glossary terms in its prompt (the
    # question goes to that LLM anyway to be answered); the local model is the fallback.
    translation_engine: Literal["local", "llm"] = "local"
    translation_glossary: bool = True  # app/glossaries/{lang}.json: terms added to the English query
    translation_glossary_file: Path | None = None  # a company's own terms: {"hi": {"शब्द|शब्दों": "term"}}
    # --- document sync (folders, Git repositories, S3 buckets) ------------------------------------
    sync_scheduler: bool = True  # run sources with an interval in the background
    # folder sources must be inside one of these (default: <DATA_DIR>/sync); JSON list in the environment
    sync_roots: list[Path] = Field(default_factory=list)
    sync_git_allow_file_urls: bool = False  # file:// repositories (tests, local demos); https otherwise
    sync_max_files: int = Field(5000, ge=1, le=200_000)
    # a run that would delete more than this share of a source's documents waits for "force"
    sync_max_delete_fraction: float = Field(0.5, ge=0.0, le=1.0)
    # --- analytics: two unanswered questions are on the same topic at this embedding similarity -------
    knowledge_gap_similarity: float = Field(0.75, ge=0.3, le=1.0)

    # --- rate limiting -----------------------------------------------------
    rate_limit_per_minute: int = 30
    login_rate_limit_per_minute: int = 20  # per client IP
    login_rate_limit_per_account: int = 10  # per account, per 5 minutes (stuffing from many IPs)
    # SSO callbacks per client IP and minute. Generous: a whole office often signs in from one NAT address,
    # and passwords are guessed at the IdP, not here. It only caps how hard one client can make us call the IdP.
    sso_rate_limit_per_minute: int = 300
    redis_url: str | None = None  # e.g. redis://redis:6379/0 -> limits shared by all replicas

    # --- audit anchors: the chain head written to an S3 bucket with Object Lock (write once) ------------
    audit_anchor_bucket: str | None = None  # the bucket must have Object Lock enabled
    audit_anchor_prefix: str = "audit-anchors/"
    audit_anchor_endpoint_url: str | None = None  # MinIO and other S3-compatible stores
    audit_anchor_region: str | None = None
    audit_anchor_interval_minutes: int = Field(60, ge=1, le=7 * 24 * 60)
    audit_anchor_retention_days: int = Field(2555, ge=1, le=36500)  # 7 years
    audit_anchor_mode: Literal["COMPLIANCE", "GOVERNANCE"] = "COMPLIANCE"

    # --- observability -----------------------------------------------------
    langsmith_tracing: bool = False

    @field_validator("translation_languages", "answer_translation_languages", mode="before")
    @classmethod
    def _language_list(cls, v):
        if isinstance(v, str):
            v = json.loads(v) if v.strip().startswith("[") else v.replace(",", " ").split()
        langs = [str(x).strip().lower() for x in v]
        bad = [x for x in langs if not x.isalpha() or not 2 <= len(x) <= 3]
        if bad:
            raise ValueError(f"not language codes: {bad}")
        return langs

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
        self._validate_sso()
        if self.llm_provider == "groq" and not self.groq_api_key:
            raise ValueError("LLM_PROVIDER=groq requires GROQ_API_KEY")
        if self.llm_provider == "openai" and not self.openai_api_key:
            raise ValueError("LLM_PROVIDER=openai requires OPENAI_API_KEY")
        if self.web_search_provider == "tavily" and not self.tavily_api_key:
            raise ValueError("WEB_SEARCH_PROVIDER=tavily requires TAVILY_API_KEY")
        return self

    @property
    def sso_enabled(self) -> bool:
        return bool(self.oidc_issuer or self.saml_idp_entity_id)

    @property
    def saml_enabled(self) -> bool:
        return bool(self.saml_idp_entity_id)

    def _validate_saml(self) -> None:
        if self.oidc_issuer:
            raise ValueError("Single sign-on uses one IdP: set OIDC_ISSUER or SAML_IDP_ENTITY_ID, not both")
        missing = [n for n in ("saml_sp_entity_id", "saml_acs_url") if not getattr(self, n)]
        if not self.saml_idp_metadata_url:
            missing += [n for n in ("saml_idp_sso_url", "saml_idp_certificate") if not getattr(self, n)]
        if missing:
            raise ValueError("SAML_IDP_ENTITY_ID needs " + ", ".join(m.upper() for m in missing)
                             + ("" if self.saml_idp_metadata_url else " (or SAML_IDP_METADATA_URL)"))
        if not self.oidc_group_mapping:
            raise ValueError("OIDC_GROUP_MAPPING is empty (SAML uses it too): map at least one IdP group")
        from app.security.saml import load_certificates

        if self.saml_idp_certificate:
            try:
                load_certificates(self.saml_idp_certificate)
            except ValueError as exc:
                raise ValueError(f"SAML_IDP_CERTIFICATE is not a PEM certificate: {exc}") from exc
        if bool(self.saml_sp_private_key) != bool(self.saml_sp_certificate):
            raise ValueError("SAML_SP_PRIVATE_KEY and SAML_SP_CERTIFICATE go together")
        if self.saml_require_encrypted_assertions and not self.saml_sp_private_key:
            raise ValueError("SAML_REQUIRE_ENCRYPTED_ASSERTIONS needs SAML_SP_PRIVATE_KEY and SAML_SP_CERTIFICATE")
        if self.saml_sp_private_key:
            from app.security.saml import load_sp_key

            load_sp_key(self.saml_sp_private_key, self.saml_sp_certificate or "")  # raises ValueError
        for url in filter(None, (self.saml_idp_sso_url, self.saml_acs_url, self.saml_idp_metadata_url,
                                 self.saml_idp_slo_url, self.saml_slo_url)):
            parsed = urlparse(url or "")
            if parsed.scheme not in ("https", "http") or not parsed.hostname:
                raise ValueError(f"not an absolute URL: {url}")
            if parsed.scheme == "http" and not (self.oidc_allow_http or parsed.hostname in _LOCAL_HOSTS):
                raise ValueError(f"{url} must use https (OIDC_ALLOW_HTTP=true for development)")

    def _validate_sso(self) -> None:
        if self.scim_group_access and not (self.scim_token and self.oidc_group_mapping):
            raise ValueError("SCIM_GROUP_ACCESS needs SCIM_TOKEN and OIDC_GROUP_MAPPING")
        if self.saml_idp_entity_id:
            self._validate_saml()
            return
        if not self.oidc_issuer:
            if self.password_login != "enabled":
                raise ValueError("PASSWORD_LOGIN=disabled/admins_only needs single sign-on (OIDC_ISSUER or "
                                 "SAML_IDP_ENTITY_ID)")
            return
        if not self.oidc_client_id or not self.oidc_redirect_uri:
            raise ValueError("OIDC_ISSUER needs OIDC_CLIENT_ID and OIDC_REDIRECT_URI")
        if not self.oidc_group_mapping:
            raise ValueError("OIDC_GROUP_MAPPING is empty: map at least one IdP group, or nobody can sign in")
        if "openid" not in self.oidc_scopes.split():
            raise ValueError("OIDC_SCOPES must include 'openid'")
        if self.app_env == "production" and self.oidc_allow_http:
            raise ValueError("OIDC_ALLOW_HTTP is for development only")
        urls = [self.oidc_issuer, self.oidc_redirect_uri, self.oidc_discovery_url, self.oidc_post_logout_redirect_uri]
        for url in filter(None, urls):
            parsed = urlparse(url)
            if parsed.scheme not in ("https", "http") or not parsed.hostname:
                raise ValueError(f"not an absolute URL: {url}")
            if parsed.scheme == "http" and not (self.oidc_allow_http or parsed.hostname in _LOCAL_HOSTS):
                raise ValueError(f"{url} must use https (OIDC_ALLOW_HTTP=true for development)")
        redirect = self.oidc_post_login_redirect
        if not redirect.startswith("/") or redirect.startswith("//") or "\\" in redirect:
            raise ValueError("OIDC_POST_LOGIN_REDIRECT must be a path on this site, e.g. /")


@lru_cache
def get_settings() -> Settings:
    return Settings()
