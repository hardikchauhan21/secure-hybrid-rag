"""Exact calculations over spreadsheet tables ("Which deal is the biggest?", "total travel budget").

Retrieval finds the right sheet, but neither sentence extraction nor a small LLM reliably takes the maximum of a
column or adds up rows: in the live test a 1.5B model named the wrong deal as the biggest one. When a question asks
for an aggregate and the most relevant retrieved passage comes from a table, the calculator plans the calculation
from the question (operation, target column, row filters), runs it over *every* row of the stored table, and answers
with the result and the rows behind it.

Safety:

* No code is generated or run: a fixed set of operations (max, min, sum, average, count; latest, earliest, next
  over dates; any of them per group or per two groups, "pipeline by owner and stage"; one column divided by
  another, "budget per head", "what share of the budget is travel", also across two sheets joined on a shared key
  column) over parsed cells. Relative dates ("this month", "next quarter", "in the next 30 days") are read from
  today's date.
* A table is read only for a document whose chunk the user was already allowed to retrieve, and its access labels
  are checked again. Tables with a quarantined chunk are never stored (``calculation_tables`` at ingestion).
* An ambiguous plan (two equally plausible columns, conflicting superlatives, nothing numeric) is declined, and the
  normal answer path runs instead.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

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
_NEAR_TIE = 0.05  # a sheet this close behind a prose passage may still answer a question that names its columns
_HOW_MUCH = re.compile(r"\bhow\s+much\b")  # an amount: added up, but never a head count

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
    if _SUM.search(q) or _HOW_MUCH.search(q):
        return "sum", None
    return None


_PERIOD_AHEAD = r"(?!\s+(?:\d+\s+)?(?:years?|quarters?|months?|weeks?|days?|fy|time|name)\b)"
_LATEST = re.compile(rf"\b(?:latest|newest|most\s+recent(?:ly)?|last{_PERIOD_AHEAD})\b")
_EARLIEST = re.compile(r"\b(?:earliest|oldest|soonest|first(?!\s+(?:name|time)))\b")
_NEXT = re.compile(rf"\b(?:next|upcoming){_PERIOD_AHEAD}\b")
_GROUP_WORD = r"(?!(?:per|by|each|for|and)\b)[a-z][a-z0-9]*"  # a phrase ends where the next grouping starts
_GROUP = re.compile(r"\b(?:per|by|for\s+each|for\s+every|each|broken\s+down\s+by|grouped\s+by|split\s+by)\s+"
                    rf"({_GROUP_WORD}(?:\s+{_GROUP_WORD}){{0,2}}(?:\s+and\s+(?:by\s+)?{_GROUP_WORD}(?:\s+{_GROUP_WORD})?){{0,2}})")


def detect_date_operation(question: str) -> str | None:
    """``latest`` / ``earliest`` / ``next`` for "which deal closes last?"; confirmed later against a date column."""
    q = question.lower()
    latest, earliest, upcoming = bool(_LATEST.search(q)), bool(_EARLIEST.search(q)), bool(_NEXT.search(q))
    if latest + earliest + upcoming != 1:
        return None
    return "latest" if latest else "earliest" if earliest else "next"


def group_phrases(question: str) -> list[str]:
    """The words after "per" / "by" / "for each": candidate names of a column to group by ("owner and stage" is two)."""
    out = []
    q = re.sub(r"\s*,\s*(?:and\s+)?", " and ", question.lower())  # "by owner, stage and region"
    for m in _GROUP.finditer(q):
        out += [_phrase(part) for part in re.split(r"\s+and\s+(?:by\s+)?", m.group(1)) if part.strip()]
    return out


# "budget per head", "travel budget per employee"; "what share of the budget is travel", "H1 spend as a share of
# the total budget": one column divided by another (the same sheet, or two sheets joined on a shared column).
_SHARE = r"(?:share|percentage|percent|proportion|fraction)"
_TAIL = r"(?:\s+(?:for|in|of|at|where|by|per)\s+[a-z0-9 ]+)?\s*$"
_RATIO_PATTERNS = (
    # "the difference between the total budget and H1 spending", "total budget minus spent h1",
    # "how much of the total budget is left after H1", "remaining budget after H1 spend"
    ("difference", re.compile(rf"\bdifference\s+between\s+(?:the\s+)?(?P<num>[a-z0-9 ]+?)\s+and\s+(?:the\s+)?"
                              rf"(?P<den>[a-z0-9 ]+?){_TAIL}")),
    ("difference", re.compile(rf"(?P<num>[a-z0-9 ]+?)\s+(?:minus|less)\s+(?:the\s+)?(?P<den>[a-z0-9 ]+?){_TAIL}")),
    ("difference", re.compile(r"(?:how\s+much\s+(?:of\s+)?)?(?:the\s+|its\s+|their\s+)?(?P<num>[a-z0-9 ]+?)\s+"
                              r"(?:is\s+|are\s+|was\s+)?(?:left|remaining|remains|unspent|still\s+available)\s+"
                              rf"after\s+(?:the\s+)?(?P<den>[a-z0-9 ]+?){_TAIL}")),
    ("difference", re.compile(r"\b(?:remaining|unspent|leftover)\s+(?P<num>[a-z0-9 ]+?)\s+after\s+(?:the\s+)?"
                              rf"(?P<den>[a-z0-9 ]+?){_TAIL}")),
    # "how much budget does Sales still have (left / available) after H1": the row is named in between
    ("difference", re.compile(r"how\s+much\s+(?P<num>[a-z0-9 ]+?)\s+(?:does|do|did|will)\s+[a-z0-9 ]+?\s+"
                              r"(?:still\s+)?(?:have|has)\s+(?:still\s+)?(?:left|available|remaining|unspent)?\s*"
                              rf"after\s+(?:the\s+)?(?P<den>[a-z0-9 ]+?){_TAIL}")),
    ("share", re.compile(rf"\b{_SHARE}\s+of\s+(?:the\s+|its\s+|their\s+|our\s+)?(?P<den>[a-z0-9 ]+?)\s+"
                         r"(?:is|are|was|were|goes\s+to|go\s+to|went\s+to|is\s+spent\s+on|has\s+been|have\s+been)"
                         r"\s+(?P<num>[a-z0-9 ]+?)\s*$")),
    ("share", re.compile(rf"(?P<num>[a-z0-9 ]+?)\s+as\s+an?\s+{_SHARE}\s+of\s+(?:the\s+|its\s+|their\s+)?"
                         r"(?P<den>[a-z0-9 ]+?)(?:\s+(?:for|in|of|at|where)\s+[a-z0-9 ]+)?\s*$")),
    ("per", re.compile(r"(?P<num>[a-z0-9 ]+?)\s+per\s+(?P<den>head|person|capita|employee|staff\s+member|fte|"
                       r"[a-z][a-z0-9]*)\b")),
)


@dataclass
class RatioAsk:
    kind: str  # "per": num / den; "share": num / den as a percentage; "difference": num - den
    num: set[str]
    den: set[str]


def detect_ratio(question: str) -> RatioAsk | None:
    q = re.sub(r"[^a-z0-9 ]+", " ", question.lower())
    q = " ".join(q.split())
    for kind, pattern in _RATIO_PATTERNS:
        m = pattern.search(q)
        if not m:
            continue
        num, den = set(_tokens(m["num"])) - _STOP, set(_tokens(m["den"])) - _STOP
        filler = {"spent", "spend", "how", "much"}  # "has been spent in H1": the column is named by "H1"
        if kind == "share" and num - filler:
            num -= filler
        if kind == "difference":
            num -= {"how", "much", "what"}
            spend = {"spending", "spend", "spent", "expense", "expenses", "cost", "costs"}
            if den & spend and den - spend:  # "H1 spending": the column is named by "H1"
                den -= spend
        if num and den:
            return RatioAsk(kind, num, den)
    return None


# ----------------------------------------------------------------------------- the table
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_MONTH_RE = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?" \
            r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE_FORMATS = (
    (re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ t]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?$"), "ymd"),
    (re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$"), "ymd"),
    (re.compile(r"^(\d{1,2})[/.](\d{1,2})[/.](\d{4})$"), "mdy"),
    (re.compile(rf"^(\d{{1,2}})\s+({_MONTH_RE})\.?,?\s+(\d{{4}})$"), "d_mon_y"),
    (re.compile(rf"^({_MONTH_RE})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})$"), "mon_d_y"),
)


def parse_date(cell: str) -> date | None:
    """``2026-11-20``, ``2026-11-20 00:00:00`` (Excel), ``11/20/2026``, ``20 Nov 2026``, ``Nov 20, 2026``.

    Slashed dates are read month first unless the first number can't be a month (``20/11/2026``)."""
    text = cell.strip().lower()
    for pattern, kind in _DATE_FORMATS:
        m = pattern.match(text)
        if not m:
            continue
        try:
            if kind == "ymd":
                return date(int(m[1]), int(m[2]), int(m[3]))
            if kind == "mdy":
                a, b, y = int(m[1]), int(m[2]), int(m[3])
                return date(y, a, b) if a <= 12 else date(y, b, a)
            if kind == "d_mon_y":
                return date(int(m[3]), _MONTHS[m[2][:3]], int(m[1]))
            return date(int(m[3]), _MONTHS[m[1][:3]], int(m[2]))
        except ValueError:
            return None
    return None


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
    is_date: bool = False
    dates: list[date | None] = field(default_factory=list)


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
        elif filled:
            dates = [parse_date(c) if c else None for c in cells]
            if sum(d is not None for d in dates) >= 0.8 * len(filled):
                col.is_date, col.dates = True, dates
        columns.append(col)
    return columns


