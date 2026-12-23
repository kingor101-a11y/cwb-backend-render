"""
영수증 관련 API 엔드포인트

이 파일의 역할:
- 영수증 업로드 및 분석 API
- 영수증 조회 API
- 엑셀 다운로드 API
"""

from contextlib import closing
from datetime import datetime
from time import perf_counter, time
from typing import List, Optional
from fastapi import APIRouter, File, UploadFile, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from app.core.auth import get_current_user
from app.core.config import settings
from app.core.receipt_database import connect
from app.services.receipt_service import (
    upload_and_analyze_receipt,
    upload_and_analyze_receipts,
    get_user_receipts,
    get_receipt_by_id,
    generate_excel_for_receipt,
)
from app.services.sqlite_receipt_service import (
    InvalidReceiptUpdate,
    delete_receipt_by_owner,
    get_expense_stats_by_owner,
    list_receipts_by_owner,
    update_receipt_by_owner,
)
from app.services.excel_import_service import (
    MAX_FILE_SIZE as MAX_EXCEL_SIZE,
    ExcelImportError,
    preview_import,
    save_import,
)
from app.models.receipt import (
    ExcelImportRequest,
    ReceiptAnalysisResponse,
    ReceiptListResponse,
    ReceiptUpdate,
)
from app.utils.file_handler import delete_file_safely


router = APIRouter(prefix="/receipts", tags=["receipts"])


@router.post("/analyze", response_model=ReceiptAnalysisResponse)
async def analyze_receipt(
    request: Request,
    file: UploadFile = File(...),
    force_save: bool = False,
    precise: bool = False,
    replace_receipt_id: Optional[int] = Query(default=None, ge=1),
    user: dict = Depends(get_current_user)
):
    """
    영수증 이미지를 업로드하고 AI 분석을 수행합니다.
    
    - **file**: 업로드할 영수증 이미지 파일 (jpg, jpeg, png)
    - **user**: 인증된 사용자 정보 (자동 주입)
    
    Returns:
        분석 결과 및 저장된 영수증 정보
    """
    user_id = user["id"]
    
    # The service checks quota only when a new AI analysis is required.
    
    # 영수증 분석 수행
    timings = request.state.performance_timings
    timings["fastapi_file_receive_ms"] = round(
        (perf_counter() - request.state.performance_started) * 1000,
        2,
    )
    client_started = request.headers.get("x-upload-started-at")
    if client_started:
        try:
            timings["flutter_to_fastapi_ms"] = round(
                time() * 1000 - float(client_started),
                2,
            )
        except ValueError:
            pass
    result = await upload_and_analyze_receipt(
        file,
        user_id,
        timings=timings,
        force_save=force_save,
        precise=precise,
        replace_receipt_id=replace_receipt_id,
    )
    
    return ReceiptAnalysisResponse(**result)


@router.post("/analyze_multi", response_model=ReceiptAnalysisResponse)
async def analyze_receipt_multi(
    request: Request,
    files: List[UploadFile] = File(...),
    force_save: bool = False,
    precise: bool = False,
    replace_receipt_id: Optional[int] = Query(default=None, ge=1),
    user: dict = Depends(get_current_user),
):
    """영수증과 구매목록 파일을 함께 업로드하여 분석합니다."""
    user_id = user["id"]

    # The service checks quota only when a new AI analysis is required.

    timings = request.state.performance_timings
    timings["fastapi_file_receive_ms"] = round(
        (perf_counter() - request.state.performance_started) * 1000,
        2,
    )
    client_started = request.headers.get("x-upload-started-at")
    if client_started:
        try:
            timings["flutter_to_fastapi_ms"] = round(
                time() * 1000 - float(client_started),
                2,
            )
        except ValueError:
            pass
    result = await upload_and_analyze_receipts(
        files,
        user_id,
        timings=timings,
        force_save=force_save,
        precise=precise,
        replace_receipt_id=replace_receipt_id,
    )
    return ReceiptAnalysisResponse(**result)


