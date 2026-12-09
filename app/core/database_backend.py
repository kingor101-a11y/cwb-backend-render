"""SQLite (local) / PostgreSQL (cloud) connections behind one sqlite3-style API.

The receipt code was written against sqlite3: ``?`` placeholders,
``with connection:`` transactions, ``BEGIN IMMEDIATE`` write serialization,
``PRAGMA table_info`` and rows readable by index or column name.
``PostgresConnection`` keeps that interface so the same queries run on
PostgreSQL when ``DATABASE_URL`` is set, while local SQLite is unchanged.
"""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit

# Any constant works; it only has to be the same for every CWB writer.
WRITE_LOCK_KEY = 0x0C3B_0001


def is_postgres_url(url: Optional[str]) -> bool:
    return bool(url) and urlsplit(url).scheme in {"postgres", "postgresql"}


def mask_url(url: str) -> str:
    """Hide the password so a database URL can be printed or logged."""
    parts = urlsplit(url)
    if parts.password is None:
        return url
    netloc = parts.netloc.replace(f":{parts.password}@", ":***@", 1)
    return urlunsplit(parts._replace(netloc=netloc))


def _replace_outside_quotes(sql: str) -> str:
    """Convert sqlite ``?`` placeholders to psycopg ``%s`` (escaping literal %)."""
    out = []
    in_quote = False
    for char in sql:
        if char == "'":
            in_quote = not in_quote
            out.append(char)
        elif char == "%":
            out.append("%%")
        elif char == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(char)
    return "".join(out)


_PRAGMA_TABLE_INFO = re.compile(r"^\s*PRAGMA\s+table_info\(\s*(\w+)\s*\)\s*;?\s*$", re.I)
_INSERT_OR_IGNORE = re.compile(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", re.I)
_BEGIN_IMMEDIATE = re.compile(r"^\s*BEGIN\s+IMMEDIATE\s*;?\s*$", re.I)


def translate_sql(sql: str, params: Sequence[Any] = ()) -> tuple[str, tuple]:
    """Rewrite one sqlite statement for PostgreSQL. Returns (sql, params)."""
    params = tuple(params or ())
    if _BEGIN_IMMEDIATE.match(sql):
        # SQLite serializes writers database-wide; a transaction-scoped
        # advisory lock gives the same guarantee and is released on commit.
        return "SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK_KEY,)
    pragma = _PRAGMA_TABLE_INFO.match(sql)
    if pragma:
        return (
            "SELECT ordinal_position - 1 AS cid, column_name AS name "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "ORDER BY ordinal_position",
            (pragma.group(1),),
        )
    if _INSERT_OR_IGNORE.match(sql):
        sql = _INSERT_OR_IGNORE.sub("INSERT INTO", sql, count=1).rstrip().rstrip(";")
        sql += " ON CONFLICT DO NOTHING"
    return _replace_outside_quotes(sql), params


class Row:
    """Row readable as ``row[0]``, ``row["name"]`` and ``dict(row)``, like sqlite3.Row."""

    __slots__ = ("_names", "_values")

    def __init__(self, names: Sequence[str], values: Sequence[Any]):
        self._names = tuple(names)
        self._values = tuple(values)

    def keys(self):
        return list(self._names)

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._names.index(key)]
        except ValueError:
            raise IndexError(f"No column named {key!r}") from None

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __eq__(self, other):
        if isinstance(other, Row):
            return self._names == other._names and self._values == other._values
        return tuple(self._values) == other

    def __repr__(self):
        return f"Row({dict(zip(self._names, self._values))!r})"


def _row_factory(cursor):
    names = [column.name for column in cursor.description or ()]
    return lambda values: Row(names, values)


class PostgresCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def fetchone(self):
        return self._cursor.fetchone() if self._cursor.description else None

    def fetchall(self):
        return self._cursor.fetchall() if self._cursor.description else []

    def __iter__(self):
        return iter(self.fetchall())


class PostgresConnection:
    """sqlite3.Connection-compatible wrapper around a psycopg 3 connection."""

    dialect = "postgresql"

    def __init__(self, raw):
        self._raw = raw
        # Callers set this for sqlite3; rows are always Row objects here.
        self.row_factory = None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> PostgresCursor:
        translated, values = translate_sql(sql, params)
        cursor = self._raw.cursor()
        cursor.execute(translated, values)
        return PostgresCursor(cursor)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> None:
        translated, _ = translate_sql(sql)
        with self._raw.cursor() as cursor:
            cursor.executemany(translated, [tuple(p) for p in seq_of_params])

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        self._raw.close()

    # sqlite3 semantics: the context manager ends the transaction, not the connection.
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