def _label_column(columns: list[Column]) -> Column | None:
    text = [c for c in columns if not c.numeric and not c.is_date]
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
    group_by: str | None = None
    dates: str | None = None  # the date filter, as described in the answer
    winners: list[dict[str, str]] = field(default_factory=list)  # the row(s) a max/min/date/lookup picked
    label: str | None = None  # the column that names a row ("Department", "Account")

    def trace(self) -> dict:
        out = {"op": self.op, "table": self.table, "column": self.column, "filters": self.filters, "rows": self.rows}
        if self.group_by:
            out["group_by"] = self.group_by
        if self.dates:
            out["dates"] = self.dates
        return out


@dataclass
class DateFilter:
    index: int
    start: date | None  # inclusive
    end: date | None    # exclusive
    month: int | None   # a month named without a year: that month in any year
    text: str
    overdue: bool = False  # also leave out rows whose status says they are done

    def test(self, d: date | None) -> bool:
        if d is None:
            return False
        if self.month is not None:
            return d.month == self.month
        return (self.start is None or d >= self.start) and (self.end is None or d < self.end)


@dataclass
class _Candidate:
    table: dict
    columns: list[Column]
    column: Column | None
    filters: dict[int, list[str]]
    score: float
    op: str = ""
    noun: str | None = None
    group: list[Column] | None = None  # one or two columns: "by owner", "by owner and stage"
    explicit: bool = True  # the question named the operation ("total", "how many"), not only a grouping
    dates: DateFilter | None = None


