"""Request/response models (the public API contract, see /docs)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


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


class FeedbackRequest(BaseModel):
    message_id: str = Field(max_length=64)
    rating: Literal[-1, 1]
    comment: str | None = Field(default=None, max_length=2000)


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
    can_delete: bool = False


class IngestResponse(BaseModel):
    doc_id: str
    title: str
    department: str
    classification: str
    num_chunks: int
    parser: str
    flagged_chunks: int
    warnings: list[str]


class RestrictedTermIn(BaseModel):
    term: str = Field(min_length=2, max_length=100)
    department: str
    classification: Literal["public", "internal", "confidential", "restricted"]
