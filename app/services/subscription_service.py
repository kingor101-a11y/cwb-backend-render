"""
구독 및 요금제 관리 서비스

이 파일의 역할:
- 사용자 구독 상태 확인
- 요금제 정보 조회
- 사용량 한도 체크
- 결제 연동 준비 (Stripe 등)
"""

from typing import Dict, Optional, List
from datetime import datetime
from app.core.config import settings


from fastapi import HTTPException
from app.core.receipt_database import monthly_attempts, consume_attempt, require_uid


def get_user_subscription(user_id: str) -> Optional[Dict]:
    require_uid(user_id)
    exempt = user_id in settings.admin_firebase_uids
    return {
        "plan": "admin" if exempt else "free",
        "status": "active",
        "monthly_limit": None if exempt else settings.FREE_TIER_MONTHLY_LIMIT,
        "is_exempt": exempt,
        "current_usage": monthly_attempts(user_id),
    }


def check_usage_limit(user_id: str) -> Dict:
    subscription = get_user_subscription(user_id)
    limit = subscription["monthly_limit"]
    used = subscription["current_usage"]
    return {
        "within_limit": limit is None or used < limit,
        "current_usage": used,
        "limit": limit,
        "remaining": None if limit is None else max(0, limit - used),
        "is_exempt": subscription["is_exempt"],
        "usage_unit": "ai_analysis_attempt",
    }


def can_process_receipt(user_id: str) -> bool:
    return check_usage_limit(user_id)["within_limit"]


def consume_receipt_attempt(user_id: str) -> None:
    """Charge one attempt immediately before AI invocation, not per upload file.

    A multi-file combined analysis is one attempt. Once AI starts, failures
    still count because the provider may have processed the request. Deleting
    a receipt does not refund usage. MOCK_GEMINI does not consume attempts.
    """
    require_uid(user_id)
    limit = None if user_id in settings.admin_firebase_uids else settings.FREE_TIER_MONTHLY_LIMIT
    if not consume_attempt(user_id, limit):
        raise HTTPException(status_code=403, detail="월간 AI 분석 시도 한도를 초과했습니다.")


def get_available_plans() -> List[Dict]:
    """
    사용 가능한 요금제 목록을 반환합니다.
    
    Returns:
        List[Dict]: 요금제 목록
    """
    # TODO: Supabase에서 요금제 정보 조회 또는 하드코딩
    return [
        {
            "id": "free",
            "name": "무료 플랜",
            "price": 0,
            "monthly_limit": settings.FREE_TIER_MONTHLY_LIMIT,
            "features": ["기본 영수증 분석", f"월 {settings.FREE_TIER_MONTHLY_LIMIT:,}회 AI 분석 시도"],
        },
        {
            "id": "pro",
            "name": "프로 플랜",
            "price": 9900,  # 월 9,900원 (예시)
            "monthly_limit": settings.PRO_TIER_MONTHLY_LIMIT,
            "features": ["고급 영수증 분석", f"월 {settings.PRO_TIER_MONTHLY_LIMIT:,}회 AI 분석 시도", "우선 지원"],
        },
    ]


def create_subscription(user_id: str, plan_id: str, payment_method: str) -> Dict:
    """
    새로운 구독을 생성합니다.
    
    Args:
        user_id: 사용자 ID
        plan_id: 요금제 ID
        payment_method: 결제 수단 (예: "stripe")
        
    Returns:
        Dict: 생성된 구독 정보
        
    Raises:
        HTTPException: 구독 생성 실패 시
    """
    # TODO: Stripe 등 결제 시스템과 연동
    # 1. Stripe에서 결제 세션 생성
    # 2. 결제 완료 후 Supabase에 구독 정보 저장
    # 3. 웹훅으로 결제 상태 동기화
    
    raise NotImplementedError("구독 생성 기능이 아직 구현되지 않았습니다.")


def cancel_subscription(user_id: str) -> Dict:
    """
    사용자의 구독을 취소합니다.
    
    Args:
        user_id: 사용자 ID
        
    Returns:
        Dict: 취소된 구독 정보
    """
    # TODO: 구독 취소 로직 구현
    # 1. Supabase에서 구독 상태를 "cancelled"로 변경
    # 2. Stripe에서 구독 취소 처리
    
    raise NotImplementedError("구독 취소 기능이 아직 구현되지 않았습니다.")
