"""
AI 분석 서비스 (Google Gemini 연동)

이 파일의 역할:
- Google Gemini API 호출 및 응답 처리
- 영수증 이미지 분석 프롬프트 관리
- AI 응답 파싱 및 검증
- 추후 Google Vision API (OCR) 연동 준비
"""

from decimal import ROUND_HALF_UP, Decimal
import io
import json
import logging
import re
import time
from datetime import date as _date
from time import perf_counter
from typing import Dict, List, Optional
from fastapi import HTTPException
from PIL import Image, ImageOps
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from app.core.config import settings


logger = logging.getLogger(__name__)


GEMINI_TIMEOUT_MS = 60_000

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
        
        # A stalled call must not hold the upload lease (receipt_dedup.LEASE_SECONDS).
        _gemini_client = genai.Client(
            api_key=settings.gemini_api_key,
            http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS),
        )
    
    return _gemini_client


# 영수증 분석용 시스템 프롬프트
RECEIPT_ANALYSIS_PROMPT = '너는 한국의 세무 전문가다. 영수증 이미지를 분석하여 다음 정보를 추출하고 분류해야 한다.\n\n**중요 규칙:**\n1. \'우유\', \'생두\', \'과일\', \'채소\', \'도서\' 등은 반드시 [면세]로 분류한다.\n2. 카페 관련 계정과목 매핑:\n   - 원두/우유 → 재료비\n   - 컵/빨대 → 소모품비\n   - 식대 → 식비\n3. 결과는 반드시 JSON 포맷으로 리턴한다.\n4. 카드사는 영수증에 카드사명이 명확히 표시된 경우에만 추출한다.\n   카드번호나 결제수단만 보고 카드사를 추측하지 않으며, 확인할 수 없으면 빈 문자열로 둔다.\n\n**JSON 구조:**\n{\n  "receipt_info": {\n    "store_name": "상호명",\n    "biz_number": "사업자번호 (없으면 빈 문자열)",\n    "date": "YYYY-MM-DD 형식",\n    "total_amount": 총결제액 (숫자),\n    "supply_value": 공급가액 (숫자),\n    "vat": 부가세 (숫자),\n    "tax_exempt_amount": 면세액 (숫자, 면세 품목이 없으면 0),\n    "payment_method": "결제수단 (현금/카드/계좌이체 등)",\n    "card_company": "영수증에 명확히 표시된 카드사명 (확인할 수 없으면 빈 문자열)",\n    "card_number": "영수증에 표시된 마스킹 카드번호 (확인할 수 없으면 빈 문자열)"\n  },\n  "classification": {\n    "account_code": "계정과목 (재료비/소모품비/식비/차량유지비/통신비/수선비/기타 중 하나)",\n    "is_tax_free": true/false,\n    "reason": "분류 이유"\n  },\n  "items": [\n    {"name": "품목명", "price": 가격 (숫자), "is_tax_free": true/false}\n  ]\n}\n\n\n[중복 영수증 식별용 추가 추출 규칙]\nreceipt_info 안에 아래 세 필드를 추가한다. 기존 필드와 품목 정보는 그대로 유지한다.\n- approval_number: 결제 영수증에 명확히 인쇄된 카드 승인번호만 문자열로 추출한다.\n  앞자리 0을 보존한다. 주문번호, 영수증 번호, 바코드를 승인번호로 사용하지 않는다.\n  현금 거래이거나 승인번호가 없거나 흐리면 빈 문자열 ""로 둔다.\n- payment_time: 영수증에 명확히 표시된 해당 결제 시각을 "HH:MM" 또는 "HH:MM:SS"로 추출한다.\n  시각이 없으면 빈 문자열 ""로 둔다. 없는 초를 00으로 보충하거나 업로드 시각으로 추측하지 않는다.\n- transaction_type: 영수증에 구매/정상 매출 승인이 명확하면 "purchase",\n  취소는 "cancel", 환불은 "refund", 불명확하면 "unknown"으로 둔다.\n사업자번호, 결제일(date), 승인번호, 결제시각은 반드시 결제 영수증에서 읽는다.\n구매목록, 촬영 날짜, 파일명, 현재 날짜로 추측하여 채우지 않는다.\n총액이 같다는 이유로 다른 거래를 같은 거래로 해석하지 않는다.\nJSON 필드 예시(값을 그대로 복사하지 말고 실제 영수증에서 확인):\n"approval_number": "", "payment_time": "", "transaction_type": "unknown"\n'


# 문서 종류. 결제 증빙이 아닌 문서(STATEMENT_DOC_TYPES)는 같은 거래의 결제 영수증과
# 따로 올라오면 지출이 두 번 잡힐 수 있어 중복 확인에서 따로 다룬다.
DOCUMENT_TYPES = ("영수증", "거래명세서", "세금계산서", "계산서", "주문내역", "기타")
STATEMENT_DOC_TYPES = ("거래명세서", "세금계산서", "계산서", "주문내역")

