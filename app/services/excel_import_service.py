"""Import a spreadsheet that lists many receipts (one row = one receipt).

No AI is involved: columns are recognized by their Korean headers. The user
checks the preview first, then only the chosen rows are saved.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import csv
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
import hashlib
import io
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional
import zipfile

from app.core.receipt_database import connect, require_uid
from app.models.receipt import ExcelImportRow, ReceiptAnalysisResult
from app.services.ai_service import _NTS_NUMBER
from app.services.sqlite_receipt_service import (
    STATEMENT_PAYMENT_DAYS,
    _document_number,
    _duplicate_amount,
    _duplicate_summary,
    _has_identifiers,
    _receipt_identifiers,
    _recorded_info,
    _same_vendor,
    insert_analysis_result,
    normalize_duplicate_store_name,
    normalize_receipt_date,
)

MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_UNPACKED_SIZE = 60 * 1024 * 1024
MAX_ROWS = 500
HEADER_SEARCH_ROWS = 15

# Header text without spaces and bracketed notes: '합계금액(원)' -> '합계금액'.
HEADERS = {
    "date": ("결제날짜", "결제일자", "결제일시", "결제일", "거래일자", "거래일시", "거래일", "승인일자",
             "승인일시", "승인일", "이용일자", "이용일시", "이용일", "작성일자", "작성일", "주문일자",
             "주문일시", "주문일", "날짜", "일자"),
    "store_name": ("거래처", "거래처명", "상호", "상호명", "가맹점", "가맹점명", "이용가맹점", "공급자상호",
                   "공급자", "판매처", "판매자"),
    "biz_number": ("사업자번호", "사업자등록번호", "가맹점사업자번호", "공급자사업자등록번호"),
    "item_summary": ("품명", "품목", "품목명", "상품명", "내용", "적요"),
    "total_amount": ("합계금액", "총결제액", "총금액", "결제금액", "이용금액", "승인금액", "합계", "금액"),
    "supply_value": ("과세공급가액", "공급가액"),
    "vat": ("부가세", "부가세액", "세액", "부가가치세"),
    "tax_exempt_amount": ("면세액", "면세금액", "면세"),
    "account_code": ("계정과목",),
    "payment_method": ("결제수단", "결제방법"),
    "approval_number": ("승인번호", "카드승인번호"),
}
REQUIRED = ("date", "store_name", "total_amount")

INGREDIENT_WORDS = re.compile(
    r"우유|원두|생두|시럽|소스|파우더|베이스|자몽청|유자청|레몬청|오트|두유|소프트믹스|크림|퓨레|초콜[렛릿]|"
    r"밀크|주스|탄산|설탕|시나몬|아이스크림|케이크|디저트|티백|찻잎"
)
SUPPLY_WORDS = re.compile(
    r"컵|빨대|스트로우|캐리어|봉투|뚜껑|리드|냅킨|포크|스푼|홀더|용기|세제|피쳐|펌프|필터|장갑|행주|물티슈"
)


class ExcelImportError(ValueError):
    """The file cannot be read; the message is shown to the user as is."""


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _header(value: Any) -> str:
    return re.sub(r"[(（\[][^)）\]]*[)）\]]|\s+", "", _text(value))


def _money(value: Any) -> Optional[int]:
    """'12,000원' -> 12000; blank or unreadable -> None."""
    if isinstance(value, bool):
        return None
    text = re.sub(r"[,\s원₩]", "", _text(value))
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return int(number.quantize(Decimal(1), rounding=ROUND_HALF_UP)) if number.is_finite() else None


def _date_and_time(value: Any) -> tuple:
    """(YYYY-MM-DD or None, HH:MM:SS or '')."""
    if isinstance(value, datetime):
        paid_at = value.strftime("%H:%M:%S")
        return value.strftime("%Y-%m-%d"), "" if paid_at == "00:00:00" else paid_at
    if isinstance(value, date):
        return value.isoformat(), ""
    text = _text(value)
    compact = re.fullmatch(r"(20\d{2})(\d{2})(\d{2})", text)
    if compact:
        text = "-".join(compact.groups())
    paid_at = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    time_text = ""
    if paid_at:
        time_text = f"{int(paid_at[1]):02d}:{paid_at[2]}" + (f":{paid_at[3]}" if paid_at[3] else "")
    return normalize_receipt_date(text), time_text


def _sheets(filename: str, content: bytes) -> List[List[tuple]]:
    extension = Path(re.split(r"[\\/]", filename or "")[-1]).suffix.lower()
    if not content:
        raise ExcelImportError("빈 파일이에요. 다른 파일을 골라 주세요.")
    if len(content) > MAX_FILE_SIZE:
        raise ExcelImportError("엑셀 파일이 너무 커요. 5MB 이하 파일로 올려 주세요.")
    if extension == ".csv":
        for encoding in ("utf-8-sig", "cp949"):
            try:
                text = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ExcelImportError("CSV 파일의 글자를 읽지 못했어요. 엑셀(.xlsx)로 저장해서 올려 주세요.")
        try:
            return [[tuple(row) for row in csv.reader(io.StringIO(text))]]
        except csv.Error:
            raise ExcelImportError("CSV 파일을 읽지 못했어요. 엑셀(.xlsx)로 저장해서 올려 주세요.") from None
    if extension == ".xls" or content.startswith(b"\xd0\xcf\x11\xe0"):
        raise ExcelImportError(
            "옛날 형식(.xls)이거나 암호가 걸린 파일이에요. 엑셀에서 암호를 풀고 .xlsx로 다시 저장해 올려 주세요.")
    if extension != ".xlsx" or not content.startswith(b"PK"):
        raise ExcelImportError("엑셀(.xlsx) 또는 CSV 파일만 올릴 수 있어요.")

    from openpyxl import load_workbook
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_SIZE:
                raise ExcelImportError("엑셀 내용이 너무 많아요. 기간을 나눠서 올려 주세요.")
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            sheets = []
            for sheet in workbook.worksheets:
                sheet.reset_dimensions()  # Some programs write a wrong sheet size.
                rows = []
                for row in sheet.iter_rows(values_only=True):
                    rows.append(tuple(row))
                    if len(rows) > MAX_ROWS * 4:
                        break
                sheets.append(rows)
            return sheets
        finally:
            workbook.close()
    except ExcelImportError:
        raise
    except Exception:
        raise ExcelImportError("엑셀 파일을 열지 못했어요. 엑셀에서 다시 저장한 뒤 올려 주세요.") from None


def _find_table(sheets: List[List[tuple]]) -> tuple:
    """(data rows, column index by field, header texts) of the best matching sheet."""
    best = None
    only_item_rows = False
    for rows in sheets:
        for index, row in enumerate(rows[:HEADER_SEARCH_ROWS]):
            headers = [_header(cell) for cell in row]
            columns = {}
            for field, names in HEADERS.items():
                # Aliases are ordered: '합계금액' wins over '금액'.
                found = next((headers.index(name) for name in names if name in headers), None)
                if found is not None:
                    columns[field] = found
            if not all(field in columns for field in REQUIRED):
                continue
            if "단가" in headers:
                only_item_rows = True  # one row = one product, not one receipt
                break
            if best is None or len(columns) > len(best[1]):
                best = (rows[index + 1:], columns, headers)
            break
    if best is None:
        raise ExcelImportError(
            "품목별로 나뉜 표만 있어요. 한 줄에 영수증 1건씩 정리된 시트가 필요해요." if only_item_rows else
            "표를 찾지 못했어요. 첫 줄에 '결제 날짜', '거래처', '합계금액' 칸이 있는지 확인해 주세요.")
    return best


def guess_account_code(items: str) -> str:
    """Ingredients anywhere in the row -> 재료비, else cups/bags etc. -> 소모품비."""
    if INGREDIENT_WORDS.search(items):
        return "재료비"
    return "소모품비" if SUPPLY_WORDS.search(items) else "기타"


def parse_receipt_rows(filename: str, content: bytes) -> List[Dict[str, Any]]:
    """Read the receipts of a workbook; `problem` marks rows that cannot be saved."""
    from app.services.ai_service import ACCOUNT_CODES

    data, columns, headers = _find_table(_sheets(filename, content))
    default_payment = "카드" if any("카드" in h or "가맹점" in h for h in headers) else ""
    result, seen = [], Counter()

    for row in data:
        def cell(field):
            index = columns.get(field)
            return row[index] if index is not None and index < len(row) else None

        store, total = _text(cell("store_name")), _money(cell("total_amount"))
        day, paid_at = _date_and_time(cell("date"))
        if day is None and (total is None or not store or re.search(r"합\s*계|총\s*계|소\s*계", store)):
            continue  # blank line, note or total row
        supply, vat, exempt = (_money(cell(f)) for f in ("supply_value", "vat", "tax_exempt_amount"))
        problem = note = ""
        if day is None:
            problem = "결제일을 읽지 못했어요"
        elif not store:
            problem = "거래처가 비어 있어요"
        elif total is None:
            problem = "금액을 읽지 못했어요"
        elif total <= 0:
            problem = "취소·환불이거나 0원이에요"
        elif supply is None and vat is None and exempt is None:
            vat = int((Decimal(total) / 11).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            supply, exempt = total - vat, 0
            note = "면세 구분이 없어 전액 과세로 넣었어요. 면세 품목이면 저장 후 고쳐 주세요"
        else:
            supply, vat = supply or 0, vat or 0
            if exempt is None:
                exempt = total - supply - vat
            if vat == 0 and exempt == 0 and supply == total:
                note = "부가세가 없어요. 면세 구매인지 확인해 주세요"
            if min(supply, vat, exempt) < 0 or abs(supply + vat + exempt - total) > 1:
                problem = "공급가액·부가세·면세액의 합이 합계금액과 달라요"

        items = _text(cell("item_summary"))
        account = _text(cell("account_code"))
        if account not in ACCOUNT_CODES:
            account = "재료비" if (exempt or 0) > 0 else guess_account_code(items)
        approval, document = _text(cell("approval_number")), ""
        if _NTS_NUMBER.match(approval):
            approval, document = "", approval
        fields = {
            "date": day or "", "payment_time": paid_at, "store_name": store,
            "biz_number": _text(cell("biz_number")), "total_amount": total or 0,
            "supply_value": supply or 0, "vat": vat or 0, "tax_exempt_amount": exempt or 0,
            "account_code": account, "item_summary": items,
            "payment_method": _text(cell("payment_method")) or default_payment,
            "approval_number": approval, "document_number": document,
        }
        # Identifies this row in any later upload of the same list. Truly
        # identical rows are numbered so both of them can be saved.
        identity = json.dumps([fields[k] for k in (
            "date", "payment_time", "store_name", "total_amount", "item_summary",
            "approval_number", "document_number")], ensure_ascii=True)
        seen[identity] += 1
        key = hashlib.sha256(f"cwb-excel-row-v1|{identity}|{seen[identity]}".encode()).hexdigest()
        result.append({"row_key": key, **fields, "problem": problem, "note": note})
        if len(result) > MAX_ROWS:
            raise ExcelImportError(f"한 번에 {MAX_ROWS}건까지 올릴 수 있어요. 기간을 나눠서 올려 주세요.")
    if not result:
        raise ExcelImportError("표에서 영수증을 찾지 못했어요. 내용이 있는 시트인지 확인해 주세요.")
    return result


class _SavedReceipts:
    """The owner's ledger, loaded once so many rows can be compared quickly."""

    def __init__(self, connection, owner: str):
        self.rows = [
            (row, _recorded_info(row["analysis_json"]), normalize_receipt_date(row["date"]))
            for row in connection.execute(
                "SELECT r.id, r.date, r.store_name, r.biz_number, r.total_amount, r.item_summary, "
                "d.analysis_json FROM receipts r LEFT JOIN cwb_dedup_records d "
                "ON d.receipt_id = r.id AND d.owner_uid = r.owner_uid "
                "WHERE r.owner_uid = ? ORDER BY r.id", (owner,)).fetchall()
        ]
        by_id = {int(row["id"]): row for row, _, _ in self.rows}
        self.by_source = {
            row["source_hash"]: by_id[int(row["receipt_id"])]
            for row in connection.execute(
                "SELECT source_hash, receipt_id FROM cwb_dedup_uploads "
                "WHERE owner_uid = ? AND receipt_id IS NOT NULL", (owner,)).fetchall()
            if int(row["receipt_id"]) in by_id
        }

    def find(self, item: Dict[str, Any]) -> tuple:
        """(saved receipt, kind): 'saved' and 'identifier' can never be saved again,
        'similar' (same day, total and vendor) only when the user insists. Equal
        payments on different days are separate purchases, unless one of the two is
        an invoice, which may be dated a few days off its payment."""
        if item["row_key"] in self.by_source:
            return _duplicate_summary(self.by_source[item["row_key"]]), "saved"
        ids, document = _receipt_identifiers(item), _document_number(item)
        similar, gap = None, STATEMENT_PAYMENT_DAYS + 1
        for row, info, day in self.rows:
            saved_ids = _receipt_identifiers(info)
            same_vendor = _same_vendor(item["biz_number"], item["store_name"],
                                       row["biz_number"], row["store_name"])
            if (ids[0] and ids[0] == saved_ids[0]) or (
                    document and document == _document_number(info) and same_vendor):
                return _duplicate_summary(row), "identifier"
            if (same_vendor and day and item["date"]
                    and _duplicate_amount(row["total_amount"]) == item["total_amount"]
                    and not (_has_identifiers(ids) and _has_identifiers(saved_ids))
                    and not (document and _document_number(info))):
                days = abs((date.fromisoformat(day) - date.fromisoformat(item["date"])).days)
                invoice = document or info.get("document_type") in ("계산서", "세금계산서")
                if days < gap and (days == 0 or invoice):
                    similar, gap = _duplicate_summary(row), days
        return (similar, "similar") if similar else (None, None)

    def business_number(self, store_name: str) -> str:
        """The number this vendor most often has in the ledger."""
        name = normalize_duplicate_store_name(store_name)
        numbers = Counter(
            row["biz_number"] for row, _, _ in self.rows
            if row["biz_number"] and name and normalize_duplicate_store_name(row["store_name"]) == name)
        return numbers.most_common(1)[0][0] if numbers else ""