class TableCalculator:
    """Answers aggregate questions over stored tables; ``fetch(doc_ids)`` returns ``Database.get_tables`` rows."""

    def __init__(self, fetch: Callable[[list[str]], list[dict]], today: Callable[[], date] = date.today):
        self.fetch = fetch
        self.today = today

    def answer(self, question: str, chunks: list[RetrievedChunk], principal: Principal) -> CalcResult | None:
        detected = detect_operation(question)
        date_op = detect_date_operation(question)
        groups = group_phrases(question)
        ratio = detect_ratio(question)
        if not chunks:
            return None
        overdue = bool(_OVERDUE.search(question.lower()))
        if detected is None and date_op is None and ((ratio is None and not groups) or overdue):
            if not overdue:
                return self._lookup(question, chunks, principal)
            # "Which deals are overdue?": the rows past their due date, listed
            noun = re.search(r"\b(?:which|what|any|many)\s+([a-z]+)\b", question.lower())
            word = _stem(noun.group(1)) if noun else None
            detected = ("count", word if word and word not in _STOP else None)
        # Only when the question is about a table: its best source must be a table chunk, not prose (otherwise
        # "What is the maximum discount?" would compute the biggest deal in a sheet that happened to be retrieved).
        top = max(chunks, key=lambda c: c.relevance)
        near = top.payload.get("sheet") is None  # prose came first, a sheet within a hair of it
        if near:
            sheets = [c for c in chunks if c.payload.get("sheet") and c.relevance >= top.relevance - _NEAR_TIE]
            if not sheets:
                return None
        doc_ids = list(dict.fromkeys(c.doc_id for c in chunks if c.payload.get("sheet")
                                     and (not near or c.relevance >= top.relevance - _NEAR_TIE)))
        tables = [t for t in self.fetch(doc_ids) if can_read(principal, t["department"], t["classification"])]
        words = set(_tokens(question)) - _STOP
        if words & _PEOPLE and not _HOW_MUCH.search(question.lower()):  # "how much ... staff" asks for money
            words |= _PEOPLE_HEADERS
        if ratio is not None:
            if (result := self._ratio(ratio, tables, question, chunks)) is not None:
                return result
            if ratio.kind in ("share", "difference"):
                return None  # a share or difference that can't be computed: never a plain total instead
        if _REMAINDER.search(question.lower()):
            return None  # "what is left after H1" that isn't a difference we can compute: never a plain total
        candidates = [c for t in tables
                      if (c := self._candidate(t, detected, date_op, groups, words, question)) is not None]
        if near:  # only when the question names the table's columns: "each owner", "closes last", "in Q4 2026"
            candidates = [c for c in candidates if c.group is not None or c.dates is not None
                          or c.op in ("latest", "earliest", "next")]
        if not candidates:
            return None
        candidates.sort(key=lambda c: c.score, reverse=True)
        best = candidates[0]
        if len(candidates) > 1 and candidates[1].score == best.score:
            return None  # two tables or columns fit equally well: don't guess
        cite = next(i for i, c in enumerate(chunks, start=1) if c.doc_id == best.table["doc_id"]
                    and c.payload.get("sheet"))
        return self._run(best, cite)

    # ------------------------------------------------------------------ lookups
    def _lookup(self, question: str, chunks: list[RetrievedChunk], principal: Principal) -> CalcResult | None:
        """One cell: "What is Legal's headcount?", "Who owns the Initech deal?". Only when the best source is a
        sheet, the question names exactly one row (by a value in it) and one other column, and no second table
        fits as well."""
        top = max(chunks, key=lambda c: c.relevance)
        if top.payload.get("sheet") is None:
            return None
        doc_ids = list(dict.fromkeys(c.doc_id for c in chunks if c.payload.get("sheet")))
        tables = [t for t in self.fetch(doc_ids) if can_read(principal, t["department"], t["classification"])]
        words = set(_tokens(question)) - _STOP
        if words & _PEOPLE:
            words |= _PEOPLE_HEADERS
        found = []
        for table in tables:
            columns = profile(table["header"], table["rows"])
            filters = _filters(table, columns, question)
            rows = [r for r in table["rows"] if _matches(r, filters)] if filters else []
            if len(rows) != 1:
                continue
            if _SENSITIVE.search(question) or any(_SENSITIVE.search(c.name) and c.tokens & words for c in columns):
                return None  # "Jordan Lee's SSN": never answer with another column instead
            asked = [c for c in columns if c.index not in filters and not _SENSITIVE.search(c.name)]
            if _PEOPLE_COLUMN.search(question.lower()):  # "who owns the Initech deal": a person, not "Deal Value"
                people = [c for c in asked if _is_person_column(c)]
                if len(people) > 1:
                    people = [c for c in people if any(t.startswith(w[:3]) for w in words for t in c.raw_tokens)]
                if len(people) != 1:
                    continue
                asked = people
                words = words | people[0].tokens
            scored = sorted(((_column_score(c, words), c) for c in asked), key=lambda s: s[0], reverse=True)
            if not scored or scored[0][0] == 0 or (len(scored) > 1 and scored[1][0] == scored[0][0]):
                continue
            found.append((scored[0][0] + len(filters), table, columns, scored[0][1], rows[0]))
        if not found:
            return None
        found.sort(key=lambda f: f[0], reverse=True)
        if len(found) > 1 and found[1][0] == found[0][0]:
            return None  # two tables answer it equally well: don't guess
        _, table, columns, col, row = found[0]
        label = _label_column(columns)
        cite = _cite(chunks, table)
        name = table["sheet"] if table["sheet"] != table["title"] else table["title"]
        value = _show_date(_cell(row, col.index)) if col.is_date else _cell(row, col.index)
        if not value:
            return None
        who = _cell(row, label.index) if label is not None and label is not col else ""
        text = f"{col.name}{f' for {who}' if who else ''}: {value} [{cite}], from '{name}'."
        filters = {columns[i].name: v for i, v in _filters(table, columns, question).items()}
        return CalcResult(text, "lookup", table=name, doc_id=table["doc_id"], column=col.name, filters=filters,
                          rows=1, cite=cite, **_picked(table, [row], label))

    # ------------------------------------------------------------------ ratios
    def _ratio(self, ask: RatioAsk, tables: list[dict], question: str,
               chunks: list[RetrievedChunk]) -> CalcResult | None:
        """One column divided by another: in one sheet row by row, or across two sheets joined on a key column whose
        values they share ("Department"). Declined when either column is ambiguous or the sheets don't join."""
        profiled = [(t, profile(t["header"], t["rows"])) for t in tables]
        num = _resolve(profiled, ask.num)
        den = _resolve(profiled, ask.den | (_PEOPLE_HEADERS if ask.den & _PEOPLE else set()))
        if num is None or den is None or num[1] is den[1]:
            return None
        (t_num, c_num, cols_num), (t_den, c_den, cols_den) = num, den
        same = t_num is t_den
        if same:
            label = _label_column(cols_num)
            if label is None:
                return None
            k_num = k_den = label
        else:
            keys = _join_keys(t_num, cols_num, t_den, cols_den)
            if keys is None:
                return None
            k_num, k_den = keys
        f_num = {i: v for i, v in _filters(t_num, cols_num, question).items() if not cols_num[i].numeric}
        f_den = {} if same else _filters(t_den, cols_den, question)
        num_rows = {_phrase(_cell(r, k_num.index)): (r, c_num.values[i]) for i, r in enumerate(t_num["rows"])
                    if _matches(r, f_num) and _cell(r, k_num.index)}
        den_rows = {_phrase(_cell(r, k_den.index)): (r, c_den.values[i]) for i, r in enumerate(t_den["rows"])
                    if _matches(r, f_den) and _cell(r, k_den.index)}
        pairs = [(_cell(r, k_num.index), a, den_rows[k][1]) for k, (r, a) in num_rows.items()
                 if k in den_rows and a is not None and den_rows[k][1] is not None
                 and (ask.kind == "difference" or den_rows[k][1] != 0)]
        if not pairs:
            return None
        share, diff = ask.kind == "share", ask.kind == "difference"
        if diff and (c_num.unit != c_den.unit
                     or bool(c_num.raw_tokens & _COUNT_WORDS) != bool(c_den.raw_tokens & _COUNT_WORDS)):
            return None  # dollars minus a head count means nothing
        unit = c_num.unit if diff else ("" if share or c_den.unit == c_num.unit else c_num.unit)

        def shown(v: float) -> str:
            return f"{100 * v:.1f}%" if share else format_number(v, unit)

        def calc(a: float, b: float) -> float:
            return a - b if diff else a / b

        cite = _cite(chunks, t_num)
        cites = f"[{cite}]" + ("" if same or (c2 := _cite(chunks, t_den)) == cite else f"[{c2}]")
        what = (f"{c_num.name} as a share of {c_den.name}" if share else
                f"{c_num.name} minus {c_den.name}" if diff else f"{c_num.name} per {c_den.name}")
        name = t_num["sheet"] if same else f"{t_num['sheet']}' and '{t_den['sheet']}"
        total_num, total_den = sum(a for _, a, _ in pairs), sum(b for _, _, b in pairs)
        where = _describe_filters(cols_num, f_num, [r for r, _ in num_rows.values()])
        if len(pairs) == 1:
            key, a, b = pairs[0]
            sign = "-" if diff else "/"
            text = (f"{what}{where or f' for {key}'}: {shown(calc(a, b))} ({format_number(a, c_num.unit)} {sign} "
                    f"{format_number(b, c_den.unit)}) {cites}, from '{name}'.")
        else:
            ranked = sorted(pairs, key=lambda p: calc(p[1], p[2]), reverse=True)
            lines = "; ".join(f"{key} {shown(calc(a, b))}" for key, a, b in ranked[:12])
            more = f"; … and {len(ranked) - 12} more" if len(ranked) > 12 else ""
            sign = "-" if diff else "/"
            text = (f"{what} by {k_num.name}{where} {cites}: {lines}{more}. Overall: "
                    f"{shown(calc(total_num, total_den))} ({format_number(total_num, c_num.unit)} {sign} "
                    f"{format_number(total_den, c_den.unit)}), from {len(pairs)} {k_num.name.lower()} values in "
                    f"'{name}'.")
        filters = {cols_num[i].name: v for i, v in f_num.items()}
        op = "share" if share else "difference" if diff else "ratio"
        return CalcResult(text, op, table=name, doc_id=t_num["doc_id"],
                          column=f"{c_num.name} {'-' if diff else '/'} {c_den.name}", filters=filters,
                          rows=len(pairs), cite=cite,
                          group_by=k_num.name if len(pairs) > 1 else None)

    # ------------------------------------------------------------------ planning
    def _candidate(self, table: dict, detected: tuple[str, str | None] | None, date_op: str | None,
                   groups: list[str], words: set[str], question: str) -> _Candidate | None:
        columns = profile(table["header"], table["rows"])
        filters = _filters(table, columns, question)
        dates = _date_filter(question, columns, self.today())
        group = _group_columns(columns, groups, filters)
        sheet_words = (set(_tokens(table["sheet"])) - _STOP - _GENERIC) & words
        bonus = 0.5 * len(sheet_words) + 1.0 * len(filters) + (1.0 if dates else 0.0) + (0.5 if group else 0.0)
        extra = dict(group=group, dates=dates)
        if date_op:
            date_col = _date_column(columns, question)
            if date_col is not None:  # "which deal closes last": the latest Expected Close
                return _Candidate(table, columns, date_col, filters, 2.0 + bonus, op=date_op, **extra)
        if detected is None:
            if group is None:
                return None
            detected, explicit = ("sum", None), False  # "pipeline per owner": the amounts, added up per owner
            if not any(c.numeric for c in columns):
                detected = ("count", None)
        else:
            explicit = True
        op, noun = detected
        numeric = [c for c in columns if c.numeric]
        if op == "count" and noun:
            countable = [c for c in numeric if c.raw_tokens & _COUNT_WORDS
                         and (noun in c.raw_tokens or (noun in _PEOPLE and c.raw_tokens & _PEOPLE_HEADERS))]
            if not countable:  # "how many deals": count rows
                about = noun in {t for c in columns for t in c.raw_tokens} or noun in set(_tokens(table["title"]))
                if not (about or filters or dates or group):
                    return None
                return _Candidate(table, columns, None, filters, bonus + (1.0 if about else 0.0), op="count",
                                  noun=noun, explicit=explicit, **extra)
            numeric = countable  # "how many people": add up the Headcount column
        if op == "count" and not noun:
            return _Candidate(table, columns, None, filters, bonus, op="count", explicit=explicit, **extra)
        if not numeric:
            return None
        scored = sorted(((_column_score(c, words), c) for c in numeric), key=lambda s: s[0], reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            return None  # no column wins on the question's words: decline rather than guess
        about = (set(_tokens(table["title"])) | set(_tokens(table["sheet"]))) & words
        # "the combined value of the deals in Commit": only a generic word ("value") names "Deal Value", but a
        # row value names the rows, and the header's own word is in the question: that is still this column
        about = about or bool(filters and scored[0][1].raw_tokens & words & _GENERIC)
        if scored[0][0] == 0 and not about:
            # The question names no column of this table and not the table: a row it names ("engineering") isn't
            # enough to pick its only number column ("Spent H1" for "planning to spend on engineering next year").
            return None
        if op == "sum" and scored[0][1].unit == "%":
            return None  # percentages of different things don't add up
        return _Candidate(table, columns, scored[0][1], filters, scored[0][0] + bonus, op=op, noun=noun,
                          explicit=explicit, **extra)

    # ------------------------------------------------------------------ running
    def _run(self, cand: _Candidate, cite: int) -> CalcResult | None:
        table, columns, col, op, noun = cand.table, cand.columns, cand.column, cand.op, cand.noun
        if op == "count" and col is not None:
            op = "sum"  # "how many people": the Headcount column, added up
        index = {id(r): i for i, r in enumerate(table["rows"])}
        rows = [r for r in table["rows"] if _matches(r, cand.filters)
                and (cand.dates is None or cand.dates.test(columns[cand.dates.index].dates[index[id(r)]]))
                and (cand.dates is None or not cand.dates.overdue or _not_done(r, columns))]
        label = _label_column(columns)
        where = _describe_filters(columns, cand.filters, rows)
        if cand.dates is not None:
            where += (" and " if where else " where ") + f"{columns[cand.dates.index].name} {cand.dates.text}"
            status = [c for c in columns if not c.numeric and not c.is_date and c.raw_tokens & _STATUS_WORDS]
            if cand.dates.overdue and status:
                where += f" and {status[0].name} not done or closed"
        name = table["sheet"] if table["sheet"] != table["title"] else table["title"]
        total = len(table["rows"])
        if len(rows) == total:
            scope = f"all {total} rows" if total > 2 else ("both rows" if total == 2 else "the only row")
        else:
            scope = f"{len(rows)} of {total} rows"
        group = cand.group
        if group:
            keys = list(dict.fromkeys(_key(r, group) for r in rows))
            if cand.explicit and len(keys) == len(rows):
                group = None  # "average headcount per department" with one row per department: the plain average
        base = dict(table=name, doc_id=table["doc_id"], filters={columns[i].name: v for i, v in cand.filters.items()},
                    rows=len(rows), cite=cite, group_by=" and ".join(g.name for g in group) if group else None,
                    dates=f"{columns[cand.dates.index].name} {cand.dates.text}" if cand.dates else None)
        if not rows:
            return CalcResult(f"No rows of '{name}'{where} [{cite}].", op, column=col.name if col else None, **base)

        def label_of(r: list[str]) -> str:
            return _cell(r, label.index) if label is not None else ""

        if op in ("latest", "earliest", "next"):
            assert col is not None
            dated = [(r, col.dates[index[id(r)]]) for r in rows]
            dated = [(r, d) for r, d in dated if d is not None]
            if op == "next":
                today = self.today()
                dated = [(r, d) for r, d in dated if d >= today]
                if not dated:
                    text = f"No {col.name} on or after {today.isoformat()} in '{name}'{where} [{cite}]."
                    return CalcResult(text, op, column=col.name, **base)
            if not dated:
                return None
            target = max(d for _, d in dated) if op == "latest" else min(d for _, d in dated)
            winners = [r for r, d in dated if d == target]
            word = {"latest": "latest", "earliest": "earliest", "next": "next"}[op]
            shown = _show_date(winners[0][col.index])
            who = " and ".join(x for x in (label_of(r) for r in winners) if x)
            detail = _detail(columns, winners, col, label)
            subject = f"{who} {'has' if len(winners) == 1 else 'share'} the {word} {col.name}" if who \
                else f"The {word} {col.name} is"
            text = f"{subject}: {shown}{detail} [{cite}]. Compared across {scope} of '{name}'{where}."
            return CalcResult(text, op, column=col.name, **base, **_picked(table, winners, label))

        if group:
            return CalcResult(self._grouped(op, noun, col, group, label, rows, index, name, where, scope, cite), op,
                              column=col.name if col else None, **base)

        if op == "count":
            names = [label_of(r) for r in rows if label_of(r)]
            listed = f": {', '.join(names[:10])}{' …' if len(names) > 10 else ''}" if names else ""
            what = _plural(noun, len(rows)) if noun else "rows"
            text = f"{len(rows)} {what} in '{name}'{where}{listed} [{cite}]."
            return CalcResult(text, "count", column=None, **base)
        assert col is not None
        pairs = [(r, col.values[index[id(r)]]) for r in rows if col.values[index[id(r)]] is not None]
        if not pairs:
            return None
        values = [v for _, v in pairs]
        if op in ("max", "min"):
            target = max(values) if op == "max" else min(values)
            winners = [r for r, v in pairs if v == target]
            word = "largest" if op == "max" else "smallest"
            value = format_number(target, col.unit)
            who = " and ".join(x for x in (label_of(r) for r in winners) if x)
            detail = _detail(columns, winners, col, label)
            subject = f"{who} {'has' if len(winners) == 1 else 'share'} the {word} {col.name}" if who \
                else f"The {word} {col.name} is"
            text = (f"{subject}: {value}{detail} [{cite}]. Compared across {scope} of '{name}'{where}.")
            return CalcResult(text, op, column=col.name, **base, **_picked(table, winners, label))
        result = sum(values) if op == "sum" else sum(values) / len(values)
        value = format_number(result, col.unit)
        if op == "sum":
            parts = ""
            if label is not None and 1 < len(pairs) <= 6:
                parts = " (" + " + ".join(f"{label_of(r)} {format_number(v, col.unit)}" for r, v in pairs) + ")"
            # "Total Budget ... adds up to", not "The total Total Budget ... is"
            subject = (f"{col.name}{where} adds up to" if "total" in col.raw_tokens
                       else f"The total {col.name}{where} is")
            text = f"{subject} {value}{parts} [{cite}], from {scope} of '{name}'."
        else:
            text = f"The average {col.name}{where} is {value} [{cite}], over {scope} of '{name}'."
        return CalcResult(text, op, column=col.name, **base)

    @staticmethod
    def _grouped(op: str, noun: str | None, col: Column | None, group: list[Column], label: Column | None,
                 rows: list[list[str]], index: dict[int, int], name: str, where: str, scope: str, cite: int) -> str:
        """One line per group, largest first: "Sam Ortiz $2,180,000 (2 rows); Dave Sales $2,050,000 (2 rows)".

        ``index`` maps a row (by identity) to its position in the table, which the column values follow."""
        by: dict[str, list[list[str]]] = {}
        for r in rows:
            by.setdefault(_key(r, group), []).append(r)
        shows_label = label is not None and label not in group
        lines: list[tuple[float, str]] = []
        for key, members in by.items():
            if op == "count" or col is None:
                names = [_cell(r, label.index) for r in members if shows_label and _cell(r, label.index)]
                listed = f" ({', '.join(names[:5])}{' …' if len(names) > 5 else ''})" if names else ""
                lines.append((len(members), f"{key}: {len(members)}{listed}"))
                continue
            values = [(r, v) for r in members if (v := col.values[index[id(r)]]) is not None]
            if not values:
                continue
            nums = [v for _, v in values]
            if op in ("max", "min"):
                target = max(nums) if op == "max" else min(nums)
                who = [_cell(r, label.index) for r, v in values if v == target and shows_label]
                named = " and ".join(who) + " " if who else ""
                lines.append((target, f"{key}: {named}{format_number(target, col.unit)}"))
            else:
                result = sum(nums) if op == "sum" else sum(nums) / len(nums)
                count = f" ({len(nums)} {'row' if len(nums) == 1 else 'rows'})" if op == "sum" and len(rows) > len(by) \
                    else ""
                lines.append((result, f"{key}: {format_number(result, col.unit)}{count}"))
        if not lines:
            return f"No values to group in '{name}'{where} [{cite}]."
        lines.sort(key=lambda x: x[0], reverse=op != "min")
        shown = [text for _, text in lines[:12]]
        more = f"; … and {len(lines) - 12} more" if len(lines) > 12 else ""
        singletons = all(len(m) == 1 for m in by.values())
        if op == "count" or col is None:
            what = (_plural(noun, 2) if noun else "Rows").capitalize()
        elif singletons and op == "sum":
            what = col.name  # one row per group: a listing, not totals
        else:
            what = {"max": f"Largest {col.name}", "min": f"Smallest {col.name}", "avg": f"Average {col.name}",
                    "sum": col.name if "total" in col.raw_tokens else f"Total {col.name}"}[op]
        text = f"{what} by {' and '.join(g.name for g in group)}{where} [{cite}]: {'; '.join(shown)}{more}."
        if op == "sum" and col is not None and len(lines) > 1:
            text += f" Overall: {format_number(sum(v for v, _ in lines), col.unit)}, from {scope} of '{name}'."
        else:
            text += f" From {scope} of '{name}'."
        return text


def _resolve(profiled: list[tuple[dict, list[Column]]], words: set[str]) -> tuple[dict, Column, list[Column]] | None:
    """The one number column, across the readable tables, that the words name best ("travel" -> Travel Budget,
    "total budget" -> Total Budget, "spend in H1" -> Spent H1); None when nothing or two columns fit equally."""
    scored = []
    for table, columns in profiled:
        for col in columns:
            if not col.numeric or col.unit == "%" or not col.tokens:
                continue
            hits = sum(1 for t in col.tokens if any(w == t or (len(w) >= 4 and len(t) >= 4 and _same_root(w, t))
                                                    for w in words))
            if hits:
                scored.append((hits + 0.5 * hits / len(col.tokens), table, col, columns))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1], scored[0][2], scored[0][3]


