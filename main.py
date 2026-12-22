import html
import json
import os
import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List

from core.analyzer import analyze_documents
from core.collector import collect_from_source
from core.validator import apply_political_noise_gate, classify_change_status

ROOT = Path(__file__).resolve().parent
SOURCES_PATH = ROOT / "config" / "sources.json"
PROFILE_PATH = ROOT / "config" / "biz_profile.json"
STATE_PATH = ROOT / "data" / "state_history.json"
DELIVERY_PATH = ROOT / "data" / "delivery_log.json"
PREVIEW_PATH = ROOT / "data" / "last_preview.html"

KST = timezone(timedelta(hours=9))


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    raw = path.read_text(encoding="utf-8").strip()
    return json.loads(raw) if raw else default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def normalize_title_key(title: str) -> str:
    core_t = (title or "").rsplit(" - ", 1)[0].strip()
    return re.sub(r"[\s·…\-\[\]\"'.,()]", "", core_t)[:28]


def resolve_run_mode(raw_mode: str, now_kst: datetime, delivery_log: Dict[str, Any]) -> str:
    mode = (raw_mode or "auto").strip().lower()
    if mode in ("daily", "weekly", "monthly"):
        return mode
    monthly_key = f"monthly:{now_kst.strftime('%Y-%m')}"
    if now_kst.day == 1 and now_kst.hour >= 9 and not delivery_log.get(monthly_key, {}).get("sent"):
        return "monthly"
    if now_kst.weekday() == 0 and now_kst.hour < 12:
        iso_year, iso_week, _ = now_kst.isocalendar()
        weekly_key = f"weekly:{iso_year}-W{iso_week:02d}"
        if not delivery_log.get(weekly_key, {}).get("sent"):
            return "weekly"
    return "daily"


def build_period_key(mode: str, now_kst: datetime) -> str:
    if mode == "monthly":
        return f"monthly:{now_kst.strftime('%Y-%m')}"
    if mode == "weekly":
        iso_year, iso_week, _ = now_kst.isocalendar()
        return f"weekly:{iso_year}-W{iso_week:02d}"
    return f"daily:{now_kst.strftime('%Y-%m-%d')}"


