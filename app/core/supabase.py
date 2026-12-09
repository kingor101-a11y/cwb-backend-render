"""
Supabase 클라이언트 초기화 및 관리

이 파일의 역할:
- Supabase 클라이언트 싱글톤 인스턴스 생성
- 데이터베이스 연결 관리
- Supabase 관련 유틸리티 함수 제공
"""

from typing import Optional
from supabase import create_client, Client
from app.core.config import settings


# 전역 Supabase 클라이언트 인스턴스
_supabase_client: Optional[Client] = None
_supabase_admin_client: Optional[Client] = None


def get_supabase_client() -> Client:
    """
    Supabase 클라이언트 싱글톤 인스턴스를 반환합니다.
    
    클라이언트 사이드에서 사용하는 anon key를 사용합니다.
    Row Level Security (RLS) 정책이 적용됩니다.
    
    Returns:
        Client: Supabase 클라이언트 인스턴스
    """
    global _supabase_client
    
    if _supabase_client is None:
        if not settings.SUPABASE_URL or not settings.SUPABASE_KEY:
            raise ValueError(
                "Supabase 설정이 누락되었습니다. "
                "SUPABASE_URL과 SUPABASE_KEY 환경 변수를 확인하세요."
            )
        
        _supabase_client = create_client(
            settings.SUPABASE_URL,
            settings.SUPABASE_KEY
        )
    
    return _supabase_client


def get_supabase_admin_client() -> Optional[Client]:
    """
    Supabase Admin 클라이언트 인스턴스를 반환합니다.
    
    서버 사이드 전용 작업에 사용하며, RLS를 우회합니다.
    주의: 민감한 작업에만 사용하고, 일반적인 쿼리는 get_supabase_client()를 사용하세요.
    
    Returns:
        Optional[Client]: Supabase Admin 클라이언트 인스턴스 (설정되지 않은 경우 None)
    """
    global _supabase_admin_client
    
    if _supabase_admin_client is None:
        if not settings.SUPABASE_SERVICE_KEY:
            return None
        
        _supabase_admin_client = create_client(
            settings.SUPABASE_URL,
            settings.SUPABASE_SERVICE_KEY
        )
    
    return _supabase_admin_client


def reset_supabase_clients():
    """
    Supabase 클라이언트를 초기화합니다.
    
    주로 테스트 환경에서 사용합니다.
    """
    global _supabase_client, _supabase_admin_client
    _supabase_client = None
    _supabase_admin_client = None
