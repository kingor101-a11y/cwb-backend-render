"""Receipt processing with owner-scoped idempotency and unchanged Firebase checks."""
import logging
from pathlib import Path
from time import perf_counter
from typing import Dict, Optional, List
from datetime import datetime, timezone
from fastapi import HTTPException, UploadFile
from app.core.config import settings
from app.core import receipt_dedup as dedup
from app.models.receipt import ReceiptAnalysisResult
from app.services.ai_service import analyze_receipt_image, analyze_receipt_multi, analyze_receipt_pdf
from app.utils.file_handler import delete_file_safely, save_uploaded_file
from app.utils.excel_generator import create_receipt_excel
from app.services.sqlite_receipt_service import (
    find_duplicate_receipt,
    find_identifier_match,
    insert_analysis_result,
    list_receipts as list_sqlite_receipts,
    update_analysis_result,
)
from app.services.sqlite_receipt_service import normalize_receipt_date, ReceiptDateRequired
from app.services.subscription_service import consume_receipt_attempt

logger = logging.getLogger(__name__)


def _mock_result():
    return {"receipt_info": {"store_name": "로컬 개발 테스트 매장", "biz_number": "",
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "total_amount": 12000,
            "supply_value": 10909, "vat": 1091, "tax_exempt_amount": 0, "payment_method": "카드"},
            "classification": {"account_code": "식비", "is_tax_free": False,
                               "reason": "로컬 디버그 모드의 기본 응답입니다."}, "items": []}


def _analyze(analysis_paths, timings, *, combined, precise):
    """Run the AI and return a validated analysis (never guesses a missing date)."""
    if combined and len(analysis_paths) > 1:
        analysis = analyze_receipt_multi([str(p) for p in analysis_paths], timings=timings, precise=precise)
    elif Path(analysis_paths[0]).suffix.lower() == ".pdf":
        analysis = analyze_receipt_pdf(str(analysis_paths[0]), timings=timings, precise=precise)
    else:
        analysis = analyze_receipt_image(str(analysis_paths[0]), timings=timings, precise=precise)
    # Reject missing/invalid dates before validation/storage; never guess today's date.
    if isinstance(analysis, dict) and isinstance(analysis.get("receipt_info"), dict):
        info = analysis["receipt_info"]
        receipt_date = normalize_receipt_date(info.get("date"))
        if receipt_date is None:
            raise ReceiptDateRequired()
        analysis = {**analysis, "receipt_info": {**info, "date": receipt_date}}
    # Reject malformed AI output before it can create a ledger entry.
    return ReceiptAnalysisResult.model_validate(analysis).model_dump(mode="json")


async def _process(files, user_id, timings, *, combined, force_save=False,
                   precise=False, replace_receipt_id=None):
    """Analyze uploaded files and save the receipt.

    precise: use the "정밀 분석" model. replace_receipt_id: re-analysis of a saved
    receipt, which is overwritten instead of adding a new one. A precise run on a
    photo that is already saved also refreshes that receipt.
    """
    paths = []
    source_hash = token = None
    timings = timings if timings is not None else {}
    try:
        started = perf_counter()
        for file in files:
            paths.append(await save_uploaded_file(file, user_id))
        timings["backend_bytes_and_temp_file_ms"] = round((perf_counter() - started) * 1000, 2)
        if settings.MOCK_GEMINI:
            return {"success": True, "message": "로컬 테스트 결과입니다.", "receipt_id": None,
                    "analysis_result": _mock_result(), "is_duplicate": False}

        # In combined mode the first file is the receipt; the rest are supporting lists.
        analysis_paths = []
        seen_hashes = set()
        for path in paths:
            fingerprint = dedup.file_fingerprint(path)
            if source_hash is None:
                source_hash = fingerprint
            if fingerprint not in seen_hashes:
                analysis_paths.append(path)
                seen_hashes.add(fingerprint)
        if replace_receipt_id is None:
            token, existing = dedup.claim(
                user_id,
                source_hash,
                force_save=force_save,
            )
            if existing:
                saved = existing.get("duplicate_receipt") or {}
                if not (precise and saved.get("id")):
                    return existing
                # Precise run on an already-saved photo: refresh that receipt.
                replace_receipt_id = int(saved["id"])

        consume_receipt_attempt(user_id)
        analysis = _analyze(analysis_paths, timings, combined=combined, precise=precise)
        started = perf_counter()
        if replace_receipt_id is not None:
            result = dedup.replace_analysis(
                user_id, replace_receipt_id, source_hash, analysis, update_analysis_result,
                find_identifier_match=find_identifier_match,
            )
            timings["receipts_db_save_ms"] = round((perf_counter() - started) * 1000, 2)
            return result
        result = dedup.finish(
            user_id,
            source_hash,
            token,
            analysis,
            insert_analysis_result,
            force_save=force_save,
            find_duplicate=find_duplicate_receipt,
            find_identifier_match=find_identifier_match,
        )
        timings["receipts_db_save_ms"] = round((perf_counter() - started) * 1000, 2)
        return result
    except dedup.ReceiptNotFound:
        raise HTTPException(status_code=404, detail="다시 분석할 영수증을 찾을 수 없습니다.") from None
    except dedup.UploadInProgress:
        raise HTTPException(status_code=409, detail="같은 영수증을 분석하고 있습니다. 15초 뒤 다시 시도해 주세요.") from None
    except ReceiptDateRequired:
        raise HTTPException(
            status_code=422,
            detail="영수증의 결제일을 읽지 못해 저장하지 않았습니다. 날짜가 선명한 사진으로 다시 올려주세요.",
        ) from None
    except HTTPException:
        raise
    except Exception as error:
        logger.error("Receipt processing failed (%s)", type(error).__name__)
        raise HTTPException(status_code=500, detail="영수증 처리 중 서버 오류가 발생했습니다.") from None
    finally:
        for path in paths:
            delete_file_safely(str(path))
        if token is not None:
            try:
                dedup.release(user_id, source_hash, token)
            except Exception as error:
                # Do not hide the original error. Crash recovery expires unfinished claims.
                logger.error("Upload claim cleanup failed (%s)", type(error).__name__)


