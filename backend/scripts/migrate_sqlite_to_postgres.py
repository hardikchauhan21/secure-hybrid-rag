"""Move a SQLite database to PostgreSQL, for going from one API server to several.

    python -m scripts.migrate_sqlite_to_postgres --sqlite data/copilot.db \\
        --postgres postgresql://copilot:secret@db:5432/copilot

Stop the API server first, so nothing is written to SQLite during the copy. The target must be empty: the
script creates the schema (the same one the server creates), refuses to write into tables that already hold
rows, and copies every table in one transaction, so a failure leaves the target unchanged.

Everything is kept as it is: ids, password hashes, sessions, the audit log with its hash chain, answer-cache
vectors. After the copy it checks, per table, that the row count and a digest of every row's values match, and
that the audit chain verifies on PostgreSQL exactly as it did on SQLite (same JWT_SECRET, which the chain key
is derived from). Any difference rolls the copy back. The vector index (Qdrant) is separate and needs no
migration.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

from app.config import Settings
from app.db import Database
from app.services import audit_key_for

BATCH = 500


class MigrationError(RuntimeError):
    pass


def _tables(conn: sqlite3.Connection) -> list[str]:
    """The copilot's tables, parents before the tables that reference them."""
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    parents = {t: {r[2] for r in conn.execute(f"PRAGMA foreign_key_list({t})")} - {t} for t in names}
    ordered: list[str] = []
    while len(ordered) < len(names):
        ready = [t for t in names if t not in ordered and parents[t] <= set(ordered)]
        if not ready:
            raise MigrationError(f"circular foreign keys between {sorted(set(names) - set(ordered))}")
        ordered += ready
    return ordered


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _order(conn: sqlite3.Connection, table: str) -> str:
    keys = [r[1] for r in sorted(conn.execute(f"PRAGMA table_info({table})"), key=lambda r: r[5]) if r[5]]
    return ", ".join(keys) if keys else "rowid"


def _value(value):
    """One value as the digest sees it: the same on both databases (PostgreSQL returns bytes for BYTEA)."""
    if isinstance(value, memoryview):
        value = bytes(value)
    if isinstance(value, bytes):
        return {"b": hashlib.sha256(value).hexdigest()}
    if isinstance(value, float) and value.is_integer():
        return int(value)  # SQLite may keep 12 where PostgreSQL's DOUBLE PRECISION gives 12.0
    return value


def _digest(rows) -> str:
    h = hashlib.sha256()
    for row in rows:
        h.update(json.dumps([_value(v) for v in row], default=str, separators=(",", ":")).encode())
        h.update(b"\n")
    return h.hexdigest()


def migrate(sqlite_path: Path, postgres_url: str, audit_key: bytes, *, log=print) -> dict:
    if not sqlite_path.exists():
        raise MigrationError(f"{sqlite_path} does not exist")
    # Opening it with Database brings an older SQLite file up to the current schema first.
    source_db = Database(sqlite_path, audit_key=audit_key)
    source_chain = source_db.verify_audit_chain()
    if not source_chain["valid"]:
        raise MigrationError(f"the SQLite audit chain doesn't verify (row {source_chain['first_invalid_id']}): "
                             "check that JWT_SECRET is the server's, or investigate before migrating")
    target_db = Database(postgres_url, audit_key=audit_key, pool_size=1)  # creates the schema
    src = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    report: dict = {"tables": {}, "source_audit_chain": source_chain}
    try:
        tables = _tables(src)
        conn = target_db._pg.acquire()
        raw = conn.raw
        try:
            target_cols = {t: target_db._pg.columns(conn, t) for t in tables}
            missing = [t for t in tables if not target_cols[t]]
            if missing:
                raise MigrationError(f"tables missing in PostgreSQL: {missing}")
            busy = [t for t in tables if raw.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()]
            if busy:
                raise MigrationError(f"the target already holds rows in {busy}: migrate into an empty database")
            for table in tables:
                cols = _columns(src, table)
                extra = [c for c in cols if c not in target_cols[table]]
                if extra:
                    raise MigrationError(f"{table}: columns {extra} don't exist in PostgreSQL")
                names = ", ".join(cols)
                insert = f"INSERT INTO {table} ({names}) VALUES ({', '.join(['%s'] * len(cols))})"
                cur = src.execute(f"SELECT {names} FROM {table} ORDER BY {_order(src, table)}")
                count = 0
                with raw.cursor() as pg:
                    while batch := cur.fetchmany(BATCH):
                        pg.executemany(insert, batch)
                        count += len(batch)
                # BIGSERIAL ids continue after the highest copied id, so new rows don't collide
                serial = raw.execute("SELECT pg_get_serial_sequence(%s, 'id')", (table,)).fetchone() \
                    if "id" in target_cols[table] else None
                if serial and serial[0] and count:
                    raw.execute(f"SELECT setval(%s, (SELECT MAX(id) FROM {table}))", (serial[0],))
                report["tables"][table] = count
                log(f"  {table}: {count} rows")
            # verify inside the transaction, so any difference rolls everything back
            for table in tables:
                cols = _columns(src, table)
                order, names = _order(src, table), ", ".join(cols)
                expected = _digest(src.execute(f"SELECT {names} FROM {table} ORDER BY {order}"))
                actual = _digest(raw.execute(f"SELECT {names} FROM {table} ORDER BY {order}").fetchall())
                if expected != actual:
                    raise MigrationError(f"{table}: rows differ after the copy")
            # read back as the server reads it: the chain must verify exactly as it did on SQLite
            target_chain = target_db.verify_audit_chain_on(conn)
            if target_chain != source_chain:
                raise MigrationError(f"the audit chain verifies differently after the copy: {source_chain} -> "
                                     f"{target_chain}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            target_db._pg.release(conn)
    finally:
        src.close()
    report["target_audit_chain"] = target_chain
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sqlite", type=Path, help="the SQLite file (default: the server's SQLITE_PATH)")
    parser.add_argument("--postgres", help="postgresql://… (default: DATABASE_URL)")
    args = parser.parse_args()
    settings = Settings()
    sqlite_path = args.sqlite or settings.sqlite_path
    url = args.postgres or settings.database_url
    if not url or not url.startswith(("postgresql://", "postgres://")):
        parser.error("give --postgres postgresql://… or set DATABASE_URL")
    print(f"Copying {sqlite_path} to PostgreSQL")
    try:
        report = migrate(sqlite_path, url, audit_key_for(settings))
    except MigrationError as exc:
        print(f"Migration failed, nothing was changed: {exc}", file=sys.stderr)
        return 1
    chain = report["target_audit_chain"]
    print(f"Done: {sum(report['tables'].values())} rows in {len(report['tables'])} tables, every table checked.")
    print(f"Audit chain: valid, {chain['checked']} rows checked.")
    print("Next: set DATABASE_URL on every API server and start them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
