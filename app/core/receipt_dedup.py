"""Owner-scoped upload idempotency. Additive metadata; original receipts stay intact."""
from contextlib import closing
from datetime import date, time as clock_time
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import time
from uuid import uuid4

# How long an unfinished upload blocks a retry of the same file ("처리 중"). Kept
# short so a crashed, abandoned or slow request never locks the user out for long.
# A later request may take over an expired claim while the first is still
# analyzing; finish() then rejects the first one (its claim token is gone), so the
# same photo is still saved at most once. The app also disables the button while
# a request is running, so a takeover only happens on a deliberate retry.
LEASE_SECONDS = 15


class UploadInProgress(Exception):
    pass


class ReceiptNotFound(Exception):
    pass


def _uid(value):
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128:
        raise ValueError("Invalid owner")
    return value


def _connect(path=None):
    # Same database as the receipts: cloud PostgreSQL or local receipts.db.
    from app.core.receipt_database import connect
    return connect(path)


TABLES = {
    "cwb_dedup_uploads": """CREATE TABLE cwb_dedup_uploads (
        owner_uid TEXT NOT NULL, source_hash TEXT NOT NULL,
        receipt_id INTEGER, claim_token TEXT, started_at REAL,
        PRIMARY KEY(owner_uid, source_hash),
        CHECK ((receipt_id IS NULL AND claim_token IS NOT NULL AND started_at IS NOT NULL)
            OR (receipt_id IS NOT NULL AND claim_token IS NULL AND started_at IS NULL)))""",
    "cwb_dedup_records": """CREATE TABLE cwb_dedup_records (
        receipt_id INTEGER PRIMARY KEY, owner_uid TEXT NOT NULL,
        transaction_key TEXT, analysis_json TEXT NOT NULL,
        UNIQUE(owner_uid, transaction_key))""",
}
TRIGGER = """CREATE TRIGGER cwb_dedup_delete AFTER DELETE ON receipts BEGIN
    DELETE FROM cwb_dedup_uploads WHERE receipt_id=OLD.id AND owner_uid=OLD.owner_uid;
    DELETE FROM cwb_dedup_records WHERE receipt_id=OLD.id AND owner_uid=OLD.owner_uid;
END"""


def migrate(path):
    """Run offline by installer, inside one transaction. No receipt backfill/deletion."""
    with closing(_connect(path)) as con, con:
        if getattr(con, "dialect", "sqlite") == "postgresql":
            # PostgreSQL gets the full schema, trigger included, from one place.
            from app.core.database_backend import ensure_postgres_schema
            ensure_postgres_schema(con)
            return
        con.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in con.execute("PRAGMA table_info(receipts)")}
        if not {"id", "owner_uid", "date", "biz_number", "total_amount", "item_summary"} <= columns:
            raise ValueError("Install the Firebase owner update first")
        for name, ddl in {**TABLES, "cwb_dedup_delete": TRIGGER}.items():
            existing = con.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
            if existing:
                if re.sub(r"\s+", " ", existing[0]).strip() != re.sub(r"\s+", " ", ddl).strip():
                    raise ValueError("Unrecognized dedup schema: " + name)
            else:
                con.execute(ddl)