def _join_keys(t_a: dict, cols_a: list[Column], t_b: dict, cols_b: list[Column]) -> tuple[Column, Column] | None:
    """Text columns of two sheets that share most of their values ("Department" in both): the join key."""
    best, best_overlap = None, 0
    for ca in (c for c in cols_a if not c.numeric and not c.is_date):
        va = {_phrase(_cell(r, ca.index)) for r in t_a["rows"]} - {""}
        for cb in (c for c in cols_b if not c.numeric and not c.is_date):
            vb = {_phrase(_cell(r, cb.index)) for r in t_b["rows"]} - {""}
            overlap = len(va & vb)
            if overlap >= 2 and overlap >= 0.5 * min(len(va), len(vb)) and overlap > best_overlap:
                best, best_overlap = (ca, cb), overlap
    return best


_PEOPLE_COLUMN = re.compile(r"\bwho(?:m|se)?\b")
_PERSON_HEADERS = frozenset({"owner", "name", "manager", "employee", "person", "lead", "rep", "representative",
                             "assignee", "contact", "approver", "author", "responsible"})


def _is_person_column(col: Column) -> bool:
    return not col.numeric and not col.is_date and bool(col.raw_tokens & _PERSON_HEADERS)


def _picked(table: dict, winners: list[list[str]], label: Column | None) -> dict:
    """The picked row(s) by header, without sensitive columns, for a follow-up that refers back to them."""
    rows = [{h: _cell(r, i) for i, h in enumerate(table["header"]) if not _SENSITIVE.search(h)} for r in winners]
    return {"winners": rows, "label": label.name if label is not None else None}


