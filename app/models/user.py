"""
사용자 관련 Pydantic 모델

이 파일의 역할:
- 사용자 정보 스키마 정의
"""

from typing import Optional
from pydantic import BaseModel, Field


class UserInfo(BaseModel):
    """사용자 정보 모델"""
    id: str = Field(..., description="사용자 ID")
    email: Optional[str] = Field(None, description="이메일")
    user_metadata: dict = Field(default_factory=dict, description="사용자 메타데이터")
