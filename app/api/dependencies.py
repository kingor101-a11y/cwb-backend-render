"""
API 공통 의존성 함수

이 파일의 역할:
- FastAPI의 Depends에서 사용할 수 있는 공통 의존성 함수 제공
- 인증, 권한 확인 등
"""

from typing import Optional
from fastapi import Depends
from app.core.auth import get_current_user, get_optional_user

# 인증이 필요한 엔드포인트에서 사용
CurrentUser = Depends(get_current_user)

# 선택적 인증이 필요한 엔드포인트에서 사용
OptionalUser = Depends(get_optional_user)
