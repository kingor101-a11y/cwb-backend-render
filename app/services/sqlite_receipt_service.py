"""SQLite persistence and Excel export for the CWB receipt application."""

import calendar
from copy import copy
import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from collections import defaultdict
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd
from openpyxl.worksheet.datavalidation import DataValidation
from app.core.database_backend import table_names
from app.core.receipt_database import connect, require_uid


BASE_DIR = Path(__file__).resolve().parents[2]
DATABASE_PATH = BASE_DIR / "receipts.db"
EXCEL_DIR = BASE_DIR / "excel_results"
EDITABLE_FIELDS = {
    "date",
    "store_name",
    "biz_number",
    "total_amount",
    "supply_value",
    "vat",
    "tax_exempt_amount",
    "account_code",
    "item_summary",
    "payment_method",
    "card_company",
    "card_number",
}
DEDUCTION_RATE_OPTIONS = (
    "우대(9/109)",
    "일반(8/108)",
    "법인(6/106)",
)
PERIOD_TYPES = ("monthly", "h1", "h2", "yearly", "all")


class ReceiptDateRequired(ValueError):
    """An unreadable receipt date must never become the upload date."""


class PeriodReceiptsNotFound(ValueError):
    """No stored receipts matched a valid requested export period."""


def normalize_receipt_date(value: Any) -> Optional[str]:
    """Return a receipt date as YYYY-MM-DD without changing stored rows."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if value is None:
        return None

    text = str(value).strip()
    match = re.search(
        r"(?P<year>\d{4})\s*(?:년|[-./])\s*"
        r"(?P<month>\d{1,2})\s*(?:월|[-./])\s*"
        r"(?P<day>\d{1,2})\s*일?",
        text,
    )
    if not match:
        return None

    try:
        parsed = date(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
        )
    except ValueError:
        return None
    return parsed.strftime("%Y-%m-%d")


def normalize_duplicate_biz_number(value: Any) -> str:
    """Normalize a business number for owner-scoped duplicate warnings."""
    return re.sub(r"[-\s]", "", str(value or "").strip())


def normalize_duplicate_store_name(value: Any) -> str:
    """Remove legal-name markers and whitespace used inconsistently by OCR."""
    return re.sub(r"\(주\)|주식회사|\s+", "", str(value or "").strip())


def _duplicate_amount(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _normalize_approval(value: Any) -> str:
    """Approval and order numbers: ignore spaces/hyphens and letter case."""
    return re.sub(r"[\s-]", "", str(value or "")).upper()


def _normalize_payment_time(value: Any) -> str:
    """'9:05' -> '09:05', '9:05:07' -> '09:05:07'; anything else -> ''."""
    match = re.match(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?", str(value or ""))
    if not match:
        return ""
    hhmm = f"{int(match.group(1)):02d}:{match.group(2)}"
    return f"{hhmm}:{match.group(3)}" if match.group(3) else hhmm


def _has_identifiers(ids: tuple) -> bool:
    """True when an approval number or an order number is known."""
    return bool(ids[0] or ids[1])


def _duplicate_summary(row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "date": row["date"],
        "store_name": row["store_name"],
        "biz_number": row["biz_number"],
        "total_amount": row["total_amount"],
        "item_summary": row["item_summary"],
    }


def _receipt_identifiers(info: Any) -> tuple:
    """(approval number, order number, payment time) used to tell receipts apart."""
    info = info if isinstance(info, dict) else {}
    return (
        _normalize_approval(info.get("approval_number")),
        _normalize_approval(info.get("order_number")),
        _normalize_payment_time(info.get("payment_time")),
    )


def _recorded_info(analysis_json: Any) -> Dict[str, Any]:
    try:
        info = json.loads(analysis_json or "{}").get("receipt_info") or {}
    except (TypeError, ValueError, AttributeError):
        info = {}
    return info if isinstance(info, dict) else {}


def _recorded_identifiers(analysis_json: Any) -> tuple:
    return _receipt_identifiers(_recorded_info(analysis_json))


# 결제 증빙이 아닌 문서: 같은 거래의 카드 영수증과 따로 올라오면 지출이 두 번 잡힐 수 있다.
STATEMENT_DOC_TYPES = ("거래명세서", "세금계산서", "계산서", "주문내역")
# 명세서 날짜와 결제일은 며칠 다를 수 있다(발급일·이체일).
STATEMENT_PAYMENT_DAYS = 5


def _is_statement(info: Any) -> bool:
    return isinstance(info, dict) and str(info.get("document_type") or "").strip() in STATEMENT_DOC_TYPES


def _document_kind(info: Any) -> str:
    """Which paper of a deal this is: payment proof, statement, (tax) invoice or order page.

    One purchase can arrive as several of them (e.g. 거래명세서 + 전자계산서 + 이체 확인),
    so two documents of different kinds may be the same expense.
    """
    if not _is_statement(info):
        return "영수증"
    kind = str(info.get("document_type")).strip()
    return "계산서" if kind == "세금계산서" else kind


def _document_number(info: Any) -> str:
    return _normalize_approval(info.get("document_number")) if isinstance(info, dict) else ""


def _same_vendor(biz_a: Any, store_a: Any, biz_b: Any, store_b: Any) -> bool:
    """Business number when both have one, else the store name."""
    a, b = normalize_duplicate_biz_number(biz_a), normalize_duplicate_biz_number(biz_b)
    if a and b:
        return a == b
    name = normalize_duplicate_store_name(store_a)
    return bool(name) and name == normalize_duplicate_store_name(store_b)


def find_identifier_match(
    connection,
    analysis_result,
    *,
    user_id: str,
    exclude_receipt_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Saved receipt of this owner with the same approval OR order number.

    Numbers are compared without spaces/hyphens and case. The date, amount and
    store do not matter: the same number means the same transaction, which is
    never saved twice. exclude_receipt_id leaves out the receipt being
    re-analyzed so it can be overwritten.
    """
    require_uid(user_id)
    info = analysis_result.get("receipt_info", {})
    approval, order, _ = _receipt_identifiers(info)
    document = _document_number(info)
    if not (approval or order or document) or "cwb_dedup_records" not in table_names(connection):
        return None
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        """
        SELECT r.id, r.date, r.store_name, r.biz_number, r.total_amount, r.item_summary,
               d.analysis_json
        FROM receipts r
        JOIN cwb_dedup_records d ON d.receipt_id = r.id AND d.owner_uid = r.owner_uid
        WHERE r.owner_uid = ?
        ORDER BY r.id ASC
        """,
        (user_id,),
    ).fetchall()
    for row in rows:
        if exclude_receipt_id is not None and int(row["id"]) == int(exclude_receipt_id):
            continue
        existing_info = _recorded_info(row["analysis_json"])
        existing_approval, existing_order, _ = _receipt_identifiers(existing_info)
        if (approval and approval == existing_approval) or (order and order == existing_order):
            return _duplicate_summary(row)
        # 같은 거래명세서(발급번호)를 다시 찍어 올린 경우. 번호는 업체마다 따로 매기니 판매처도 같아야 한다.
        if document and document == _document_number(existing_info) and _same_vendor(
            info.get("biz_number"), info.get("store_name"), row["biz_number"], row["store_name"]
        ):
            return _duplicate_summary(row)
    return None