def chained_value(result: CalcResult, question: str) -> str | None:
    """What a follow-up's "it" / "they" / "their" refers to, from a calculated answer that picked one row.

    "Who owns the largest deal?" → the Owner ("Sam Ortiz"); "Which department has the largest budget?" → the
    Department; otherwise the row's label ("Umbrella Logistics"). None when the answer picked no single row.
    """
    if len(result.winners) != 1:
        return None
    row = {h: v for h, v in result.winners[0].items() if v and parse_number(v) is None}  # text, not amounts
    q = question.lower()
    if _PEOPLE_COLUMN.search(q):
        people = [h for h in row if set(_tokens(h)) & _PERSON_HEADERS]
        if len(people) > 1:  # "who owns" → Owner, when there is also a Name column
            words = set(_tokens(question)) - _STOP
            people = [h for h in people if any(t.startswith(w[:3]) for w in words for t in _tokens(h))] or people
        if people:
            return row[people[0]]
    if m := re.search(r"\b(?:which|what)\s+([a-z]+)", q):
        noun = _stem(m.group(1))
        named = [h for h in row if noun in set(_tokens(h))]
        if len(named) == 1:
            return row[named[0]]
    return row.get(result.label) if result.label else None


def _cite(chunks: list[RetrievedChunk], table: dict) -> int:
    return next((i for i, c in enumerate(chunks, start=1) if c.doc_id == table["doc_id"] and c.payload.get("sheet")),
                1)