# Account codes offered by the app's edit screens; the AI must pick one of these.
ACCOUNT_CODES = ("재료비", "소모품비", "식비", "차량유지비", "통신비", "수선비", "기타")
ACCOUNT_CODE_ALIASES = {
    "복리후생비": "식비", "식대": "식비", "접대비": "식비",
    "차량비": "차량유지비", "유류비": "차량유지비", "주유비": "차량유지비",
    "수선유지비": "수선비", "수리비": "수선비",
    "원재료비": "재료비", "매입": "재료비",
    "비품": "소모품비", "사무용품비": "소모품비",
}

ACCURACY_RULES = """

[정확도 규칙 - 반드시 지킨다]
1. store_name: 실제로 물건이나 서비스를 판매한 곳(판매처)의 이름을 쓴다.
   - 영수증에 '판매자 정보'(판매자상호)와 '가맹점 정보'가 따로 있으면(네이버페이·카카오페이
     통합 카드 영수증, 오픈마켓 등) 반드시 '판매자상호'와 그 판매자의 사업자등록번호를 쓴다.
   - '이용상점'과 '결제서비스업체'가 따로 있으면 '이용상점'의 상호와 사업자등록번호를 쓴다.
   - 결제대행사·간편결제사(네이버파이낸셜, 카카오페이, 토스페이먼츠, KG이니시스, NHN KCP,
     나이스페이, 페이코 등)나 카드사 이름은 판매자가 아니므로 store_name 과 biz_number 에 쓰지 않는다.
   - 위 구분이 없는 일반 매출전표는 '가맹점명/상호'를 쓴다.
2. total_amount: 할인·쿠폰·포인트를 반영한 뒤 실제로 결제된 최종 금액
   ('결제금액', '승인금액', '받을금액', '합계')을 쓴다.
   할인액, 쿠폰액, 포인트 사용·적립액, 받은 돈, 거스름돈은 총액이 아니다.
3. items: 할인, 쿠폰, 포인트, 적립, 봉투 보증금 환급 같은 줄은 품목에 넣지 않는다.
4. 금액은 쉼표와 '원' 없이 숫자만 쓴다.
5. 공급가액·부가세: 영수증에 적힌 값이 있으면 그대로 쓴다.
   부가세가 따로 적혀 있지 않으면 과세 금액(총액 - 면세액)에 대해
   부가세 = 과세 금액 ÷ 11 (원 미만 반올림), 공급가액 = 과세 금액 - 부가세 로 계산한다.
   면세 품목만 있으면 tax_exempt_amount = 총액, supply_value = 0, vat = 0 이다.
6. 검증: supply_value + vat + tax_exempt_amount 가 total_amount 와 같아야 한다.
7. account_code 는 반드시 다음 중 하나만 쓴다: 재료비, 소모품비, 식비, 차량유지비, 통신비, 수선비, 기타.
   - 원두·생두·우유·시럽·파우더·과일 등 음료와 음식 재료 → 재료비
   - 컵·빨대·뚜껑·포장재·세제·위생용품 → 소모품비
   - 음식점 식사, 직원 식대 → 식비
   - 주유·주차·통행료·세차 → 차량유지비
   - 휴대폰·인터넷 요금 → 통신비
   - 장비 수리·부품 교체 → 수선비
   - 그 외 → 기타
8. date 는 YYYY-MM-DD, biz_number 는 영수증에 있으면 000-00-00000 형식으로 쓴다.
9. 중복 판정용 식별 정보를 영수증에 보이는 그대로 옮긴다(추측 금지, 없으면 빈 문자열).
   - approval_number: 카드 승인번호.
   - order_number: '주문번호', '주문 ID', 'ORDER NO' 등 주문 식별값. 대소문자·하이픈·영문을
     그대로 둔다. 승인번호, 영수증 번호, 가맹점번호, 사업자번호와 혼동하지 않는다.
   - payment_time: 결제 시각을 초까지 보이면 HH:MM:SS, 분까지만 보이면 HH:MM 으로 쓴다.
"""

