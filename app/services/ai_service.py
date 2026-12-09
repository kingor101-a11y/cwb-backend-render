"""
AI 분석 서비스 (Google Gemini 연동)

이 파일의 역할:
- Google Gemini API 호출 및 응답 처리
- 영수증 이미지 분석 프롬프트 관리
- AI 응답 파싱 및 검증
- 추후 Google Vision API (OCR) 연동 준비
"""

import json
import logging
from time import perf_counter
from typing import Dict, List, Optional
from fastapi import HTTPException
from PIL import Image
from google import genai
from google.genai import types
from app.core.config import settings


logger = logging.getLogger(__name__)


# Gemini 모델 인스턴스 (싱글톤 패턴)
_gemini_client: Optional[genai.Client] = None


def get_gemini_model() -> genai.Client:
    """
    Gemini 모델 인스턴스를 반환합니다.
    
    Returns:
        GenerativeModel: Gemini 모델 인스턴스
    """
    global _gemini_client
    
    if _gemini_client is None:
        if not settings.gemini_api_key:
            raise ValueError(
                "Google API 키가 설정되지 않았습니다. "
                "GOOGLE_API_KEY 환경 변수를 확인하세요."
            )
        
        _gemini_client = genai.Client(api_key=settings.gemini_api_key)
    
    return _gemini_client


# 영수증 분석용 시스템 프롬프트
RECEIPT_ANALYSIS_PROMPT = '너는 한국의 세무 전문가다. 영수증 이미지를 분석하여 다음 정보를 추출하고 분류해야 한다.\n\n**중요 규칙:**\n1. \'우유\', \'생두\', \'과일\', \'채소\', \'도서\' 등은 반드시 [면세]로 분류한다.\n2. 카페 관련 계정과목 매핑:\n   - 원두/우유 → 재료비\n   - 컵/빨대 → 소모품비\n   - 식대 → 복리후생비\n3. 결과는 반드시 JSON 포맷으로 리턴한다.\n4. 카드사는 영수증에 카드사명이 명확히 표시된 경우에만 추출한다.\n   카드번호나 결제수단만 보고 카드사를 추측하지 않으며, 확인할 수 없으면 빈 문자열로 둔다.\n\n**JSON 구조:**\n{\n  "receipt_info": {\n    "store_name": "상호명",\n    "biz_number": "사업자번호 (없으면 빈 문자열)",\n    "date": "YYYY-MM-DD 형식",\n    "total_amount": 총결제액 (숫자),\n    "supply_value": 공급가액 (숫자),\n    "vat": 부가세 (숫자),\n    "tax_exempt_amount": 면세액 (숫자, 면세 품목이 없으면 0),\n    "payment_method": "결제수단 (현금/카드/계좌이체 등)",\n    "card_company": "영수증에 명확히 표시된 카드사명 (확인할 수 없으면 빈 문자열)",\n    "card_number": "영수증에 표시된 마스킹 카드번호 (확인할 수 없으면 빈 문자열)"\n  },\n  "classification": {\n    "account_code": "계정과목 (재료비/소모품비/복리후생비 등)",\n    "is_tax_free": true/false,\n    "reason": "분류 이유"\n  },\n  "items": [\n    {"name": "품목명", "price": 가격 (숫자), "is_tax_free": true/false}\n  ]\n}\n\n\n[중복 영수증 식별용 추가 추출 규칙]\nreceipt_info 안에 아래 세 필드를 추가한다. 기존 필드와 품목 정보는 그대로 유지한다.\n- approval_number: 결제 영수증에 명확히 인쇄된 카드 승인번호만 문자열로 추출한다.\n  앞자리 0을 보존한다. 주문번호, 영수증 번호, 바코드를 승인번호로 사용하지 않는다.\n  현금 거래이거나 승인번호가 없거나 흐리면 빈 문자열 ""로 둔다.\n- payment_time: 영수증에 명확히 표시된 해당 결제 시각을 "HH:MM" 또는 "HH:MM:SS"로 추출한다.\n  시각이 없으면 빈 문자열 ""로 둔다. 없는 초를 00으로 보충하거나 업로드 시각으로 추측하지 않는다.\n- transaction_type: 영수증에 구매/정상 매출 승인이 명확하면 "purchase",\n  취소는 "cancel", 환불은 "refund", 불명확하면 "unknown"으로 둔다.\n사업자번호, 결제일(date), 승인번호, 결제시각은 반드시 결제 영수증에서 읽는다.\n구매목록, 촬영 날짜, 파일명, 현재 날짜로 추측하여 채우지 않는다.\n총액이 같다는 이유로 다른 거래를 같은 거래로 해석하지 않는다.\nJSON 필드 예시(값을 그대로 복사하지 말고 실제 영수증에서 확인):\n"approval_number": "", "payment_time": "", "transaction_type": "unknown"\n'