def connect_postgres(url: str) -> PostgresConnection:
    try:
        import psycopg
    except ImportError as error:  # pragma: no cover - depends on deployment image
        raise RuntimeError("DATABASE_URL is PostgreSQL but psycopg is not installed") from error
    raw = psycopg.connect(url, autocommit=False, row_factory=_row_factory, connect_timeout=15)
    return PostgresConnection(raw)


def connect_sqlite(path, *, create: bool = False) -> sqlite3.Connection:
    mode = "rwc" if create else "rw"
    connection = sqlite3.connect(
        Path(path).resolve().as_uri() + f"?mode={mode}", uri=True, timeout=30
    )
    connection.row_factory = sqlite3.Row
    return connection


def connect_url(url: str, *, create: bool = False):
    """Open ``postgresql://…`` or ``sqlite:///path`` (the latter for tools and tests)."""
    if is_postgres_url(url):
        return connect_postgres(url)
    parts = urlsplit(url)
    if parts.scheme == "sqlite":
        path = url[len("sqlite:///"):] if url.startswith("sqlite:///") else parts.path
        return connect_sqlite(path, create=create)
    raise ValueError("DATABASE_URL must start with postgresql:// or sqlite:///")


def dialect_of(connection) -> str:
    return getattr(connection, "dialect", "sqlite")


def table_names(connection) -> set[str]:
    if dialect_of(connection) == "postgresql":
        query = (
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema()"
        )
    else:
        query = "SELECT name FROM sqlite_master WHERE type = 'table'"
    return {row[0] for row in connection.execute(query).fetchall()}


# Same tables, columns and constraints as the migrated local SQLite database
# (receipt_database.migrate_owner + receipt_dedup.migrate), in PostgreSQL types.
POSTGRES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS receipts (
        id BIGSERIAL PRIMARY KEY,
        date TEXT,
        store_name TEXT,
        biz_number TEXT,
        total_amount DOUBLE PRECISION,
        supply_value DOUBLE PRECISION,
        vat DOUBLE PRECISION,
        tax_exempt_amount DOUBLE PRECISION,
        account_code TEXT,
        item_summary TEXT,
        payment_method TEXT,
        card_company TEXT,
        card_number TEXT,
        owner_uid TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS ix_cwb_receipts_owner_id ON receipts(owner_uid, id)",
    """CREATE TABLE IF NOT EXISTS cwb_security_meta (
        key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS cwb_monthly_usage (
        owner_uid TEXT NOT NULL, period TEXT NOT NULL,
        attempts INTEGER NOT NULL CHECK (attempts >= 0),
        PRIMARY KEY (owner_uid, period))""",
    """CREATE TABLE IF NOT EXISTS cwb_dedup_uploads (
        owner_uid TEXT NOT NULL, source_hash TEXT NOT NULL,
        receipt_id BIGINT, claim_token TEXT, started_at DOUBLE PRECISION,
        PRIMARY KEY (owner_uid, source_hash),
        CHECK ((receipt_id IS NULL AND claim_token IS NOT NULL AND started_at IS NOT NULL)
            OR (receipt_id IS NOT NULL AND claim_token IS NULL AND started_at IS NULL)))""",
    """CREATE TABLE IF NOT EXISTS cwb_dedup_records (
        receipt_id BIGINT PRIMARY KEY, owner_uid TEXT NOT NULL,
        transaction_key TEXT, analysis_json TEXT NOT NULL,
        UNIQUE (owner_uid, transaction_key))""",
    # Archive written by a past one-off duplicate repair; kept for history only.
    """CREATE TABLE IF NOT EXISTS cwb_confirmed_duplicate_repairs (
        repair_key TEXT PRIMARY KEY, owner_uid TEXT NOT NULL,
        kept_receipt_id BIGINT NOT NULL, archived_receipt_id BIGINT NOT NULL,
        archived_at TEXT NOT NULL, archive_json TEXT NOT NULL)""",
    """CREATE OR REPLACE FUNCTION cwb_dedup_delete() RETURNS trigger AS $$
    BEGIN
        DELETE FROM cwb_dedup_uploads WHERE receipt_id = OLD.id AND owner_uid = OLD.owner_uid;
        DELETE FROM cwb_dedup_records WHERE receipt_id = OLD.id AND owner_uid = OLD.owner_uid;
        RETURN OLD;
    END $$ LANGUAGE plpgsql""",
    "DROP TRIGGER IF EXISTS cwb_dedup_delete ON receipts",
    """CREATE TRIGGER cwb_dedup_delete AFTER DELETE ON receipts
        FOR EACH ROW EXECUTE FUNCTION cwb_dedup_delete()""",
)


def ensure_postgres_schema(connection: PostgresConnection) -> None:
    """Create the CWB tables if missing. Idempotent; never drops data."""
    with connection._raw.cursor() as cursor:
        for statement in POSTGRES_SCHEMA:
            cursor.execute(statement)
