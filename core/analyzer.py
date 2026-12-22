import json
import re
import time
from typing import Any, Dict, List

from google import genai
from google.genai import types

from core.validator import verify_numeric_grounding

PREFERRED_FLASH_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]


def build_gemini_client(gemini_api_key: str) -> Any:
    """표준 Gemini API 엔드포인트로 클라이언트 생성 (AIza 및 AQ. 키 모두 지원)"""
    key = (gemini_api_key or "").strip().strip('"').strip("'")
    if not key:
        return None
    return genai.Client(api_key=key)


def discover_available_flash_models(client: Any) -> List[str]:
    """현재 API 키에서 호출 가능한 최신 Flash 모델 목록을 동적 탐색"""
    discovered: List[str] = []
    try:
        for m in client.models.list():
            raw_name = getattr(m, "name", "") or ""
            short_name = raw_name.replace("models/", "").strip()
            lower = short_name.lower()
            if "flash" not in lower:
                continue
            if any(skip in lower for skip in ("image", "audio", "tts", "embedding", "live", "robotics", "computer-use")):
                continue
            discovered.append(short_name)
    except Exception:
        pass

    discovered.sort(reverse=True)
    merged: List[str] = []
    for name in discovered + PREFERRED_FLASH_MODELS:
        if name and name not in merged:
            merged.append(name)
    return merged


def _extract_pub_date(body: str) -> str:
    m = re.search(r"게시일:\s*(\d{4}-\d{2}-\d{2})", body or "")
    return m.group(1) if m else "미기재"


def _rule_based_fallback_card(doc: Dict[str, Any], reason: str) -> Dict[str, Any]:
    pub_date = _extract_pub_date(doc.get("body", ""))
    return {
        "doc_uid": doc["doc_uid"],
        "title": doc["title"],
        "source_name": doc["source_name"],
        "domain": doc["domain"],
        "change_status": doc.get("change_status", "NEW"),
        "risk_level": "검토필요",
        "impact_summary": f"[규칙 기반 자동 요약 - {reason}] {doc.get('body', '')[:280]}",
        "target_entities": "개인·법인 해당 여부 원문 확인",
        "key_dates": f"게시일: {pub_date} / 마감일: {doc.get('deadline_date') or '미기재'} / 시행일: {doc.get('effective_date') or '미기재'}",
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
    model_state: Dict[str, Any],
) -> Dict[str, Any]:
    if client is None:
        return _rule_based_fallback_card(doc, "GEMINI_API_KEY 미설정")

    body_text = doc.get("body", "")
    is_title_only = "제목 기반(원문 미수집)" in body_text or len(body_text) < 90
    raw_text = f"{doc.get('title', '')}\n{body_text}"

    title_mode_rule = (
        """
4. 현재 문서는 제목만 수집된 [제목 기반] 보도자료입니다.
   - impact_summary: "제공된 원문에 구체적 내용이 기재되어 있지 않아..." 같은 장황한 사과문을 반복하지 말고, 제목이 뜻하는 정책 핵심과 '[제목만 수집됨·본문 링크 확인]' 표기를 1~2문장으로 간결하게 작성하세요.
   - target_entities: [사업자 프로필](개인·법인, 소프트웨어·전자상거래, 부동산업·임대·개발, 서울·경기) 기준으로 '관련성: 높음/중간/낮음'과 추정 적용 대상을 1줄로 표기하세요.
   - key_dates: 게시일(YYYY-MM-DD)을 적고, 시행일·마감일은 '원문 확인'으로 간결히 적으세요.
   - recommended_action: 관련성이 낮으면 '별도 조치 불필요(참고)'로 적고, 관련성이 있으면 '공식 원문에서 세부 대상·시행일 확인 후 담당자 검토' 형태로 구체적인 확인 포인트를 1줄로 적으세요.
""".strip()
        if is_title_only
        else """
4. 본문이 충분히 제공된 문서입니다. impact_summary, target_entities, key_dates, recommended_action 각 항목을 원문 근거로 빠짐없이 구조화해 요약하세요.
""".strip()
    )

    prompt = f"""
당신은 대한민국 기업·개인 자산 및 조세·규제 리스크 분석가입니다.
아래 [사업자 프로필]과 [정책/법령 원문]만을 근거로 리스크를 분석하여 반드시 지정된 JSON 스키마로만 응답하세요.

[엄격 규칙]
1. 원문에 명시되지 않은 세율(%), 금액(원), 날짜(YYYY-MM-DD)를 절대 추측하거나 생성하지 마세요.
2. 행동 권고는 단정적 법률 자문 대신 '기한 확인·증빙 확보·담당자 검토' 톤으로 작성하세요.
3. 프로필 정보가 부족한 항목은 억측하지 말고 '프로필 추가 정보 필요'로 표기하세요.
{title_mode_rule}

[실행 모드]: {run_mode}
[사업자 프로필]:
{json.dumps(biz_profile, ensure_ascii=False)}

[정책/법령 원문]:
- 출처: {doc.get('source_name')} ({doc.get('domain')})
- 상태: {doc.get('change_status', 'NEW')}
- 제목: {doc.get('title')}
- 본문: {body_text}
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

    base_candidates = model_state.get("candidates", PREFERRED_FLASH_MODELS)
    preferred = model_state.get("preferred_model")
    if preferred and preferred in base_candidates:
        candidates = [preferred] + [m for m in base_candidates if m != preferred]
    else:
        candidates = list(base_candidates)

    last_err: Exception | None = None
    for model_name in candidates:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=response_schema,
                        temperature=0.1,
                    ),
                )
                if model_state.get("preferred_model") != model_name:
                    model_state["preferred_model"] = model_name
                    print(f"[INFO] 활성 Gemini 모델 확정: {model_name}")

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
                last_err = e
                err_text = f"{type(e).__name__} {e}"
                is_transient = any(tok in err_text for tok in ("ServerError", "503", "500", "429", "UNAVAILABLE"))
                if attempt == 0 and is_transient:
                    time.sleep(2)
                    continue
                # 일시 오류 재시도 실패 또는 모델 미지원(404) 시 다음 Flash 모델로 자동 우회
                break

    err_name = type(last_err).__name__ if last_err else "UnknownError"
    err_msg = str(last_err)[:120] if last_err else ""
    print(f"[WARN] Gemini API 호출 실패 ({doc['doc_uid']}): {err_name} - {err_msg}")
    return _rule_based_fallback_card(doc, f"Gemini API 장애 폴백({err_name})")


def analyze_documents(
    actionable_docs: List[Dict[str, Any]],
    biz_profile: Dict[str, Any],
    gemini_api_key: str,
    run_mode: str,
    max_llm_calls: int = 15,
) -> List[Dict[str, Any]]:
    client = build_gemini_client(gemini_api_key)
    model_state: Dict[str, Any] = {
        "preferred_model": None,
        "candidates": discover_available_flash_models(client) if client else [],
    }
    results: List[Dict[str, Any]] = []

    for idx, doc in enumerate(actionable_docs):
        if idx < max_llm_calls:
            results.append(analyze_single_doc(client, doc, biz_profile, run_mode, model_state))
        else:
            results.append(_rule_based_fallback_card(doc, "일일 LLM 호출 상한 초과 폴백"))
    return results