def _cell(row: list[str], index: int) -> str:
    return row[index].strip() if index < len(row) else ""


def _key(row: list[str], group: list[Column]) -> str:
    """"Dave Sales, Commit": the row's values in the grouping columns."""
    return ", ".join(_cell(row, g.index) or "(blank)" for g in group)


def _plural(noun: str | None, n: int) -> str:
    if not noun:
        return "rows"
    return noun + ("s" if not noun.endswith("s") and n != 1 else "")


def _show_date(cell: str) -> str:
    return re.sub(r"[ T]00:00(?::00(?:\.0+)?)?$", "", cell.strip())


def _detail(columns: list[Column], winners: list[list[str]], col: Column, label: Column | None) -> str:
    if len(winners) != 1:
        return ""
    extra = [f"{c.name}: {_show_date(winners[0][c.index]) if c.is_date else winners[0][c.index]}" for c in columns
             if c is not col and c is not label and c.index < len(winners[0]) and winners[0][c.index]
             and not _SENSITIVE.search(c.name)]
    return f" ({'; '.join(extra[:3])})" if extra else ""


# ----------------------------------------------------------------------------- dates and groups
def _date_column(columns: list[Column], question: str) -> Column | None:
    """The date column a question orders by: one whose header shares a word ("closes" / "Expected Close"), or the
    only date column when the question says "when" or "date"."""
    dated = [c for c in columns if c.is_date]
    if not dated:
        return None
    words = {w for w in _tokens(question) if len(w) >= 4}
    named = [c for c in dated if any(_same_root(w, t) for w in words for t in c.raw_tokens if len(t) >= 4)]
    if len(named) == 1:
        return named[0]
    if not named and len(dated) == 1 and re.search(r"\b(?:when|date|dated|deadline|due)\b", question.lower()):
        return dated[0]
    return None


