"""PII and secret detection / redaction.

Detectors are regexes paired with *validators* (Luhn for card numbers, mod-97
for IBANs, Verhoeff for Aadhaar, range rules for SSNs) so that ordinary numbers
such as invoice IDs or revenue figures are not redacted.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass


def _luhn(number: str) -> bool:
    digits = [int(d) for d in re.sub(r"\D", "", number)]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _iban(value: str) -> bool:
    s = re.sub(r"\s", "", value).upper()
    if not 15 <= len(s) <= 34:
        return False
    rearranged = s[4:] + s[:4]
    try:
        return int("".join(str(int(ch, 36)) for ch in rearranged)) % 97 == 1
    except ValueError:
        return False


_VERHOEFF_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VERHOEFF_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def _verhoeff(number: str) -> bool:
    c = 0
    for i, d in enumerate(reversed(re.sub(r"\D", "", number))):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(d)]]
    return c == 0


def _ssn(value: str) -> bool:
    area, group, serial = value.split("-")
    return area not in {"000", "666"} and not area.startswith("9") and group != "00" and serial != "0000"


@dataclass(frozen=True)
class Detector:
    kind: str
    pattern: re.Pattern[str]
    category: str  # "pii" | "secret"
    high_risk: bool
    validator: Callable[[str], bool] | None = None


DETECTORS: tuple[Detector, ...] = (
    # --- secrets (always redacted) ---------------------------------------------
    Detector("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"),
             "secret", True),
    Detector("AWS_ACCESS_KEY", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "secret", True),
    Detector("GITHUB_TOKEN", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b"),
             "secret", True),
    Detector("OPENAI_KEY", re.compile(r"\bsk-(proj-)?[A-Za-z0-9_\-]{20,}\b"), "secret", True),
    Detector("GROQ_KEY", re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"), "secret", True),
    Detector("SLACK_TOKEN", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "secret", True),
    Detector("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "secret", True),
    Detector("PASSWORD_ASSIGNMENT",
             re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)\s*[:=]\s*['\"]?[^\s'\"]{6,}"),
             "secret", True),
    # --- high-risk PII (always redacted) ------------------------------------
    Detector("CREDIT_CARD", re.compile(r"\b(?:\d[ -]?){12,18}\d\b"), "pii", True, _luhn),
    Detector("US_SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "pii", True, _ssn),
    Detector("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b"), "pii", True, _iban),
    Detector("IN_AADHAAR", re.compile(r"\b[2-9]\d{3}\s?\d{4}\s?\d{4}\b"), "pii", True, _verhoeff),
    Detector("IN_PAN", re.compile(r"\b[A-Z]{3}[PCHFATBLJG][A-Z]\d{4}[A-Z]\b"), "pii", True),
    # --- contact PII (redacted for web egress; configurable on output) ------
    Detector("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "pii", False),
    Detector("PHONE", re.compile(r"(?<![\w-])(?:\+?\d{1,3}[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?![\w-])"),
             "pii", False),
)


@dataclass
class Finding:
    kind: str
    category: str
    high_risk: bool
    start: int
    end: int


def detect(text: str) -> list[Finding]:
    findings: list[Finding] = []
    taken: list[tuple[int, int]] = []
    for det in DETECTORS:
        for m in det.pattern.finditer(text):
            s, e = m.span()
            if any(s < te and e > ts for ts, te in taken):
                continue
            if det.validator and not det.validator(m.group(0)):
                continue
            findings.append(Finding(det.kind, det.category, det.high_risk, s, e))
            taken.append((s, e))
    return sorted(findings, key=lambda f: f.start)


def redact(text: str, *, include_low_risk: bool = True) -> tuple[str, list[Finding]]:
    """Replace findings with ``[REDACTED:<KIND>]``. Returns (text, applied findings)."""
    findings = [f for f in detect(text) if include_low_risk or f.high_risk]
    out = text
    for f in reversed(findings):
        out = out[: f.start] + f"[REDACTED:{f.kind}]" + out[f.end :]
    return out, findings
