"""
구독 및 요금제 관련 Pydantic 모델

이 파일의 역할:
- 구독 정보 요청/응답 스키마 정의
- 요금제 정보 모델 정의
"""

from typing import Optional, List
from pydantic import BaseModel, Field


class SubscriptionInfo(BaseModel):
    """구독 정보 모델"""
    plan: str = Field(..., description="요금제 ID")
    is_exempt: bool = False
    status: str = Field(..., description="구독 상태 (active/cancelled)")
    monthly_limit: Optional[int] = Field(..., description="월간 한도, 관리자 예외는 null")
    current_usage: Optional[int] = Field(None, description="현재 사용량")
    expires_at: Optional[str] = Field(None, description="구독 만료일")


class UsageLimitResponse(BaseModel):
    """사용량 한도 응답 모델"""
    is_exempt: bool = False
    usage_unit: str = "ai_analysis_attempt"
    within_limit: bool = Field(..., description="한도 내 여부")
    current_usage: int = Field(..., description="현재 사용량")
    limit: Optional[int] = Field(..., description="월간 한도")
    remaining: Optional[int] = Field(..., description="남은 사용량")


class PlanFeature(BaseModel):
    """요금제 기능 모델"""
    name: str = Field(..., description="기능명")
    included: bool = Field(default=True, description="포함 여부")


class PlanInfo(BaseModel):
    """요금제 정보 모델"""
    id: str = Field(..., description="요금제 ID")
    name: str = Field(..., description="요금제명")
    price: int = Field(..., description="가격 (원)")
    monthly_limit: int = Field(..., description="월간 처리 한도")
    features: List[str] = Field(default_factory=list, description="기능 목록")


class PlanListResponse(BaseModel):
    """요금제 목록 응답 모델"""
    plans: List[PlanInfo] = Field(default_factory=list, description="요금제 목록")
