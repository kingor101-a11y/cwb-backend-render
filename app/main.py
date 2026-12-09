"""
FastAPI 애플리케이션 진입점

이 파일의 역할:
- FastAPI 앱 인스턴스 생성 및 설정
- CORS 미들웨어 설정
- API 라우터 등록
- 전역 이벤트 핸들러 설정
"""

import json
from time import perf_counter

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from app.core.config import settings
from app.core.auth import get_current_user
from app.core.receipt_database import validate_database
from app.core.logging_security import install_sensitive_logging_filter
from app.api.v1 import receipts, subscriptions, users
from app.utils.file_handler import cleanup_temp_files
from app.models.receipt import ReceiptUpdate
from app.services.sqlite_receipt_service import (
    PeriodReceiptsNotFound,
    create_excel_file,
    create_period_excel_file,
    delete_receipt_by_id,
    list_receipts,
    update_receipt_by_id,
)


install_sensitive_logging_filter()


# FastAPI 앱 인스턴스 생성
app = FastAPI(
    title=settings.APP_NAME,
    description="카페 전용 영수증 분석 SaaS API",
    version=settings.APP_VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# CORS 미들웨어 설정
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Upload-Started-At"],
    expose_headers=["X-Performance-Timings"],
)


@app.middleware("http")
async def reject_disallowed_origins(request: Request, call_next):
    """Reject browser origins outside the explicit environment allowlist."""
    origin = request.headers.get("origin")
    if origin and origin not in settings.cors_origins:
        return JSONResponse(
            status_code=403,
            content={"detail": "허용되지 않은 Origin입니다."},
        )
    return await call_next(request)


@app.middleware("http")
async def log_analysis_performance(request: Request, call_next):
    """Measure request receipt through response creation without changing behavior."""
    started = perf_counter()
    request.state.performance_started = started
    request.state.performance_timings = {}
    response = await call_next(request)
    if request.url.path in {
        "/api/v1/receipts/analyze",
        "/api/v1/receipts/analyze_multi",
    }:
        timings = request.state.performance_timings
        timings["backend_total_ms"] = round((perf_counter() - started) * 1000, 2)
        response.headers["X-Performance-Timings"] = json.dumps(
            timings,
            separators=(",", ":"),
        )
        print(
            "[PERF] "
            + json.dumps(
                {
                    "path": request.url.path,
                    "method": request.method,
                    **timings,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    return response


# API 라우터 등록
app.include_router(receipts.router, prefix="/api/v1")
app.include_router(subscriptions.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")


@app.get("/health")
async def health_check():
    """
    서버 상태 확인 엔드포인트
    
    Returns:
        서버 상태 정보
    """
    return {
        "status": "healthy",
        "security_version": "cwb-owner-v1",
        "auth_mode": settings.AUTH_MODE,
        "project_id": settings.FIREBASE_PROJECT_ID,
        "message": "서버가 정상 작동 중입니다.",
        "version": settings.APP_VERSION,
    }


@app.get("/export_all")
async def export_all_excel(
    background_tasks: BackgroundTasks,
    deduction_rate: str = "우대(9/109)",
    _user: dict = Depends(get_current_user),
):
    """기존 CWB SQLite 데이터를 전체 엑셀로 내보냅니다."""
    stored_receipts = list_receipts(user_id=_user["id"])
    if not stored_receipts:
        raise HTTPException(status_code=404, detail="저장된 데이터가 없습니다.")

    file_path = create_excel_file(
        stored_receipts,
        "전체지출내역",
        deduction_rate=deduction_rate,
    )
    background_tasks.add_task(file_path.unlink, missing_ok=True)
    return FileResponse(
        path=file_path,
        filename=file_path.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/export_monthly")
async def export_monthly_excel(
    year: int,
    month: int,
    background_tasks: BackgroundTasks,
    deduction_rate: str = "우대(9/109)",
    _user: dict = Depends(get_current_user),
):
    """저장 형식과 관계없이 지정 연월의 CWB 데이터를 엑셀로 내보냅니다."""
    if month < 1 or month > 12:
        raise HTTPException(status_code=400, detail="month는 1부터 12까지입니다.")

    stored_receipts = list_receipts(year=year, month=month, user_id=_user["id"])
    if not stored_receipts:
        raise HTTPException(
            status_code=404,
            detail=f"{year}년 {month}월에 저장된 데이터가 없습니다.",
        )

    file_path = create_excel_file(
        stored_receipts,
        f"{year}년_{month}월_지출정리",
        deduction_rate=deduction_rate,
    )
    background_tasks.add_task(file_path.unlink, missing_ok=True)
    return FileResponse(
        path=file_path,
        filename=file_path.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/export_period")
async def export_period_excel(
    background_tasks: BackgroundTasks,
    period_type: str = "monthly",
    year: int | None = None,
    month: int | None = None,
    deduction_rate: str = "우대(9/109)",
    _user: dict = Depends(get_current_user),
):
    """기간 유형에 맞는 CWB 데이터를 기존 세무 엑셀 형식으로 내보냅니다."""
    try:
        file_path = create_period_excel_file(
            period_type=period_type,
            year=year,
            month=month,
            deduction_rate=deduction_rate,
            user_id=_user["id"],
        )
    except PeriodReceiptsNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None

    background_tasks.add_task(file_path.unlink, missing_ok=True)
    return FileResponse(
        path=file_path,
        filename=file_path.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.patch("/receipt/{receipt_id}")
async def update_receipt(
    receipt_id: int,
    update: ReceiptUpdate,
    _user: dict = Depends(get_current_user),
):
    fields = update.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=400, detail="수정할 값이 없습니다.")
    if not update_receipt_by_id(receipt_id, fields, user_id=_user["id"]):
        raise HTTPException(status_code=404, detail="영수증을 찾을 수 없습니다.")
    return {"success": True, "message": "영수증이 수정되었습니다."}


@app.delete("/receipt/{receipt_id}")
async def delete_receipt(
    receipt_id: int,
    _user: dict = Depends(get_current_user),
):
    if not delete_receipt_by_id(receipt_id, user_id=_user["id"]):
        raise HTTPException(status_code=404, detail="영수증을 찾을 수 없습니다.")
    return {"success": True, "message": "영수증이 삭제되었습니다."}


@app.on_event("startup")
async def startup_event():
    """
    애플리케이션 시작 시 실행되는 이벤트 핸들러
    
    - 임시 파일 정리
    - 데이터베이스 연결 확인 등
    """
    # 오래된 임시 파일 정리
    validate_database()
    cleanup_temp_files(older_than_hours=24)
    
    print(f"{settings.APP_NAME} v{settings.APP_VERSION} 시작됨")


@app.on_event("shutdown")
async def shutdown_event():
    """
    애플리케이션 종료 시 실행되는 이벤트 핸들러
    
    - 리소스 정리
    - 연결 종료 등
    """
    print(f"{settings.APP_NAME} 종료됨")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG,
    )