def _same_root(a: str, b: str) -> bool:
    """"closing" / "close", "expires" / "expiry", "starts" / "start": they share all but the last letter of the
    shorter word, and at least 4 letters ("status" / "start" don't)."""
    common = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        common += 1
    return common >= max(4, min(len(a), len(b)) - 1)


_QUARTER = re.compile(r"\bq([1-4])\s*(?:fy\s*)?(\d{4})\b")
_DATE_EXPR = re.compile(
    rf"\b(?P<rel>before|after|by|until|in|during|from|since|on)\s+(?:the\s+)?"
    rf"(?P<what>q[1-4]\s*(?:fy\s*)?\d{{4}}|{_MONTH_RE}(?:\s+\d{{4}})?|\d{{4}})\b")


_RELATIVE = re.compile(
    r"\b(?:(?P<which>this|next|last|previous|coming|current)\s+(?P<unit>week|month|quarter|year)"
    r"|(?:in|within|over|during|for)\s+the\s+(?P<dir>next|last|past|coming)\s+(?P<n>\d{1,3})\s+"
    r"(?P<units>days?|weeks?|months?))\b")
_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
                "November", "December")


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    return date(d.year + y, m + 1, 1)


def _relative_range(m: re.Match, today: date) -> tuple[date, date, str]:
    """[start, end) and how to say it: "this month" -> 2026-12-01..2027-01-01, "this month (December 2026)"."""
    if m["which"]:
        step = {"this": 0, "current": 0, "next": 1, "coming": 1, "last": -1, "previous": -1}[m["which"]]
        unit = m["unit"]
        if unit == "week":
            start = date.fromordinal(today.toordinal() - today.weekday() + 7 * step)
            end = date.fromordinal(start.toordinal() + 7)
            shown = f"week of {start.isoformat()}"
        elif unit == "month":
            start = _add_months(date(today.year, today.month, 1), step)
            end = _add_months(start, 1)
            shown = f"{_MONTH_NAMES[start.month - 1]} {start.year}"
        elif unit == "quarter":
            first = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
            start = _add_months(first, 3 * step)
            end = _add_months(start, 3)
            shown = f"Q{(start.month - 1) // 3 + 1} {start.year}"
        else:
            start, end = date(today.year + step, 1, 1), date(today.year + step + 1, 1, 1)
            shown = str(start.year)
        return start, end, f"{m['which']} {unit} ({shown})"
    n, units = int(m["n"]), m["units"].rstrip("s")
    days = n * {"day": 1, "week": 7, "month": 30}[units]
    if m["dir"] in ("next", "coming"):
        start, end = today, date.fromordinal(today.toordinal() + days + 1)
        shown = f"{today.isoformat()} to {date.fromordinal(end.toordinal() - 1).isoformat()}"
    else:
        start, end = date.fromordinal(today.toordinal() - days), date.fromordinal(today.toordinal() + 1)
        shown = f"{start.isoformat()} to {today.isoformat()}"
    return start, end, f"in the {m['dir']} {n} {m['units']} ({shown})"