def _can_fill_items(item: Dict[str, Any], duplicate: Optional[Dict[str, Any]], kind: Optional[str]) -> bool:
    """The saved receipt is certainly this row, but its item text is empty."""
    return (kind in ("saved", "identifier") and bool(item["item_summary"])
            and not str(duplicate["item_summary"] or "").strip()
            and _duplicate_amount(duplicate["total_amount"]) == item["total_amount"])


def preview_import(filename: str, content: bytes, *, user_id: str, database_path=None) -> Dict[str, Any]:
    """Rows of the file with duplicates marked. Nothing is saved."""
    require_uid(user_id)
    items = parse_receipt_rows(filename, content)
    with closing(connect(database_path)) as connection:
        saved = _SavedReceipts(connection, user_id)
    for item in items:
        item["biz_number"] = item["biz_number"] or saved.business_number(item["store_name"])
        item["duplicate_receipt"], item["duplicate_kind"] = saved.find(item)
        item["fill_items"] = not item["problem"] and _can_fill_items(
            item, item["duplicate_receipt"], item["duplicate_kind"])
        item["selected"] = item["fill_items"] or not (
            item["problem"] or item["note"] or item["duplicate_kind"])
    return {"items": items, "count": len(items),
            "duplicate_count": sum(1 for i in items if i["duplicate_kind"])}