MULTI_RECEIPT_ANALYSIS_PROMPT = '너는 한국의 세무 전문가다.\n첫 번째 이미지는 영수증(결제 정보)이고, 두 번째 이미지는 구매 목록(주문 상세)이다.\n두 이미지를 합쳐서 하나의 완전한 지출 내역으로 정리해줘.\n\n영수증에서는 결제금액, 결제수단, 날짜와 명확히 표시된 카드사를 가져오고\n구매 목록에서는 품목명, 수량, 옵션, 가격을 가져와서\n하나의 JSON으로 합쳐서 반환해줘.\n\n카드사는 영수증에 카드사명이 명확히 표시된 경우에만 추출하고,\n확인할 수 없으면 추측하지 말고 빈 문자열로 반환해줘.\n\n결과는 반드시 JSON 포맷으로만 리턴한다.\n\n[중복 영수증 식별용 추가 추출 규칙]\nreceipt_info 안에 아래 세 필드를 추가한다. 기존 필드와 품목 정보는 그대로 유지한다.\n- approval_number: 결제 영수증에 명확히 인쇄된 카드 승인번호만 문자열로 추출한다.\n  앞자리 0을 보존한다. 주문번호, 영수증 번호, 바코드를 승인번호로 사용하지 않는다.\n  현금 거래이거나 승인번호가 없거나 흐리면 빈 문자열 ""로 둔다.\n- payment_time: 영수증에 명확히 표시된 해당 결제 시각을 "HH:MM" 또는 "HH:MM:SS"로 추출한다.\n  시각이 없으면 빈 문자열 ""로 둔다. 없는 초를 00으로 보충하거나 업로드 시각으로 추측하지 않는다.\n- transaction_type: 영수증에 구매/정상 매출 승인이 명확하면 "purchase",\n  취소는 "cancel", 환불은 "refund", 불명확하면 "unknown"으로 둔다.\n사업자번호, 결제일(date), 승인번호, 결제시각은 반드시 결제 영수증에서 읽는다.\n구매목록, 촬영 날짜, 파일명, 현재 날짜로 추측하여 채우지 않는다.\n총액이 같다는 이유로 다른 거래를 같은 거래로 해석하지 않는다.\nJSON 필드 예시(값을 그대로 복사하지 말고 실제 영수증에서 확인):\n"approval_number": "", "payment_time": "", "transaction_type": "unknown"\n'


def normalize_card_fields(analysis_result: Dict) -> Dict:
    """Normalize explicit Gemini card fields without inferring an issuer."""
    receipt_info = analysis_result.get("receipt_info")
    if not isinstance(receipt_info, dict):
        return analysis_result

    if not str(receipt_info.get("card_company", "")).strip():
        for field_name in ("card_issuer", "issuer", "card_name"):
            value = receipt_info.get(field_name)
            if isinstance(value, str) and value.strip():
                receipt_info["card_company"] = value.strip()
                break
        else:
            receipt_info["card_company"] = ""

    if not str(receipt_info.get("card_number", "")).strip():
        for field_name in ("card_no", "masked_card_number", "cardNumber"):
            value = receipt_info.get(field_name)
            if isinstance(value, str) and value.strip():
                receipt_info["card_number"] = value.strip()
                break
        else:
            receipt_info["card_number"] = ""
    return analysis_result