def _tied_column(dated: list[Column], q: str, at: int) -> Column | None:
    """The date column the words just before a date phrase name ("deals *closing* this month" -> Expected Close)."""
    before = _tokens(q[:at])[-3:]
    return next((c for c in dated if any(_same_root(w, t) for w in before for t in c.raw_tokens
                                         if len(t) >= 4 and len(w) >= 4)), None)


def _date_filter(question: str, columns: list[Column], today: date | None = None) -> DateFilter | None:
    """"closing in December", "close before 2027", "due in Q1 2027", "closing this month", "in the next 30 days":
    a range on the date column the words before it name. A date phrase not tied to a date column ("the Q4 2026
    pipeline") filters nothing. Relative phrases are read from ``today``."""
    dated = [c for c in columns if c.is_date]
    if not dated:
        return None
    q = question.lower()
    if today is not None and _OVERDUE.search(q):
        # "overdue", "past due", "late": the due-like date column is before today
        due = [c for c in dated if c.raw_tokens & _DUE_WORDS] or (dated if len(dated) == 1 else [])
        if len(due) == 1:
            return DateFilter(due[0].index, None, today, None, f"before today ({today.isoformat()})", overdue=True)
        return None
    if today is not None:
        for m in _RELATIVE.finditer(q):
            col = _tied_column(dated, q, m.start())
            if col is not None:
                start, end, text = _relative_range(m, today)
                return DateFilter(col.index, start, end, None, text)
    for m in _DATE_EXPR.finditer(q):
        col = _tied_column(dated, q, m.start())
        if col is None:
            continue
        rel, what = m["rel"], m["what"].strip()
        month, start, end = None, None, None
        if qm := _QUARTER.match(what):
            year, quarter = int(qm[2]), int(qm[1])
            start = date(year, 3 * quarter - 2, 1)
            end = date(year + (quarter == 4), 1 if quarter == 4 else 3 * quarter + 1, 1)
        elif what.isdigit():
            start, end = date(int(what), 1, 1), date(int(what) + 1, 1, 1)
        else:
            parts = what.split()
            mon = _MONTHS[parts[0][:3]]
            if len(parts) == 2:
                year = int(parts[1])
                start, end = date(year, mon, 1), date(year + (mon == 12), 1 if mon == 12 else mon + 1, 1)
            elif rel in ("in", "during", "on"):
                month = mon
            else:
                continue  # "before March" without a year: which March?
        if rel in ("before", "until", "by"):
            start, end = None, (end if rel == "by" else start)
        elif rel in ("after",):
            start, end = end, None
        elif rel in ("from", "since"):
            end = None
        return DateFilter(col.index, start, end, month, f"{'in' if rel == 'during' else rel} {_title(what)}")
    return None


_OVERDUE = re.compile(r"\b(?:overdue|past\s+(?:its\s+|their\s+)?due|late|missed\s+(?:its\s+|their\s+|the\s+)?"
                      r"(?:deadline|due\s+date|close\s+date)|behind\s+schedule|"
                      # "past their expected close date", "past the deadline"
                      r"past\s+(?:its|their|the)\s+(?:[a-z]+\s+){0,2}(?:date|deadline))\b")
_REMAINDER = re.compile(r"\b(?:left|remaining|remains|unspent|available)\b.*\bafter\b")
_DUE_WORDS = frozenset({"due", "deadline", "close", "end", "expiry", "expire", "expiration", "target", "renewal",
                        "delivery", "completion", "finish"})
# A row whose status or stage says it is finished is never overdue.
_DONE = frozenset({"done", "closed", "complete", "completed", "paid", "won", "lost", "cancelled", "canceled",
                   "resolved", "delivered", "closed won", "closed lost", "shipped"})
_STATUS_WORDS = frozenset({"status", "stage", "state"})


def _not_done(row: list[str], columns: list[Column]) -> bool:
    return not any(_cell(row, c.index).lower() in _DONE for c in columns
                   if not c.numeric and not c.is_date and c.raw_tokens & _STATUS_WORDS)


def _title(what: str) -> str:
    return " ".join(p.upper() if p[0] == "q" else p.capitalize() for p in what.split())


def _group_columns(columns: list[Column], groups: list[str], filters: dict[int, list[str]]) -> list[Column] | None:
    """The text columns named after "per" / "by" / "for each" ("by stage", "per owner", "by owner and stage", at
    most three); never a row value ("owned by Sam Ortiz" filters by Owner, it doesn't group)."""
    found: list[Column] = []
    for phrase in groups:
        words = phrase.split()
        for n in range(len(words), 0, -1):
            head = set(words[:n]) - _STOP
            if not head:
                continue
            hits = [c for c in columns if not c.numeric and not c.is_date and head <= c.raw_tokens]
            if len(hits) == 1 and hits[0].index not in filters:
                if hits[0] not in found:
                    found.append(hits[0])
                break
    return found[:3] or None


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
