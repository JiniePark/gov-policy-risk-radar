import hashlib
import re
from datetime import datetime, date
from typing import Dict, Any, List, Tuple


def normalize_text(text: str) -> str:
    """공백·개행·특수기호 변형으로 인한 해시 오탐 방지용 정규화"""
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def compute_composite_hash(doc: Dict[str, Any]) -> str:
    """
    본문뿐 아니라 마감일·시행일·첨부파일 메타데이터를 결합해
    기한 단축 및 첨부 교체까지 정확히 UPDATED로 감지
    """
    payload = "|".join([
        normalize_text(doc.get("title", "")),
        normalize_text(doc.get("body", "")),
        str(doc.get("deadline_date", "")),
        str(doc.get("effective_date", "")),
        str(doc.get("attachment_name", "")),
        str(doc.get("attachment_size", "")),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def classify_change_status(
    doc: Dict[str, Any], state_history: Dict[str, Any]
) -> Tuple[str, str]:
    """반환: (NEW | UPDATED | UNCHANGED, new_hash)"""
    uid = doc["doc_uid"]
    new_hash = compute_composite_hash(doc)
    prev = state_history.get(uid)

    if not prev:
        return "NEW", new_hash
    if prev.get("hash") != new_hash:
        return "UPDATED", new_hash
    return "UNCHANGED", new_hash


def apply_political_noise_gate(
    doc: Dict[str, Any], watchlist_keywords: List[str], today: date | None = None
) -> str:
    """
    반환:
      - 'ACTIONABLE': 일간/주간/월간 본 분석 대상
      - 'WATCHLIST': 단순 발의안이지만 조세·금융 핵심 키워드 포함 (주간·월간 참고용)
      - 'DROP': 단순 정쟁·초기 접수 발의안 제외
    """
    today = today or date.today()
    source_domain = doc.get("domain", "")
    stage = doc.get("legal_stage", "")

    if source_domain != "입법·정치일정":
        return "ACTIONABLE"

    eff_str = doc.get("effective_date")
    if eff_str:
        try:
            eff_date = datetime.strptime(eff_str[:10], "%Y-%m-%d").date()
            if 0 <= (eff_date - today).days <= 90:
                return "ACTIONABLE"
        except ValueError:
            pass

    actionable_stages = {"소위통과", "위원회의결", "본회의의결", "정부입법예고", "공포"}
    if any(s in stage for s in actionable_stages):
        return "ACTIONABLE"

    combined = f"{doc.get('title', '')} {doc.get('body', '')}"
    if any(kw in combined for kw in watchlist_keywords):
        return "WATCHLIST"

    return "DROP"


def verify_numeric_grounding(
    llm_output: Dict[str, Any], raw_source_text: str
) -> Dict[str, Any]:
    """
    LLM이 출력한 세율(%), 금액(원), 날짜가 원문 텍스트에 실제 존재하는지 검증.
    원문에 없는 수치는 '원문 미기재(링크 확인)'으로 치환하고 검증 상태를 기록.
    """
    norm_source = re.sub(r"[\s,]", "", raw_source_text or "")
    number_pattern = re.compile(
        r"\d+(?:\.\d+)?%|\d[\d,]*(?:\.\d+)?\s*(?:조|억|만|천)?원|\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}"
    )

    unverified_tokens: List[str] = []

    def _sanitize_field(value: Any) -> Any:
        if isinstance(value, str):
            tokens = number_pattern.findall(value)
            sanitized = value
            for tok in tokens:
                compact_tok = re.sub(r"[\s,]", "", tok)
                if compact_tok not in norm_source:
                    unverified_tokens.append(tok)
                    sanitized = sanitized.replace(tok, "[원문 미기재·링크 확인]")
            return sanitized
        if isinstance(value, list):
            return [_sanitize_field(v) for v in value]
        if isinstance(value, dict):
            return {k: _sanitize_field(v) for k, v in value.items()}
        return value

    checked = _sanitize_field(llm_output)
    checked["verification_status"] = (
        "원문 일치" if not unverified_tokens else f"일부 치환({len(unverified_tokens)}건)"
    )
    checked["unverified_tokens"] = unverified_tokens
    return checked