# 거래명세서·주문내역 규칙 (CWB 장부와 같은 기준, 2026-12)
STATEMENT_RULES = """

[거래명세서·주문내역 규칙 - 반드시 지킨다]
10. document_type: 이 문서가 무엇인지 하나만 쓴다.
    영수증(카드·현금 영수증, 매출전표, 이체 확인), 거래명세서, 세금계산서, 계산서, 주문내역(쇼핑몰 주문 화면), 기타.
    '전자계산서'·'계산서'(부가세 칸이 없는 면세 계산서)는 계산서, '전자세금계산서'·'세금계산서'는 세금계산서 로 구별한다.
    결제 영수증과 구매목록을 함께 받았으면 영수증 으로 쓴다.
11. 같은 문서가 '공급자 보관용'과 '공급받는자 보관용'처럼 두 장 이상 찍혀 있으면 한 장만 읽는다.
    품목과 금액을 두 번 넣거나 더하지 않는다. 발급번호·금액·품목이 같으면 같은 문서다.
12. document_number: 거래명세서·세금계산서의 '발급 No.', '문서번호', '전표번호'처럼 그 문서를 구별하는 번호를
    보이는 그대로 쓴다. 이 번호는 order_number 나 approval_number 에 넣지 않는다. 없으면 빈 문자열.
    전자계산서·전자세금계산서의 국세청 '승인번호'(예: 20261026-41000151-00005147)도 카드 승인번호가 아니니 document_number 에 쓴다.
13. 결제 영수증 없이 거래명세서·세금계산서·주문내역만 받았을 때 date 는 실제 거래일이다. 찾는 순서:
    품목의 '일자' 칸 → 주문일·결제일·거래일 → 발급번호 앞의 날짜(예: 20261209-0000493 이면 2026-12-09)
    → 그래도 없으면 발행일·작성일. '발행일'·'출력일'은 문서를 뽑은 날일 수 있어 앞의 날짜가 있으면 쓰지 않는다.
    결제 영수증을 함께 받았으면 지금처럼 결제 영수증의 날짜를 쓴다.
14. 적립금·할인·쿠폰·포인트·마일리지로 깎은 금액은 discount_amount 에 양수로 쓴다(없으면 0).
    total_amount 는 할인을 뺀 뒤 실제로 낼(낸) 금액이다. '금액: ₩521,960'처럼 청구·결제 금액이 따로 적혀 있으면 그 값을 쓴다.
    표 아래 '합계'가 할인·적립금을 빼지 않고 오히려 더해 놓은 숫자일 수 있으니, 그런 합계는 total_amount 로 쓰지 않는다.
    supply_value·vat·tax_exempt_amount 도 할인을 뺀 뒤 금액 기준으로 쓴다.
15. items 의 name 은 앞의 [SALE]·[특가] 같은 꺾쇠 표시와 뒤의 '(=20kg)'·'(+3,000원)' 같은 괄호 설명을 빼고 품목 이름만 쓴다.
    price 는 할인 전 그 품목의 금액 그대로 둔다(할인은 discount_amount 에만).
16. 계산서(면세 계산서)의 '공급가액'은 면세 금액이다. tax_exempt_amount 에 쓰고 supply_value·vat 는 0 으로 둔다.
    payment_method 는 현금·수표·어음·외상미수금 칸 중 금액이 적힌 칸을 보고 쓴다(현금 칸이면 계좌이체).
"""

# 과세·면세 구분 규칙: 인쇄된 금액이 품목 이름보다 우선이다 (2026-12)
TAX_RULES = """

[과세·면세 구분 규칙 - 앞의 '과일은 면세' 규칙보다 우선한다]
17. tax_printed: 문서에 인쇄된 부가세 표시를 그대로 옮긴다. 계산하거나 추측하지 않는다.
    부가세(세액) 칸에 0보다 큰 금액이 인쇄되어 있으면 "과세",
    부가세가 0으로 인쇄되어 있거나 전액이 면세 금액으로 인쇄되어 있거나 세액 칸이 없는 계산서이면 "면세",
    부가세·면세 표시가 아무것도 없으면 "없음".
18. "과세"이면 인쇄된 공급가액·부가세를 그대로 쓴다. 품목이 과일이나 우유처럼 보여도 전액 면세로 바꾸지 않는다.
    과세와 면세가 함께 인쇄된 영수증은 각각의 금액을 그대로 쓴다.
19. 면세는 가공하지 않은 농산물(생과일·냉동과일·채소·생두)과 흰 우유 등이다.
    과일청(딸기청·자몽청·유자청·레몬청), 시럽, 퓨레, 잼, 농축액, 주스, 소스, 파우더, 볶은 원두는
    과일이나 커피 이름이 들어 있어도 가공식품이므로 과세이다. is_tax_free 를 false 로 쓴다.
"""

RECEIPT_ANALYSIS_PROMPT += ACCURACY_RULES + STATEMENT_RULES + TAX_RULES

