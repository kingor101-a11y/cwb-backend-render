"""
영수증 관련 Pydantic 모델

이 파일의 역할:
- 영수증 분석 요청/응답 스키마 정의
- 데이터 검증 및 직렬화
"""

from datetime import date as calendar_date
from typing import Any, Literal, Optional, List
from pydantic import BaseModel, Field, field_validator, model_validator


class ReceiptAnalysisRequest(BaseModel):
    """영수증 분석 요청 모델"""
    # 사용자 인증은 HTTP Bearer 토큰으로 처리하므로 여기서는 생략
    pass


class ReceiptItem(BaseModel):
    """영수증 품목 모델"""
    name: str = Field(..., description="품목명")
    price: float = Field(..., description="가격")
    is_tax_free: bool = Field(default=False, description="면세 여부")


class ReceiptInfo(BaseModel):
    """영수증 기본 정보 모델"""
    store_name: str = Field(..., description="상호명")
    biz_number: str = Field(default="", description="사업자번호")
    date: str = Field(..., description="결제일시 (YYYY-MM-DD 형식)")
    total_amount: float = Field(..., description="총결제액")
    supply_value: float = Field(..., description="공급가액")
    vat: float = Field(..., description="부가세")
    tax_exempt_amount: float = Field(default=0, description="면세액")
    payment_method: str = Field(..., description="결제수단")
    card_company: str = Field(default="", description="카드사")
    card_number: str = Field(default="", description="마스킹 카드번호")
    approval_number: str = Field(default="", description="영수증에 인쇄된 승인번호")
    order_number: str = Field(default="", description="영수증에 인쇄된 주문번호")
    payment_time: str = Field(default="", description="표시된 결제 시각 HH:MM 또는 HH:MM:SS")
    transaction_type: str = Field(default="unknown", description="purchase/cancel/refund/unknown")
    document_type: str = Field(default="", description="영수증/거래명세서/세금계산서/주문내역/기타")
    document_number: str = Field(default="", description="거래명세서·세금계산서 발급번호")
    discount_amount: float = Field(default=0, description="적립금·할인·쿠폰으로 깎은 금액")


class Classification(BaseModel):
    """영수증 분류 정보 모델"""
    account_code: str = Field(..., description="계정과목")
    is_tax_free: bool = Field(default=False, description="면세 여부")
    reason: str = Field(..., description="분류 이유")


class ReceiptAnalysisResult(BaseModel):
    """영수증 분석 결과 모델"""
    receipt_info: ReceiptInfo
    classification: Classification
    items: List[ReceiptItem] = Field(default_factory=list)


class ReceiptAnalysisResponse(BaseModel):
    """영수증 분석 응답 모델"""
    is_duplicate: bool = Field(default=False, description="기존 영수증 재사용 여부")
    duplicate_kind: Optional[str] = Field(
        None, description="identifier(승인/주문번호 일치, 저장 차단) / similar / same_photo"
    )
    success: bool = Field(..., description="성공 여부")
    message: str = Field(..., description="응답 메시지")
    receipt_id: Optional[int] = Field(None, description="저장된 영수증 ID")
    analysis_result: Optional[ReceiptAnalysisResult] = Field(None, description="분석 결과")
    parsed_data: Optional[ReceiptAnalysisResult] = Field(None, description="중복 확인 대상 분석 결과")
    duplicate_receipt: Optional[dict[str, Any]] = Field(None, description="기존 중복 영수증 정보")


class ReceiptListResponse(BaseModel):
    """영수증 목록 응답 모델"""
    receipts: List[dict] = Field(default_factory=list, description="영수증 목록")
    total: int = Field(..., description="전체 개수")
    limit: int = Field(..., description="조회한 개수")
    offset: int = Field(..., description="오프셋")


class ReceiptUpdate(BaseModel):
    """Allow only known receipt columns to be changed."""

    date: Optional[str] = None
    store_name: Optional[str] = None
    biz_number: Optional[str] = None
    total_amount: Optional[float] = None
    supply_value: Optional[float] = None
    vat: Optional[float] = None
    tax_exempt_amount: Optional[float] = None
    account_code: Optional[str] = None
    item_summary: Optional[str] = None
    payment_method: Optional[str] = None
    card_company: Optional[str] = None
    card_number: Optional[str] = None

    model_config = {"extra": "forbid"}


class ExcelImportRow(BaseModel):
    """엑셀에서 골라 저장할 영수증 한 건"""

    row_key: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    date: str
    payment_time: str = Field(default="", max_length=8)
    store_name: str = Field(..., min_length=1, max_length=200)
    biz_number: str = Field(default="", max_length=30)
    total_amount: int = Field(..., gt=0, le=10_000_000_000)
    supply_value: int = Field(default=0, ge=0)
    vat: int = Field(default=0, ge=0)
    tax_exempt_amount: int = Field(default=0, ge=0)
    account_code: Literal["재료비", "소모품비", "식비", "차량유지비", "통신비", "수선비", "기타"]
    item_summary: str = Field(default="", max_length=4000)
    payment_method: str = Field(default="", max_length=50)
    approval_number: str = Field(default="", max_length=60)
    document_number: str = Field(default="", max_length=60)
    allow_duplicate: bool = False
    fill_items: bool = False

    @field_validator("date")
    @classmethod
    def _real_date(cls, value: str) -> str:
        return calendar_date.fromisoformat(value).isoformat()

    @model_validator(mode="after")
    def _parts_match_total(self) -> "ExcelImportRow":
        if abs(self.supply_value + self.vat + self.tax_exempt_amount - self.total_amount) > 1:
            raise ValueError("amounts do not add up")
        return self


class ExcelImportRequest(BaseModel):
    items: List[ExcelImportRow] = Field(..., min_length=1, max_length=500)