def analyze_receipt_image(
    image_path: str,
    timings: Optional[Dict[str, float]] = None,
) -> Dict:
    """
    Google Gemini API를 사용하여 영수증 이미지를 분석합니다.
    
    Args:
        image_path: 분석할 이미지 파일 경로
        
    Returns:
        Dict: 분석 결과 딕셔너리 (JSON 구조)
        
    Raises:
        HTTPException: AI 분석 중 오류가 발생한 경우
    """
    try:
        timings = timings if timings is not None else {}
        preprocessing_started = perf_counter()
        # 이미지 형식을 확인하고 Gemini inline data로 전달합니다.
        with Image.open(image_path) as image:
            mime_type = Image.MIME.get(image.format)
        if not mime_type:
            raise ValueError("지원하지 않는 이미지 MIME 형식입니다.")
        with open(image_path, "rb") as image_file:
            image_bytes = image_file.read()
        timings["image_preprocess_and_bytes_ms"] = round(
            (perf_counter() - preprocessing_started) * 1000,
            2,
        )
        
        # 프롬프트 구성
        user_prompt = f"""{RECEIPT_ANALYSIS_PROMPT}

이 영수증 이미지를 분석하여 위에서 요구한 JSON 형식으로 결과를 반환해주세요."""

        # Gemini 클라이언트 가져오기
        client = get_gemini_model()
        
        # Gemini API 호출 (JSON 모드로 응답 받음)
        gemini_started = perf_counter()
        response = client.models.generate_content(
            model=settings.GEMINI_MODEL,
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                user_prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        timings["gemini_api_ms"] = round(
            (perf_counter() - gemini_started) * 1000,
            2,
        )
        
        # 응답에서 텍스트 추출
        parsing_started = perf_counter()
        content = response.text.strip()
        
        # JSON 파싱 (마크다운 코드 블록 제거)
        if "```json" in content:
            content = content.split("```json")[1].split("```")[0].strip()
        elif "```" in content:
            content = content.split("```")[1].split("```")[0].strip()
        
        analysis_result = normalize_card_fields(json.loads(content))
        timings["gemini_json_parse_ms"] = round(
            (perf_counter() - parsing_started) * 1000,
            2,
        )
        
        # 응답 검증 (기본적인 구조 확인)
        if "receipt_info" not in analysis_result:
            raise ValueError("AI 응답에 receipt_info가 포함되지 않았습니다.")
        
        return analysis_result
        
    except json.JSONDecodeError as error:
        logger.error("Gemini JSON parsing failed (%s)", type(error).__name__)
        raise HTTPException(
            status_code=500,
            detail="AI 응답 형식을 처리하지 못했습니다.",
        ) from None
    except HTTPException:
        raise
    except Exception as error:
        logger.error("Gemini image analysis failed (%s)", type(error).__name__)
        raise HTTPException(
            status_code=500,
            detail="AI 분석 중 오류가 발생했습니다.",
        ) from None


def analyze_receipt_pdf(
    pdf_path: str,
    timings: Optional[Dict[str, float]] = None,
) -> Dict:
    """Google Gemini API를 사용하여 PDF 영수증을 분석합니다."""
    try:
        timings = timings if timings is not None else {}
        preprocessing_started = perf_counter()
        with open(pdf_path, "rb") as pdf_file:
            pdf_bytes = pdf_file.read()
        timings["image_preprocess_and_bytes_ms"] = round(
            (perf_counter() - preprocessing_started) * 1000,
            2,
        )

        client = get_gemini_model()
        gemini_started = perf_counter()
        response = client.models.generate_content(
            model=settings.GEMINI_MODEL,
            contents=[
                types.Part.from_bytes(
                    data=pdf_bytes,
                    mime_type="application/pdf",
                ),
                RECEIPT_ANALYSIS_PROMPT,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        timings["gemini_api_ms"] = round(
            (perf_counter() - gemini_started) * 1000,
            2,
        )
        parsing_started = perf_counter()
        analysis_result = normalize_card_fields(json.loads(response.text.strip()))
        timings["gemini_json_parse_ms"] = round(
            (perf_counter() - parsing_started) * 1000,
            2,
        )
        if "receipt_info" not in analysis_result:
            raise ValueError("AI 응답에 receipt_info가 포함되지 않았습니다.")
        return analysis_result
    except HTTPException:
        raise
    except Exception as error:
        logger.error("Gemini PDF analysis failed (%s)", type(error).__name__)
        raise HTTPException(
            status_code=500,
            detail="PDF AI 분석 중 오류가 발생했습니다.",
        ) from None


def analyze_receipt_multi(
    file_paths: List[str],
    timings: Optional[Dict[str, float]] = None,
) -> Dict:
    """영수증과 구매목록을 Gemini에 함께 전달하여 분석합니다."""
    try:
        timings = timings if timings is not None else {}
        preprocessing_started = perf_counter()
        contents = []
        for file_path in file_paths:
            if file_path.lower().endswith(".pdf"):
                mime_type = "application/pdf"
            else:
                with Image.open(file_path) as image:
                    mime_type = Image.MIME.get(image.format)
                if not mime_type:
                    raise ValueError(f"지원하지 않는 이미지 형식입니다: {file_path}")

            with open(file_path, "rb") as uploaded_file:
                contents.append(
                    types.Part.from_bytes(
                        data=uploaded_file.read(),
                        mime_type=mime_type,
                    )
                )

        timings["image_preprocess_and_bytes_ms"] = round(
            (perf_counter() - preprocessing_started) * 1000,
            2,
        )
        contents.append(MULTI_RECEIPT_ANALYSIS_PROMPT)
        client = get_gemini_model()
        gemini_started = perf_counter()
        response = client.models.generate_content(
            model=settings.GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        timings["gemini_api_ms"] = round(
            (perf_counter() - gemini_started) * 1000,
            2,
        )
        parsing_started = perf_counter()
        analysis_result = normalize_card_fields(json.loads(response.text.strip()))
        timings["gemini_json_parse_ms"] = round(
            (perf_counter() - parsing_started) * 1000,
            2,
        )
        if "receipt_info" not in analysis_result:
            raise ValueError("AI 응답에 receipt_info가 포함되지 않았습니다.")
        return analysis_result
    except HTTPException:
        raise
    except Exception as error:
        logger.error("Gemini combined analysis failed (%s)", type(error).__name__)
        raise HTTPException(
            status_code=500,
            detail="통합 AI 분석 중 오류가 발생했습니다.",
        ) from None


def extract_text_with_ocr(image_path: str) -> str:
    """
    Google Vision API를 사용하여 이미지에서 텍스트를 추출합니다 (OCR).
    
    추후 Google Vision API 연동 시 구현합니다.
    
    Args:
        image_path: OCR을 수행할 이미지 파일 경로
        
    Returns:
        str: 추출된 텍스트
        
    Raises:
        HTTPException: OCR 처리 중 오류가 발생한 경우
    """
    # TODO: Google Vision API 연동
    # from google.cloud import vision
    # client = vision.ImageAnnotatorClient()
    # ...
    
    raise NotImplementedError("Google Vision API 연동이 아직 구현되지 않았습니다.")
