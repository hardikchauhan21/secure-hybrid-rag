"""PostgreSQL behind the same interface as SQLite, for running several API servers on one database.

The data layer is written as plain SQL in SQLite's dialect (``app/db.py`` and the modules that call
``Database.connect()``). Rather than keeping two copies of every query, a connection from :class:`PgPool` accepts
that SQL and translates what differs:

* ``?`` placeholders become ``%s`` (and a literal ``%`` becomes ``%%``);
* ``INSERT OR IGNORE`` becomes ``ON CONFLICT DO NOTHING``, ``INSERT OR REPLACE`` an upsert on the table's primary
  key (read from the catalogue);
* ``json_extract(col, '$.key')`` becomes ``col::jsonb ->> 'key'``, two-argument ``MAX``/``MIN`` become
  ``GREATEST``/``LEAST``, ``LIKE`` (case-insensitive in SQLite) becomes ``ILIKE``;
* ``BEGIN IMMEDIATE``, which serialises audit-log writers so the hash chain never forks, becomes a transaction
  advisory lock: the same guarantee across servers;
* the schema: ``INTEGER PRIMARY KEY AUTOINCREMENT`` → ``BIGSERIAL``, ``INTEGER`` → ``BIGINT``, ``REAL`` →
  ``DOUBLE PRECISION``.

Rows support ``row[0]``, ``row["name"]`` and ``dict(row)`` like ``sqlite3.Row``; numbers come back as ``int`` and
``float`` (never ``Decimal``), so values read back hash the same way for the audit chain. A unique-constraint
violation raises :class:`IntegrityError`, a subclass of ``sqlite3.IntegrityError``, so callers handle both
databases alike. The whole test suite runs against both (``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import queue
import re
import sqlite3
import threading
from decimal import Decimal
from typing import Any

AUDIT_LOCK = 727_170  # pg_advisory_xact_lock key for audit-log writers


class IntegrityError(sqlite3.IntegrityError):
    """A PostgreSQL constraint violation, catchable as ``sqlite3.IntegrityError``."""


# ------------------------------------------------------------------ SQL translation
_STRING_OR_MARK = re.compile(r"'(?:[^']|'')*'|\?|%")
_JSON_EXTRACT = re.compile(r"json_extract\(\s*([\w.]+)\s*,\s*'\$\.(\w+)'\s*\)", re.I)
_INSERT_OR = re.compile(r"^\s*INSERT\s+OR\s+(IGNORE|REPLACE)\s+INTO\s+(\w+)\s*\(([^)]*)\)", re.I | re.S)


def _split_args(text: str) -> list[str] | None:
    """Top-level comma-separated arguments of ``text`` (which starts just after an opening parenthesis), or None
    if the call isn't closed."""
    depth, args, start, quote = 0, [], 0, False
    for i, ch in enumerate(text):
        if ch == "'":
            quote = not quote
        elif quote:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                args.append(text[start:i])
                return [*args, text[i + 1:]]  # the last item is the rest of the statement
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(text[start:i])
            start = i + 1
    return None


def _scalar_min_max(sql: str) -> str:
    """SQLite's two-argument MAX(a, b) / MIN(a, b) are GREATEST / LEAST in PostgreSQL."""
    out, pos = [], 0
    for m in re.finditer(r"\b(MAX|MIN)\(", sql, re.I):
        if m.start() < pos:
            continue
        parts = _split_args(sql[m.end():])
        if parts is None or len(parts) < 3:  # an aggregate: one argument (+ the rest)
            continue
        args, rest = parts[:-1], parts[-1]
        name = "GREATEST" if m.group(1).upper() == "MAX" else "LEAST"
        out.append(sql[pos:m.start()] + f"{name}({','.join(args)})")
        pos = len(sql) - len(rest)
    return "".join(out) + sql[pos:]


def translate(sql: str, primary_keys: dict[str, list[str]], *, has_params: bool) -> str:
    """One statement in SQLite's dialect, rewritten for PostgreSQL."""
    if re.fullmatch(r"\s*BEGIN\s+IMMEDIATE\s*;?\s*", sql, re.I):
        return f"SELECT pg_advisory_xact_lock({AUDIT_LOCK})"
    sql = _JSON_EXTRACT.sub(lambda m: f"({m.group(1)}::jsonb ->> '{m.group(2)}')", sql)
    sql = re.sub(r"\bIFNULL\(", "COALESCE(", sql, flags=re.I)
    # SQLite's null-safe "a IS NOT b" / "a IS b"
    sql = re.sub(r"\bIS\s+NOT\s+(?!NULL\b)", "IS DISTINCT FROM ", sql, flags=re.I)
    sql = re.sub(r"\bIS\s+(?!NOT\b|NULL\b|DISTINCT\b|TRUE\b|FALSE\b)", "IS NOT DISTINCT FROM ", sql, flags=re.I)
    sql = re.sub(r"(?<![\w])LIKE(?![\w])", "ILIKE", sql)
    sql = _scalar_min_max(sql)
    m = _INSERT_OR.match(sql)
    if m:
        kind, table, cols = m.group(1).upper(), m.group(2), [c.strip() for c in m.group(3).split(",")]
        sql = f"INSERT INTO {table}({', '.join(cols)})" + sql[m.end():]
        if kind == "IGNORE":
            sql += " ON CONFLICT DO NOTHING"
        else:
            keys = primary_keys.get(table.lower())
            if not keys:
                raise ValueError(f"INSERT OR REPLACE into {table}: no primary key known")
            update = [c for c in cols if c.lower() not in keys]
            sql += f" ON CONFLICT ({', '.join(keys)}) " + (
                "DO UPDATE SET " + ", ".join(f"{c}=EXCLUDED.{c}" for c in update) if update else "DO NOTHING")

    def mark(match: re.Match) -> str:
        token = match.group(0)
        if token == "?":
            return "%s"
        if token == "%":
            return "%%" if has_params else "%"
        return token.replace("%", "%%") if has_params else token  # psycopg reads % inside literals too

    return _STRING_OR_MARK.sub(mark, sql)


