"""
Supabase 쿼리 헬퍼 함수

이 파일의 역할:
- 자주 사용하는 Supabase 쿼리 패턴을 함수로 추상화
- 코드 재사용성 향상
- 일관된 에러 처리
"""

from typing import List, Optional, Dict
from supabase import Client
from app.core.supabase import get_supabase_client


def get_receipts_by_user(
    user_id: str,
    limit: int = 50,
    offset: int = 0
) -> List[Dict]:
    """
    사용자의 영수증 목록을 조회합니다.
    
    Args:
        user_id: 사용자 ID
        limit: 조회할 최대 개수
        offset: 오프셋
        
    Returns:
        List[Dict]: 영수증 목록
    """
    supabase: Client = get_supabase_client()
    
    # TODO: 실제 Supabase 쿼리 구현
    # response = supabase.table("receipts") \
    #     .select("*") \
    #     .eq("user_id", user_id) \
    #     .order("created_at", desc=True) \
    #     .limit(limit) \
    #     .offset(offset) \
    #     .execute()
    # 
    # return response.data
    
    return []


def count_receipts_by_user(user_id: str, start_date: Optional[str] = None) -> int:
    """
    사용자의 영수증 개수를 조회합니다.
    
    Args:
        user_id: 사용자 ID
        start_date: 시작 날짜 (ISO 형식, 월간 사용량 계산용)
        
    Returns:
        int: 영수증 개수
    """
    supabase: Client = get_supabase_client()
    
    # TODO: 실제 Supabase 쿼리 구현
    # query = supabase.table("receipts") \
    #     .select("id", count="exact") \
    #     .eq("user_id", user_id)
    # 
    # if start_date:
    #     query = query.gte("created_at", start_date)
    # 
    # response = query.execute()
    # return response.count or 0
    
    return 0