def _analysis(row: ExcelImportRow) -> Dict[str, Any]:
    names = [name.strip() for name in re.split(r",\s+", row.item_summary) if name.strip()]
    tax_free = row.total_amount == row.tax_exempt_amount
    return ReceiptAnalysisResult.model_validate({
        "receipt_info": {
            **row.model_dump(include={
                "store_name", "biz_number", "date", "total_amount", "supply_value", "vat",
                "tax_exempt_amount", "payment_method", "approval_number", "document_number",
                "payment_time"}),
            "transaction_type": "purchase",
            "document_type": "계산서" if row.document_number and row.vat == 0 else
                             "세금계산서" if row.document_number else "영수증",
        },
        "classification": {"account_code": row.account_code, "is_tax_free": tax_free,
                           "reason": "엑셀 파일에서 가져온 내역"},
        "items": [{"name": name, "price": 0, "is_tax_free": tax_free} for name in names],
    }).model_dump(mode="json")


def save_import(rows: List[ExcelImportRow], *, user_id: str, database_path=None) -> Dict[str, Any]:
    """Save the chosen rows in one transaction: all of them or, on an error, none.

    A duplicate row with fill_items adds no receipt; it only completes the empty
    item text of the saved one.

    Safe to repeat: a row that was already saved is skipped by its row_key.
    """
    require_uid(user_id)
    saved_ids, skipped = [], []
    records, sources, summaries, filled_ids = [], [], [], []
    with closing(connect(database_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        saved = _SavedReceipts(connection, user_id)
        done = set()
        for row in rows:
            if row.row_key in done:
                continue
            item = row.model_dump()
            duplicate, kind = saved.find(item)
            if row.fill_items and duplicate and _can_fill_items(item, duplicate, kind):
                done.add(row.row_key)
                if duplicate["id"] not in filled_ids:
                    summaries.append((row.item_summary, duplicate["id"], user_id))
                    filled_ids.append(duplicate["id"])
                continue
            if duplicate and not (kind == "similar" and row.allow_duplicate):
                skipped.append({"row_key": row.row_key, "duplicate_kind": kind,
                                "duplicate_receipt": duplicate})
                continue
            done.add(row.row_key)
            analysis = _analysis(row)
            receipt_id = insert_analysis_result(connection, analysis, user_id=user_id)
            encoded = json.dumps(analysis, ensure_ascii=False, allow_nan=False)
            records.append((receipt_id, user_id, encoded))
            sources.append((user_id, row.row_key, receipt_id))
            if len(analysis["items"]) > 5:
                # The usual summary stops at five items; the file lists them all.
                summaries.append((row.item_summary, receipt_id, user_id))
            saved_ids.append(receipt_id)
        # Batched: the cloud database is a long round trip away.
        for sql, values in (
            ("INSERT INTO cwb_dedup_records VALUES (?,?,NULL,?)", records),
            ("INSERT INTO cwb_dedup_uploads VALUES (?,?,?,NULL,NULL) ON CONFLICT(owner_uid, source_hash) "
             "DO UPDATE SET receipt_id=excluded.receipt_id, claim_token=NULL, started_at=NULL", sources),
            ("UPDATE receipts SET item_summary = ? WHERE id = ? AND owner_uid = ?", summaries),
        ):
            if values:
                connection.executemany(sql, values)
    return {"saved": len(saved_ids), "receipt_ids": saved_ids, "filled": len(filled_ids), "skipped": skipped}