def find_duplicate_receipt(
    connection,
    analysis_result,
    *,
    user_id: str,
) -> Optional[Dict[str, Any]]:
    """Possible re-upload of an older receipt (a warning, not a block).

    Same approval/order numbers are handled by find_identifier_match. Here, two
    receipts that both carry an approval or order number are never warned
    about: if the numbers differed they are separate purchases even with the
    same date, total and store. Only when one side has no number at all (e.g.
    receipts saved before numbers were stored) do date + total + vendor decide.
    The vendor is the business number when both have one, else the store name.
    """
    require_uid(user_id)
    info = analysis_result.get("receipt_info", {})
    receipt_date = normalize_receipt_date(info.get("date"))
    amount = _duplicate_amount(info.get("total_amount"))
    if receipt_date is None or amount is None:
        return None

    incoming_biz = normalize_duplicate_biz_number(info.get("biz_number"))
    incoming_store = normalize_duplicate_store_name(info.get("store_name"))
    incoming_ids = _receipt_identifiers(info)
    incoming_statement = _is_statement(info)
    incoming_kind = _document_kind(info)
    incoming_document = _document_number(info)
    day = date.fromisoformat(receipt_date)
    first_day = (day - timedelta(days=STATEMENT_PAYMENT_DAYS)).isoformat()
    last_day = (day + timedelta(days=STATEMENT_PAYMENT_DAYS)).isoformat()
    connection.row_factory = sqlite3.Row
    # Approval/order numbers and time live in the analysis kept for each receipt.
    has_records = "cwb_dedup_records" in table_names(connection)
    analysis_column = "d.analysis_json" if has_records else "NULL"
    records_join = (
        "LEFT JOIN cwb_dedup_records d ON d.receipt_id = r.id AND d.owner_uid = r.owner_uid"
        if has_records else ""
    )
    rows = connection.execute(
        f"""
        SELECT r.id, r.date, r.store_name, r.biz_number, r.total_amount, r.item_summary,
               {analysis_column} AS analysis_json
        FROM receipts r {records_join}
        WHERE r.owner_uid = ? AND substr(r.date, 1, 10) BETWEEN ? AND ?
        ORDER BY r.id ASC
        """,
        (user_id, first_day, last_day),
    ).fetchall()

    for row in rows:
        if _duplicate_amount(row["total_amount"]) != amount:
            continue
        existing_info = _recorded_info(row["analysis_json"])
        if incoming_kind != _document_kind(existing_info):
            # 거래명세서·계산서·주문내역·카드 영수증 중 서로 다른 두 서류: 같은 거래일 수 있다.
            # 번호는 서로 달라도 되고 날짜는 며칠 차이 나도 되니, 금액·판매처가 같으면 확인을 받는다.
            if _same_vendor(info.get("biz_number"), info.get("store_name"),
                            row["biz_number"], row["store_name"]):
                return _duplicate_summary(row)
            continue
        if str(row["date"] or "")[:10] != receipt_date:
            continue
        if incoming_statement and incoming_document and _document_number(existing_info) \
                and incoming_document != _document_number(existing_info):
            continue  # 발급번호가 다른 명세서 두 장은 다른 거래
        existing_ids = _receipt_identifiers(existing_info)
        if _has_identifiers(incoming_ids) and _has_identifiers(existing_ids):
            continue
        existing_biz = normalize_duplicate_biz_number(row["biz_number"])
        if incoming_biz and existing_biz:
            same_vendor = incoming_biz == existing_biz
        else:
            existing_store = normalize_duplicate_store_name(row["store_name"])
            same_vendor = bool(incoming_store) and incoming_store == existing_store
        if same_vendor:
            return _duplicate_summary(row)
    return None


RECEIPT_ANALYSIS_COLUMNS = (
    "date", "store_name", "biz_number", "total_amount", "supply_value",
    "vat", "tax_exempt_amount", "account_code", "item_summary",
    "payment_method", "card_company", "card_number",
)


def item_summary_from_analysis(analysis_result) -> str:
    """품목 요약: 앞 5개 품목 이름, 적립금·할인을 썼으면 그 금액을 덧붙인다."""
    items = analysis_result.get("items", []) or []
    summary = ", ".join(
        str(item.get("name", ""))
        for item in items[:5]
        if isinstance(item, dict) and item.get("name")
    )
    info = analysis_result.get("receipt_info", {}) or {}
    discount = _duplicate_amount(info.get("discount_amount")) if isinstance(info, dict) else None
    if discount is not None and discount > 0:
        note = f"적립금·할인 {int(discount):,}원 차감"
        summary = f"{summary} ({note})" if summary else note
    return summary


def receipt_values_from_analysis(analysis_result) -> tuple:
    """Receipt column values (RECEIPT_ANALYSIS_COLUMNS order) from an AI analysis."""
    info = analysis_result.get("receipt_info", {})
    classification = analysis_result.get("classification", {})
    items = analysis_result.get("items", [])
    normalized_date = normalize_receipt_date(info.get("date"))
    if normalized_date is None:
        raise ReceiptDateRequired()

    item_summary = item_summary_from_analysis(analysis_result)
    card_company = next((
        str(info.get(field_name)).strip()
        for field_name in ("card_company", "card_issuer", "issuer", "card_name")
        if info.get(field_name) and str(info.get(field_name)).strip()
    ), "")
    card_number = next((
        str(info.get(field_name)).strip()
        for field_name in ("card_number", "card_no", "masked_card_number", "cardNumber")
        if info.get(field_name) and str(info.get(field_name)).strip()
    ), "")

    return (
        normalized_date,
        info.get("store_name", ""),
        info.get("biz_number", ""),
        info.get("total_amount", 0) or 0,
        info.get("supply_value", 0) or 0,
        info.get("vat", 0) or 0,
        info.get("tax_exempt_amount", 0) or 0,
        classification.get("account_code", ""),
        item_summary,
        info.get("payment_method", ""),
        card_company,
        card_number,
    )