def render_email_html(
    mode: str,
    now_kst: datetime,
    health_rows: List[Dict[str, str]],
    analyzed_cards: List[Dict[str, Any]],
    watchlist_docs: List[Dict[str, Any]],
    is_test: bool = False,
) -> str:
    mode_title = {"daily": "일간", "weekly": "주간", "monthly": "월간"}.get(mode, "일간")
    date_str = now_kst.strftime("%Y-%m-%d %H:%M KST")

    test_banner = (
        "<div style='margin-bottom:16px;padding:10px 12px;background:#fef3c7;border:1px solid #f59e0b;"
        "border-radius:6px;font-size:12px;color:#92400e;'>"
        "<strong>[검증 발송]</strong> 발송 장부 중복 차단을 우회해 실행한 테스트 메일입니다. "
        "state_history.json 및 delivery_log.json은 변경되지 않았습니다."
        "</div>"
        if is_test
        else ""
    )

    status_badge_color = {
        "OK": "#166534",
        "BLOCKED": "#9a3412",
        "ERROR": "#991b1b",
        "SKIPPED": "#475569",
    }

    health_html = ""
    for row in health_rows:
        color = status_badge_color.get(row["code"], "#1e293b")
        health_html += f"""
        <tr>
          <td style="padding:8px;border:1px solid #cbd5e1;">{html.escape(row['name'])}</td>
          <td style="padding:8px;border:1px solid #cbd5e1;">{html.escape(row['domain'])}</td>
          <td style="padding:8px;border:1px solid #cbd5e1;font-weight:bold;color:{color};">{html.escape(row['label'])}</td>
        </tr>
        """

    cards_html = ""
    if not analyzed_cards:
        cards_html = """
        <div style="padding:16px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;color:#475569;">
          금일 새롭게 탐지되거나 기한·첨부가 변경된 주요 정책·입법 건이 없습니다. 상단 헬스 리포트에서 기관별 수집 건수 및 상태를 확인하세요.
        </div>
        """
    else:
        for card in analyzed_cards:
            badge = "신규(NEW)" if card.get("change_status") == "NEW" else "정정·기한변경(UPDATED)"
            cards_html += f"""
            <div style="margin-bottom:16px;padding:16px;border:1px solid #cbd5e1;border-radius:8px;background:#ffffff;">
              <div style="font-size:12px;color:#2563eb;font-weight:bold;margin-bottom:4px;">
                [{badge}] {html.escape(card.get('source_name', ''))} · {html.escape(card.get('domain', ''))} · 위험도: {html.escape(card.get('risk_level', ''))}
              </div>
              <div style="font-size:16px;font-weight:bold;color:#0f172a;margin-bottom:8px;">
                <a href="{html.escape(card.get('url', '#'))}" style="color:#0f172a;text-decoration:none;">{html.escape(card.get('title', ''))}</a>
              </div>
              <p style="margin:6px 0;font-size:14px;color:#334155;line-height:1.5;">
                <strong>핵심 요약:</strong> {html.escape(card.get('impact_summary', ''))}
              </p>
              <p style="margin:4px 0;font-size:13px;color:#475569;">
                <strong>적용 대상:</strong> {html.escape(card.get('target_entities', ''))} | <strong>주요 일정:</strong> {html.escape(card.get('key_dates', ''))}
              </p>
              <p style="margin:4px 0;font-size:13px;color:#0f766e;">
                <strong>권고 대응:</strong> {html.escape(card.get('recommended_action', ''))}
              </p>
              <div style="margin-top:8px;font-size:11px;color:#64748b;">
                수치 원문 검증: {html.escape(card.get('verification_status', ''))} |
                <a href="{html.escape(card.get('url', '#'))}" style="color:#2563eb;">공식 원문 바로가기 &rarr;</a>
              </div>
            </div>
            """

    watchlist_html = ""
    if watchlist_docs:
        items_li = "".join(
            f"<li style='margin-bottom:6px;'><a href='{html.escape(d['url'])}' style='color:#1d4ed8;'>{html.escape(d['title'])}</a> <span style='color:#64748b;font-size:12px;'>({html.escape(d.get('legal_stage', ''))})</span></li>"
            for d in watchlist_docs[:15]
        )
        watchlist_html = f"""
        <h3 style="margin-top:24px;font-size:16px;color:#1e293b;border-bottom:2px solid #e2e8f0;padding-bottom:6px;">
          조세·금융 핵심 키워드 발의안 Watchlist (참고용)
        </h3>
        <ul style="padding-left:20px;font-size:13px;color:#334155;">{items_li}</ul>
        """

    return f"""
    <html>
    <body style="font-family:'Malgun Gothic',Arial,sans-serif;max-width:760px;margin:0 auto;padding:20px;color:#1e293b;background:#f1f5f9;">
      <div style="background:#ffffff;padding:24px;border-radius:10px;border:1px solid #cbd5e1;">
        <h2 style="margin:0 0 6px 0;color:#0f172a;">[Gov Policy Risk Radar] {mode_title} 정책·세제 리스크 브리핑</h2>
        <div style="font-size:12px;color:#64748b;margin-bottom:16px;">생성 시각: {date_str}</div>
        {test_banner}

        <h3 style="font-size:15px;color:#0f172a;margin-bottom:8px;">1. 기관별 수집 헬스 리포트 (Silent Failure Zero)</h3>
        <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:24px;">
          <thead>
            <tr style="background:#f8fafc;">
              <th style="padding:8px;border:1px solid #cbd5e1;text-align:left;">수집 원천</th>
              <th style="padding:8px;border:1px solid #cbd5e1;text-align:left;">분야</th>
              <th style="padding:8px;border:1px solid #cbd5e1;text-align:left;">수집 상태</th>
            </tr>
          </thead>
          <tbody>{health_html}</tbody>
        </table>

        <h3 style="font-size:15px;color:#0f172a;margin-bottom:12px;">2. 신규·변경 정책 및 입법예고 분석 ({len(analyzed_cards)}건)</h3>
        {cards_html}

        {watchlist_html}

        <div style="margin-top:28px;padding:12px;background:#f8fafc;border-top:1px solid #cbd5e1;font-size:11px;color:#64748b;line-height:1.5;">
          <strong>[법적 면책 고지]</strong> 본 브리핑은 공공 Open API 및 공식 RSS 원문을 기반으로 자동 수집·요약된 참고 자료이며,
          개별 사안에 대한 세무·법률 자문이나 투자 권유를 구성하지 않습니다. 실제 신고·계약·의사결정 전 반드시 공식 원문 링크 및 담당 세무사·법무사·변호사의 검토를 거치시기 바랍니다.
        </div>
      </div>
    </body>
    </html>
    """


