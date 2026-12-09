"""
사용자 관련 API 엔드포인트

이 파일의 역할:
- 사용자 정보 조회 API
- 프로필 관리 API (추후 확장)
"""

from fastapi import APIRouter, Depends
from app.core.auth import get_current_user
from app.models.user import UserInfo


router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=UserInfo)
async def get_my_info(user: dict = Depends(get_current_user)):
    """
    현재 사용자의 정보를 조회합니다.
    
    - **user**: 인증된 사용자 정보 (자동 주입)
    
    Returns:
        사용자 정보
    """
    return UserInfo(**user)