def insert_analysis_result(connection, analysis_result, *, user_id):
    """Insert using the caller's transaction, including dedup metadata atomically."""
    require_uid(user_id)
    values = receipt_values_from_analysis(analysis_result)
    cursor = connection.execute(
        f"""
        INSERT INTO receipts ({', '.join(RECEIPT_ANALYSIS_COLUMNS)}, owner_uid)
        VALUES ({', '.join('?' for _ in RECEIPT_ANALYSIS_COLUMNS)}, ?)
        RETURNING id
        """,
        (*values, user_id),
    )
    # RETURNING works on SQLite 3.35+ and PostgreSQL (which has no lastrowid).
    return int(cursor.fetchone()[0])


def update_analysis_result(connection, receipt_id, analysis_result, *, user_id) -> bool:
    """Overwrite a saved receipt with a new analysis (caller's transaction)."""
    require_uid(user_id)
    values = receipt_values_from_analysis(analysis_result)
    cursor = connection.execute(
        f"UPDATE receipts SET {', '.join(f'{c} = ?' for c in RECEIPT_ANALYSIS_COLUMNS)} "
        "WHERE id = ? AND owner_uid = ?",
        (*values, receipt_id, user_id),
    )
    return cursor.rowcount == 1


def save_analysis_result(analysis_result, database_path=None, *, user_id):
    """Compatibility entry point for trusted internal callers (no source file)."""
    connection = connect(database_path)
    try:
        rid = insert_analysis_result(connection, analysis_result, user_id=user_id)
        connection.commit()
        return rid
    finally:
        connection.close()


def list_receipts(
    year: Optional[int] = None,
    month: Optional[int] = None,
    database_path: Optional[Path] = None,
    *,
    user_id: str,
) -> List[Dict[str, Any]]:
    """Read only the authenticated owner's receipts."""
    require_uid(user_id)
    connection = connect(database_path)
    try:
        connection.row_factory = sqlite3.Row
        rows = [dict(row) for row in connection.execute(
            "SELECT * FROM receipts WHERE owner_uid=? ORDER BY id ASC", (user_id,)
        ).fetchall()]
    finally:
        connection.close()

    if year is None or month is None:
        return rows

    selected = []
    for row in rows:
        normalized = normalize_receipt_date(row.get("date"))
        if normalized is None:
            continue
        parsed = datetime.strptime(normalized, "%Y-%m-%d")
        if parsed.year == year and parsed.month == month:
            selected.append(row)
    return selected


def _period_bounds(
    period_type: str,
    year: Optional[int] = None,
    month: Optional[int] = None,
):
    """Validate a period request and return its inclusive date bounds."""
    normalized_type = str(period_type or "").strip().lower()
    if normalized_type not in PERIOD_TYPES:
        raise ValueError(
            "period_type은 monthly, h1, h2, yearly, all 중 하나여야 합니다."
        )
    if normalized_type == "all":
        return normalized_type, None, None

    if year is None:
        raise ValueError(f"{normalized_type} 기간에는 year가 필요합니다.")
    if year < 1 or year > 9999:
        raise ValueError("year는 1부터 9999까지입니다.")

    if normalized_type == "monthly":
        if month is None:
            raise ValueError("monthly 기간에는 month가 필요합니다.")
        if month < 1 or month > 12:
            raise ValueError("month는 1부터 12까지입니다.")
        last_day = calendar.monthrange(year, month)[1]
        return normalized_type, date(year, month, 1), date(year, month, last_day)
    if normalized_type == "h1":
        return normalized_type, date(year, 1, 1), date(year, 6, 30)
    if normalized_type == "h2":
        return normalized_type, date(year, 7, 1), date(year, 12, 31)
    return normalized_type, date(year, 1, 1), date(year, 12, 31)