MULTI_RECEIPT_ANALYSIS_PROMPT = '너는 한국의 세무 전문가다.\n첫 번째 이미지는 영수증(결제 정보)이고, 두 번째 이미지는 구매 목록(주문 상세)이다.\n두 이미지를 합쳐서 하나의 완전한 지출 내역으로 정리해줘.\n\n영수증에서는 결제금액, 결제수단, 날짜와 명확히 표시된 카드사를 가져오고\n구매 목록에서는 품목명, 수량, 옵션, 가격을 가져와서\n하나의 JSON으로 합쳐서 반환해줘.\n\n카드사는 영수증에 카드사명이 명확히 표시된 경우에만 추출하고,\n확인할 수 없으면 추측하지 말고 빈 문자열로 반환해줘.\n\n결과는 반드시 JSON 포맷으로만 리턴한다.\n\n[중복 영수증 식별용 추가 추출 규칙]\nreceipt_info 안에 아래 세 필드를 추가한다. 기존 필드와 품목 정보는 그대로 유지한다.\n- approval_number: 결제 영수증에 명확히 인쇄된 카드 승인번호만 문자열로 추출한다.\n  앞자리 0을 보존한다. 주문번호, 영수증 번호, 바코드를 승인번호로 사용하지 않는다.\n  현금 거래이거나 승인번호가 없거나 흐리면 빈 문자열 ""로 둔다.\n- payment_time: 영수증에 명확히 표시된 해당 결제 시각을 "HH:MM" 또는 "HH:MM:SS"로 추출한다.\n  시각이 없으면 빈 문자열 ""로 둔다. 없는 초를 00으로 보충하거나 업로드 시각으로 추측하지 않는다.\n- transaction_type: 영수증에 구매/정상 매출 승인이 명확하면 "purchase",\n  취소는 "cancel", 환불은 "refund", 불명확하면 "unknown"으로 둔다.\n사업자번호, 결제일(date), 승인번호, 결제시각은 반드시 결제 영수증에서 읽는다.\n구매목록, 촬영 날짜, 파일명, 현재 날짜로 추측하여 채우지 않는다.\n총액이 같다는 이유로 다른 거래를 같은 거래로 해석하지 않는다.\nJSON 필드 예시(값을 그대로 복사하지 말고 실제 영수증에서 확인):\n"approval_number": "", "payment_time": "", "transaction_type": "unknown"\n'


MULTI_RECEIPT_ANALYSIS_PROMPT += ACCURACY_RULES + STATEMENT_RULES + TAX_RULES


def _string(description: str, **extra) -> Dict:
    return {"type": "STRING", "description": description, **extra}


def _number(description: str) -> Dict:
    return {"type": "NUMBER", "description": description}


# Gemini structured output: every field is always present, amounts are numbers.
RECEIPT_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "receipt_info": {
            "type": "OBJECT",
            "properties": {
                "store_name": _string("가맹점(판매처) 상호명"),
                "biz_number": _string("사업자번호 000-00-00000, 없으면 빈 문자열"),
                "date": _string("결제일 YYYY-MM-DD"),
                "total_amount": _number("실제 결제된 최종 금액"),
                "supply_value": _number("공급가액"),
                "vat": _number("부가세"),
                "tax_exempt_amount": _number("면세액, 없으면 0"),
                "payment_method": _string("결제수단 (카드/현금/계좌이체 등)"),
                "card_company": _string("영수증에 명확히 표시된 카드사명, 없으면 빈 문자열"),
                "card_number": _string("마스킹 카드번호, 없으면 빈 문자열"),
                "approval_number": _string("카드 승인번호, 없으면 빈 문자열"),
                "order_number": _string("주문번호/주문 ID, 없으면 빈 문자열"),
                "payment_time": _string("결제 시각 HH:MM 또는 HH:MM:SS, 없으면 빈 문자열"),
                "transaction_type": _string(
                    "거래 유형", enum=["purchase", "cancel", "refund", "unknown"]
                ),
                "document_type": _string("문서 종류", enum=list(DOCUMENT_TYPES)),
                "document_number": _string("거래명세서·세금계산서 발급번호/문서번호, 없으면 빈 문자열"),
                "discount_amount": _number("적립금·할인·쿠폰·포인트로 깎은 금액(양수), 없으면 0"),
                "tax_printed": _string("문서에 인쇄된 부가세 표시", enum=["과세", "면세", "없음"]),
            },
            "required": [
                "store_name", "biz_number", "date", "total_amount", "supply_value", "vat",
                "tax_exempt_amount", "payment_method", "card_company", "card_number",
                "approval_number", "order_number", "payment_time", "transaction_type",
                "document_type", "document_number", "discount_amount", "tax_printed",
            ],
        },
        "classification": {
            "type": "OBJECT",
            "properties": {
                "account_code": _string("계정과목", enum=list(ACCOUNT_CODES)),
                "is_tax_free": {"type": "BOOLEAN", "description": "전액 면세 여부"},
                "reason": _string("분류 이유"),
            },
            "required": ["account_code", "is_tax_free", "reason"],
        },
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": _string("품목명"),
                    "price": _number("품목 금액"),
                    "is_tax_free": {"type": "BOOLEAN", "description": "면세 품목 여부"},
                },
                "required": ["name", "price", "is_tax_free"],
            },
        },
    },
    "required": ["receipt_info", "classification", "items"],
}