@router.post("/import/preview")
def preview_excel_import(
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    """여러 건이 든 엑셀을 읽어 목록과 중복 여부를 돌려줍니다 (저장하지 않음)."""
    content = file.file.read(MAX_EXCEL_SIZE + 1)
    try:
        return preview_import(file.filename or "", content, user_id=user["id"])
    except ExcelImportError as error:
        raise HTTPException(status_code=400, detail=str(error))


@router.post("/import")
def save_excel_import(
    payload: ExcelImportRequest,
    user: dict = Depends(get_current_user),
):
    """미리보기에서 고른 영수증을 한꺼번에 저장합니다."""
    return save_import(payload.items, user_id=user["id"])


@router.get("/", response_model=ReceiptListResponse)
async def list_receipts(
    limit: int = 50,
    offset: int = 0,
    user: dict = Depends(get_current_user)
):
    """
    사용자의 영수증 목록을 조회합니다.
    
    - **limit**: 조회할 최대 개수 (기본값: 50)
    - **offset**: 오프셋 (페이지네이션용)
    - **user**: 인증된 사용자 정보 (자동 주입)
    
    Returns:
        영수증 목록 및 메타데이터
    """
    user_id = user["id"]
    receipts = get_user_receipts(user_id, limit=limit, offset=offset)
    
    return ReceiptListResponse(
        receipts=receipts,
        total=len(receipts),  # TODO: 실제 전체 개수 조회
        limit=limit,
        offset=offset,
    )


# Registered before "/{receipt_id}" so "stats" is not read as a receipt ID.
@router.get("/stats")
def get_expense_stats(
    year: int = Query(default_factory=lambda: datetime.now().year, ge=2000, le=2100),
    month: Optional[int] = Query(default=None, ge=1, le=12),
    deduction_rate: str = Query(default="9/109", max_length=20),
    user: dict = Depends(get_current_user),
):
    """연도(및 선택 월)의 월별·계정과목별·과면세 지출 통계를 조회합니다 (본인 영수증만)."""
    with closing(connect()) as conn:
        try:
            return get_expense_stats_by_owner(
                conn, user["id"], year, month=month, deduction_rate=deduction_rate
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error))


@router.get("/{receipt_id}")
async def get_receipt(
    receipt_id: str,
    user: dict = Depends(get_current_user)
):
    """
    특정 영수증의 상세 정보를 조회합니다.
    
    - **receipt_id**: 영수증 ID
    - **user**: 인증된 사용자 정보 (자동 주입)
    
    Returns:
        영수증 상세 정보
    """
    user_id = user["id"]
    receipt = get_receipt_by_id(receipt_id, user_id)
    
    if not receipt:
        raise HTTPException(status_code=404, detail="영수증을 찾을 수 없습니다.")
    
    return receipt


@router.get("/{receipt_id}/excel")
async def download_receipt_excel(
    receipt_id: str,
    user: dict = Depends(get_current_user)
):
    """
    영수증 분석 결과를 엑셀 파일로 다운로드합니다.
    
    - **receipt_id**: 영수증 ID
    - **user**: 인증된 사용자 정보 (자동 주입)
    
    Returns:
        엑셀 파일 다운로드
    """
    user_id = user["id"]
    excel_path = generate_excel_for_receipt(receipt_id, user_id)
    
    # 파일명 추출
    from pathlib import Path
    filename = Path(excel_path).name
    
    return FileResponse(
        path=excel_path,
        filename=filename,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


@router.get("")
def get_receipts(
    year: Optional[int] = Query(None, ge=2000, le=2100),
    month: Optional[int] = Query(None, ge=1, le=12),
    keyword: Optional[str] = Query(None, max_length=100),
    user: dict = Depends(get_current_user),
):
    """저장된 영수증을 연/월/검색어로 조회합니다 (본인 영수증만)."""
    if month is not None and year is None:
        raise HTTPException(status_code=400, detail="월을 지정하려면 연도도 함께 지정해 주세요.")
    with closing(connect()) as conn:
        items = list_receipts_by_owner(
            conn, user["id"], year=year, month=month, keyword=keyword
        )
    return {"items": items, "count": len(items)}


@router.patch("/{receipt_id}")
def patch_receipt(
    receipt_id: int,
    payload: ReceiptUpdate,
    user: dict = Depends(get_current_user),
):
    """본인 영수증의 수정 가능한 항목을 변경합니다."""
    with closing(connect()) as conn:
        try:
            updated = update_receipt_by_owner(
                conn, receipt_id, user["id"], payload.model_dump(exclude_none=True)
            )
        except InvalidReceiptUpdate as error:
            raise HTTPException(status_code=400, detail=str(error))
    if not updated:
        raise HTTPException(status_code=404, detail="영수증을 찾을 수 없습니다.")
    return {"receipt": updated}


@router.delete("/{receipt_id}")
def remove_receipt(
    receipt_id: int,
    user: dict = Depends(get_current_user),
):
    """본인 영수증과 중복 방지 메타데이터를 함께 삭제합니다."""
    with closing(connect()) as conn:
        deleted = delete_receipt_by_owner(conn, receipt_id, user["id"])
    if not deleted:
        raise HTTPException(status_code=404, detail="영수증을 찾을 수 없습니다.")
    return {"deleted": True, "receipt_id": receipt_id}
