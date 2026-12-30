"""Live web search with an egress data-loss-prevention (DLP) gate.

Before any query leaves the network it is:

* redacted of PII and secrets, and
* refused outright if it contains a registered restricted term (e.g. an M&A
  codename) – leaking a codename to a search engine is itself a leak.

Providers: Tavily (``WEB_SEARCH_PROVIDER=tavily``) or an *offline snapshot* – a
small curated JSON corpus searched lexically – so routing to the web can be
demonstrated and tested without network access. Web results are untrusted: the
agent scans them for indirect prompt injection like any other context.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.guardrails import pii
from app.text import term_coverage

logger = logging.getLogger(__name__)
SNAPSHOT_PATH = Path(__file__).parent / "web_snapshot.json"


@dataclass
class WebResult:
    title: str
    url: str
    content: str
    score: float


@dataclass
class EgressDecision:
    allowed: bool
    query: str
    reasons: list[str]


def egress_check(query: str, restricted_terms: list[dict]) -> EgressDecision:
    reasons: list[str] = []
    lowered = query.lower()
    for term in restricted_terms:
        if re.search(rf"(?<!\w){re.escape(term['term'].lower())}(?!\w)", lowered):
            return EgressDecision(False, "", [f"restricted_term:{term['department']}"])
    redacted, findings = pii.redact(query, include_low_risk=True)
    if findings:
        reasons.append("pii_redacted:" + ",".join(sorted({f.kind for f in findings})))
        redacted = re.sub(r"\[REDACTED:[A-Z_]+\]", "", redacted)
    return EgressDecision(True, re.sub(r"\s+", " ", redacted).strip(), reasons)


class OfflineWebSearch:
    name = "offline-snapshot"

    def __init__(self, path: Path = SNAPSHOT_PATH):
        self.docs = json.loads(path.read_text()) if path.exists() else []

    def search(self, query: str, max_results: int = 4) -> list[WebResult]:
        scored = []
        for d in self.docs:
            s = term_coverage(query, f"{d['title']} {d['content']}")
            if s >= 0.34:
                scored.append(WebResult(d["title"], d["url"], d["content"], s))
        return sorted(scored, key=lambda r: r.score, reverse=True)[:max_results]


class TavilySearch:
    name = "tavily"

    def __init__(self, api_key: str, timeout: float = 15.0):
        self.api_key = api_key
        self.timeout = timeout

    def search(self, query: str, max_results: int = 4) -> list[WebResult]:
        resp = httpx.post(
            "https://api.tavily.com/search",
            json={"api_key": self.api_key, "query": query, "max_results": max_results, "search_depth": "basic"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return [
            WebResult(r.get("title", ""), r.get("url", ""), (r.get("content") or "")[:2000], float(r.get("score", 0)))
            for r in resp.json().get("results", [])
        ]


class DisabledWebSearch:
    name = "disabled"

    def search(self, query: str, max_results: int = 4) -> list[WebResult]:
        return []


def build_web_search(provider: str, api_key: str | None):
    if provider == "tavily" and api_key:
        return TavilySearch(api_key)
    if provider == "disabled":
        return DisabledWebSearch()
    return OfflineWebSearch()