def translate_schema(schema: str) -> list[str]:
    """SQLite DDL as PostgreSQL statements."""
    schema = re.sub(r"--[^\n]*", "", schema)
    schema = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "BIGSERIAL PRIMARY KEY", schema, flags=re.I)
    schema = re.sub(r"\bINTEGER\b", "BIGINT", schema)
    schema = re.sub(r"\bREAL\b", "DOUBLE PRECISION", schema)
    schema = re.sub(r"\bBLOB\b", "BYTEA", schema)
    return [s.strip() for s in schema.split(";") if s.strip()]


# ------------------------------------------------------------------ rows and cursors
class Row(tuple):
    """A result row usable like ``sqlite3.Row``: by position, by column name, and with ``dict(row)``."""

    _names: tuple[str, ...]

    def __new__(cls, values, names):
        row = super().__new__(cls, values)
        row._names = names
        return row

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return tuple.__getitem__(self, self._names.index(key))
            except ValueError:
                raise IndexError(f"no column {key!r}") from None
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self._names)


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, memoryview):
        return bytes(value)
    return value


class Cursor:
    def __init__(self, cur):
        self._cur = cur
        self._names = tuple(d.name for d in cur.description) if cur.description else ()

    def _row(self, values) -> Row:
        return Row([_plain(v) for v in values], self._names)

    def fetchone(self) -> Row | None:
        values = self._cur.fetchone() if self._names else None
        return self._row(values) if values is not None else None

    def fetchall(self) -> list[Row]:
        return [self._row(v) for v in self._cur.fetchall()] if self._names else []

    def __iter__(self):
        return iter(self.fetchall())

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    @property
    def description(self):
        return self._cur.description


class Connection:
    """The subset of ``sqlite3.Connection`` the data layer uses."""

    def __init__(self, raw, primary_keys: dict[str, list[str]]):
        self.raw = raw
        self._keys = primary_keys

    def execute(self, sql: str, params: Any = None) -> Cursor:
        import psycopg

        params = tuple(params) if params is not None else None
        statement = translate(sql, self._keys, has_params=bool(params))
        try:
            return Cursor(self.raw.execute(statement, params or None))
        except psycopg.errors.IntegrityError as exc:
            raise IntegrityError(str(exc)) from exc

    def executemany(self, sql: str, seq) -> Cursor:
        import psycopg

        rows = [tuple(p) for p in seq]
        statement = translate(sql, self._keys, has_params=True)
        cur = self.raw.cursor()
        try:
            if rows:
                cur.executemany(statement, rows)
        except psycopg.errors.IntegrityError as exc:
            raise IntegrityError(str(exc)) from exc
        return Cursor(cur)

    def executescript(self, script: str) -> None:
        for statement in translate_schema(script):
            self.raw.execute(statement)

    def commit(self) -> None:
        self.raw.commit()

    def rollback(self) -> None:
        self.raw.rollback()


# ------------------------------------------------------------------ pool
class PgPool:
    """A small thread-safe pool: each ``Database.connect()`` borrows one connection for one transaction."""

    def __init__(self, url: str, *, size: int = 10):
        import psycopg  # optional dependency: only needed with DATABASE_URL
        from psycopg.adapt import Dumper

        class BoolAsInt(Dumper):  # SQLite stores booleans as 0 / 1, and so does this schema
            oid = psycopg.postgres.types["int8"].oid

            def dump(self, obj):
                return b"1" if obj else b"0"

        self._psycopg = psycopg
        self._dumper = BoolAsInt
        self.url = url
        self.size = size
        self._idle: queue.LifoQueue = queue.LifoQueue()
        self._lock = threading.Lock()
        self._open = 0
        self.primary_keys: dict[str, list[str]] = {}

    def _new(self):
        raw = self._psycopg.connect(self.url, autocommit=False)
        raw.adapters.register_dumper(bool, self._dumper)
        return raw

    def acquire(self) -> Connection:
        try:
            raw = self._idle.get_nowait()
        except queue.Empty:
            with self._lock:
                grow = self._open < self.size
                if grow:
                    self._open += 1
            if grow:
                try:
                    raw = self._new()
                except Exception:
                    with self._lock:
                        self._open -= 1
                    raise
            else:
                raw = self._idle.get(timeout=30)
        if raw.closed:
            raw = self._new()
        return Connection(raw, self.primary_keys)

    def release(self, conn: Connection) -> None:
        if conn.raw.closed:
            with self._lock:
                self._open -= 1
            return
        self._idle.put(conn.raw)

    def load_primary_keys(self, conn: Connection) -> None:
        rows = conn.execute(
            "SELECT tc.table_name, kcu.column_name FROM information_schema.table_constraints tc"
            " JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name"
            " AND tc.table_schema = kcu.table_schema"
            " WHERE tc.constraint_type = 'PRIMARY KEY' AND tc.table_schema = current_schema()"
            " ORDER BY tc.table_name, kcu.ordinal_position").fetchall()
        keys: dict[str, list[str]] = {}
        for table, column in rows:
            keys.setdefault(table.lower(), []).append(column.lower())
        self.primary_keys.clear()
        self.primary_keys.update(keys)

    def columns(self, conn: Connection, table: str) -> set[str]:
        return {r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema()"
            " AND table_name = ?", (table,)).fetchall()}

    def close(self) -> None:
        while True:
            try:
                self._idle.get_nowait().close()
            except queue.Empty:
                break
