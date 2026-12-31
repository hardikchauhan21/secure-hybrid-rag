"""When are two questions "the same question"? The safety core of the answer cache.

Embedding similarity alone is not enough: "Who approves discounts **above** 15 percent?" and "… **below** 15
percent?" score 0.98 with bge-small, higher than real paraphrases (0.74–0.96). So a reworded question only reuses
an answer when, after normalising wording, both questions ask about **the same things**:

* numbers, codes (Q3, L5, FY2027) and names must be identical;
* negations ("not", "never", "can't") must be identical;
* every other content word must be the same word or a listed synonym ("PTO" = "paid time off", "biggest" =
  "largest", "salary" = "pay"). Opposites (above/below, largest/smallest) are never synonyms;
* and the sentence embeddings must still agree (``min_similarity``).

Function words, word order, punctuation, case, word endings and polite filler ("can you tell me", "please") don't
matter. The rule is deliberately strict: a missed reuse costs one normal answer, a wrong reuse is a wrong answer.
"""

from __future__ import annotations

import re
import unicodedata

# phrases first (longest first), then single words → a canonical token
_PHRASES = {
    "paid time off": "pto", "vacation days": "pto", "vacation day": "pto", "holiday allowance": "pto",
    "pto days": "pto", "pto day": "pto",
    "time off": "pto", "annual leave": "pto", "new hires": "new employee", "new hire": "new employee",
    "new starters": "new employee", "new starter": "new employee", "carry over": "carryover",
    "roll over": "carryover", "rollover": "carryover", "carried over": "carryover", "rolled over": "carryover",
    "wi fi": "wifi", "per diem": "perdiem", "work from home": "remote", "working from home": "remote",
    "remote work": "remote", "remote working": "remote", "allowed to": "can", "permitted to": "can",
    "able to": "can", "how long do i have to": "deadline", "what is the deadline for": "deadline",
    "deadline for": "deadline", "take place": "held", "can not": "not", "cannot": "not",
}
_SYNONYMS = {
    "biggest": "largest", "largest": "largest", "maximum": "largest", "max": "largest",
    "smallest": "smallest", "minimum": "smallest", "min": "smallest", "tiniest": "smallest",
    "salary": "pay", "salaries": "pay", "compensation": "pay", "wage": "pay", "pay": "pay",
    "get": "receive", "gets": "receive", "given": "receive", "receive": "receive", "entitled": "receive",
    "allowance": "receive",
    "hire": "employee", "staff": "employee", "worker": "employee", "employee": "employee",
    "happen": "held", "occur": "held", "held": "held", "conducted": "held",
    "submit": "file", "submitting": "file", "file": "file", "filing": "file", "hand": "file",
    "receipts": "receipt", "rules": "policy", "policy": "policy", "guidelines": "policy",
    "company": "", "companys": "", "our": "", "firm": "",  # "the company's policy" = "our policy" = "the policy"
}
_NEGATIONS = {"not", "no", "never", "without", "dont", "doesnt", "didnt", "cant", "isnt", "arent", "wont",
              "shouldnt", "mustnt", "nobody", "none", "neither", "nor"}
_STOPWORDS = set("""a an the is are was were be been being am do does did done to of for in on at by with from into
onto about as and or if then than that this these those it its it's i me my mine we us our ours you your yours he
she they them their what whats which who whom whose how when where why there here any some much many can could would
should will shall may might must please tell know let lets want wondering wonder kindly hi hello hey just also
currently exactly actually really quick question so up has have had having""".split())  # noqa: SIM905
_HARD = re.compile(r"\d")


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = text.replace("%", " percent ").replace("&", " and ")
    text = re.sub(r"(\d),(\d)", r"\1\2", text)
    text = re.sub(r"[’'`]", "", text)               # what's → whats, can't → cant
    text = re.sub(r"[^a-z0-9]+", " ", text)
    for phrase in sorted(_PHRASES, key=len, reverse=True):
        text = re.sub(rf"\b{phrase}\b", f" {_PHRASES[phrase]} ", text)
    return text


def _stem(word: str) -> str:
    """A light stemmer: plurals and -ed / -ing / -e endings (approve, approves, approved → approv)."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 5 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 4 and word.endswith("ed"):
        return word[:-2]
    if len(word) > 4 and word.endswith("e"):
        return word[:-1]
    return word


def signature(question: str) -> dict:
    """What a question is about, with wording normalised away."""
    words = _fold(question).split()
    negated = any(w in _NEGATIONS for w in words)
    content, hard = set(), set()
    for w in words:
        if w in _NEGATIONS or w in _STOPWORDS:
            continue
        if _HARD.search(w):
            hard.add(w)
            continue
        w = _SYNONYMS.get(w, _SYNONYMS.get(_stem(w), w))
        if w:  # names (Acme, Jordan, EMEA) are content words too: they must match
            content.add(_stem(w))
    return {"content": frozenset(content), "hard": frozenset(hard), "negated": negated}


def exact_key(question: str) -> str:
    """Two questions with the same key differ only in case, punctuation, spacing and filler words."""
    sig = signature(question)
    return "|".join([" ".join(sorted(sig["content"])), " ".join(sorted(sig["hard"])),
                     "not" if sig["negated"] else ""])


def same_question(a: str | dict, b: str | dict, similarity: float, *, min_similarity: float = 0.8) -> tuple[bool, str]:
    """Is ``b`` the same question as ``a``? ``similarity`` is the cosine of their embeddings."""
    sa = a if isinstance(a, dict) else signature(a)
    sb = b if isinstance(b, dict) else signature(b)
    if sa["hard"] != sb["hard"]:
        return False, "different numbers or codes"
    if sa["negated"] != sb["negated"]:
        return False, "one is negated"
    if sa["content"] != sb["content"]:
        return False, "different content words: " + ", ".join(sorted(sa["content"] ^ sb["content"]))
    if similarity < min_similarity:
        return False, f"embeddings disagree ({similarity:.2f})"
    return True, "same question"
