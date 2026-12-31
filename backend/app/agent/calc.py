"""Exact calculations over spreadsheet tables ("Which deal is the biggest?", "total travel budget").

Retrieval finds the right sheet, but neither sentence extraction nor a small LLM reliably takes the maximum of a
column or adds up rows: in the live test a 1.5B model named the wrong deal as the biggest one. When a question asks
for an aggregate and the most relevant retrieved passage comes from a table, the calculator plans the calculation
from the question (operation, target column, row filters), runs it over *every* row of the stored table, and answers
with the result and the rows behind it.

Safety:

* No code is generated or run: a fixed set of operations (max, min, sum, average, count) over parsed numbers.
* A table is read only for a document whose chunk the user was already allowed to retrieve, and its access labels
  are checked again. Tables with a quarantined chunk are never stored (``calculation_tables`` at ingestion).
* An ambiguous plan (two equally plausible columns, conflicting superlatives, nothing numeric) is declined, and the
  normal answer path runs instead.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from app.retrieval.vectorstore import RetrievedChunk
from app.security.rbac import Principal, can_read

# ----------------------------------------------------------------------------- the question
_MAX_ADJ = re.compile(
    r"\b(?:largest|biggest|highest|greatest|most\s+(?:expensive|valuable))\b"
    r"|\bthe\s+most\b(?!\s+(?:recent(?:ly)?|likely|important|common|popular|frequent(?:ly)?|often|useful|relevant))"
)
_MIN_ADJ = re.compile(r"\b(?:smallest|lowest|cheapest|fewest)\b|\b(?<!at\s)least\b")
_MAX_NOUN = re.compile(r"\b(?:maximum|max)\b")
_MIN_NOUN = re.compile(r"\b(?:minimum|min)\b")
_AVG = re.compile(r"\b(?:average|avg)\b")
_COUNT = re.compile(r"\bhow\s+many\s+([a-z]+)|\b(?:number|count)\s+of\s+([a-z]+)")
_SUM = re.compile(r"\b(?:total|sum|combined|altogether|add(?:ed)?\s+up)\b|\bin\s+all\b")

_STOP = frozenset({
    "a", "an", "the", "of", "in", "on", "for", "to", "by", "at", "from", "with", "and", "or", "is", "are",
    "was", "were", "be", "been", "being", "what", "which", "who", "whose", "how", "many", "much", "does", "do",
    "did", "our", "we", "us", "my", "me", "i", "you", "your", "their", "its", "it", "this", "that", "these",
    "those", "all", "across", "per", "each", "there", "here", "than", "any", "every", "get", "got", "has",
    "have", "had", "can", "could", "will", "would", "should", "s"
})
# Header words that say nothing about *which* quantity a column holds ("Total Budget" is about budget).
_GENERIC = frozenset({
    "total", "value", "amount", "sum", "number", "no", "num", "figure", "usd", "eur", "gbp"
})
# Headers that hold counts of things: "how many people" adds them up instead of counting rows.
_COUNT_WORDS = frozenset({
    "count", "headcount", "number", "qty", "quantity", "unit", "seat", "people", "employee", "staff", "fte",
    "user", "day", "hour", "week", "month", "year"
})
_PEOPLE = frozenset({
    "people", "person", "employee", "staff", "head", "fte", "worker"
})
_PEOPLE_HEADERS = frozenset({
    "headcount", "people", "employee", "staff", "fte"
})
# Preferred label columns, in order ("Name" beats "Employee ID").
_LABEL_WORDS = ("name", "title", "account", "department", "customer", "client", "vendor", "supplier", "product",
                "item", "project", "company", "team", "region", "country", "office", "role", "position", "employee")
# Never echo these columns in an answer, even to a reader of the table.
_SENSITIVE = re.compile(r"ssn|social\s*security|passport|password|secret|token|iban|card|account\s*(?:no|num)|birth",
                        re.IGNORECASE)


def _stem(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 5 and token.endswith("ed") and not token.endswith("eed"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


_STOP = _STOP | {_stem(w) for w in _STOP}  # tokens are stemmed: "does" -> "doe"


def _tokens(text: str) -> list[str]:
    return [_stem(t) for t in re.findall(r"[a-z0-9]+", text.lower())]


def _phrase(text: str) -> str:
    return " ".join(_tokens(text))


def detect_operation(question: str) -> tuple[str, str | None] | None:
    """``(operation, counted noun)`` for an aggregate question, else None.

    Superlative adjectives decide over the nouns "maximum" / "minimum", which are often part of a column name:
    "highest band minimum" is the max of "Band Minimum".
    """
    q = question.lower()
    is_max, is_min = bool(_MAX_ADJ.search(q)), bool(_MIN_ADJ.search(q))
    if is_max != is_min:
        return ("max" if is_max else "min"), None
    if is_max and is_min:
        return None  # "highest ... lowest ...": two questions in one
    is_max, is_min = bool(_MAX_NOUN.search(q)), bool(_MIN_NOUN.search(q))
    if is_max != is_min:
        return ("max" if is_max else "min"), None
    if _AVG.search(q):
        return "avg", None
    if m := _COUNT.search(q):
        return "count", _stem(m.group(1) or m.group(2))
    if _SUM.search(q):
        return "sum", None
    return None


# ----------------------------------------------------------------------------- the table
_NUMBER = re.compile(
    r"^(?P<neg>-|\()?\s*(?P<cur>[$€£])?\s*(?P<neg2>-)?(?P<num>\d{1,3}(?:,\d{3})+|\d+)(?P<dec>\.\d+)?"
    r"\s*(?P<suf>%|k|m|b|mn|bn)?\s*\)?$",
    re.IGNORECASE,
)
_SCALE = {"k": 1e3, "m": 1e6, "mn": 1e6, "b": 1e9, "bn": 1e9}


def parse_number(cell: str) -> tuple[float, str] | None:
    """``("$1,200,000")`` -> ``(1200000.0, "$")``; ``"3.5%"`` -> ``(3.5, "%")``; dates and IDs -> None."""
    m = _NUMBER.match(cell.strip().replace("\u2212", "-"))
    if not m:
        return None
    value = float(m["num"].replace(",", "") + (m["dec"] or ""))
    suffix = (m["suf"] or "").lower()
    value *= _SCALE.get(suffix, 1)
    if m["neg"] or m["neg2"]:
        value = -value
    return value, m["cur"] or ("%" if suffix == "%" else "")


def format_number(value: float, unit: str = "") -> str:
    text = f"{abs(value):,.2f}".rstrip("0").rstrip(".") if round(value, 2) != round(value) else f"{abs(round(value)):,}"
    sign = "-" if value < 0 else ""
    if unit == "%":
        return f"{sign}{text}%"
    return f"{sign}{unit}{text}"


@dataclass
class Column:
    index: int
    name: str
    tokens: set[str]  # informative header words
    raw_tokens: set[str]
    numeric: bool = False
    unit: str = ""
    values: list[float | None] = field(default_factory=list)


def profile(header: list[str], rows: list[list[str]]) -> list[Column]:
    columns: list[Column] = []
    for i, name in enumerate(header):
        raw = set(_tokens(name)) - _STOP
        col = Column(i, name, (raw - _GENERIC) or raw, raw)
        cells = [(row[i] if i < len(row) else "").strip() for row in rows]
        parsed = [parse_number(c) if c else None for c in cells]
        filled = [c for c in cells if c]
        hits = [p for p in parsed if p is not None]
        if filled and len(hits) >= 0.8 * len(filled):
            col.numeric = True
            col.values = [p[0] if p else None for p in parsed]
            units = [p[1] for p in hits]
            col.unit = max(set(units), key=units.count)
        columns.append(col)
    return columns


def _label_column(columns: list[Column]) -> Column | None:
    text = [c for c in columns if not c.numeric]
    for word in _LABEL_WORDS:
        for c in text:
            if word in c.raw_tokens:
                return c
    return text[0] if text else None


def _column_score(col: Column, words: set[str]) -> float:
    hit = len(col.tokens & words)
    return hit + 0.5 * hit / len(col.tokens) if col.tokens else 0.0


# ----------------------------------------------------------------------------- the plan
@dataclass
class CalcResult:
    answer: str
    op: str
    table: str
    doc_id: str
    column: str | None
    filters: dict[str, list[str]]
    rows: int  # rows the result was computed over
    cite: int  # 1-based index of the cited chunk

    def trace(self) -> dict:
        return {"op": self.op, "table": self.table, "column": self.column, "filters": self.filters,
                "rows": self.rows}


@dataclass
class _Candidate:
    table: dict
    columns: list[Column]
    column: Column | None
    filters: dict[int, list[str]]
    score: float


class TableCalculator:
    """Answers aggregate questions over stored tables; ``fetch(doc_ids)`` returns ``Database.get_tables`` rows."""

    def __init__(self, fetch: Callable[[list[str]], list[dict]]):
        self.fetch = fetch

    def answer(self, question: str, chunks: list[RetrievedChunk], principal: Principal) -> CalcResult | None:
        detected = detect_operation(question)
        if detected is None or not chunks:
            return None
        op, noun = detected
        # Only when the question is about a table: its best source must be a table chunk, not prose (otherwise
        # "What is the maximum discount?" would compute the biggest deal in a sheet that happened to be retrieved).
        top = max(chunks, key=lambda c: c.relevance)
        if not top.payload.get("sheet"):
            return None
        doc_ids = list(dict.fromkeys(c.doc_id for c in chunks if c.payload.get("sheet")))
        tables = [t for t in self.fetch(doc_ids) if can_read(principal, t["department"], t["classification"])]
        words = set(_tokens(question)) - _STOP
        if words & _PEOPLE:
            words |= _PEOPLE_HEADERS
        candidates = [c for t in tables if (c := self._candidate(t, op, noun, words, question)) is not None]
        if not candidates:
            return None
        candidates.sort(key=lambda c: c.score, reverse=True)
        best = candidates[0]
        if len(candidates) > 1 and candidates[1].score == best.score:
            return None  # two tables or columns fit equally well: don't guess
        cite = next(i for i, c in enumerate(chunks, start=1) if c.doc_id == best.table["doc_id"]
                    and c.payload.get("sheet"))
        return self._run(op, noun, best, cite)

    # ------------------------------------------------------------------ planning
    def _candidate(self, table: dict, op: str, noun: str | None, words: set[str], question: str) -> _Candidate | None:
        columns = profile(table["header"], table["rows"])
        filters = _filters(table, columns, question)
        sheet_words = (set(_tokens(table["sheet"])) - _STOP - _GENERIC) & words
        bonus = 0.5 * len(sheet_words) + 1.0 * len(filters)
        numeric = [c for c in columns if c.numeric]
        if op == "count" and noun:
            countable = [c for c in numeric if c.raw_tokens & _COUNT_WORDS
                         and (noun in c.raw_tokens or (noun in _PEOPLE and c.raw_tokens & _PEOPLE_HEADERS))]
            if not countable:  # "how many deals": count rows
                about = noun in {t for c in columns for t in c.raw_tokens} or noun in set(_tokens(table["title"]))
                if not (about or filters):
                    return None
                return _Candidate(table, columns, None, filters, bonus + (1.0 if about else 0.0))
            numeric = countable  # "how many people": add up the Headcount column
        if not numeric:
            return None
        scored = sorted(((_column_score(c, words), c) for c in numeric), key=lambda s: s[0], reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            return None  # no column wins on the question's words: decline rather than guess
        return _Candidate(table, columns, scored[0][1], filters, scored[0][0] + bonus)

    # ------------------------------------------------------------------ running
    def _run(self, op: str, noun: str | None, cand: _Candidate, cite: int) -> CalcResult | None:
        table, columns, col = cand.table, cand.columns, cand.column
        if op == "count" and col is not None:
            op = "sum"  # "how many people": the Headcount column, added up
        rows = [r for r in table["rows"] if _matches(r, cand.filters)]
        label = _label_column(columns)
        where = _describe_filters(columns, cand.filters, rows)
        name = table["sheet"] if table["sheet"] != table["title"] else table["title"]
        total = len(table["rows"])
        if len(rows) == total:
            scope = f"all {total} rows" if total > 2 else ("both rows" if total == 2 else "the only row")
        else:
            scope = f"{len(rows)} of {total} rows"
        base = dict(table=name, doc_id=table["doc_id"], filters={columns[i].name: v for i, v in cand.filters.items()},
                    rows=len(rows), cite=cite)
        if op == "count":
            names = [r[label.index] for r in rows if label is not None and r[label.index]]
            listed = f": {', '.join(names[:10])}{' …' if len(names) > 10 else ''}" if names else ""
            what = noun + ("s" if noun and not noun.endswith("s") and len(rows) != 1 else "") if noun else "rows"
            text = f"{len(rows)} {what} in '{name}'{where}{listed} [{cite}]."
            return CalcResult(text, "count", column=None, **base)
        assert col is not None
        pairs = [(r, v) for r, v in zip(table["rows"], col.values, strict=False) if v is not None and r in rows]
        if not pairs:
            return None
        values = [v for _, v in pairs]
        if op in ("max", "min"):
            target = max(values) if op == "max" else min(values)
            winners = [r for r, v in pairs if v == target]
            word = "largest" if op == "max" else "smallest"
            value = format_number(target, col.unit)
            who = " and ".join(r[label.index] for r in winners if label is not None and r[label.index])
            detail = ""
            if len(winners) == 1:
                extra = [f"{c.name}: {winners[0][c.index]}" for c in columns
                         if c is not col and c is not label and winners[0][c.index] and not _SENSITIVE.search(c.name)]
                detail = f" ({'; '.join(extra[:3])})" if extra else ""
            subject = f"{who} {'has' if len(winners) == 1 else 'share'} the {word} {col.name}" if who \
                else f"The {word} {col.name} is"
            text = (f"{subject}: {value}{detail} [{cite}]. Compared across {scope} of '{name}'{where}.")
            return CalcResult(text, op, column=col.name, **base)
        result = sum(values) if op == "sum" else sum(values) / len(values)
        value = format_number(result, col.unit)
        if op == "sum":
            parts = ""
            if label is not None and 1 < len(pairs) <= 6:
                parts = " (" + " + ".join(f"{r[label.index]} {format_number(v, col.unit)}" for r, v in pairs) + ")"
            # "Total Budget ... adds up to", not "The total Total Budget ... is"
            subject = (f"{col.name}{where} adds up to" if "total" in col.raw_tokens
                       else f"The total {col.name}{where} is")
            text = f"{subject} {value}{parts} [{cite}], from {scope} of '{name}'."
        else:
            text = f"The average {col.name}{where} is {value} [{cite}], over {scope} of '{name}'."
        return CalcResult(text, op, column=col.name, **base)


# ----------------------------------------------------------------------------- filters
def _filters(table: dict, columns: list[Column], question: str) -> dict[int, list[str]]:
    """Text cells the question names ("Commit", "Sam Ortiz", "Sales and Marketing"), by column.

    A value that is also part of the table's own name ("Pipeline" in 'Pipeline Q4 2026') refers to the table, not
    to a row, unless the question pairs it with its column ("in the Pipeline stage").
    """
    q = f" {_phrase(question)} "
    context = set(_tokens(table["title"])) | set(_tokens(table["sheet"])) | set(_tokens(table.get("filename", "")))
    found: dict[int, list[str]] = {}
    for col in columns:
        if col.numeric:
            continue
        seen: set[str] = set()
        for row in table["rows"]:
            phrase = _phrase(row[col.index]) if col.index < len(row) else ""
            if not phrase or phrase in seen or len(phrase) < 2 or phrase.replace(" ", "").isdigit():
                continue
            seen.add(phrase)
            if f" {phrase} " not in q:
                continue
            if set(phrase.split()) <= context:
                header = " ".join(sorted(col.tokens))
                if f" {phrase} {header} " not in q and f" {header} {phrase} " not in q:
                    continue
            found.setdefault(col.index, []).append(phrase)
    # "senior software engineer" in the question also matches the value "Software Engineer": keep the most
    # specific value named. A value then matches every cell that contains it ("software engineers" covers
    # "Senior Software Engineer" and "Staff Software Engineer").
    for col_index, phrases in found.items():
        found[col_index] = [p for p in phrases if not any(p != o and f" {p} " in f" {o} " for o in phrases)]
    return found


def _matches(row: list[str], filters: dict[int, list[str]]) -> bool:
    for index, phrases in filters.items():
        cell = f" {_phrase(row[index])} " if index < len(row) else "  "
        if not any(f" {p} " in cell for p in phrases):
            return False
    return True


def _describe_filters(columns: list[Column], filters: dict[int, list[str]], rows: list[list[str]]) -> str:
    if not filters:
        return ""
    parts = []
    for index, phrases in filters.items():
        shown = []
        for p in phrases:  # show the value as written in the sheet
            cell = next((r[index] for r in rows if f" {p} " in f" {_phrase(r[index])} "), p)
            shown.append(cell if _phrase(cell) == p else p)
        exact = all(_phrase(r[index]) in phrases for r in rows)
        verb = ("is" if len(shown) == 1 else "is one of") if exact else "contains"
        parts.append(f"{columns[index].name} {verb} {' or '.join(shown)}")
    return " where " + " and ".join(parts)