def send_naver_mail(subject: str, html_body: str, user: str, app_pw: str, mail_to: str) -> None:
    if not (user and app_pw and mail_to):
        raise RuntimeError("네이버 SMTP 시크릿(NAVER_USER, NAVER_APP_PASSWORD, MAIL_TO)이 누락되었습니다.")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = user.strip()
    msg["To"] = mail_to.strip()
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465, timeout=20) as server:
        server.login(user.strip(), app_pw.strip())
        server.sendmail(user.strip(), [addr.strip() for addr in mail_to.split(",")], msg.as_string())


def main() -> None:
    now_kst = datetime.now(KST)
    sources_cfg = load_json(SOURCES_PATH, {"sources": []})
    biz_profile = load_json(PROFILE_PATH, {})
    state_history: Dict[str, Any] = load_json(STATE_PATH, {})
    delivery_log: Dict[str, Any] = load_json(DELIVERY_PATH, {})

    run_mode = resolve_run_mode(os.getenv("RUN_MODE", "auto"), now_kst, delivery_log)
    dry_run = os.getenv("DRY_RUN", "false").strip().lower() == "true"
    force_send = os.getenv("FORCE_SEND", "false").strip().lower() == "true"
    period_key = build_period_key(run_mode, now_kst)

    print(
        f"[INFO] 실행 모드: {run_mode} | 회차 키: {period_key} | "
        f"DRY_RUN: {dry_run} | FORCE_SEND: {force_send}"
    )

    if not dry_run and not force_send and delivery_log.get(period_key, {}).get("sent"):
        print(f"[SKIP] 이미 발송 완료된 회차({period_key})이므로 중복 발송을 방지하고 종료합니다.")
        return

    # 전일 기수집 제목 키를 사전 확보해 URL이 바뀐 동일 기사 교차 중복을 차단
    prev_title_keys = {
        normalize_title_key(v.get("title", ""))
        for v in state_history.values()
        if isinstance(v, dict) and v.get("title")
    }
    today_title_keys = set()

    env_map = dict(os.environ)
    watchlist_keywords = biz_profile.get("watchlist_keywords", [])
    health_rows: List[Dict[str, str]] = []
    actionable_docs: List[Dict[str, Any]] = []
    watchlist_docs: List[Dict[str, Any]] = []

    for src in sources_cfg.get("sources", []):
        if not src.get("enabled"):
            health_rows.append({
                "name": src["name"],
                "domain": src["domain"],
                "code": "SKIPPED",
                "label": "SKIPPED(미검증 비활성)",
            })
            continue

        code, label, docs = collect_from_source(src, env_map)
        new_cnt = 0
        upd_cnt = 0
        act_cnt = 0
        wl_cnt = 0

        for doc in docs:
            change_status, new_hash = classify_change_status(doc, state_history)
            gate = apply_political_noise_gate(doc, watchlist_keywords, today=now_kst.date())
            t_key = normalize_title_key(doc.get("title", ""))

            state_history[doc["doc_uid"]] = {
                "hash": new_hash,
                "title": doc["title"],
                "source_name": doc["source_name"],
                "domain": doc["domain"],
                "url": doc["url"],
                "deadline_date": doc.get("deadline_date", ""),
                "effective_date": doc.get("effective_date", ""),
                "legal_stage": doc.get("legal_stage", ""),
                "gate": gate,
                "last_status": change_status,
                "updated_at": now_kst.isoformat(),
            }

            if change_status in ("NEW", "UPDATED"):
                if change_status == "NEW":
                    new_cnt += 1
                    if t_key and (t_key in prev_title_keys or t_key in today_title_keys):
                        continue
                else:
                    upd_cnt += 1
                    if t_key and t_key in today_title_keys:
                        continue

                if t_key:
                    today_title_keys.add(t_key)

                doc["change_status"] = change_status
                if gate == "ACTIONABLE":
                    actionable_docs.append(doc)
                    act_cnt += 1
                elif gate == "WATCHLIST":
                    watchlist_docs.append(doc)
                    wl_cnt += 1

        if code == "OK":
            if new_cnt == 0 and upd_cnt == 0:
                label = f"OK(수집 {len(docs)}건 · 변동 없음)"
            elif src.get("domain") == "입법·정치일정":
                label = f"OK(수집 {len(docs)}건 · 신규 {new_cnt}건 · 분석 {act_cnt}건 · Watchlist {wl_cnt}건)"
            else:
                label = f"OK(수집 {len(docs)}건 · 분석 {act_cnt}건 / 원시 신규 {new_cnt}·변경 {upd_cnt})"

        health_rows.append({
            "name": src["name"],
            "domain": src["domain"],
            "code": code,
            "label": label,
        })

    print("-" * 60)
    for row in health_rows:
        print(f"[HEALTH] {row['name']} -> {row['label']}")
    print("-" * 60)

    analyzed_cards = analyze_documents(
        actionable_docs=actionable_docs,
        biz_profile=biz_profile,
        gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
        run_mode=run_mode,
    )

    for card in analyzed_cards:
        print(
            f"[CARD] [{card.get('change_status')}] {card.get('title')} "
            f"| 위험도:{card.get('risk_level')} | 검증:{card.get('verification_status')}"
        )

    html_body = render_email_html(
        mode=run_mode,
        now_kst=now_kst,
        health_rows=health_rows,
        analyzed_cards=analyzed_cards,
        watchlist_docs=watchlist_docs,
        is_test=force_send and not dry_run,
    )

    if dry_run:
        PREVIEW_PATH.write_text(html_body, encoding="utf-8")
        print(f"[DRY_RUN] 메일 발송 및 상태·장부 저장 생략. 미리보기 저장: {PREVIEW_PATH}")
        return

    if not force_send:
        save_json(STATE_PATH, state_history)

    mode_kr = {"daily": "일간", "weekly": "주간", "monthly": "월간"}.get(run_mode, "일간")
    prefix = "[검증]" if force_send else ""
    subject = f"{prefix}[정책레이더·{mode_kr}] {now_kst.strftime('%Y-%m-%d')} 브리핑 (신규·변경 {len(analyzed_cards)}건)"

    send_naver_mail(
        subject=subject,
        html_body=html_body,
        user=os.getenv("NAVER_USER", ""),
        app_pw=os.getenv("NAVER_APP_PASSWORD", ""),
        mail_to=os.getenv("MAIL_TO", ""),
    )

    if force_send:
        print(f"[SUCCESS] [검증] 메일 발송 완료 ({period_key}, state_history/delivery_log 미변경).")
        return

    delivery_log[period_key] = {
        "sent": True,
        "sent_at": now_kst.isoformat(),
        "mode": run_mode,
        "analyzed_count": len(analyzed_cards),
        "watchlist_count": len(watchlist_docs),
    }
    save_json(DELIVERY_PATH, delivery_log)
    print(f"[SUCCESS] 메일 발송 및 발송 장부({period_key}) 기록 완료.")


if __name__ == "__main__":
    main()
