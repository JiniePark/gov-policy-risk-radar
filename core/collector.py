import hashlib
import io
import json
import re
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

import feedparser
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GovPolicyRiskRadar/2.0",
    "Referer": "https://github.com/",
}

_LAW_AUTH_ERROR_KEYWORDS = ("인증에 실패", "검증에 실패", "미승인", "도메인주소")


def extract_text_from_html(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer"]):
        tag.decompose()
    return " ".join(soup.get_text(" ", strip=True).split())


def extract_text_from_pdf_bytes(data: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        texts = [page.extract_text() or "" for page in reader.pages[:15]]
        merged = " ".join(" ".join(texts).split())
        return merged if merged else "[스캔 PDF - 원문 링크 확인 필요]"
    except Exception:
        return "[PDF 파싱 생략 - 원문 링크 확인 필요]"


def extract_text_from_hwpx_bytes(data: bytes) -> str:
    try:
        texts: List[str] = []
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in sorted(zf.namelist()):
                if name.startswith("Contents/section") and name.endswith(".xml"):
                    root = ET.fromstring(zf.read(name))
                    section_txt = " ".join(t.strip() for t in root.itertext() if t.strip())
                    texts.append(section_txt)
        merged = " ".join(texts).strip()
        return merged[:6000] if merged else "[HWPX 본문 비어있음 - 원문 링크 확인 필요]"
    except Exception:
        return "[HWPX 파싱 생략 - 원문 링크 확인 필요]"


def safe_parse_attachment(filename: str, content_bytes: bytes | None = None) -> str:
    """구형 .hwp는 안전 우회, .hwpx 및 텍스트 PDF만 파싱"""
    lower = (filename or "").lower()
    if lower.endswith(".hwp"):
        return "[구형 HWP 첨부 - 원문 링크 확인 필요]"
    if not content_bytes:
        return ""
    if lower.endswith(".hwpx"):
        return extract_text_from_hwpx_bytes(content_bytes)
    if lower.endswith(".pdf"):
        return extract_text_from_pdf_bytes(content_bytes)
    return "[첨부파일 - 원문 링크 확인 필요]"


def _format_ymd(raw: str) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return str(raw or "").strip()


def _parse_law_go_kr_items(
    text: str, root_key: str, item_key: str
) -> Tuple[List[Dict[str, Any]], bool]:
    """
    법제처 API 응답(JSON 또는 XML) 파싱.
    반환: (아이템 리스트, 정상 스키마 여부)
    """
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            return [], False
        section = data.get(root_key)
        if isinstance(section, dict):
            raw_list = section.get(item_key) or []
            if isinstance(raw_list, dict):
                raw_list = [raw_list]
            if not isinstance(raw_list, list):
                return [], False
            return raw_list, True
        return [], False
    except json.JSONDecodeError:
        try:
            root = ET.fromstring(text)
        except ET.ParseError as e:
            raise RuntimeError(f"법제처 응답 파싱 실패: {e}")

        items = [
            {child.tag: (child.text or "") for child in node}
            for node in root.findall(f".//{item_key}")
        ]
        if not items and root.tag == "Response":
            err_msg = (
                root.findtext(".//msg") or root.findtext(".//result") or ""
            ).strip()
            if err_msg:
                raise RuntimeError(f"법제처 XML 오류: {err_msg[:45]}")
        return items, root.tag.lower() in (root_key.lower(), "lspresearch", "lawsearch")


def _collect_law_go_kr(source: Dict[str, Any], api_key: str) -> List[Dict[str, Any]]:
    targets = [
        ("lsPrea", "LsPreaSearch", "lsPrea", "정부입법예고"),
        ("eflaw", "LawSearch", "law", "시행예정법령"),
        ("law", "LawSearch", "law", "공포·개정법령"),
    ]
    non_empty_valid_response = False

    for target, root_key, item_key, legal_stage in targets:
        params = {
            "OC": api_key.strip(),
            "target": target,
            "type": "JSON",
            "display": 25,
        }
        r = requests.get(
            source["endpoint"], params=params, headers=DEFAULT_HEADERS, timeout=20
        )
        r.raise_for_status()
        body_text = (r.text or "").strip()

        if not body_text:
            continue

        if any(msg in body_text for msg in _LAW_AUTH_ERROR_KEYWORDS):
            raise RuntimeError("법제처 OC 인증/도메인 검증 실패")

        items, is_valid_schema = _parse_law_go_kr_items(body_text, root_key, item_key)
        if is_valid_schema:
            non_empty_valid_response = True

        docs: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            pk = str(
                item.get("입법예고일련번호")
                or item.get("법령일련번호")
                or item.get("법령ID")
                or ""
            ).strip()
            title = str(
                item.get("법령명")
                or item.get("입법예고명")
                or item.get("법령명한글")
                or ""
            ).strip()
            if not pk or not title:
                continue

            dept = str(item.get("소관부처명") or "").strip()
            eff_date = _format_ymd(item.get("시행일자", ""))
            end_date = _format_ymd(item.get("입법예고종료일", ""))
            pub_date = _format_ymd(item.get("공포일자", ""))
            detail_path = str(item.get("법령상세링크") or "").strip()
            url = (
                f"https://www.law.go.kr{detail_path}"
                if detail_path.startswith("/")
                else (detail_path or "https://www.law.go.kr")
            )
            uid = (
                f"law_go_kr:{pk}"
                if target == "lsPrea"
                else f"law_go_kr:{target}:{pk}"
            )
            body = (
                f"소관부처: {dept} | 공포일자: {pub_date or '미정'} | "
                f"시행일자: {eff_date or '미정'} | 입법예고종료일: {end_date or '미정'} | "
                f"구분: {item.get('제개정구분명', '')}"
            )
            docs.append({
                "doc_uid": uid,
                "source_id": source["id"],
                "source_name": source["name"],
                "domain": source["domain"],
                "title": title,
                "body": body,
                "deadline_date": end_date,
                "effective_date": eff_date,
                "attachment_name": "",
                "attachment_size": "",
                "legal_stage": legal_stage,
                "url": url,
            })

        if docs:
            return docs

    if not non_empty_valid_response:
        raise RuntimeError("법제처 API 빈 응답/비정상 스키마(lsPrea·eflaw·law)")
    return []


def _collect_assembly(source: Dict[str, Any], api_key: str) -> List[Dict[str, Any]]:
    params = {"KEY": api_key.strip(), "Type": "json", "pIndex": 1, "pSize": 30, "AGE": "22"}
    r = requests.get(source["endpoint"], params=params, headers=DEFAULT_HEADERS, timeout=20)
    r.raise_for_status()
    data = r.json()
    result_node = data.get("RESULT")
    if isinstance(result_node, dict) and result_node.get("CODE") != "INFO-000":
        raise RuntimeError(f"국회 API 오류: {result_node.get('MESSAGE')}")

    table = data.get("nzmimeepazxkubdpn")
    if isinstance(table, list) and len(table) >= 2 and isinstance(table[1], dict):
        rows = table[1].get("row") or []
    else:
        rows = []
    if not isinstance(rows, list):
        rows = []

    docs: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        bill_id = str(row.get("BILL_ID") or "").strip()
        title = str(row.get("BILL_NAME") or "").strip()
        if not bill_id or not title:
            continue
        stage = str(row.get("PROC_RESULT") or "발의접수").strip()
        proposer = str(row.get("PROPOSER") or "").strip()
        committee = str(row.get("COMMITTEE") or "소관위 미정").strip()
        propose_dt = _format_ymd(row.get("PROPOSE_DT", ""))
        committee_dt = _format_ymd(row.get("COMMITTEE_DT", ""))
        url = str(row.get("DETAIL_LINK") or "https://likms.assembly.go.kr").strip()

        body = (
            f"의안번호: {row.get('BILL_NO', '')} | 제안자: {proposer} | "
            f"소관위원회: {committee} | 제안일: {propose_dt} | "
            f"위원회회부일: {committee_dt or '미정'} | 진행상태: {stage}"
        )
        docs.append({
            "doc_uid": f"assembly:{bill_id}",
            "source_id": source["id"],
            "source_name": source["name"],
            "domain": source["domain"],
            "title": title,
            "body": body,
            "deadline_date": "",
            "effective_date": "",
            "attachment_name": "",
            "attachment_size": "",
            "legal_stage": stage,
            "url": url,
        })
    return docs


def _collect_data_go_kr(source: Dict[str, Any], api_key: str) -> List[Dict[str, Any]]:
    decoded_key = urllib.parse.unquote(api_key.strip())
    params = {
        "serviceKey": decoded_key,
        "target": "lawmaking",
        "type": "json",
        "numOfRows": 25,
        "pageNo": 1,
    }
    r = requests.get(source["endpoint"], params=params, headers=DEFAULT_HEADERS, timeout=20)
    r.raise_for_status()
    if "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in r.text:
        raise RuntimeError("공공데이터포털 인증키 미등록 오류")

    items: List[Dict[str, Any]] = []
    try:
        data = r.json()
        body_node = (
            (data.get("response") or {}).get("body")
            or data.get("LawSearch")
            or {}
        )
        items_node = body_node.get("items")
        if isinstance(items_node, dict):
            raw_items = items_node.get("item") or []
        else:
            raw_items = body_node.get("law") or []
        if isinstance(raw_items, dict):
            raw_items = [raw_items]
        items = raw_items if isinstance(raw_items, list) else []
    except json.JSONDecodeError:
        root = ET.fromstring(r.text)
        for node in root.findall(".//item") + root.findall(".//law"):
            items.append({child.tag: (child.text or "") for child in node})

    docs: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ls_id = str(item.get("lsId") or item.get("법령일련번호") or item.get("ancNo") or "").strip()
        title = str(item.get("lsNm") or item.get("법령명") or "").strip()
        if not ls_id or not title:
            continue
        st_yd = _format_ymd(item.get("stYd") or item.get("입법예고시작일") or "")
        ed_yd = _format_ymd(item.get("edYd") or item.get("입법예고종료일") or "")
        dept = str(item.get("orgNm") or item.get("소관부처명") or "").strip()
        detail = extract_text_from_html(str(item.get("lsSmry") or item.get("주요내용") or ""))
        url = str(item.get("lsDtlUrl") or "https://opinion.lawmaking.go.kr").strip()

        body = f"소관부처: {dept} | 예고기간: {st_yd} ~ {ed_yd} | 요약: {detail[:1500]}"
        docs.append({
            "doc_uid": f"data_go_kr:{ls_id}",
            "source_id": source["id"],
            "source_name": source["name"],
            "domain": source["domain"],
            "title": title,
            "body": body,
            "deadline_date": ed_yd,
            "effective_date": "",
            "attachment_name": "",
            "attachment_size": "",
            "legal_stage": "정부입법예고",
            "url": url,
        })
    return docs


KST = timezone(timedelta(hours=9))

PORTAL_HOME_TITLES = {
    "국토교통부",
    "공정거래위원회",
    "국세청",
    "국세청 홈택스",
    "국세청 홈택스 - 메인",
    "대한민국 정책브리핑",
    "재정경제부",
    "기획재정부",
    "보도자료",
    "공지·공고",
    "국세정책/제도",
    "연말정산",
    "연말정산 종합 안내",
    "신고시 유의사항",
    "세액계산 흐름도",
    "세액계산 흐름도 [개인]",
    "세법집행기준",
    "등록현황",
    "세무서식",
    "전체 해석례",
}

NOISE_TITLE_RE = re.compile(
    r"(채용\s*공고|카드/한컷|영상\s*\||멀티미디어|일일\s*정례\s*브리핑|공모\s*직위|"
    r"통신판매사업자조회|주소로\s*관할세무서|세금상식|납세안내|홈택스\s*AI\s*챗봇|"
    r"우수\s*제품.*휴게소|달리는\s*국민신문고|클린농촌)"
)

ARCHIVE_YEAR_TITLE_RE = re.compile(
    r"(?:^(?:19\d{2}|20(?:0\d|1\d|2[0-4]))년\s|\((?:19\d{2}|20(?:0\d|1\d|2[0-4]))(?:\.\d{1,2})?\)$)"
)


def _normalize_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(qs), parsed.fragment)
    )


