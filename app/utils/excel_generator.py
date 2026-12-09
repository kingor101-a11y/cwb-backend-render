"""
엑셀 파일 생성 유틸리티

이 파일의 역할:
- 영수증 분석 결과를 엑셀 파일로 변환
- 세무 신고용 형식으로 데이터 포맷팅
"""

import pandas as pd
from datetime import datetime
from pathlib import Path
from typing import Dict
from fastapi import HTTPException
from app.core.config import settings


def create_receipt_excel(analysis_result: Dict) -> str:
    """
    분석 결과를 엑셀 파일로 변환합니다.
    
    Args:
        analysis_result: AI 분석 결과 딕셔너리
        
    Returns:
        str: 생성된 엑셀 파일 경로
        
    Raises:
        HTTPException: 엑셀 파일 생성 중 오류 발생 시
    """
    try:
        receipt_info = analysis_result.get("receipt_info", {})
        classification = analysis_result.get("classification", {})
        items = analysis_result.get("items", [])
        
        # 품목 요약 생성
        item_summary = ", ".join([item.get("name", "") for item in items[:5]])  # 최대 5개 품목
        if len(items) > 5:
            item_summary += f" 외 {len(items) - 5}개"
        
        # 데이터프레임 생성
        df = pd.DataFrame([{
            "결제일시": receipt_info.get("date", ""),
            "상호명": receipt_info.get("store_name", ""),
            "사업자번호": receipt_info.get("biz_number", ""),
            "총결제액": receipt_info.get("total_amount", 0),
            "공급가액": receipt_info.get("supply_value", 0),
            "부가세": receipt_info.get("vat", 0),
            "면세액(의제매입)": receipt_info.get("tax_exempt_amount", 0),
            "계정과목": classification.get("account_code", ""),
            "품목요약": item_summary,
            "결제수단": receipt_info.get("payment_method", "")
        }])
        
        # 엑셀 파일 저장 경로 생성
        temp_dir = Path(settings.TEMP_DIR)
        temp_dir.mkdir(parents=True, exist_ok=True)
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        excel_filename = f"receipt_{timestamp}.xlsx"
        excel_path = temp_dir / excel_filename
        
        # 엑셀 파일 저장
        df.to_excel(str(excel_path), index=False, engine='openpyxl')
        
        return str(excel_path)
        
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"엑셀 파일 생성 중 오류 발생: {str(e)}"
        )