async def upload_and_analyze_receipt(file: UploadFile, user_id: str,
                                     timings: Optional[Dict[str, float]] = None,
                                     force_save: bool = False,
                                     precise: bool = False,
                                     replace_receipt_id: Optional[int] = None) -> Dict:
    return await _process(
        [file], user_id, timings, combined=False, force_save=force_save,
        precise=precise, replace_receipt_id=replace_receipt_id,
    )


async def upload_and_analyze_receipts(files: List[UploadFile], user_id: str,
                                     timings: Optional[Dict[str, float]] = None,
                                     force_save: bool = False,
                                     precise: bool = False,
                                     replace_receipt_id: Optional[int] = None) -> Dict:
    if not 2 <= len(files) <= 3:
        raise HTTPException(status_code=400, detail="영수증과 구매목록을 포함해 2~3개 파일을 올려주세요.")
    return await _process(
        files, user_id, timings, combined=True, force_save=force_save,
        precise=precise, replace_receipt_id=replace_receipt_id,
    )


def get_user_receipts(
    user_id: str,
    limit: int = 50,
    offset: int = 0
) -> List[Dict]:
    """
    사용자의 영수증 목록을 조회합니다.
    
    Args:
        user_id: 사용자 ID
        limit: 조회할 최대 개수
        offset: 오프셋 (페이지네이션용)
        
    Returns:
        List[Dict]: 영수증 목록
    """
    if limit < 1 or limit > 500 or offset < 0:
        raise HTTPException(status_code=400, detail="목록 조회 범위가 올바르지 않습니다.")
    rows = list_sqlite_receipts(user_id=user_id)
    return rows[offset:offset + limit]


def get_receipt_by_id(receipt_id: str, user_id: str) -> Optional[Dict]:
    """
    특정 영수증을 조회합니다.
    
    Args:
        receipt_id: 영수증 ID
        user_id: 사용자 ID (권한 확인용)
        
    Returns:
        Optional[Dict]: 영수증 정보 또는 None
        
    Raises:
        HTTPException: 영수증을 찾을 수 없거나 권한이 없는 경우
    """
    try:
        target_id = int(receipt_id)
    except (TypeError, ValueError):
        return None
    return next(
        (row for row in list_sqlite_receipts(user_id=user_id) if int(row.get("id", -1)) == target_id),
        None,
    )


def generate_excel_for_receipt(receipt_id: str, user_id: str) -> str:
    """
    영수증 분석 결과를 엑셀 파일로 생성합니다.
    
    Args:
        receipt_id: 영수증 ID
        user_id: 사용자 ID
        
    Returns:
        str: 생성된 엑셀 파일 경로
        
    Raises:
        HTTPException: 영수증을 찾을 수 없거나 엑셀 생성 실패 시
    """
    receipt = get_receipt_by_id(receipt_id, user_id)
    
    if not receipt:
        raise HTTPException(status_code=404, detail="영수증을 찾을 수 없습니다.")
    
    analysis_result = {
        "receipt_info": {
            "date": receipt.get("date", ""),
            "store_name": receipt.get("store_name", ""),
            "biz_number": receipt.get("biz_number", ""),
            "total_amount": receipt.get("total_amount", 0),
            "supply_value": receipt.get("supply_value", 0),
            "vat": receipt.get("vat", 0),
            "tax_exempt_amount": receipt.get("tax_exempt_amount", 0),
            "payment_method": receipt.get("payment_method", ""),
            "card_company": receipt.get("card_company", ""),
            "card_number": receipt.get("card_number", ""),
        },
        "classification": {"account_code": receipt.get("account_code", "")},
        "items": ([{"name": receipt.get("item_summary", "")}]
                  if receipt.get("item_summary") else []),
    }
    excel_path = create_receipt_excel(analysis_result)
    
    return excel_path
