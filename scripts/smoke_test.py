import json
import os
import sys
import urllib.parse
from pathlib import Path

import requests
from google import genai
from google.genai import types

ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = ROOT / "config" / "sources.json"


def check_gemini(api_key: str) -> tuple[str, str]:
    key = (api_key or "").strip().strip('"').strip("'")
    if not key:
        return "ERROR", "GEMINI_API_KEY 미설정"
    try:
        client = genai.Client(api_key=key)
        candidates = []
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "").strip()
            lower = name.lower()
            if "flash" in lower and not any(s in lower for s in ("image", "audio", "tts", "embedding", "live")):
                candidates.append(name)
        candidates.sort(reverse=True)
        for fallback in ("gemini-3.5-flash", "gemini-3-flash-preview", "gemini-2.5-flash", "gemini-2.0-flash"):
            if fallback not in candidates:
                candidates.append(fallback)

        last_err = ""
        for model_name in candidates:
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents="Reply with OK only.",
                    config=types.GenerateContentConfig(max_output_tokens=5, temperature=0.0),
                )
                text = (resp.text or "").strip()
                return "OK", f"모델 [{model_name}] 인증 및 호출 정상 (응답: {text})"
            except Exception as e:
                last_err = f"{type(e).__name__} - {str(e)[:70]}"
        return "ERROR", f"사용 가능한 Flash 모델 호출 실패: {last_err}"
    except Exception as e:
        return "ERROR", f"Gemini API 초기화 실패: {type(e).__name__} - {str(e)[:80]}"


def check_law_go_kr(oc: str) -> tuple[str, str]:
    if not oc:
        return "ERROR", "LAW_GO_KR_OC 미설정"
    url = "https://www.law.go.kr/DRF/lawSearch.do"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GovPolicyRiskRadar/2.0",
        "Referer": "https://github.com/",
    }
    params = {"OC": oc.strip(), "target": "eflaw", "type": "XML", "display": 3}
    try:
        r = requests.get(url, params=params, headers=headers, timeout=15)
        if r.status_code in (401, 403):
            return "BLOCKED", f"HTTP {r.status_code} 접근 차단"
        if r.status_code != 200:
            return "ERROR", f"HTTP {r.status_code}"
        if "인증에 실패" in r.text or "검증에 실패" in r.text or "미승인" in r.text:
            return "ERROR", "OC 인증/도메인 검증 실패"
        return "OK", f"응답 정상 (길이 {len(r.text)} bytes)"
    except requests.Timeout:
        return "BLOCKED", "타임아웃 (해외 IP 차단 가능성)"
    except Exception as e:
        return "ERROR", str(e)


def check_assembly(api_key: str) -> tuple[str, str]:
    if not api_key:
        return "ERROR", "ASSEMBLY_API_KEY 미설정"
    url = "https://open.assembly.go.kr/portal/openapi/nzmimeepazxkubdpn"
    params = {"KEY": api_key.strip(), "Type": "json", "pIndex": 1, "pSize": 3, "AGE": "22"}
    try:
        r = requests.get(url, params=params, timeout=15)
        if r.status_code in (401, 403):
            return "BLOCKED", f"HTTP {r.status_code} 접근 차단"
        data = r.json()
        if "RESULT" in data and data["RESULT"].get("CODE") != "INFO-000":
            return "ERROR", f"{data['RESULT'].get('CODE')}: {data['RESULT'].get('MESSAGE')}"
        rows = data.get("nzmimeepazxkubdpn", [None, {}])[1].get("row", [])
        return "OK", f"수집 가능 ({len(rows)}건 샘플 확인)"
    except requests.Timeout:
        return "BLOCKED", "타임아웃 (해외 IP 차단 가능성)"
    except Exception as e:
        return "ERROR", str(e)


def check_data_go_kr(api_key: str) -> tuple[str, str]:
    if not api_key:
        return "ERROR", "DATA_GO_KR_KEY 미설정"
    url = "https://apis.data.go.kr/1170000/law/lawSearchList.do"
    decoded_key = urllib.parse.unquote(api_key.strip())
    params = {"serviceKey": decoded_key, "target": "lawmaking", "type": "json", "numOfRows": 3, "pageNo": 1}
    try:
        r = requests.get(url, params=params, timeout=15)
        if r.status_code in (401, 403):
            return "BLOCKED", f"HTTP {r.status_code} 접근 차단"
        if "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in r.text:
            return "ERROR", "인증키 미등록 오류"
        if r.status_code != 200:
            return "ERROR", f"HTTP {r.status_code}"
        return "OK", f"응답 정상 (길이 {len(r.text)} bytes)"
    except requests.Timeout:
        return "BLOCKED", "타임아웃 (해외 IP 차단 가능성)"
    except Exception as e:
        return "ERROR", str(e)


def check_rss(endpoint: str) -> tuple[str, str]:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; GovPolicyRiskRadar/2.0)"}
    try:
        r = requests.get(endpoint, headers=headers, timeout=12)
        if r.status_code in (401, 403, 406):
            return "BLOCKED", f"HTTP {r.status_code} 해외 IP/WAF 차단"
        if r.status_code != 200:
            return "ERROR", f"HTTP {r.status_code}"
        if "<rss" not in r.text.lower() and "<feed" not in r.text.lower() and "<item" not in r.text.lower():
            return "BLOCKED", "RSS XML 대신 차단/안내 HTML 반환"
        return "OK", "GitHub Actions 도달 가능 (enabled: true 전환 권장)"
    except requests.Timeout:
        return "BLOCKED", "연결 타임아웃 (국내 IP 전용 방화벽 추정)"
    except Exception as e:
        return "ERROR", str(e)


def main() -> None:
    sources_cfg = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    print("=" * 76)
    print("Gov Policy Risk Radar v2.0.1 - Smoke Test & Reachability Diagnostic")
    print("=" * 76)

    has_mvp_failure = False

    g_status, g_detail = check_gemini(os.getenv("GEMINI_API_KEY", ""))
    print(f"[LLM     ] {'gemini_api':22s} | {g_status:7s} | {g_detail}")
    if g_status != "OK":
        has_mvp_failure = True

    for src in sources_cfg.get("sources", []):
        sid = src["id"]
        name = src["name"]
        stype = src["type"]
        enabled = src["enabled"]

        if not enabled and stype == "api":
            status, detail = "SKIPPED", "비활성 API (law_go_kr_notice와 통합 운영)"
        elif sid == "law_go_kr_notice":
            status, detail = check_law_go_kr(os.getenv("LAW_GO_KR_OC", ""))
        elif sid == "assembly_bill_info":
            status, detail = check_assembly(os.getenv("ASSEMBLY_API_KEY", ""))
        elif sid == "data_go_kr_lawmaking":
            status, detail = check_data_go_kr(os.getenv("DATA_GO_KR_KEY", ""))
        elif stype == "rss":
            status, detail = check_rss(src["endpoint"])
        else:
            status, detail = "SKIPPED", "알 수 없는 원천 유형"

        tag = "ACTIVE" if enabled else "INACTIVE"
        print(f"[{tag:8s}] {sid:22s} | {status:7s} | {detail} ({name})")
        if enabled and status != "OK":
            has_mvp_failure = True

    print("=" * 76)
    if has_mvp_failure:
        print("[주의] Gemini API 또는 활성화된 Phase 1 MVP API 중 실패 항목이 있습니다.")
        sys.exit(1)
    else:
        print("[성공] Gemini API 및 활성화된 Phase 1 MVP API가 모두 정상 작동합니다.")


if __name__ == "__main__":
    main()