def filter_receipts_by_period(
    receipts: Iterable[Dict[str, Any]],
    period_type: str,
    year: Optional[int] = None,
    month: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Filter by the ISO YYYY-MM-DD prefix stored at the start of receipt dates."""
    normalized_type, start_date, end_date = _period_bounds(
        period_type,
        year=year,
        month=month,
    )
    receipt_list = list(receipts)
    if normalized_type == "all":
        return receipt_list

    selected = []
    for receipt in receipt_list:
        date_prefix = str(receipt.get("date") or "").strip()[:10]
        try:
            receipt_date = date.fromisoformat(date_prefix)
        except ValueError:
            continue
        if start_date <= receipt_date <= end_date:
            selected.append(receipt)
    return selected


def list_receipts_for_period(
    period_type: str,
    year: Optional[int] = None,
    month: Optional[int] = None,
    database_path: Optional[Path] = None,
    *,
    user_id: str,
) -> List[Dict[str, Any]]:
    """Read an owner's receipts and restrict them to a validated export period."""
    _period_bounds(period_type, year=year, month=month)
    receipts = list_receipts(database_path=database_path, user_id=user_id)
    return filter_receipts_by_period(
        receipts,
        period_type,
        year=year,
        month=month,
    )


def _period_label(period_type: str, year: Optional[int], month: Optional[int]) -> str:
    normalized_type, _, _ = _period_bounds(period_type, year=year, month=month)
    if normalized_type == "monthly":
        return f"{year}년 {month}월"
    if normalized_type == "h1":
        return f"{year}년 상반기"
    if normalized_type == "h2":
        return f"{year}년 하반기"
    if normalized_type == "yearly":
        return f"{year}년 연간"
    return "전체 기간"


def _period_filename_prefix(
    period_type: str,
    year: Optional[int],
    month: Optional[int],
) -> str:
    normalized_type, _, _ = _period_bounds(period_type, year=year, month=month)
    if normalized_type == "monthly":
        return f"{year}년_{month}월_지출정리"
    if normalized_type == "h1":
        return f"{year}년_상반기_지출정리"
    if normalized_type == "h2":
        return f"{year}년_하반기_지출정리"
    if normalized_type == "yearly":
        return f"{year}년_연간_지출정리"
    return "전체지출내역"


def update_receipt_by_id(
    receipt_id: int,
    fields: Dict[str, Any],
    database_path: Optional[Path] = None,
    *,
    user_id: str,
) -> bool:
    require_uid(user_id)
    updates = {key: value for key, value in fields.items() if key in EDITABLE_FIELDS}
    if not updates:
        return False
    assignments = ", ".join(f"{field} = ?" for field in updates)
    connection = connect(database_path)
    try:
        cursor = connection.execute(
            f"UPDATE receipts SET {assignments} WHERE id = ? AND owner_uid = ?",
            (*updates.values(), receipt_id, user_id),
        )
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


def delete_receipt_by_id(
    receipt_id: int,
    database_path: Optional[Path] = None,
    *,
    user_id: str,
) -> bool:
    require_uid(user_id)
    connection = connect(database_path)
    try:
        cursor = connection.execute("DELETE FROM receipts WHERE id = ? AND owner_uid = ?", (receipt_id, user_id))
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


HISTORY_COLUMNS = (
    "id", "date", "store_name", "biz_number", "total_amount",
    "supply_value", "vat", "tax_exempt_amount", "account_code",
    "item_summary", "payment_method", "card_company",
)
# receipt_dedup.py metadata tables that may hold a receipt_id reference.
DEDUP_TABLES = ("cwb_dedup_uploads", "cwb_dedup_records")


class InvalidReceiptUpdate(ValueError):
    pass


def list_receipts_by_owner(
    connection: sqlite3.Connection,
    owner_uid: str,
    year: Optional[int] = None,
    month: Optional[int] = None,
    keyword: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Owner-scoped history, newest first, filtered by normalized date and keyword."""
    require_uid(owner_uid)
    query = f"SELECT {', '.join(HISTORY_COLUMNS)} FROM receipts WHERE owner_uid = ?"
    params: List[Any] = [owner_uid]
    needle = (keyword or "").strip()
    if needle:
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        query += " AND (store_name LIKE ? ESCAPE '\\' OR item_summary LIKE ? ESCAPE '\\')"
        params.extend([like, like])

    entries = []
    for row in connection.execute(query, params).fetchall():
        item = dict(row)
        # Legacy rows store dates as "2026.07.10" or "2026년 7월 10일".
        normalized = normalize_receipt_date(item.get("date"))
        if year is not None:
            if normalized is None or int(normalized[:4]) != year:
                continue
            if month is not None and int(normalized[5:7]) != month:
                continue
        entries.append((normalized or "", item["id"], item))
    entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [item for _, _, item in entries]


def update_receipt_by_owner(
    connection: sqlite3.Connection,
    receipt_id: int,
    owner_uid: str,
    updates: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Apply editable fields to the owner's receipt; None when it is not theirs."""
    require_uid(owner_uid)
    filtered = {k: v for k, v in updates.items() if k in EDITABLE_FIELDS and v is not None}
    if "date" in filtered:
        normalized = normalize_receipt_date(filtered["date"])
        if normalized is None:
            raise InvalidReceiptUpdate("결제일자는 YYYY-MM-DD 형식으로 입력해 주세요.")
        filtered["date"] = normalized
    with connection:
        if filtered:
            set_clause = ", ".join(f"{col} = ?" for col in filtered)
            connection.execute(
                f"UPDATE receipts SET {set_clause} WHERE id = ? AND owner_uid = ?",
                (*filtered.values(), receipt_id, owner_uid),
            )
        row = connection.execute(
            f"SELECT {', '.join(HISTORY_COLUMNS)} FROM receipts WHERE id = ? AND owner_uid = ?",
            (receipt_id, owner_uid),
        ).fetchone()
    return dict(row) if row else None


def delete_receipt_by_owner(
    connection: sqlite3.Connection,
    receipt_id: int,
    owner_uid: str,
) -> bool:
    """Delete the owner's receipt and its dedup metadata in one transaction."""
    require_uid(owner_uid)
    with connection:
        row = connection.execute(
            "SELECT id FROM receipts WHERE id = ? AND owner_uid = ?",
            (receipt_id, owner_uid),
        ).fetchone()
        if not row:
            return False
        existing = table_names(connection)
        for table in DEDUP_TABLES:
            if table in existing:
                connection.execute(
                    f"DELETE FROM {table} WHERE receipt_id = ? AND owner_uid = ?",
                    (receipt_id, owner_uid),
                )
        connection.execute(
            "DELETE FROM receipts WHERE id = ? AND owner_uid = ?",
            (receipt_id, owner_uid),
        )
    return True


def _excel_date_sort_key(receipt: Dict[str, Any]):
    """Chronological dates first; unknown dates last. Stable sort preserves ties."""
    normalized = normalize_receipt_date(receipt.get("date"))
    return (normalized is None, normalized or "")


def _excel_money(value):
    """Unknown/invalid money is not silently treated as zero."""
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _excel_sum(values):
    values = list(values)
    return None if any(value is None for value in values) else sum(values, Decimal(0))


def _excel_value(number):
    if number is None:
        return "확인 필요"
    return int(number) if number == number.to_integral_value() else float(number)


def normalize_deduction_rate(rate: str) -> str:
    """Return the exact label used by the workbook deduction-rate dropdown."""
    mapping = {
        "9/109": "우대(9/109)",
        "8/108": "일반(8/108)",
        "6/106": "법인(6/106)",
    }
    normalized = str(rate or "").strip()
    return mapping.get(
        normalized,
        normalized if normalized in DEDUCTION_RATE_OPTIONS else "우대(9/109)",
    )


def _deduction_fraction(rate: str):
    """Return (label, numerator, denominator); unknown rates are rejected."""
    text = str(rate or "").strip()
    label = normalize_deduction_rate(text)
    if text != label and label.find(f"({text})") == -1:
        raise ValueError("공제율은 9/109, 8/108, 6/106 중 하나여야 합니다.")
    numerator, denominator = re.search(r"\((\d+)/(\d+)\)", label).groups()
    return label, Decimal(numerator), Decimal(denominator)


def _stats_money(value: Any) -> int:
    """Parse "12,000원"-style amounts; unreadable values count as 0."""
    if value is None or isinstance(value, bool):
        return 0
    text = re.sub(r"[,\s원]", "", str(value))
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return 0
    if not number.is_finite():
        return 0
    return int(number.quantize(Decimal(1), rounding=ROUND_HALF_UP))


_EXEMPT_FOOD = re.compile(r"우유|생두|달걀|계란|생과일|냉동\s*과일|채소|야채|레몬|라임|딸기|바나나")


def is_deemed_target(account: Any, items: Any) -> bool:
    """Whether a receipt's exempt amount counts toward the deemed input credit.

    Cups and milk bought together are filed under one account, so 소모품비 also
    counts when the receipt lists an exempt food. Only the exempt part is used.
    """
    account = str(account or "").strip()
    return account == "재료비" or (
        account == "소모품비" and bool(_EXEMPT_FOOD.search(str(items or ""))))


def get_expense_stats_by_owner(
    connection: sqlite3.Connection,
    owner_uid: str,
    year: int,
    month: Optional[int] = None,
    deduction_rate: str = "9/109",
) -> Dict[str, Any]:
    """Monthly, per-account and taxable/exempt spending for one owner's year."""
    require_uid(owner_uid)
    if month is not None and not 1 <= month <= 12:
        raise ValueError("월은 1~12 사이여야 합니다.")
    rate_label, numerator, denominator = _deduction_fraction(deduction_rate)

    rows = connection.execute(
        "SELECT date, total_amount, supply_value, vat, tax_exempt_amount, account_code, item_summary "
        "FROM receipts WHERE owner_uid = ?",
        (owner_uid,),
    ).fetchall()

    monthly_totals = {m: 0 for m in range(1, 13)}
    monthly_counts = {m: 0 for m in range(1, 13)}
    categories: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {"total_amount": 0, "count": 0}
    )
    sums = {"total_amount": 0, "supply_value": 0, "vat": 0, "tax_exempt_amount": 0}
    deemed_target = 0
    receipt_count = 0
    undated_count = 0

    for row in rows:
        normalized = normalize_receipt_date(row["date"])
        if normalized is None:
            undated_count += 1
            continue
        if int(normalized[:4]) != year:
            continue
        row_month = int(normalized[5:7])
        amount = _stats_money(row["total_amount"])

        # The yearly trend always covers all 12 months of the selected year.
        monthly_totals[row_month] += amount
        monthly_counts[row_month] += 1
        if month is not None and row_month != month:
            continue

        exempt = _stats_money(row["tax_exempt_amount"])
        account = str(row["account_code"] or "").strip() or "기타"
        receipt_count += 1
        sums["total_amount"] += amount
        sums["supply_value"] += _stats_money(row["supply_value"])
        sums["vat"] += _stats_money(row["vat"])
        sums["tax_exempt_amount"] += exempt
        # Refunds and cancellations (negative amounts) reduce the target too,
        # matching the 면세내역 sheet's SUMIF in the Excel export.
        if exempt != 0 and is_deemed_target(account, row["item_summary"]):
            deemed_target += exempt
        categories[account]["total_amount"] += amount
        categories[account]["count"] += 1

    total = sums["total_amount"]
    by_category = [
        {
            "account_code": account,
            **values,
            "ratio": round(values["total_amount"] / total * 100, 1) if total > 0 else 0.0,
        }
        for account, values in sorted(
            categories.items(), key=lambda entry: (-entry[1]["total_amount"], entry[0])
        )
    ]
    credit = (Decimal(deemed_target) * numerator / denominator).quantize(
        Decimal(1), rounding=ROUND_DOWN
    )

    return {
        "year": year,
        "month": month,
        "deduction_rate": f"{numerator}/{denominator}",
        "deduction_rate_label": rate_label,
        "undated_count": undated_count,
        "summary": {
            **sums,
            "deemed_target_amount": deemed_target,
            "estimated_deemed_credit": int(credit),
            "receipt_count": receipt_count,
        },
        "by_month": [
            {"month": m, "total_amount": monthly_totals[m], "count": monthly_counts[m]}
            for m in range(1, 13)
        ],
        "by_category": by_category,
    }


def _copy_excel_style(source, target) -> None:
    """Copy an adjacent report cell's visual style without sharing style objects."""
    target.font = copy(source.font)
    target.fill = copy(source.fill)
    target.border = copy(source.border)
    target.alignment = copy(source.alignment)
    target.protection = copy(source.protection)
    target.number_format = source.number_format


def add_deemed_tax_to_summary(
    ws_summary,
    deduction_rate: str = "우대(9/109)",
    *,
    exempt_max_row: int = 1,
) -> int:
    """Append the deduction selector, eligible amount, and estimated credit."""
    from openpyxl.styles import Alignment

    deduction_rate = normalize_deduction_rate(deduction_rate)
    rate_row = ws_summary.max_row + 1
    eligible_amount_row = rate_row + 1
    credit_row = eligible_amount_row + 1

    ws_summary.cell(row=rate_row, column=1, value="의제매입 공제율")
    ws_summary.cell(row=rate_row, column=2, value=deduction_rate)
    ws_summary.cell(
        row=rate_row,
        column=3,
        value="드롭다운에서 본인 사업자 유형에 맞게 선택",
    )

    validation = DataValidation(
        type="list",
        formula1='"우대(9/109),일반(8/108),법인(6/106)"',
        allow_blank=False,
    )
    validation.error = "목록에 있는 공제율을 선택해 주세요."
    validation.errorTitle = "공제율 확인"
    validation.prompt = "사업자 유형에 맞는 공제율을 선택해 주세요."
    validation.promptTitle = "의제매입 공제율"
    validation.showErrorMessage = True
    validation.showInputMessage = True
    ws_summary.add_data_validation(validation)
    validation.add(f"B{rate_row}")

    ws_summary.cell(row=eligible_amount_row, column=1, value="의제매입 대상 금액")
    eligible_amount_cell = ws_summary.cell(
        row=eligible_amount_row,
        column=2,
        value=(
            f'=SUMIF(면세내역!K2:K{exempt_max_row},"O",'
            f'면세내역!D2:D{exempt_max_row})'
            if exempt_max_row >= 2
            else 0
        ),
    )
    ws_summary.cell(
        row=eligible_amount_row,
        column=3,
        value="면세내역에서 의제매입 대상(O)으로 선택한 금액 합계",
    )

    ws_summary.cell(row=credit_row, column=1, value="예상 의제매입 공제세액")
    credit_cell = ws_summary.cell(
        row=credit_row,
        column=2,
        value=(
            f'=ROUNDDOWN(B{eligible_amount_row}*'
            f'IF(B{rate_row}="우대(9/109)",9/109,'
            f'IF(B{rate_row}="일반(8/108)",8/108,6/106)),0)'
        ),
    )
    ws_summary.cell(
        row=credit_row,
        column=3,
        value="의제매입 대상 금액 × 선택 공제율 (원 미만 절사)",
    )

    style_source_row = max(2, rate_row - 1)
    for target_row in (rate_row, eligible_amount_row, credit_row):
        for column in range(1, 4):
            _copy_excel_style(
                ws_summary.cell(row=style_source_row, column=column),
                ws_summary.cell(row=target_row, column=column),
            )
        ws_summary.row_dimensions[target_row].height = 36

    ws_summary.cell(row=rate_row, column=2).alignment = Alignment(
        horizontal="center",
        vertical="center",
        wrap_text=True,
    )
    for amount_cell in (eligible_amount_cell, credit_cell):
        amount_cell.number_format = "#,##0"
        amount_cell.alignment = Alignment(
            horizontal="right",
            vertical="center",
            indent=1,
        )
    ws_summary.print_area = ws_summary.dimensions
    return rate_row


def add_deemed_tax_to_exempt_sheet(ws_exempt, summary_rate_row: int) -> int:
    """Add per-receipt eligibility choices and their estimated credits."""
    from openpyxl.styles import Alignment

    eligible_col = ws_exempt.max_column + 1
    credit_col = eligible_col + 1
    eligible_header = ws_exempt.cell(
        row=1,
        column=eligible_col,
        value="의제매입 대상",
    )
    credit_header = ws_exempt.cell(row=1, column=credit_col, value="예상 공제액")
    _copy_excel_style(ws_exempt.cell(row=1, column=eligible_col - 1), eligible_header)
    _copy_excel_style(eligible_header, credit_header)

    eligible_letter = eligible_header.column_letter

    for row in range(2, ws_exempt.max_row + 1):
        eligible = is_deemed_target(ws_exempt.cell(row=row, column=5).value,
                                    ws_exempt.cell(row=row, column=6).value)
        eligible_cell = ws_exempt.cell(
            row=row,
            column=eligible_col,
            value="O" if eligible else "X",
        )
        _copy_excel_style(ws_exempt.cell(row=row, column=5), eligible_cell)
        eligible_cell.alignment = Alignment(
            horizontal="center",
            vertical="center",
            wrap_text=True,
        )

        formula = (
            f'=IF({eligible_letter}{row}="O",'
            f'ROUNDDOWN(D{row}*IF(요약!$B${summary_rate_row}="우대(9/109)",'
            f'9/109,IF(요약!$B${summary_rate_row}="일반(8/108)",'
            f'8/108,6/106)),0),0)'
        )
        cell = ws_exempt.cell(row=row, column=credit_col, value=formula)
        _copy_excel_style(ws_exempt.cell(row=row, column=4), cell)
        cell.number_format = "#,##0"
        cell.alignment = Alignment(
            horizontal="right",
            vertical="center",
            wrap_text=True,
            indent=1,
        )

    if ws_exempt.max_row >= 2:
        validation = DataValidation(
            type="list",
            formula1='"O,X"',
            allow_blank=False,
        )
        validation.error = "O 또는 X를 선택해 주세요."
        validation.errorTitle = "의제매입 대상 확인"
        validation.prompt = "의제매입 대상이면 O, 아니면 X를 선택해 주세요."
        validation.promptTitle = "의제매입 대상"
        validation.showErrorMessage = True
        validation.showInputMessage = True
        ws_exempt.add_data_validation(validation)
        validation.add(f"{eligible_letter}2:{eligible_letter}{ws_exempt.max_row}")

    ws_exempt.column_dimensions[eligible_letter].width = 18
    ws_exempt.column_dimensions[credit_header.column_letter].width = 18
    ws_exempt.auto_filter.ref = ws_exempt.dimensions
    ws_exempt.print_area = ws_exempt.dimensions
    return credit_col


def add_deemed_tax_to_detail_sheet(ws_detail, exempt_max_row: int) -> int:
    """Link detail rows to the eligibility choices and credits on exempt rows."""
    from openpyxl.styles import Alignment

    eligible_col = ws_detail.max_column + 1
    credit_col = eligible_col + 1
    eligible_header = ws_detail.cell(
        row=1,
        column=eligible_col,
        value="의제매입 대상",
    )
    credit_header = ws_detail.cell(row=1, column=credit_col, value="예상 공제액")
    _copy_excel_style(ws_detail.cell(row=1, column=eligible_col - 1), eligible_header)
    _copy_excel_style(eligible_header, credit_header)

    for row in range(2, ws_detail.max_row + 1):
        if exempt_max_row >= 2:
            eligible_value = (
                f'=IF(G{row}<=0,"-",IFERROR('
                f'INDEX(면세내역!$K$2:$K${exempt_max_row},'
                f'MATCH({row},면세내역!$I$2:$I${exempt_max_row},0)),"-"))'
            )
            credit_value = (
                f'=IF(G{row}<=0,0,IFERROR('
                f'INDEX(면세내역!$L$2:$L${exempt_max_row},'
                f'MATCH({row},면세내역!$I$2:$I${exempt_max_row},0)),0))'
            )
        else:
            eligible_value = "-"
            credit_value = 0

        eligible_cell = ws_detail.cell(
            row=row,
            column=eligible_col,
            value=eligible_value,
        )
        _copy_excel_style(ws_detail.cell(row=row, column=11), eligible_cell)
        eligible_cell.alignment = Alignment(
            horizontal="center",
            vertical="center",
            wrap_text=True,
        )

        credit_cell = ws_detail.cell(
            row=row,
            column=credit_col,
            value=credit_value,
        )
        _copy_excel_style(ws_detail.cell(row=row, column=7), credit_cell)
        credit_cell.number_format = "#,##0"
        credit_cell.alignment = Alignment(
            horizontal="right",
            vertical="center",
            wrap_text=True,
            indent=1,
        )

    ws_detail.column_dimensions[eligible_header.column_letter].width = 18
    ws_detail.column_dimensions[credit_header.column_letter].width = 18
    ws_detail.auto_filter.ref = ws_detail.dimensions
    ws_detail.print_area = ws_detail.dimensions
    return credit_col


def _deemed_tax_results(book, summary_rate_row: int) -> Dict[str, Dict[str, Any]]:
    """Download-time results of the deemed-tax formulas, keyed by sheet and cell."""
    summary, exempt, detail = book["요약"], book["면세내역"], book["상세내역"]
    _, numerator, denominator = _deduction_fraction(summary.cell(summary_rate_row, 2).value)

    def credit(amount):
        return int((amount * numerator / denominator).quantize(Decimal(1), rounding=ROUND_DOWN))

    exempt_results, by_detail_row = {}, {}
    eligible_total = Decimal(0)
    for row in range(2, exempt.max_row + 1):
        amount = _excel_money(exempt.cell(row, 4).value)
        eligible = exempt.cell(row, 11).value
        if amount is not None:
            row_credit = credit(amount) if eligible == "O" else 0
            exempt_results[f"L{row}"] = row_credit
            if eligible == "O":
                eligible_total += amount
            by_detail_row.setdefault(exempt.cell(row, 9).value, (eligible, row_credit))

    detail_results = {}
    if exempt.max_row >= 2:
        for row in range(2, detail.max_row + 1):
            exempt_amount = detail.cell(row, 7).value
            if exempt_amount is None or (type(exempt_amount) in (int, float) and exempt_amount <= 0):
                eligible, row_credit = "-", 0
            else:
                eligible, row_credit = by_detail_row.get(row, ("-", 0))
            detail_results[f"L{row}"] = eligible
            detail_results[f"M{row}"] = row_credit

    target = _excel_value(eligible_total)
    return {
        "요약": {f"B{summary_rate_row + 1}": target,
                 f"B{summary_rate_row + 2}": credit(eligible_total)},
        "면세내역": exempt_results,
        "상세내역": detail_results,
    }


def _store_formula_results(file_path: Path, sheet_order: List[str], results) -> None:
    """Write cached formula results so previewers that never recalculate show them.

    openpyxl saves formulas with an empty <v/>; Excel still recalculates on open
    (fullCalcOnLoad), but mobile/web previews display only the cached value.
    """
    import zipfile
    from xml.sax.saxutils import escape

    def fill(xml: str, values: Dict[str, Any]) -> str:
        def replace(match):
            value = values.get(match.group(1))
            if value is None:
                return match.group(0)
            attrs, formula = match.group(2), match.group(3)
            if isinstance(value, str):
                return f'<c r="{match.group(1)}"{attrs} t="str">{formula}<v>{escape(value)}</v></c>'
            return f'<c r="{match.group(1)}"{attrs}>{formula}<v>{value}</v></c>'

        return re.sub(r'<c r="([A-Z]+\d+)"((?: s="\d+")?)>(<f>.*?</f>)<v ?/></c>', replace, xml)

    parts = {f"xl/worksheets/sheet{index}.xml": results[title]
             for index, title in enumerate(sheet_order, start=1) if title in results}
    temp_path = file_path.with_suffix(".tmp")
    with zipfile.ZipFile(file_path) as source, zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename in parts:
                data = fill(data.decode("utf-8"), parts[item.filename]).encode("utf-8")
            target.writestr(item, data)
    temp_path.replace(file_path)


def _excel_tax_tables(detail_rows):
    """Snapshot report from recorded amounts, not a tax-deductibility decision."""
    taxable, exempt, review = [], [], []
    totals, supplies, vats, exemptions, unresolved_amounts = [], [], [], [], []
    for source_row, row in enumerate(detail_rows, start=2):
        raw = [row.get(key) for key in ("총결제액", "공급가액", "부가세", "면세액")]
        total, supply, vat, tax_free = numbers = [_excel_money(value) for value in raw]
        notes = []
        unresolved = None
        if any(value is None for value in numbers):
            notes.append("금액이 비어 있거나 숫자로 읽을 수 없어 합계 확인 필요")
        else:
            unresolved = Decimal(0)
            full_exempt = total != 0 and vat == 0 and tax_free == total
            if full_exempt and supply != 0:
                notes.append("전액 면세인데 공급가액에도 금액이 기록됨. 과세 공급가액에서 제외")
            elif total != supply + vat + tax_free:
                notes.append("총결제액과 공급가액+부가세+면세액이 일치하지 않음")
            if vat == 0 and total != tax_free:
                notes.append("부가세가 0으로 기록되어 과세/면세 구분 확인 필요")
                if abs(tax_free) <= abs(total) and total * tax_free >= 0:
                    unresolved = total - tax_free
            if vat != 0 and supply == 0:
                notes.append("부가세가 있지만 공급가액이 0으로 기록됨")
            if any(value != 0 and total * value < 0 for value in (supply, vat, tax_free)):
                notes.append("결제금액과 세부 금액의 부호가 달라 원본 확인 필요")

        total_supply = None if vat is None else (supply if vat != 0 else Decimal(0))
        totals.append(total)
        supplies.append(total_supply)
        vats.append(vat)
        exemptions.append(tax_free)
        unresolved_amounts.append(unresolved)
        common = {key: row[key] for key in ("결제일시", "상호명", "사업자번호")}
        context = {
            "계정과목": row["계정과목"], "품목(영수증 전체)": row["품목"],
            "결제수단": row["결제수단"], "카드사": row["카드사"],
            "상세내역 행": source_row, "확인사항": " / ".join(notes),
        }
        if vat is not None and vat != 0:
            taxable.append({
                **common, "과세 공급가액": _excel_value(supply), "부가세액": _excel_value(vat),
                "과세 결제금액": _excel_value(None if supply is None else supply + vat), **context,
            })
        if tax_free is not None and tax_free != 0:
            exempt.append({**common, "면세금액": _excel_value(tax_free), **context})
        if notes:
            review.append({**row, "구분 확인 필요금액": _excel_value(unresolved),
                           "상세내역 행": source_row, "확인사항": " / ".join(notes)})

    total, supply, vat, tax_free, unresolved = map(
        _excel_sum, (totals, supplies, vats, exemptions, unresolved_amounts))
    components = (total, supply, vat, tax_free, unresolved)
    difference = None if any(value is None for value in components) else total - supply - vat - tax_free - unresolved
    entries = [
        ("총 지출액", _excel_value(total), "저장된 총결제액 합계 (원)"),
        ("과세 공급가액", _excel_value(supply), "부가세가 기재된 영수증의 공급가액 합계. 확인필요 항목은 원본 대조"),
        ("부가세액", _excel_value(vat), "저장된 부가세 합계. 공제 가능액이나 납부세액을 확정한 값은 아님"),
        ("면세금액", _excel_value(tax_free), "저장된 면세액만 합산 (원)"),
        ("구분 확인 필요금액", _excel_value(unresolved), "부가세가 0으로 기록되어 과세/면세 구분을 확인할 금액 (원)"),
        ("금액 집계 차이", _excel_value(difference), "총 지출액 - 과세 공급가액 - 부가세액 - 면세금액 - 구분 확인 필요금액"),
        ("영수증 건수", len(detail_rows), "과세와 면세가 섞인 영수증도 한 건으로 집계"),
        ("확인 필요 건수", len(review), "확인필요 시트의 원본 금액과 확인사항을 검토"),
        ("구분 기준", "", "과세/면세 혼합 영수증은 두 시트에 해당 금액만 각각 표시. 품목은 영수증 전체 내용"),
        ("자료 수정", "", "다운로드 시점의 집계표입니다. 앱에서 영수증을 수정한 뒤 다시 내려받으세요."),
    ]
    summary = [{"항목": label, "금액 / 건수": value, "설명": note} for label, value, note in entries]
    return summary, taxable, exempt, review


def _format_tax_report(writer):
    """Format the added report tabs; preserve the existing detail table layout."""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.page import PageMargins

    for sheet in writer.book.worksheets:
        # Receipt text is untrusted data, never an Excel formula.
        for cells in sheet.iter_rows(min_row=2):
            for cell in cells:
                if cell.data_type == 'f':
                    cell.data_type = 's'
        if sheet.title == "상세내역":
            continue
        sheet.sheet_view.showGridLines = False
        for cell in sheet[1]:
            cell.font = Font(name="Calibri", size=11, bold=True)
            cell.fill = PatternFill("solid", fgColor="F2F2F2")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.row_dimensions[1].height = 32
        for cells in sheet.iter_rows(min_row=2):
            for cell in cells:
                is_number = type(cell.value) in (int, float)
                cell.font = Font(name="Calibri", size=11)
                cell.alignment = Alignment(vertical="center", wrap_text=True,
                                           horizontal="right" if is_number else "left",
                                           indent=1 if is_number else 0)
                if is_number:
                    digits = max(0, -Decimal(str(cell.value)).normalize().as_tuple().exponent)
                    amount_format = '#,##0' + ('.' + '0' * digits if digits else '')
                    cell.number_format = f'{amount_format};[Red]({amount_format});0'
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_margins = PageMargins(left=0.25, right=0.25, top=0.25, bottom=0.25)
        sheet.print_options.horizontalCentered = True
        sheet.print_area = sheet.dimensions
        if sheet.title == "요약":
            for col, width in (("A", 29), ("B", 22), ("C", 88)):
                sheet.column_dimensions[col].width = width
            for row in range(2, sheet.max_row + 1):
                sheet.row_dimensions[row].height = 36
                sheet.cell(row, 2).alignment = Alignment(horizontal="right", vertical="center", indent=1)
            for cell in sheet[2]:
                font = copy(cell.font); font.bold = True; cell.font = font
            for row in (8, 9):
                sheet.cell(row, 2).number_format = '#,##0"건"'
        else:
            sheet.freeze_panes = "D2"
            sheet.print_title_rows = "1:1"
            sheet.auto_filter.ref = sheet.dimensions
            for cell in sheet[1]:
                title = str(cell.value)
                width = 19
                if title == "결제일시": width = 15
                elif title == "상호명": width = 25
                elif title in ("품목", "품목(영수증 전체)"): width = 48
                elif title == "확인사항": width = 66
                elif title == "상세내역 행": width = 13
                elif title in ("계정과목", "결제수단", "카드사"): width = 14
                sheet.column_dimensions[cell.column_letter].width = width
            for row in range(2, sheet.max_row + 1):
                sheet.row_dimensions[row].height = 72


def create_excel_file(
    receipts: Iterable[Dict[str, Any]],
    filename_prefix: str,
    deduction_rate: str = "우대(9/109)",
) -> Path:
    """Generate the CWB date-sorted tax summary and recorded receipt details."""
    receipt_list = sorted(receipts, key=_excel_date_sort_key)
    if not receipt_list:
        raise ValueError("해당 기간에 저장된 데이터가 없습니다.")

    detail_rows = []
    for receipt in receipt_list:
        detail_rows.append({
            "결제일시": receipt.get("date", ""),
            "상호명": receipt.get("store_name", ""),
            "사업자번호": receipt.get("biz_number", ""),
            "총결제액": receipt.get("total_amount", 0),
            "공급가액": receipt.get("supply_value", 0),
            "부가세": receipt.get("vat", 0),
            "면세액": receipt.get("tax_exempt_amount", 0),
            "계정과목": receipt.get("account_code", ""),
            "품목": receipt.get("item_summary", ""),
            "결제수단": receipt.get("payment_method", ""),
            "카드사": receipt.get("card_company", ""),
        })
    summary, taxable, exempt, review = _excel_tax_tables(detail_rows)

    EXCEL_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{filename_prefix}_{datetime.now().strftime('%H%M%S%f')}.xlsx"
    file_path = EXCEL_DIR / filename
    with pd.ExcelWriter(file_path, engine="openpyxl") as writer:
        pd.DataFrame(summary).to_excel(
            writer, sheet_name="요약", index=False
        )
        pd.DataFrame(detail_rows).to_excel(
            writer, sheet_name="상세내역", index=False
        )
        common = ["결제일시", "상호명", "사업자번호"]
        context = ["계정과목", "품목(영수증 전체)", "결제수단", "카드사", "상세내역 행", "확인사항"]
        pd.DataFrame(taxable, columns=common + ["과세 공급가액", "부가세액", "과세 결제금액"] + context).to_excel(
            writer, sheet_name="과세내역", index=False)
        pd.DataFrame(exempt, columns=common + ["면세금액"] + context).to_excel(
            writer, sheet_name="면세내역", index=False)
        pd.DataFrame(review, columns=list(detail_rows[0]) + ["구분 확인 필요금액", "상세내역 행", "확인사항"]).to_excel(
            writer, sheet_name="확인필요", index=False)
        _format_tax_report(writer)
        exempt_sheet = writer.book["면세내역"]
        summary_rate_row = add_deemed_tax_to_summary(
            writer.book["요약"],
            deduction_rate=deduction_rate,
            exempt_max_row=exempt_sheet.max_row,
        )
        add_deemed_tax_to_exempt_sheet(
            exempt_sheet,
            summary_rate_row=summary_rate_row,
        )
        add_deemed_tax_to_detail_sheet(
            writer.book["상세내역"],
            exempt_max_row=exempt_sheet.max_row,
        )
        formula_results = _deemed_tax_results(writer.book, summary_rate_row)
        sheet_order = list(writer.book.sheetnames)
    _store_formula_results(file_path, sheet_order, formula_results)
    return file_path


def create_period_excel_file(
    period_type: str = "monthly",
    year: Optional[int] = None,
    month: Optional[int] = None,
    deduction_rate: str = "우대(9/109)",
    database_path: Optional[Path] = None,
    *,
    user_id: str,
) -> Path:
    """Query a validated period and generate the standard CWB workbook."""
    stored_receipts = list_receipts_for_period(
        period_type,
        year=year,
        month=month,
        database_path=database_path,
        user_id=user_id,
    )
    if not stored_receipts:
        label = _period_label(period_type, year, month)
        raise PeriodReceiptsNotFound(f"{label}에 저장된 데이터가 없습니다.")
    return create_excel_file(
        stored_receipts,
        _period_filename_prefix(period_type, year, month),
        deduction_rate=deduction_rate,
    )