def file_fingerprint(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(128 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def transaction_key(analysis):
    """Conservative exact comparison of visible identifiers, never fuzzy totals."""
    info = analysis.get("receipt_info", {})
    business = re.sub(r"[\s-]", "", str(info.get("biz_number", "")))
    approval = str(info.get("approval_number", "")).strip().upper()
    day = str(info.get("date", "")).strip()
    paid_at = str(info.get("payment_time", "")).strip()
    kind = info.get("transaction_type", "unknown")
    if not re.fullmatch(r"[0-9]{10}", business) or len(set(business)) == 1:
        return None
    if not re.fullmatch(r"[A-Z0-9]{6,32}", approval) or not any(c.isdigit() for c in approval):
        return None
    if len(set(approval)) == 1 or kind not in {"purchase", "cancel", "refund"}:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        return None
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", paid_at):
        return None
    try:
        date.fromisoformat(day)
        clock_time.fromisoformat(paid_at)
        raw_amount = info.get("total_amount")
        if isinstance(raw_amount, bool):
            return None
        amount = Decimal(str(raw_amount))
        if not amount.is_finite() or amount <= 0:
            return None
    except (ValueError, InvalidOperation):
        return None
    # Preserve time precision: 12:30 is not equated to a guessed 12:30:00.
    parts = ["cwb-transaction-v1", business, day, paid_at, approval, kind, str(amount.normalize())]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode("ascii")).hexdigest()


def _duplicate_receipt(row):
    return {
        "id": int(row["id"]),
        "date": row["date"],
        "store_name": row["store_name"],
        "biz_number": row["biz_number"],
        "total_amount": row["total_amount"],
        "item_summary": row["item_summary"],
    }


BLOCKED_DUPLICATE_MESSAGE = "이미 등록된 영수증입니다 (승인번호/주문번호 일치)"


def _duplicate_warning(duplicate_receipt, parsed_data, kind="similar"):
    """kind: "similar" (may be a re-upload; the user may still save it),
    "same_photo" (this exact file was saved) or "identifier" (same approval or
    order number: blocked, never saved again)."""
    blocked = kind == "identifier"
    return {
        "success": True,
        "message": BLOCKED_DUPLICATE_MESSAGE if blocked
        else "이미 저장된 것으로 보이는 영수증입니다. 확인 후 강제 저장해 주세요.",
        "receipt_id": None,
        "analysis_result": parsed_data,
        "parsed_data": parsed_data,
        "is_duplicate": True,
        "duplicate_kind": kind,
        "duplicate_receipt": duplicate_receipt,
    }


def _existing(con, owner, receipt_id):
    row = con.execute("SELECT r.*, d.analysis_json FROM receipts r JOIN cwb_dedup_records d "
                      "ON d.receipt_id=r.id AND d.owner_uid=r.owner_uid "
                      "WHERE r.id=? AND r.owner_uid=?", (receipt_id, owner)).fetchone()
    if row is None:
        return None
    result = json.loads(row["analysis_json"])
    info = result["receipt_info"]
    for key in ("date", "store_name", "biz_number", "total_amount", "supply_value", "vat",
                "tax_exempt_amount", "payment_method", "card_company", "card_number"):
        if row[key] is not None:
            info[key] = row[key]
    result["classification"]["account_code"] = row["account_code"] or ""
    from app.services.sqlite_receipt_service import item_summary_from_analysis
    old_summary = item_summary_from_analysis(result)
    if row["item_summary"] is not None and row["item_summary"] != old_summary:
        result["items"] = [{"name": row["item_summary"], "price": 0, "is_tax_free": False}]
    return _duplicate_warning(_duplicate_receipt(row), result, "same_photo")


def claim(owner, source_hash, path=None, *, force_save=False):
    """Return (token, None) or (None, existing response); a pending retry costs no AI."""
    _uid(owner)
    if not re.fullmatch(r"[a-f0-9]{64}", source_hash):
        raise ValueError("Invalid upload hash")
    now = time.time()
    with closing(_connect(path)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM cwb_dedup_uploads WHERE owner_uid=? AND source_hash=?",
                          (owner, source_hash)).fetchone()
        if row:
            if row["receipt_id"] is not None:
                if not force_save:
                    response = _existing(con, owner, row["receipt_id"])
                    if response:
                        return None, response
            elif now - row["started_at"] < LEASE_SECONDS:
                raise UploadInProgress()
            con.execute("DELETE FROM cwb_dedup_uploads WHERE owner_uid=? AND source_hash=?", (owner, source_hash))
        token = uuid4().hex
        con.execute("INSERT INTO cwb_dedup_uploads VALUES (?,?,NULL,?,?)", (owner, source_hash, token, now))
        return token, None


def release(owner, source_hash, token, path=None):
    _uid(owner)
    with closing(_connect(path)) as con, con:
        con.execute("DELETE FROM cwb_dedup_uploads WHERE owner_uid=? AND source_hash=? "
                    "AND claim_token=? AND receipt_id IS NULL", (owner, source_hash, token))


def finish(
    owner,
    source_hash,
    token,
    analysis,
    insert_receipt,
    path=None,
    *,
    force_save=False,
    find_duplicate=None,
    find_identifier_match=None,
):
    """Serialize identity lookup + receipt + metadata insert in one SQLite transaction.

    A receipt with the same approval/order number as a saved one is blocked even
    with force_save; other duplicates are warnings the user may override.
    """
    _uid(owner)
    key = transaction_key(analysis)
    with closing(_connect(path)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        valid = con.execute("SELECT 1 FROM cwb_dedup_uploads WHERE owner_uid=? AND source_hash=? "
                            "AND claim_token=? AND receipt_id IS NULL", (owner, source_hash, token)).fetchone()
        if not valid:
            raise UploadInProgress()
        blocked = (
            find_identifier_match(con, analysis, user_id=owner)
            if find_identifier_match is not None
            else None
        )
        duplicate = (
            find_duplicate(con, analysis, user_id=owner)
            if find_duplicate is not None and not force_save and blocked is None
            else None
        )
        match = (
            con.execute(
                "SELECT receipt_id FROM cwb_dedup_records "
                "WHERE owner_uid=? AND transaction_key=?",
                (owner, key),
            ).fetchone()
            if key and not force_save and duplicate is None and blocked is None
            else None
        )
        if blocked is not None:
            # Point this photo at the saved receipt so a re-upload is recognized.
            rid = blocked["id"]
            response = _duplicate_warning(blocked, analysis, "identifier")
        elif duplicate is not None:
            rid = duplicate["id"]
            # The match is only "possibly the same receipt", so the new photo's
            # approval/order numbers must not be pinned on the old row: that
            # would turn a later "save anyway" into a hard identifier block.
            unnumbered = {**analysis, "receipt_info": {
                **analysis.get("receipt_info", {}), "approval_number": "", "order_number": ""}}
            encoded = json.dumps(unnumbered, ensure_ascii=False, allow_nan=False)
            metadata_exists = con.execute(
                "SELECT 1 FROM cwb_dedup_records WHERE receipt_id=? AND owner_uid=?",
                (rid, owner),
            ).fetchone()
            if metadata_exists is None:
                # Legacy rows may predate upload idempotency. Attach only
                # metadata so the same source can be warned without another
                # AI call; no new receipt ledger row is created.
                con.execute(
                    "INSERT INTO cwb_dedup_records VALUES (?,?,NULL,?)",
                    (rid, owner, encoded),
                )
            response = _duplicate_warning(duplicate, analysis)
        elif match:
            row = con.execute(
                "SELECT * FROM receipts WHERE id=? AND owner_uid=?",
                (match[0], owner),
            ).fetchone()
            if row is None:
                raise ValueError("Dedup record ownership mismatch")
            rid = int(row["id"])
            response = _duplicate_warning(_duplicate_receipt(row), analysis, "identifier")
        else:
            # Serialization/validation must succeed before any new ledger row is committed.
            encoded = json.dumps(analysis, ensure_ascii=False, allow_nan=False)
            rid = insert_receipt(con, analysis, user_id=owner)
            # A user-approved duplicate must not collide with the unique exact
            # transaction key. It remains protected by its upload fingerprint.
            stored_key = None if force_save else key
            con.execute("INSERT INTO cwb_dedup_records VALUES (?,?,?,?)", (rid, owner, stored_key, encoded))
            response = {"success": True, "message": "영수증 분석이 완료되었습니다.", "receipt_id": rid,
                        "analysis_result": analysis, "parsed_data": analysis,
                        "duplicate_receipt": None, "is_duplicate": False}
        con.execute("UPDATE cwb_dedup_uploads SET receipt_id=?,claim_token=NULL,started_at=NULL "
                    "WHERE owner_uid=? AND source_hash=? AND claim_token=?", (rid, owner, source_hash, token))
        return response


def replace_analysis(owner, receipt_id, source_hash, analysis, update_receipt, path=None,
                     *, find_identifier_match=None):
    """Re-analysis (e.g. "정밀 분석"): overwrite a saved receipt instead of adding one.

    The receipt row, its stored analysis/transaction key and the photo's upload
    fingerprint are updated in one transaction, so later uploads of the same
    photo or transaction are recognized as this receipt.
    """
    _uid(owner)
    key = transaction_key(analysis)
    encoded = json.dumps(analysis, ensure_ascii=False, allow_nan=False)
    with closing(_connect(path)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM receipts WHERE id=? AND owner_uid=?",
                       (receipt_id, owner)).fetchone() is None:
            raise ReceiptNotFound()
        if find_identifier_match is not None:
            # The receipt being re-read is excluded, so it can be overwritten;
            # another receipt with the same number must not be duplicated.
            other = find_identifier_match(con, analysis, user_id=owner,
                                          exclude_receipt_id=receipt_id)
            if other is not None:
                return _duplicate_warning(other, analysis, "identifier")
        if not update_receipt(con, receipt_id, analysis, user_id=owner):
            raise ReceiptNotFound()
        if key:
            # Another saved receipt already owns this exact transaction: keep the
            # unique key there and leave this one protected by its photo hash.
            taken = con.execute(
                "SELECT 1 FROM cwb_dedup_records WHERE owner_uid=? AND transaction_key=? AND receipt_id<>?",
                (owner, key, receipt_id),
            ).fetchone()
            if taken:
                key = None
        con.execute(
            "INSERT INTO cwb_dedup_records VALUES (?,?,?,?) ON CONFLICT(receipt_id) DO UPDATE SET "
            "owner_uid=excluded.owner_uid, transaction_key=excluded.transaction_key, "
            "analysis_json=excluded.analysis_json",
            (receipt_id, owner, key, encoded),
        )
        con.execute(
            "INSERT INTO cwb_dedup_uploads VALUES (?,?,?,NULL,NULL) ON CONFLICT(owner_uid, source_hash) "
            "DO UPDATE SET receipt_id=excluded.receipt_id, claim_token=NULL, started_at=NULL",
            (owner, source_hash, receipt_id),
        )
    return {"success": True, "message": "정밀 분석 결과로 영수증을 다시 저장했습니다.",
            "receipt_id": receipt_id, "analysis_result": analysis, "parsed_data": analysis,
            "duplicate_receipt": None, "is_duplicate": False}