def _collect_rss(source: Dict[str, Any]) -> List[Dict[str, Any]]:
    endpoint = _normalize_url(source["endpoint"])
    r = requests.get(endpoint, headers=DEFAULT_HEADERS, timeout=15)
    if r.status_code in (401, 403, 406):
        raise PermissionError(f"HTTP {r.status_code} 해외 IP 차단")
    r.raise_for_status()

    feed = feedparser.parse(r.content)
    is_google_news = "news.google.com" in endpoint
    today_kst = datetime.now(KST).date()
    docs: List[Dict[str, Any]] = []

    for entry in feed.entries[:25]:
        link = str(entry.get("link") or "").strip()
        title = str(entry.get("title") or "").strip()
        if not link or not title:
            continue

        core_title = title.rsplit(" - ", 1)[0].strip()
        if core_title in PORTAL_HOME_TITLES:
            continue
        if NOISE_TITLE_RE.search(title) or ARCHIVE_YEAR_TITLE_RE.search(core_title):
            continue

        parsed_dt = entry.get("published_parsed") or entry.get("updated_parsed")
        pub_date = ""
        if parsed_dt:
            pub_dt_kst = datetime(*parsed_dt[:6], tzinfo=timezone.utc).astimezone(KST).date()
            if (today_kst - pub_dt_kst).days > 3:
                continue
            pub_date = pub_dt_kst.strftime("%Y-%m-%d")
        elif is_google_news:
            continue

        if is_google_news:
            # 구글 뉴스 RSS는 리다이렉트 URL 변동이 잦으므로 정규화 제목 해시를 고유 키로 사용
            norm_uid_key = re.sub(r"[\s·…\-\[\]\"'.,()]", "", core_title)[:45]
            uid_hash = hashlib.sha1(norm_uid_key.encode("utf-8")).hexdigest()[:16]
            doc_uid = f"{source['id']}:gn:{uid_hash}"
            body = f"게시일: {pub_date} | 제목: {title} | 유형: 제목 기반(원문 미수집)"
        else:
            doc_uid = f"{source['id']}:{link}"
            summary = extract_text_from_html(entry.get("summary", "") or entry.get("description", ""))
            body = f"게시일: {pub_date} | 내용: {summary[:2000]}"

        enclosures = entry.get("enclosures", [])
        att_name = enclosures[0].get("href", "").split("/")[-1] if enclosures else ""
        att_size = str(enclosures[0].get("length", "")) if enclosures else ""

        docs.append({
            "doc_uid": doc_uid,
            "source_id": source["id"],
            "source_name": source["name"],
            "domain": source["domain"],
            "title": title,
            "body": body,
            "deadline_date": "",
            "effective_date": "",
            "attachment_name": att_name,
            "attachment_size": att_size,
            "legal_stage": "부처고시·보도",
            "url": link,
        })
    return docs


def collect_from_source(
    source: Dict[str, Any], env_map: Dict[str, str]
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """
    기관별 격리 수집기.
    반환: (상태코드[OK|BLOCKED|ERROR], 상태라벨, 수집문서리스트)
    """
    sid = source["id"]
    auth_env = source.get("auth_env")
    api_key = env_map.get(auth_env, "") if auth_env else ""

    if auth_env and not api_key:
        return "ERROR", f"ERROR(시크릿 {auth_env} 미설정)", []

    try:
        if sid == "law_go_kr_notice":
            docs = _collect_law_go_kr(source, api_key)
        elif sid == "assembly_bill_info":
            docs = _collect_assembly(source, api_key)
        elif sid == "data_go_kr_lawmaking":
            docs = _collect_data_go_kr(source, api_key)
        elif source.get("type") == "rss":
            docs = _collect_rss(source)
        else:
            return "ERROR", "ERROR(미지원 수집기 유형)", []

        return "OK", f"OK(수집 {len(docs)}건)", docs

    except (requests.Timeout, PermissionError) as e:
        return "BLOCKED", f"BLOCKED(해외 IP 제한: {e})", []
    except Exception as e:
        return "ERROR", f"ERROR(API/서버 오류: {str(e)[:60]})", []
