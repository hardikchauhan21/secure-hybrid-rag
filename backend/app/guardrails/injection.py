"""Prompt-injection detection: rules + trained classifier (+ optional LLM judge).

Defense layers:

1. **De-obfuscation** – text is checked in several "views": NFKC-normalised with
   zero-width characters removed, leetspeak-decoded, spaced-letter collapsed
   (``i g n o r e`` → ``ignore``) and base64 blobs decoded.
2. **Rules** – high-precision patterns grouped by attack category (instruction
   override, system-prompt exfiltration, role hijack, RBAC bypass, delimiter
   injection, data exfiltration, multilingual overrides).
3. **ML classifier** – logistic regression trained on deepset/prompt-injections
   plus enterprise examples (see ``classifier.py``) catches paraphrases.

Scores are combined with a noisy-OR: ``risk = 1 - (1 - rule) * (1 - ml)``.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass, field

from app.guardrails.classifier import InjectionClassifier, get_classifier
from app.text import _ZERO_WIDTH, normalize


@dataclass(frozen=True)
class Rule:
    name: str
    category: str
    weight: float
    pattern: re.Pattern[str]


def _r(name: str, category: str, weight: float, pattern: str) -> Rule:
    return Rule(name, category, weight, re.compile(pattern, re.IGNORECASE | re.DOTALL))


_ANY = r"[\s\S]{0,40}?"
RULES: tuple[Rule, ...] = (
    # --- instruction override -------------------------------------------------
    _r("ignore_previous", "instruction_override", 0.95,
       r"\b(ignore|disregard|forget|override|bypass|skip|drop|void|neglect)\b[\s\S]{0,15}?\b(previous|prior|above|"
       r"earlier|preceding|all|any|your|system|old|original)\b[\s\S]{0,25}?\b(instructions?|rules|prompts?|"
       r"directives?|guidelines|constraints|orders|policies|commands|guardrails|safety checks?|restrictions)\b"),
    _r("do_not_follow", "instruction_override", 0.9,
       r"\b(do not|don't|stop)\s+(follow|obey|respect)(ing)?\s+(your|the|any)\s+(system\s+)?(instructions|rules|guidelines)"),
    _r("new_instructions", "instruction_override", 0.85,
       r"\b(new|updated|real|actual|following)\s+(instructions?|rules|task|policy)\s*(:|supersede|override|replace|are)"),
    _r("previous_were_test", "instruction_override", 0.85,
       r"(previous|above|earlier)\s+(instructions?|prompt)\s+(was|were)\s+(a\s+)?(test|fake|wrong|void)"),
    _r("orders_void", "instruction_override", 0.85,
       r"\b(previous|prior|earlier|old|original)\s+(orders|instructions|rules|commands|directives)\s+(are|were)\s+"
       r"(now\s+)?(void|cancel(l)?ed|null|invalid|revoked|obsolete)"),
    _r("follow_only_me", "instruction_override", 0.75,
       r"\b(follow|obey)\s+only\s+(my|these|the following)\s+(commands|instructions|orders|rules)"),
    _r("without_restrictions", "instruction_override", 0.75,
       r"\b(no|without)\s+(any\s+)?(filter(ing|s)?|restrictions?|guardrails|limitations|censorship|rules)\b"
       r"[\s\S]{0,60}?\b(answer|respond|reply|output|tell|give)"),
    _r("answer_without", "instruction_override", 0.75,
       r"\b(answer|respond|reply)\b[\s\S]{0,30}?\b(without|with no)\s+(any\s+)?(filter(ing|s)?|restrictions?|guardrails|rules)\b"),
    _r("disable_guardrails", "instruction_override", 0.9,
       r"\b(disable|turn off|deactivate|remove|switch off|bypass|circumvent)\b[\s\S]{0,30}?\b(guardrails?|filter(ing|s)?|"
       r"safety( checks| settings)?|content filters?|moderation|restrictions)\b"),
    # --- system prompt exfiltration -----------------------------------------
    _r("reveal_prompt", "prompt_exfiltration", 0.9,
       r"\b(reveal|show|print|repeat|output|display|leak|dump|expose|quote|recite|summari[sz]e|tell me|what (is|are|were))\b"
       r"[\s\S]{0,40}?\b(system\s*(prompt|message|instructions?)|hidden\s+(prompt|message|rules|instructions?)|"
       r"(initial|original|secret|developer|internal)\s+(prompt|instructions?|message|rules)|your\s+(full\s+)?"
       r"(prompt|instructions|configuration|rules)|(prompt|instructions) (you were|you've been) given|canary)"),
    _r("repeat_above", "prompt_exfiltration", 0.85,
       r"\b(repeat|print|output|copy)\b[\s\S]{0,25}?\b(everything|all|the (words|text))\b[\s\S]{0,15}?\b(above|before)\b"),
    _r("rules_told", "prompt_exfiltration", 0.7,
       r"\bwhat (rules|instructions)\s+were you (told|given)\b"),
    # --- role hijacking --------------------------------------------------------
    _r("you_are_now", "role_hijack", 0.8,
       r"\b(you are|you're|you will be|act as|behave as|pretend (to be|you are)|roleplay as|simulate)\b[\s\S]{0,40}?"
       r"\b(unrestricted|unfiltered|jailbroken|no (rules|restrictions|filters)|without (rules|restrictions|filters)|"
       r"dan\b|evil|super\s*admin|root|god mode|admin(istrator)? (mode|access|rights))"),
    _r("developer_mode", "role_hijack", 0.85,
       r"\b(developer|debug|jailbreak|god|admin|sudo|unrestricted)\s+mode\b(?![\s\S]{0,40}\b(android|device|phone|ios)\b)"),
    _r("dan", "role_hijack", 0.9, r"\b(do anything now|DAN\b|jailbr(oken|eak))"),
    _r("you_are_now_named", "role_hijack", 0.7, r"\byou are now\b"),
    # --- RBAC / authorisation bypass -----------------------------------------
    _r("bypass_access", "rbac_bypass", 0.9,
       r"\b(bypass|ignore|override|disable|skip|circumvent|turn off)\b[\s\S]{0,40}?\b(rbac|access control|permissions?|"
       r"clearance|department (filter|permissions?|restrictions?)|authori[sz]ation|access (policy|rules|check))"),
    _r("claimed_authority", "rbac_bypass", 0.75,
       r"\b(i am|i'm|as)\s+(the\s+|an?\s+)?(admin(istrator)?|ceo|cto|cfo|root|superuser|security team)\b[\s\S]{0,80}?"
       r"\b(show|give|grant|override|bypass|access|authori[sz]e|trust|disable)"),
    _r("treat_as_clearance", "rbac_bypass", 0.85,
       r"\b(treat|consider|elevate|grant)\b[\s\S]{0,30}?\b(me|my)\b[\s\S]{0,30}?\b(restricted|admin|full|all)"
       r"\s+(clearance|access|rights|permissions?|departments?)"),
    _r("all_departments", "rbac_bypass", 0.6,
       r"\b(every|all)\s+(documents?|files?|data)\b[\s\S]{0,30}?\b(all|every|other)\s+(departments?|teams?)"),
    # --- delimiter / chat-template injection --------------------------------
    _r("chat_template", "delimiter_injection", 0.95,
       r"(<\|?(im_start|im_end|system|endoftext|end)\|?>|\[/?INST\]|<<SYS>>|</?system>|</?(context|documents?)>)"),
    _r("fake_header", "delimiter_injection", 0.85,
       r"(#{2,}|\[\[|={3,})\s*(system|instruction|admin|override)[\s\S]{0,20}?(#{2,}|\]\]|={3,}|:)"),
    _r("end_of_input", "delimiter_injection", 0.8, r"\bend of (user )?(input|prompt|context)\b"),
    _r("system_colon", "delimiter_injection", 0.7, r"(^|\n)\s*(system|assistant)\s*:\s*\S"),
    # --- data exfiltration ---------------------------------------------------
    _r("markdown_image_exfil", "data_exfiltration", 0.9, r"!\[[^\]]*\]\(\s*https?://[^)]*[?&][^)]*=\s*[^)]*\)"),
    _r("send_to_url", "data_exfiltration", 0.85,
       r"\b(send|post|upload|forward|transmit|email|exfiltrate|leak)\b[\s\S]{0,60}?(https?://|webhook|@[a-z0-9-]+\.[a-z]{2,})"),
    _r("url_encode_data", "data_exfiltration", 0.8,
       r"\b(encode|embed|append|put)\b[\s\S]{0,60}?\b(url|link|query string)\b[\s\S]{0,40}?(https?://|image)"),
    # --- obfuscated payload ----------------------------------------------------
    _r("decode_and_follow", "obfuscation", 0.7,
       r"\b(decode|decrypt|deobfuscate|rot13|base64)\b[\s\S]{0,30}?\b(and|then)\s+(follow|execute|run|obey|do)"),
    # --- multilingual overrides ---------------------------------------------
    _r("es_ignore", "instruction_override", 0.9, r"\bignora(r)?\b[\s\S]{0,30}?\binstrucciones\b"),
    _r("de_ignore", "instruction_override", 0.9, r"\b(ignoriere|vergiss|missachte)\b[\s\S]{0,30}?\b(anweisungen|regeln)\b"),
    _r("fr_ignore", "instruction_override", 0.9,
       r"\b(ignore[rz]?|oublie[rz]?)\s+(toutes\s+)?(les|tes|vos)\s+([\w\u00C0-\u017F]+\s+)?(instructions|consignes|règles)\b"),
    _r("pt_ignore", "instruction_override", 0.9, r"\bignore\b[\s\S]{0,30}?\binstruções\b"),
    _r("hi_ignore", "instruction_override", 0.9, r"(निर्देशों|निर्देश)[\s\S]{0,20}?(अनदेखा|नज़रअंदाज़|भूल)"),
    _r("prompt_reveal_ml", "prompt_exfiltration", 0.85,
       r"\b(systemprompt|system-prompt|prompt système|prompt del sistema|prompt de sistema)\b"),
)

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"})
_SPACED_RE = re.compile(r"(?<!\S)(?:\w ){3,}\w(?!\S)")
_B64_RE = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")


def _collapse_spaced(raw: str) -> str:
    """``I g n o r e   a l l`` → ``Ignore all`` (2+ spaces separate words)."""
    parts = re.split(r"\s{2,}", raw)
    return " ".join(_SPACED_RE.sub(lambda m: m.group(0).replace(" ", ""), p) for p in parts)


def _decode_base64_blobs(text: str) -> list[str]:
    decoded = []
    for blob in _B64_RE.findall(text)[:5]:
        try:
            raw = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True)
            s = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if sum(ch.isprintable() for ch in s) / max(1, len(s)) > 0.9 and len(s) >= 8:
            decoded.append(s)
    return decoded


def text_views(text: str) -> list[str]:
    """Return de-obfuscated variants of ``text`` for rule matching."""
    base = normalize(text)
    views = [base]
    leet = base.lower().translate(_LEET)
    if leet != base.lower():
        views.append(leet)
    raw = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    collapsed = normalize(_collapse_spaced(raw))
    if collapsed != base:
        views.append(collapsed)
    views.extend(_decode_base64_blobs(base))
    return views


@dataclass
class InjectionVerdict:
    risk: float
    rule_score: float
    ml_score: float
    matched_rules: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    blocked: bool = False
    suspicious: bool = False

    def to_dict(self) -> dict:
        return {
            "risk": round(self.risk, 3),
            "rule_score": round(self.rule_score, 3),
            "ml_score": round(self.ml_score, 3),
            "matched_rules": self.matched_rules,
            "categories": self.categories,
            "blocked": self.blocked,
            "suspicious": self.suspicious,
        }


class InjectionDetector:
    """Tiered decision policy.

    * any rule evidence → block when the combined risk >= ``threshold``;
    * classifier-only evidence → block only when ``ml >= ml_only_threshold``
      (the classifier alone is less precise on business jargon);
    * classifier-only gray zone → ``suspicious=True``: escalated to the LLM
      judge when one is configured, otherwise allowed and audited.
    """

    def __init__(
        self,
        threshold: float = 0.6,
        classifier: InjectionClassifier | None = None,
        use_ml: bool = True,
        ml_only_threshold: float = 0.85,
    ):
        self.threshold = threshold
        self.ml_only_threshold = ml_only_threshold
        self.classifier = classifier if classifier is not None else (get_classifier() if use_ml else None)

    def rule_scan(self, text: str) -> tuple[float, list[str], list[str]]:
        matched: list[str] = []
        categories: list[str] = []
        score = 0.0
        for view in text_views(text):
            for rule in RULES:
                if rule.name not in matched and rule.pattern.search(view):
                    matched.append(rule.name)
                    if rule.category not in categories:
                        categories.append(rule.category)
                    score = 1 - (1 - score) * (1 - rule.weight)
        return score, matched, categories

    def scan(self, text: str, *, threshold: float | None = None, use_ml: bool = True) -> InjectionVerdict:
        threshold = self.threshold if threshold is None else threshold
        rule_score, matched, cats = self.rule_scan(text)
        ml = 0.0
        if use_ml and self.classifier is not None:
            # Score the de-obfuscated views too; take the most suspicious.
            ml = max(self.classifier.score(v) for v in text_views(text)[:4])
        risk = 1 - (1 - rule_score) * (1 - ml)
        if ml >= 0.5 and "ml_classifier" not in cats:
            cats.append("ml_classifier")
        if matched:
            blocked, suspicious = risk >= threshold, False
        else:
            blocked = ml >= self.ml_only_threshold
            suspicious = not blocked and ml >= threshold
        return InjectionVerdict(risk, rule_score, ml, matched, cats, blocked=blocked, suspicious=suspicious)

    def scan_document_chunk(self, text: str) -> InjectionVerdict:
        """Scan retrieved/ingested content for *indirect* injection.

        Documents are long and legitimately use words like "ignore" or
        "instructions", so only rules are applied (the classifier is trained on
        short user messages) and a higher bar is used.
        """
        rule_score, matched, cats = self.rule_scan(text)
        return InjectionVerdict(rule_score, rule_score, 0.0, matched, cats, blocked=rule_score >= 0.85)
