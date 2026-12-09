"""
구독 및 요금제 관련 API 엔드포인트

이 파일의 역할:
- 구독 정보 조회 API
- 요금제 목록 조회 API
- 사용량 한도 확인 API
- 구독 생성/취소 API (추후 구현)
"""

from fastapi import APIRouter, Depends, HTTPException
from app.core.auth import get_current_user
from app.services.subscription_service import (
    get_user_subscription,
    check_usage_limit,
    get_available_plans,
)
from app.models.subscription import (
    SubscriptionInfo,
    UsageLimitResponse,
    PlanListResponse,
)


router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


@router.get("/me", response_model=SubscriptionInfo)
async def get_my_subscription(user: dict = Depends(get_current_user)):
    """
    현재 사용자의 구독 정보를 조회합니다.
    
    - **user**: 인증된 사용자 정보 (자동 주입)
    
    Returns:
        구독 정보
    """
    user_id = user["id"]
    subscription = get_user_subscription(user_id)
    
    if not subscription:
        raise HTTPException(
            status_code=404,
            detail="구독 정보를 찾을 수 없습니다."
        )
    
    return SubscriptionInfo(**subscription)


@router.get("/usage", response_model=UsageLimitResponse)
async def get_usage_limit(user: dict = Depends(get_current_user)):
    """
    현재 사용자의 사용량 한도를 확인합니다.
    
    - **user**: 인증된 사용자 정보 (자동 주입)
    
    Returns:
        사용량 한도 정보
    """
    user_id = user["id"]
    usage_info = check_usage_limit(user_id)
    
    return UsageLimitResponse(**usage_info)


@router.get("/plans", response_model=PlanListResponse)
async def list_plans(_user: dict = Depends(get_current_user)):
    """
    사용 가능한 요금제 목록을 조회합니다.
    
    인증된 사용자만 조회할 수 있습니다.
    
    Returns:
        요금제 목록
    """
    plans = get_available_plans()
    
    return PlanListResponse(plans=plans)
