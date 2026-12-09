"""Owner migration and durable monthly AI-attempt accounting (SQLite/PostgreSQL)."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.core.config import settings
from app.core.database_backend import connect_postgres, connect_sqlite, is_postgres_url

DATABASE_PATH = Path(__file__).resolve().parents[2] / "receipts.db"
KST = timezone(timedelta(hours=9))


def require_uid(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128:
        raise ValueError("A nonempty, exact authenticated UID is required")
    return value


def connect(database_path=None):
    """Cloud PostgreSQL when DATABASE_URL is set; otherwise the local receipts.db.

    An explicit database_path (tests, offline tools) always means SQLite.
    """
    if database_path is None and is_postgres_url(settings.DATABASE_URL):
        return connect_postgres(settings.DATABASE_URL)
    path = Path(database_path) if database_path is not None else DATABASE_PATH
    # Runtime must never silently create an empty database in another directory.
    return connect_sqlite(path)


def migrate_owner(database_path: Path, owner_uid: str) -> int:
    """Offline, additive migration. Caller must stop the server and back up first."""
    require_uid(owner_uid)
    if owner_uid == "local-dev-user":
        raise ValueError("Use the owner's real Firebase UID")
    with closing(connect(database_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(receipts)")}
        required = {"id", "date", "store_name", "biz_number", "total_amount", "supply_value",
                    "vat", "tax_exempt_amount", "account_code", "item_summary",
                    "payment_method", "card_company", "card_number"}
        if not required <= columns:
            raise ValueError("Unknown receipts schema; no changes were applied")
        connection.execute("CREATE TABLE IF NOT EXISTS cwb_security_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        previous = connection.execute("SELECT value FROM cwb_security_meta WHERE key='legacy_owner_uid'").fetchone()
        if previous is not None and previous[0] != owner_uid:
            raise ValueError("Legacy owner is already assigned; automatic reassignment is forbidden")
        if "owner_uid" not in columns:
            connection.execute("ALTER TABLE receipts ADD COLUMN owner_uid TEXT")
        changed = connection.execute(
            "UPDATE receipts SET owner_uid=? WHERE owner_uid IS NULL OR owner_uid=''", (owner_uid,)
        ).rowcount
        connection.execute("CREATE INDEX IF NOT EXISTS ix_cwb_receipts_owner_id ON receipts(owner_uid,id)")
        connection.execute("""CREATE TABLE IF NOT EXISTS cwb_monthly_usage (
            owner_uid TEXT NOT NULL, period TEXT NOT NULL,
            attempts INTEGER NOT NULL CHECK(attempts >= 0),
            PRIMARY KEY(owner_uid,period))""")
        connection.execute("INSERT OR IGNORE INTO cwb_security_meta(key,value) VALUES('legacy_owner_uid',?)", (owner_uid,))
        return changed


def validate_database(database_path=None):
    with closing(connect(database_path)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(receipts)")}
        if "owner_uid" not in columns:
            raise RuntimeError("Run the offline CWB owner migration before starting the server")
        connection.execute("SELECT owner_uid,period,attempts FROM cwb_monthly_usage LIMIT 0")


def current_period() -> str:
    return datetime.now(KST).strftime("%Y-%m")


def monthly_attempts(owner_uid: str, database_path=None, *, period=None) -> int:
    require_uid(owner_uid)
    with closing(connect(database_path)) as connection:
        row = connection.execute(
            "SELECT attempts FROM cwb_monthly_usage WHERE owner_uid=? AND period=?",
            (owner_uid, period or current_period()),
        ).fetchone()
        return int(row[0]) if row else 0


def consume_attempt(owner_uid: str, limit, database_path=None, *, period=None) -> bool:
    """Atomically consume one AI attempt; None means no app-level quota."""
    require_uid(owner_uid)
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0):
        raise ValueError("Invalid monthly limit")
    period = period or current_period()
    with closing(connect(database_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT attempts FROM cwb_monthly_usage WHERE owner_uid=? AND period=?", (owner_uid, period)
        ).fetchone()
        used = int(row[0]) if row else 0
        if limit is not None and used >= limit:
            return False
        # Qualify the column: PostgreSQL rejects a bare "attempts" here as ambiguous
        # (existing row vs. EXCLUDED); SQLite accepts both forms.
        connection.execute(
            """INSERT INTO cwb_monthly_usage(owner_uid,period,attempts) VALUES(?,?,1)
            ON CONFLICT(owner_uid,period) DO UPDATE SET attempts=cwb_monthly_usage.attempts+1""",
            (owner_uid, period),
        )
        return True
