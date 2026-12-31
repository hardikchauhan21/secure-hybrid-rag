"""Request/response models (the public API contract, see /docs)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)
    # "cookie": browser session in an httpOnly cookie (token never exposed to JavaScript) + CSRF token.
    # "bearer": token in the response body, for API clients and scripts.
    session: Literal["bearer", "cookie"] = "bearer"


class UserOut(BaseModel):
    user_id: str
    email: str
    name: str
    role: str
    departments: list[str]
    clearance: str
    permissions: list[str]
    grants: list[dict] = []  # active temporary grants: {department, classification}


class LoginResponse(BaseModel):
    access_token: str | None = None  # omitted in cookie mode
    token_type: str = "bearer"
    csrf_token: str | None = None  # cookie mode: send as X-CSRF-Token on POST/DELETE
    expires_in: int
    user: UserOut


class LogoutResponse(BaseModel):
    # After single sign-on: open this URL to end the session at the identity provider too.
    logout_url: str | None = None


class SessionResponse(BaseModel):
    authenticated: bool
    user: UserOut | None = None
    csrf_token: str | None = None


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    conversation_id: str | None = Field(default=None, max_length=64)
    allow_web: bool = True

    @field_validator("question")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("question must not be blank")
        return v


class Citation(BaseModel):
    n: int
    id: str
    doc_id: str | None = None
    title: str | None = None
    filename: str | None = None
    department: str | None = None
    classification: str | None = None
    page: int | None = None
    sheet: str | None = None
    section: str | None = None
    url: str | None = None
    source_type: str
    snippet: str
    score: float
    via_grant: bool | None = None  # readable only through a temporary access grant
    version: int | None = None
    updated_at: float | None = None  # when this version was uploaded
    effective_date: str | None = None
    stale: str | None = None  # why the source may be out of date


class ChatResponse(BaseModel):
    conversation_id: str
    message_id: str
    answer: str
    citations: list[Citation]
    route: str | None
    route_reason: str | None = None
    blocked: bool
    block_reason: str | None = None
    generation_mode: str | None = None
    grounding: float | None = None
    events: list[dict]
    trace: list[dict]
    input_verdict: dict | None = None
    latency_ms: float
    language: str | None = None     # set when the question was not in English
    question_en: str | None = None  # the English question the pipeline answered
    answer_en: str | None = None    # the verified English answer, when the answer was translated
    cache: dict | None = None  # {"status": "hit" | "stored" | "miss" | "skipped", "match": "exact" | "reworded", ...}


FeedbackReason = Literal["wrong", "incomplete", "not_found", "outdated", "sources", "other"]
RootCause = Literal["retrieval_miss", "answer_error", "access", "content_gap", "outdated_document", "guardrail",
                    "not_a_problem", "other"]


class FeedbackRequest(BaseModel):
    message_id: str = Field(max_length=64)
    rating: Literal[-1, 1]
    reason: FeedbackReason | None = None  # what went wrong, for 👎
    comment: str | None = Field(default=None, max_length=2000)


class FeedbackReview(BaseModel):
    """A reviewer's update; only the fields sent are changed (send null to clear one)."""

    model_config = ConfigDict(extra="forbid")
    status: Literal["open", "resolved", "dismissed"] | None = None
    root_cause: RootCause | None = None
    review_note: str | None = Field(default=None, max_length=2000)
    # what a correct answer contains: {"expect": "answer" | "not_found", "keywords": [...], "source": "file"}
    expected: dict | None = None
    add_to_eval: bool | None = None


class DocumentOut(BaseModel):
    id: str
    title: str
    filename: str
    department: str
    classification: str
    num_chunks: int
    parser: str
    size_bytes: int
    created_at: float
    uploaded_by: str | None = None
    can_delete: bool = False
    can_manage: bool = False  # upload a new version, restore one, set dates
    version: int = 1
    versions: int = 1
    effective_date: str | None = None
    review_by: str | None = None
    stale: str | None = None  # why it may be out of date
    synced_from: dict | None = None  # {"source", "source_id", "path"}: its content comes from a sync source
    suggested_replaces: dict | None = None  # {"id", "title", "version"}: it says it replaces this document
    doc_type: str | None = None  # for retention rules: policy, contract, financial, …


class IngestResponse(BaseModel):
    doc_id: str
    title: str
    department: str
    classification: str
    num_chunks: int
    parser: str
    flagged_chunks: int
    warnings: list[str]
    version: int = 1
    replaced: str | None = None
    changes: dict | None = None
    suggested_replaces: dict | None = None


class Supersede(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replaces: str = Field(..., min_length=1, max_length=64)


class DocumentDates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effective_date: str | None = Field(None, max_length=10)  # YYYY-MM-DD; null clears
    review_by: str | None = Field(None, max_length=10)
    doc_type: str | None = Field(None, max_length=20)


class RestrictedTermIn(BaseModel):
    term: str = Field(min_length=2, max_length=100)
    department: str
    classification: Literal["public", "internal", "confidential", "restricted"]