GENERATION_CONFIG = types.GenerateContentConfig(
    response_mime_type="application/json",
    response_schema=RECEIPT_RESPONSE_SCHEMA,
    temperature=0.1,
)


def _won(value) -> Decimal:
    """Amount as whole won; unreadable values count as 0."""
    try:
        text = str(value if value is not None else 0).replace(",", "").replace("원", "").strip()
        return Decimal(text or "0").quantize(Decimal(1), rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal(0)


def reconcile_amounts(analysis_result: Dict) -> Dict:
    """Make supply + VAT + tax-exempt add up to the total (Korean 10% VAT)."""
    info = analysis_result.get("receipt_info")
    if not isinstance(info, dict):
        return analysis_result
    total = _won(info.get("total_amount"))
    supply = _won(info.get("supply_value"))
    vat = _won(info.get("vat"))
    exempt = _won(info.get("tax_exempt_amount"))
    classification = analysis_result.get("classification") or {}
    items = [i for i in analysis_result.get("items") or [] if isinstance(i, dict)]
    all_tax_free = (
        classification.get("is_tax_free") is True
        or (items and all(i.get("is_tax_free") is True for i in items))
    )

    if total != 0:
        if vat == 0 and exempt == 0 and supply == total and all_tax_free:
            # A tax-exempt invoice prints its exempt amount as '공급가액'.
            supply, exempt = Decimal(0), total
        if vat == 0 and supply == 0 and (all_tax_free or exempt == total):
            # Fully tax-exempt purchase (e.g. milk, green beans).
            exempt = total
        elif vat == 0 and supply == 0:
            # No VAT printed: VAT-inclusive price, VAT = taxable / 11.
            taxable = total - exempt
            vat = (taxable / 11).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            supply = taxable - vat
        elif supply == 0:
            supply = total - vat - exempt
        untaxed = total - vat * 11
        if vat > 0 and exempt == 0 and supply + vat == total and untaxed > 100 and any(
                _is_plain_exempt_food(i) for i in items):
            # Milk hidden in '공급가액': VAT is 10%, so the rest was not taxed.
            supply, exempt = vat * 10, untaxed
        difference = total - (supply + vat + exempt)
        rest = total - vat - exempt
        if vat > 0 and exempt > 0 and abs(difference) > 10 and abs(rest - vat * 10) <= 10:
            # Total, VAT and exempt amount agree; only '공급가액' was misread.
            supply, difference = rest, Decimal(0)
        # Absorb small rounding gaps into the supply value; larger gaps are left
        # for the Excel review sheet so a misread is never silently "fixed".
        if difference != 0 and abs(difference) <= 10:
            supply += difference

    info.update(
        total_amount=int(total), supply_value=int(supply),
        vat=int(vat), tax_exempt_amount=int(exempt),
    )
    return analysis_result


# Processed food that is taxable although its name contains a fruit.
_PROCESSED_FOOD = re.compile(
    r"(?:딸기|자몽|레몬|라임|유자|매실|오미자|모과|생강|대추|청귤|한라봉|복숭아|자두|블루베리|망고|패션후르츠|"
    r"사과|석류|과일|수제)\s*청(?!포도|귤|매실|사과|양|경)"
    r"|시럽|퓨레|퓌레|잼|농축액|주스|쥬스|소스|파우더|볶은|로스팅"
)


_PLAIN_EXEMPT_FOOD = re.compile(r"우유|생두|달걀|계란|생과일|채소|야채")


def _is_plain_exempt_food(item: Dict) -> bool:
    name = str(item.get("name") or "")
    return bool(_PLAIN_EXEMPT_FOOD.search(name)) and not _PROCESSED_FOOD.search(name)


def normalize_tax_kind(analysis_result: Dict) -> Dict:
    """Let the printed tax decide, then the processed-food rule; never the fruit's name.

    - 세금계산서로 읽었지만 세액이 인쇄되지 않은 국세청 문서는 면세 계산서다.
    - 부가세가 인쇄됐는데 전액 면세로 읽었거나, 과일청 같은 가공식품을 면세로 읽었으면
      과세로 돌려놓는다(부가세는 reconcile_amounts 가 과세 금액 ÷ 11 로 계산).
    """
    info = analysis_result.get("receipt_info")
    if not isinstance(info, dict):
        return analysis_result
    printed = str(info.pop("tax_printed", "") or "").strip()
    total, exempt = _won(info.get("total_amount")), _won(info.get("tax_exempt_amount"))
    if (info.get("document_type") == "세금계산서" and printed == "면세"
            and _NTS_NUMBER.match(str(info.get("document_number") or ""))):
        info["document_type"] = "계산서"
        info.update(supply_value=0, vat=0, tax_exempt_amount=int(total))
        return analysis_result
    if printed == "면세" or info.get("document_type") == "계산서" or total <= 0:
        return analysis_result

    classification = analysis_result.get("classification")
    items = [i for i in analysis_result.get("items") or [] if isinstance(i, dict)]
    free = [i for i in items if i.get("is_tax_free") is True]
    processed = [i for i in free if _PROCESSED_FOOD.search(str(i.get("name") or ""))]
    if printed == "과세" and _won(info.get("vat")) == 0 and exempt in (0, total):
        taxable_items, exempt_left = free, Decimal(0)
    elif processed and len(processed) == len(free):
        taxable_items, exempt_left = processed, Decimal(0)
    elif processed and exempt == sum(_won(i.get("price")) for i in free):
        taxable_items = processed
        exempt_left = exempt - sum(_won(i.get("price")) for i in processed)
    else:
        return analysis_result

    for item in taxable_items:
        item["is_tax_free"] = False
    if isinstance(classification, dict):
        classification["is_tax_free"] = False
    if exempt_left != exempt:
        info.update(supply_value=0, vat=0, tax_exempt_amount=int(exempt_left))
    return analysis_result


def normalize_account_code(analysis_result: Dict) -> Dict:
    """Keep account_code inside the app's list (old names map to new ones)."""
    classification = analysis_result.get("classification")
    if isinstance(classification, dict):
        code = str(classification.get("account_code") or "").strip()
        if code not in ACCOUNT_CODES:
            classification["account_code"] = ACCOUNT_CODE_ALIASES.get(code, "기타")
    return analysis_result


_DISCOUNT_WORDS = re.compile(r"적립|할인|쿠폰|포인트|에누리|마일리지")
_NAME_TAGS = re.compile(r"^(?:\s*[\[【][^\]】]{1,12}[\]】]\s*)+")
# A trailing note in brackets, one nested level allowed: '(=20kg (+191,300원))'.
_NAME_NOTE = re.compile(r"\s*[(（]((?:[^()（）]|[(（][^()（）]*[)）])*)[)）]\s*$")
_NOTE_WORDS = re.compile(r"kg|g|원|\+|=", re.IGNORECASE)
# 국세청 전자(세금)계산서 승인번호: 작성일 8자리-8자리-8자리.
_NTS_NUMBER = re.compile(r"^\s*20\d{6}-?\d{8}-?\d{8}\s*$")


def clean_item_name(name) -> str:
    """'[SALE] 케냐 키암부 AA 워시드 (=20kg)' -> '케냐 키암부 AA 워시드'."""
    text = str(name or "").strip()
    cleaned = _NAME_TAGS.sub("", text)
    note = _NAME_NOTE.search(cleaned)
    if note and _NOTE_WORDS.search(note.group(1)):
        cleaned = cleaned[:note.start()]
    cleaned = cleaned.strip()
    return cleaned or text


def _is_discount_item(item: Dict) -> bool:
    name = clean_item_name(item.get("name"))
    if _won(item.get("price")) < 0:
        return True
    return bool(_DISCOUNT_WORDS.search(name)) and len(name) <= 12


def _date_from_document_number(number: str) -> str:
    """'20261209-0000493' -> '2026-12-09' (only a real calendar date)."""
    match = re.match(r"\s*(20\d{2})(\d{2})(\d{2})(?!\d)", str(number or ""))
    if not match:
        return ""
    try:
        return _date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
    except ValueError:
        return ""


def _apply_discount_to_parts(info: Dict, total: Decimal, discount: Decimal) -> None:
    """Printed supply/VAT/exempt are often pre-discount: bring them down to the paid total."""
    supply, vat, exempt = (_won(info.get(k)) for k in ("supply_value", "vat", "tax_exempt_amount"))
    parts = supply + vat + exempt
    if discount <= 0 or total <= 0 or parts <= 0 or abs(parts - (total + discount)) > 1:
        return
    if vat == 0:
        if supply == 0:
            exempt = total
        elif exempt == 0:
            supply = total
        else:
            exempt = (exempt * total / parts).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            supply = total - exempt
    else:
        exempt = (exempt * total / parts).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        taxable = total - exempt
        vat = (taxable / 11).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        supply = taxable - vat
    info.update(supply_value=int(supply), vat=int(vat), tax_exempt_amount=int(exempt))


def normalize_statement_fields(analysis_result: Dict) -> Dict:
    """거래명세서·주문내역 정리 (CWB 장부와 같은 기준).

    - 공급자·공급받는자 보관용 두 장이 한 번에 읽혀 같은 줄이 두 번 들어오면 한 번만 둔다.
    - 적립금·할인 줄은 품목에서 빼고 discount_amount 로 옮긴다.
    - '합계'가 할인을 더해 놓은 숫자면 실제 낸 돈(품목 합계 - 할인)으로 바로잡는다.
    - 품목 이름의 [SALE] 표시와 (=20kg) 같은 괄호 설명을 뺀다.
    - 날짜를 못 읽었으면 발급번호 앞의 날짜(20261209-...)를 쓴다.
    """
    info = analysis_result.get("receipt_info")
    if not isinstance(info, dict):
        return analysis_result
    doc_type = str(info.get("document_type") or "").strip()
    info["document_type"] = doc_type if doc_type in DOCUMENT_TYPES else ""
    info["document_number"] = str(info.get("document_number") or "").strip()[:40]
    # 전자계산서 승인번호를 카드 승인번호 칸에 읽어 온 경우 문서 번호로 옮긴다.
    approval = str(info.get("approval_number") or "")
    if _NTS_NUMBER.match(approval):
        info["document_number"] = info["document_number"] or approval.strip()
        info["approval_number"] = ""
        if not info["document_type"]:
            info["document_type"] = "세금계산서" if _won(info.get("vat")) else "계산서"
    discount = abs(_won(info.get("discount_amount")))

    raw_items = analysis_result.get("items")
    items = [dict(i) for i in raw_items if isinstance(i, dict)] if isinstance(raw_items, list) else []
    total = _won(info.get("total_amount"))

    # Two copies of one statement read as one: the same rows (at least two,
    # e.g. 품목 + 적립금) repeated back to back. A single repeated row may be a
    # real second bag, so it is left alone.
    half = len(items) // 2
    if half >= 2 and len(items) % 2 == 0:
        key = lambda i: (clean_item_name(i.get("name")), _won(i.get("price")))
        if [key(i) for i in items[:half]] == [key(i) for i in items[half:]]:
            single = items[:half]
            goods = sum((_won(i.get("price")) for i in single if not _is_discount_item(i)), Decimal(0))
            off = discount or sum((abs(_won(i.get("price"))) for i in single if _is_discount_item(i)), Decimal(0))
            if total > 0 and abs(total - 2 * (goods - off)) <= 1:
                total = total / 2
                for k in ("supply_value", "vat", "tax_exempt_amount"):
                    info[k] = int((_won(info.get(k)) / 2).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            items = single

    kept, found = [], Decimal(0)
    for item in items:
        if _is_discount_item(item):
            found += abs(_won(item.get("price")))
            continue
        item["name"] = clean_item_name(item.get("name"))
        kept.append(item)
    if discount == 0:
        discount = found

    item_sum = sum((_won(i.get("price")) for i in kept), Decimal(0))
    if discount > 0 and item_sum > 0 and abs(total - (item_sum + discount)) <= 1:
        total = item_sum - discount  # 합계가 할인을 더해 놓은 경우 (550,040 -> 521,960)
    _apply_discount_to_parts(info, total, discount)

    if info["document_type"] == "계산서":
        # 면세 계산서의 '공급가액'은 면세 금액이다.
        info.update(supply_value=0, vat=0, tax_exempt_amount=int(total))
    info["total_amount"] = int(total)
    info["discount_amount"] = int(discount)
    if not str(info.get("date") or "").strip():
        info["date"] = _date_from_document_number(info["document_number"]) or info.get("date", "")
    if isinstance(raw_items, list):
        analysis_result["items"] = kept
    return analysis_result


def _image_part(image_path: str) -> types.Part:
    """Image bytes for Gemini, with EXIF rotation applied so text is upright."""
    with Image.open(image_path) as image:
        mime_type = Image.MIME.get(image.format)
        if not mime_type:
            raise ValueError("지원하지 않는 이미지 MIME 형식입니다.")
        orientation = image.getexif().get(0x0112, 1)
        if orientation not in (None, 1):
            upright = ImageOps.exif_transpose(image)
            if upright.mode not in ("RGB", "L"):
                upright = upright.convert("RGB")
            buffer = io.BytesIO()
            upright.save(buffer, format="JPEG", quality=95)
            return types.Part.from_bytes(data=buffer.getvalue(), mime_type="image/jpeg")
    with open(image_path, "rb") as image_file:
        return types.Part.from_bytes(data=image_file.read(), mime_type=mime_type)


RETRY_DELAYS_SECONDS = (2, 5)
# The precise model thinks longer: one call may take up to 110 s, so it gets a
# single retry to stay inside the upload lease (receipt_dedup.LEASE_SECONDS).
PRECISE_TIMEOUT_MS = 110_000
PRECISE_RETRY_DELAYS_SECONDS = (3,)
PRECISE_GENERATION_CONFIG = GENERATION_CONFIG.model_copy(
    update={"http_options": types.HttpOptions(timeout=PRECISE_TIMEOUT_MS)}
)
AI_BUSY_MESSAGE = "AI 서버가 일시적으로 혼잡합니다. 잠시 후 다시 시도해 주세요."
AI_QUOTA_MESSAGE = (
    "AI 사용량 한도에 도달했습니다. 잠시 후 다시 시도하거나, "
    "정밀 분석 대신 일반 분석을 이용해 주세요."
)


def _is_temporary_overload(error: Exception) -> bool:
    code = getattr(error, "code", None)
    return isinstance(error, genai_errors.ServerError) or code in (429, 503)


def _generate(client: genai.Client, *, precise: bool = False, **request):
    """Call Gemini, retrying briefly when Google reports temporary overload (503/429).

    precise=True switches to the "정밀 분석" model with a longer time limit.
    """
    if precise:
        request["model"] = settings.GEMINI_PRECISE_MODEL
        request["config"] = PRECISE_GENERATION_CONFIG
    delays = PRECISE_RETRY_DELAYS_SECONDS if precise else RETRY_DELAYS_SECONDS
    for delay in (*delays, None):
        try:
            return client.models.generate_content(**request)
        except genai_errors.APIError as error:
            if not _is_temporary_overload(error):
                raise
            if delay is None:
                code = getattr(error, "code", "")
                logger.warning("Gemini unavailable after retries (%s)", code)
                if code == 429:
                    raise HTTPException(status_code=429, detail=AI_QUOTA_MESSAGE) from None
                raise HTTPException(status_code=503, detail=AI_BUSY_MESSAGE) from None
            time.sleep(delay)


def _finalize(analysis_result: Dict) -> Dict:
    if "receipt_info" not in analysis_result:
        raise ValueError("AI 응답에 receipt_info가 포함되지 않았습니다.")
    return reconcile_amounts(normalize_tax_kind(normalize_account_code(
        normalize_statement_fields(normalize_card_fields(analysis_result)))))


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
    *,
    precise: bool = False,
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
        # 이미지 형식을 확인하고, 휴대폰 사진의 회전(EXIF)을 바로잡아 전달합니다.
        image_part = _image_part(image_path)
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
        response = _generate(
            client,
            model=settings.GEMINI_MODEL,
            contents=[image_part, user_prompt],
            config=GENERATION_CONFIG,
            precise=precise,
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
        
        # 구조 확인, 계정과목 정리, 공급가액+부가세+면세액=총액 맞추기
        analysis_result = _finalize(json.loads(content))
        timings["gemini_json_parse_ms"] = round(
            (perf_counter() - parsing_started) * 1000,
            2,
        )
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
    *,
    precise: bool = False,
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
        response = _generate(
            client,
            model=settings.GEMINI_MODEL,
            contents=[
                types.Part.from_bytes(
                    data=pdf_bytes,
                    mime_type="application/pdf",
                ),
                RECEIPT_ANALYSIS_PROMPT,
            ],
            config=GENERATION_CONFIG,
            precise=precise,
        )
        timings["gemini_api_ms"] = round(
            (perf_counter() - gemini_started) * 1000,
            2,
        )
        parsing_started = perf_counter()
        analysis_result = _finalize(json.loads(response.text.strip()))
        timings["gemini_json_parse_ms"] = round(
            (perf_counter() - parsing_started) * 1000,
            2,
        )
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
    *,
    precise: bool = False,
) -> Dict:
    """영수증과 구매목록을 Gemini에 함께 전달하여 분석합니다."""
    try:
        timings = timings if timings is not None else {}
        preprocessing_started = perf_counter()
        contents = []
        for file_path in file_paths:
            if file_path.lower().endswith(".pdf"):
                with open(file_path, "rb") as uploaded_file:
                    contents.append(
                        types.Part.from_bytes(
                            data=uploaded_file.read(),
                            mime_type="application/pdf",
                        )
                    )
            else:
                contents.append(_image_part(file_path))

        timings["image_preprocess_and_bytes_ms"] = round(
            (perf_counter() - preprocessing_started) * 1000,
            2,
        )
        contents.append(MULTI_RECEIPT_ANALYSIS_PROMPT)
        client = get_gemini_model()
        gemini_started = perf_counter()
        response = _generate(
            client,
            model=settings.GEMINI_MODEL,
            contents=contents,
            config=GENERATION_CONFIG,
            precise=precise,
        )
        timings["gemini_api_ms"] = round(
            (perf_counter() - gemini_started) * 1000,
            2,
        )
        parsing_started = perf_counter()
        analysis_result = _finalize(json.loads(response.text.strip()))
        timings["gemini_json_parse_ms"] = round(
            (perf_counter() - parsing_started) * 1000,
            2,
        )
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
