import json
from typing import Any, Dict, List

from google import genai
from google.genai import types

from core.validator import verify_numeric_grounding


def build_gemini_client(gemini_api_key: str) -> Any:
    """
    AQ. 접두사(Vertex AI Express/통합 인증 키)와 AIzaSy(표준 키)를
    자동 판별하여 알맞은 엔드포인트로 Gemini 클라이언트를 생성
    """
    key = (gemini_api_key or "").strip().strip('"').strip("'")
    if not key:
        return None
    if key.startswith("AQ."):
        return genai.Client(vertexai=True, api_key=key)
    return genai.Client(api_key=key)


def _rule_based_fallback_card(doc: Dict[str, Any], reason: str) -> Dict[str, Any]:
    return {
        "doc_uid": doc["doc_uid"],
        "title": doc["title"],
        "source_name": doc["source_name"],
        "domain": doc["domain"],
        "change_status": doc.get("change_status", "NEW"),
        "risk_level": "검토필요",
        "impact_summary": f"[규칙 기반 자동 요약 - {reason}] {doc.get('body', '')[:280]}",
        "target_entities": "개인·법인 해당 여부 원문 확인",
        "key_dates": f"마감일: {doc.get('deadline_date') or '미기재'} / 시행일: {doc.get('effective_date') or '미기재'}",
        "recommended_action": "기한 확인 · 관련 증빙 확보 · 담당 세무/법무 전문가 검토",
        "url": doc["url"],
        "verification_status": "규칙기반(LLM 미사용)",
        "unverified_tokens": [],
    }


def analyze_single_doc(
    client: Any,
    doc: Dict[str, Any],
    biz_profile: Dict[str, Any],
    run_mode: str,
) -> Dict[str, Any]:
    if client is None:
        return _rule_based_fallback_card(doc, "GEMINI_API_KEY 미설정")

    raw_text = f"{doc.get('title', '')}\n{doc.get('body', '')}"
    prompt = f"""
당신은 대한민국 기업·개인 자산 및 조세·규제 리스크 분석가입니다.
아래 [사업자 프로필]과 [정책/법령 원문]만을 근거로 리스크를 분석하여 반드시 지정된 JSON 스키마로만 응답하세요.

[엄격 규칙]
1. 원문에 명시되지 않은 세율(%), 금액(원), 날짜(YYYY-MM-DD)를 절대 추측하거나 생성하지 마세요.
2. 행동 권고는 단정적 법률 자문 대신 '기한 확인·증빙 확보·담당자 검토' 톤으로 작성하세요.
3. 프로필 정보가 부족한 항목은 억측하지 말고 '프로필 추가 정보 필요'로 표기하세요.

[실행 모드]: {run_mode}
[사업자 프로필]:
{json.dumps(biz_profile, ensure_ascii=False)}

[정책/법령 원문]:
- 출처: {doc.get('source_name')} ({doc.get('domain')})
- 상태: {doc.get('change_status', 'NEW')}
- 제목: {doc.get('title')}
- 본문: {doc.get('body')}
- 마감일: {doc.get('deadline_date') or '미기재'}
- 시행일: {doc.get('effective_date') or '미기재'}
""".strip()

    response_schema = {
        "type": "OBJECT",
        "properties": {
            "risk_level": {"type": "STRING", "enum": ["높음", "보통", "낮음", "참고"]},
            "impact_summary": {"type": "STRING"},
            "target_entities": {"type": "STRING"},
            "key_dates": {"type": "STRING"},
            "recommended_action": {"type": "STRING"},
        },
        "required": ["risk_level", "impact_summary", "target_entities", "key_dates", "recommended_action"],
    }

    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=response_schema,
                temperature=0.1,
            ),
        )
        parsed = json.loads(response.text)
        merged = {
            "doc_uid": doc["doc_uid"],
            "title": doc["title"],
            "source_name": doc["source_name"],
            "domain": doc["domain"],
            "change_status": doc.get("change_status", "NEW"),
            "url": doc["url"],
            **parsed,
        }
        return verify_numeric_grounding(merged, raw_text)

    except Exception as e:
        print(f"[WARN] Gemini API 호출 실패 ({doc['doc_uid']}): {type(e).__name__} - {str(e)[:120]}")
        return _rule_based_fallback_card(doc, f"Gemini API 장애 폴백({type(e).__name__})")


def analyze_documents(
    actionable_docs: List[Dict[str, Any]],
    biz_profile: Dict[str, Any],
    gemini_api_key: str,
    run_mode: str,
    max_llm_calls: int = 15,
) -> List[Dict[str, Any]]:
    client = build_gemini_client(gemini_api_key)
    results: List[Dict[str, Any]] = []

    for idx, doc in enumerate(actionable_docs):
        if idx < max_llm_calls:
            results.append(analyze_single_doc(client, doc, biz_profile, run_mode))
        else:
            results.append(_rule_based_fallback_card(doc, "일일 LLM 호출 상한 초과 폴백"))
    return results
