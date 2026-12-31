"""
Market Flow Intelligence System — CLI 진입점

실행 방법:
  python app/main.py --report morning
  python app/main.py --report morning --send-email
  python app/main.py --report evening
  python app/main.py --report evening --send-email
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
import traceback
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

def _force_utf8_console() -> None:
    """Windows 터미널 UTF-8 강제 (이모지/한글 출력).
    CLI로 직접 실행될 때만 호출해야 함 — 모듈 임포트 시점에 무조건 실행하면
    sys.stdout을 재할당해버려 pytest 등 stdout을 자체 캡처하는 도구가 깨진다
    (실제로 이 모듈을 테스트에서 import하자 pytest capture teardown이 크래시함).
    """
    if sys.platform == "win32":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# .env 로드 (프로젝트 루트 기준)
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(_PROJECT_ROOT / ".env", override=True)
except ImportError:
    pass  # python-dotenv 미설치 시 환경변수는 시스템 레벨에서 주입

from app.utils.config_loader import get_config, load_holdings
from app.utils.data_validator import DataValidator
from app.utils.telegram_notifier import TelegramNotifier
from app.collectors.price_collector import PriceCollector, check_backup_flow
from app.collectors.kis_collector import wait_stop_note as kis_wait_stop_note
from app.collectors.news_collector import NewsCollector
from app.collectors.macro_collector import MacroCollector
from app.collectors.disclosure_collector import DisclosureCollector
from app.engine.signal_scorer import SignalScorer
from app.engine.rating_analyzer import RatingAnalyzer, apply_grade_cap
from app.engine.history_tracker import HistoryTracker, CHANGE_EMOJI, volume_revisions
from app.engine.portfolio_analyzer import build_portfolio_summary
from app.engine.trade_levels import build_trade_levels
from app.engine.trade_level_tracker import (TradeLevelTracker, apply_record_fixes, exit_base_rate,
                                            undo_unfinished_session_evals)
from app.engine.accuracy_audit import audit, summary_lines, verdict as accuracy_verdict
from app.engine.outlook import (
    format_outlook_section, load_calibration, outlook_rows, recent_calibration,
)
from app.engine.outlook_tracker import OutlookTracker
from app.engine.splits import SplitRegistry
from app.collectors.theme_scanner import scan_theme_strength
from app.collectors.calendar_collector import build_event_calendar, get_us_company_events
from app.utils.market_calendar import summarize_data_freshness
from app.reports.report_builder import (
    ReportBuilder,
    format_trade_levels_section,
    save_report,
    verify_forbidden_expressions,
)
from app.reports.chart_generator import generate_report_charts
from app.delivery.email_sender import EmailSender
from app.utils.market_calendar import (
    calendar_gaps, now_kst, resolve_target_session, stock_market, index_market,
)
from app.utils import delivery_log
from app.utils.watchlist_check import validate_watchlist


# ── 로깅 설정 ────────────────────────────────────────────────────────────────
def _setup_logging() -> None:
    """실행 로그를 data/logs/market_flow.log 에 누적 저장"""
    log_dir = _PROJECT_ROOT / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "market_flow.log"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )

logger = logging.getLogger("market_flow")


# ── 컬러 출력 헬퍼 ──────────────────────────────────────────────────────────
GRADE_COLORS = {
    "추천": "\033[92m",   # 초록
    "안전": "\033[94m",   # 파랑
    "보통": "\033[93m",   # 노랑
    "주의": "\033[91m",   # 빨강(밝)
    "위험": "\033[31m",   # 빨강(진)
}
RESET = "\033[0m"
BOLD  = "\033[1m"

# 네이버 수급(비공식 소스)의 실패율이 이 값 이상이면 주소·형식이 바뀌었을
# 가능성으로 보고 텔레그램 경고 — 1~2종목의 일시적 네트워크 오류는 알림에서 제외
_SCRAPER_FAILURE_ALERT_THRESHOLD = 0.7


def print_section(title: str) -> None:
    print(f"\n{BOLD}{'─' * 60}{RESET}")
    print(f"{BOLD}  {title}{RESET}")
    print(f"{BOLD}{'─' * 60}{RESET}")


def print_rating(r: dict) -> None:
    color = GRADE_COLORS.get(r["grade"], "")
    print(
        f"  {r['emoji']} {BOLD}{r['name']}{RESET} ({r['ticker']}) "
        f"| {color}{BOLD}[{r['grade']}]{RESET} "
        f"점수:{r['total_score']:.0f}  리스크:{r['risk_score']:.0f}  신뢰도:{r['data_confidence']:.0f}"
    )
    if r["positive_factors"]:
        print(f"     ✅ {r['positive_factors'][0]}")
    if r["negative_factors"]:
        print(f"     ⚠️  {r['negative_factors'][0]}")


def check_kr_investor_flow_failure_rate(price_data: dict) -> tuple[int, int] | None:
    """KR 종목의 수급 데이터(KIS 우선, 네이버 폴백) (실패 건수, 전체 건수) 반환.
    KR 종목 자체가 없거나 investor_flow 데이터가 하나도 없으면 None.
    """
    kr_flows = [
        d["investor_flow"] for sid, d in price_data.items()
        if sid.startswith("KR_") and d.get("investor_flow")
    ]
    if not kr_flows:
        return None
    fail_count = sum(1 for f in kr_flows if f.get("_mock"))
    return fail_count, len(kr_flows)


def _summarize_investor_flow_sources(price_data: dict) -> str:
    """수급 데이터가 실제로 어느 소스(KIS/네이버/Mock)에서 왔는지, 못 받은 종목은 몇 개인지 요약"""
    kr_flows = [
        d["investor_flow"] for sid, d in price_data.items()
        if sid.startswith("KR_") and d.get("investor_flow")
    ]
    kis    = sum(1 for f in kr_flows if f.get("_source") == "kis")
    failed = sum(1 for f in kr_flows if f.get("_failed"))
    mock   = sum(1 for f in kr_flows if f.get("_mock")) - failed
    naver  = len(kr_flows) - kis - mock - failed
    parts = []
    if kis:   parts.append(f"KIS {kis}")
    if naver: parts.append(f"네이버 {naver}")
    if mock:  parts.append(f"Mock {mock}")
    if failed: parts.append(f"없음 {failed}")
    return " / ".join(parts) if parts else "0종목"


_SOURCE_LABEL = {"kis": "KIS", "info": "공식종가", "yfinance": "yfinance", "stale": "지연"}


def summarize_run_quality(
    price_data: dict, missing_stocks: dict, target: dict,
    macro_data: dict | None = None, confidence: float | None = None,
    news_data: dict | None = None, backup_flow: str | None = None,
) -> tuple[str, bool]:
    """이번 실행의 데이터 품질을 한 줄로 요약한다. 반환: (요약, 이상 여부).

    예) KR 7/7 (KIS 7) · US 11/11 (yfinance 9, 공식종가 2) · 지수 5/5 · 지연 0 · 결측 0 · 신뢰도 92

    왜 필요한가 — 2026-10 운영 점검 때 지난 한 달간 결측·지연이 몇 번 났는지,
    어느 소스가 쓰였는지 확인할 수 없었다. 실행 로그는 로그인해야 보이고 7일 뒤
    삭제된다. 이 한 줄을 실행 결과 주석으로 남기면 공개 API로 언제든 조회된다.
    """
    def _target_of(market: str) -> str | None:
        return target.get("kr_date" if market == "KR" else "us_date")

    parts: list[str] = []
    for market in ("KR", "US"):
        tgt = _target_of(market)
        rows = [p for sid, p in price_data.items() if stock_market(sid) == market]
        total = len(rows) + sum(1 for sid in missing_stocks if stock_market(sid) == market)
        if not total:
            continue
        fresh = [p for p in rows if p.get("data_date") == tgt]
        sources = Counter(
            "Mock" if p.get("_mock") else _SOURCE_LABEL.get(p.get("price_source"), "?")
            for p in fresh
        )
        detail = ", ".join(f"{k} {n}" for k, n in sources.most_common())
        parts.append(f"{market} {len(fresh)}/{total}" + (f" ({detail})" if detail else ""))

    index_off = 0
    dates = (macro_data or {}).get("data_dates") or {}
    if dates:
        index_ok = sum(
            1 for name, d in dates.items()
            if index_market(name) and d == _target_of(index_market(name))
        )
        index_off = len(dates) - index_ok
        parts.append(f"지수 {index_ok}/{len(dates)}")

    # 지연 종목은 이름과 실제 날짜까지 — 2026-11-25~27 'US 지연 1'이 세 번 났는데 공개
    # 기록만으로는 어느 종목인지(SanDisk, 11/19에 멈춤) 알 수 없었다.
    stale_ids = [
        f"{sid} {str(p['data_date'])[5:]}" for sid, p in price_data.items()
        if p.get("data_date") and p["data_date"] != _target_of(stock_market(sid))
    ]
    stale = len(stale_ids)
    parts.append(f"지연 {stale}" + (f"({', '.join(stale_ids)})" if stale_ids else ""))
    parts.append(f"결측 {len(missing_stocks)}")
    # 직전 거래일 봉이 비어 등락률이 며칠치 누적인 종목(SanDisk 분할 직후 실측)
    gaps = sum(1 for p in price_data.values() if (p.get("prev_gap_sessions") or 0) > 0)
    if gaps:
        parts.append(f"불연속 {gaps}")
    # 지표 창 안에 빈 날이 있어 기술 지표를 싣지 않은 종목(2026-12-01 SanDisk 실측)
    holes = [f"{sid} {len(p.get('bar_gaps') or [])}일" for sid, p in price_data.items()
             if p.get("withheld")]
    if holes:
        parts.append(f"빈 봉 {len(holes)}({', '.join(holes)})")
    # 야후가 비워 보낸 날을 KIS 확정 일봉으로 채운 종목 — 데이터는 온전하므로 이상으로 치지 않는다
    filled = [f"{sid} {len(p['kis_filled'])}일" for sid, p in price_data.items() if p.get("kis_filled")]
    if filled:
        parts.append(f"KIS 보충 {len(filled)}({', '.join(filled)})")
    # 실제 기사가 하나라도 있는 종목 수 — 한 시장이 통째로 0이면 이상으로 본다.
    # 2026-10~11 클라우드는 뉴스가 사실상 전부 예시 기사였는데 아무 기록도 없었다.
    news_dead = False
    if news_data is not None:
        for market in ("KR", "US"):
            sids = [sid for sid in price_data if stock_market(sid) == market]
            if not sids:
                continue
            ok = sum(1 for sid in sids
                     if any(not n.get("_mock") for n in (news_data.get(sid) or [])))
            parts.append(f"뉴스 {market} {ok}/{len(sids)}")
            news_dead = news_dead or ok == 0
    # 이번 실행의 값이 아니라 KIS가 멈추는 날 쓸 경로의 상태 — 이상으로 치지 않는다(경고는 따로 남긴다)
    if backup_flow:
        parts.append(f"예비 수급 {backup_flow}")
    if confidence is not None:
        parts.append(f"신뢰도 {confidence:.0f}")
    return " · ".join(parts), bool(stale or missing_stocks or index_off or gaps or holes or news_dead)


def attach_price_context(trade_levels: dict, price_data: dict) -> None:
    """참고 가격대에 가격 쪽 사정을 붙인다(계산 규칙인 trade_levels.py는 건드리지 않는다).

    - sigma: 최근 60거래일 변동성 — 표의 '손절선 도달(20일)' 확률에 쓴다
    - withheld: 일봉 빈 날로 지표를 싣지 않은 종목 — '이력 부족'·'유지 조건 충족'으로
      보이지 않게 이유를 바로잡고, 청산 신호 상태를 건드리지 않게 표시한다(annotate_signals)
    """
    for sid, lv in trade_levels.items():
        p = price_data.get(sid) or {}
        lv["sigma"] = p.get("sigma_60d")
        if p.get("withheld"):
            note = f"일봉 빈 날 {len(p.get('bar_gaps') or [])}일 — 지표 보류"
            lv["withheld"] = note
            if lv["kind"] == "entry" and not lv.get("available"):
                lv["reason"] = note


# GitHub은 한 단계(step)에 주석을 종류별로 처음 10개만 남기고 나머지는 버린다 — 실측 2026-12-03
# 저녁: notice 12개 중 '참고 가격대 기록 복구'·'전망 채점'이 보이지 않았다. 종류별로 9개까지는
# 바로 내고, 그 뒤는 모았다가 실행이 끝날 때(main) 남겨 둔 마지막 한 칸에 묶어 낸다.
_ANNOTATION_CAP = 10
_annotation_sent: dict[str, int] = {}
_annotation_held: dict[str, list[str]] = {}


def _escape_annotation(message: str) -> str:
    """워크플로 명령 데이터 이스케이프 — %를 먼저 바꿔야 줄바꿈 표시(%0A)가 다시 바뀌지 않는다."""
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _gh_annotation(level: str, message: str) -> None:
    """GitHub Actions 실행 결과에 주석을 남긴다 — 로그는 로그인해야 보이고 7일 뒤
    지워지지만, 주석은 실행 목록에서 바로 보인다. 로컬 실행에서는 아무것도 안 한다.
    여러 줄 메시지도 주석 하나로 나간다."""
    if os.getenv("GITHUB_ACTIONS") != "true":
        return
    sent = _annotation_sent.get(level, 0)
    if sent < _ANNOTATION_CAP - 1:
        _annotation_sent[level] = sent + 1
        print(f"::{level}::{_escape_annotation(message)}")
    else:
        _annotation_held.setdefault(level, []).append(message)


def _flush_held_annotations() -> None:
    """상한 때문에 모아 둔 주석을 종류별로 하나에 묶어 낸다 — 버려지는 줄이 없게."""
    for level, msgs in _annotation_held.items():
        text = "\n".join([f"주석 {len(msgs)}건 묶음 — GitHub은 단계마다 종류별 "
                          f"{_ANNOTATION_CAP}개까지만 남긴다", *msgs])
        _annotation_sent[level] = _annotation_sent.get(level, 0) + 1
        print(f"::{level}::{_escape_annotation(text)}")
    _annotation_held.clear()


def report_backup_flow(price_data: dict, kr_date: str) -> str | None:
    """예비 수급(네이버)을 점검하고, 끊겼으면 실행 기록에 경고를 남긴다. 반환: 품질 줄에 적을 상태.
    보조 점검이라 실패해도 파이프라인은 계속."""
    try:
        state, reason = check_backup_flow(price_data, kr_date)
    except Exception as e:
        logger.warning("[BACKUP_FLOW_ERROR] 예비 수급 점검 실패 (무시하고 계속): %s", e)
        return None
    if reason:
        note = f"예비 수급(네이버) 끊김 — {reason} · KIS가 응답하지 않는 날 국내 종목 수급이 빠짐"
        logger.warning("[BACKUP_FLOW_ERROR] %s", note)
        print(f"  ⚠️ {note}")
        _gh_annotation("warning", note)
    return state


def _report_missed_deliveries(notifier: TelegramNotifier) -> None:
    """발송 기록이 없는 지난 회차를 알린다. 보조 점검이라 실패해도 파이프라인은 계속."""
    try:
        missed = delivery_log.find_missed()
    except Exception as e:
        logger.warning("[DELIVERY_LOG_ERROR] 누락 점검 실패 (무시하고 계속): %s", e)
        return
    if not missed:
        return
    names = {"morning": "아침", "evening": "저녁"}
    labels = ", ".join(f"{d} {names.get(t, t)}" for t, d in missed)
    logger.error("[REPORT_MISSED] 발송 기록이 없는 회차: %s", labels)
    print(f"  ⚠️ 발송 기록이 없는 회차: {labels}")
    _gh_annotation("warning", f"발송 기록이 없는 회차: {labels}")
    try:
        # 텔레그램으로 알린 경우에만 '알림 완료'로 기록 — 일시 실패면 다음 실행이 다시 알린다
        if notifier.is_configured() and notifier.notify_missed_reports(missed):
            delivery_log.mark_alerted(missed)
    except Exception as e:
        logger.error("[TELEGRAM_NOTIFY_ERROR] 누락 알림 실패: %s", e)


# ── 파이프라인 ───────────────────────────────────────────────────────────────

def fallback_too_late(report_type: str, now: datetime) -> str | None:
    """예비 실행이 보내면 안 되는 때면 그 이유(한 줄), 보내도 되면 None.

    예비 실행은 '지금 이전의 가장 최근 회차'만 맡고, 그 회차의 발송 가능 시간이 지났으면
    보내지 않는다. 실측(2026-12-02~03): 19~22시간 밀려 도착한 예약이 실행 시각의 '오늘'
    회차를 정시보다 먼저 보냈다 — 저녁 결산 18:28, 아침 브리핑 02:31(미국 장중 가격).
    """
    slot_day, due, until = delivery_log.fallback_slot(report_type, now)
    if now <= until:
        return None
    name = "아침 브리핑" if report_type == "morning" else "저녁 결산"
    return (f"예비 실행이 늦게 도착({now:%m-%d %H:%M}) — 가장 최근 {name} 회차"
            f"({slot_day:%m-%d} {due:%H:%M})의 발송 가능 시간({until:%H:%M})이 지나 보내지 않음")


def run_pipeline(report_type: str, send_email: bool, force: bool = False,
                 fallback: bool = False) -> None:
    _setup_logging()
    if fallback and not force:
        late = fallback_too_late(report_type, now_kst())
        if late:
            logger.info("[FALLBACK_LATE] %s", late)
            print(f"\n  ⏭️  {late}\n")
            _gh_annotation("notice", late)
            return
    # 계약 C1 — 대상 거래일을 먼저 확정한다. 실행 시각은 여기서 역할이 끝난다.
    # 이 한 줄이 "예약이 4시간 밀리면 기준이 장중으로 미끄러지던" 구조를 끊는다.
    target   = resolve_target_session(report_type)
    date_str = target["report_date"]
    time_str = now_kst().strftime("%H:%M")

    logger.info(
        "파이프라인 시작 — type=%s  발행일=%s  대상세션 KR=%s US=%s  실행=%s",
        report_type, date_str, target["kr_date"], target["us_date"], time_str,
    )
    print(f"\n{BOLD}🚀 Market Flow Intelligence System{RESET}")
    print(f"   리포트 유형: {report_type.upper()}  |  발행일: {date_str}  (실행 {time_str})")
    print(f"   대상 거래일: 한국 {target['kr_date']}  |  미국 {target['us_date']}")

    notifier = TelegramNotifier()

    # ── 휴장일 달력 누락 경고 — 연말 45일 전부터 ──
    # 다음 해 휴장일이 없으면 연초 공휴일에 리포트가 비거나 지연으로 나간다.
    # 로그 경고만으로는 그날이 와야 드러나서, 미리 실행 기록·텔레그램으로 알린다.
    try:
        gaps = calendar_gaps(now_kst().date())
    except Exception as e:
        logger.warning("[HOLIDAY_CALENDAR_ERROR] 달력 점검 실패: %s", e)
        gaps = []
    if gaps:
        names = {"KR": "한국", "US": "미국"}
        msg = ("휴장일 미등록: " + ", ".join(f"{names.get(m, m)} {y}년" for m, y in gaps)
               + " — config/market_holidays.json에 공식 공고 기준으로 추가 필요")
        print(f"  ⚠️ {msg}")
        logger.warning("[HOLIDAY_CALENDAR_GAP] %s", msg)
        _gh_annotation("warning", msg)
        if send_email and notifier.is_configured():
            try:
                notifier.notify_calendar_gap(msg)
            except Exception as e:
                logger.error("[TELEGRAM_NOTIFY_ERROR] 휴장일 누락 알림 실패: %s", e)

    # ── 발송 기록 점검 — 중복 방지·누락 감지 ──
    # 이메일을 보내는 실행에서만 한다. 발송하지 않는 로컬 생성까지 막을 이유는 없다.
    # 데이터 수집·Claude 호출 전에 판정해야 중복 실행이 비용을 쓰지 않는다.
    if send_email:
        _report_missed_deliveries(notifier)
        prev_sent = delivery_log.already_sent(report_type, date_str)
        if prev_sent and not force:
            msg = (f"{date_str} {'아침 브리핑' if report_type == 'morning' else '저녁 결산'}은 "
                   f"{prev_sent}에 이미 발송됨 — 중복 발송하지 않고 종료")
            logger.info("[DUPLICATE_SKIP] %s", msg)
            print(f"\n  ⏭️  {msg}\n     (그래도 다시 보내려면 --force)\n")
            _gh_annotation("notice", msg)
            return

    try:
        # ── Step 1: 설정 로드 ──
        print_section("Step 1. 설정 로드")
        cfg = get_config()
        stocks = cfg.watchlist.stocks
        stock_ids = [s["id"] for s in stocks]
        print(f"  관심종목: {len(stocks)}개 로드 완료")
        print(f"  관심테마: {len(cfg.themes.themes)}개 로드 완료")
        print(f"  투자성향: {cfg.user.risk_tolerance}")
        logger.info("설정 로드 완료 — %d개 종목", len(stocks))

        # 관심종목 목록과 수집 심볼 매핑이 어긋나면 해당 종목이 조용히 결측된다
        try:
            wl_problems = validate_watchlist(stocks)
        except Exception as e:
            logger.warning("[WATCHLIST_CHECK_ERROR] 관심종목 점검 실패 (무시하고 계속): %s", e)
            wl_problems = []
        for prob in wl_problems:
            print(f"  ⚠️ 관심종목 설정: {prob}")
            logger.error("[WATCHLIST_CONFIG] %s", prob)
            _gh_annotation("warning", f"관심종목 설정 — {prob}")

        # ── Step 2: Collector 실행 ──
        use_mock = os.getenv("USE_MOCK_DATA", "true").lower() == "true"
        data_mode = "Mock" if use_mock else "실제 데이터 (yfinance)"
        print_section(f"Step 2. 데이터 수집 ({data_mode})")

        price_col       = PriceCollector()
        news_col        = NewsCollector()
        macro_col       = MacroCollector()
        disclosure_col  = DisclosureCollector()

        try:
            price_data = price_col.collect(
                stock_ids, target={"KR": target["kr_date"], "US": target["us_date"]}
            )
        except Exception as e:
            logger.error("[COLLECTOR_ERROR] 가격 데이터 수집 실패: %s", e)
            raise

        # 액면분할 기록 — 실행 사이에 저장된 가격(등급 이력·참고 가격대)을 분할 후
        # 단위로 환산하는 데 쓴다. 이번 수집의 90일 일봉 창에 보인 분할을 쌓는다.
        split_registry = SplitRegistry()
        try:
            new_splits = split_registry.update(price_data)
            if new_splits:
                split_registry.save()
                for sid, d, ratio in new_splits:
                    print(f"  ✂️ 액면분할 확인: {sid} {d} {ratio:g}:1 — 저장된 가격을 분할 후 기준으로 환산")
                    logger.info("[SPLIT] %s %s %g:1", sid, d, ratio)
        except Exception as e:
            logger.warning("[SPLIT_REGISTRY_ERROR] 분할 기록 갱신 실패 (무시하고 계속): %s", e)

        # 계약 C3 — 대상 거래일 데이터가 없는 종목을 여기서 떼어낸다.
        # 이 분리를 하지 않으면 값이 빈 종목이 등급 산정·주목 종목·차트까지
        # 흘러들어가 "데이터가 있는 척"하게 된다. 리포트에는 빠진 사실을
        # 명시하고, 분석에서는 제외한다.
        missing_stocks = {
            sid: p for sid, p in price_data.items() if p.get("missing")
        }
        if missing_stocks:
            price_data = {
                sid: p for sid, p in price_data.items() if not p.get("missing")
            }
            stocks     = [s for s in stocks if s["id"] not in missing_stocks]
            stock_ids  = [i for i in stock_ids if i not in missing_stocks]
            for sid, m in missing_stocks.items():
                logger.warning(
                    "[DATA_MISSING] %s(%s) 대상일 %s — %s",
                    m.get("name", sid), sid, m.get("target_date"), m.get("missing_reason"),
                )
            print(f"  ⚠️ 대상 거래일 데이터 없음 {len(missing_stocks)}종목 — 분석에서 제외: "
                  + ", ".join(m.get("name", sid) for sid, m in missing_stocks.items()))

        # 결측과 별개로 "지연"(데이터는 있으나 대상일보다 이전) 종목도 운영자가
        # 콘솔에서 바로 볼 수 있게 한다 — 분석에는 포함되지만(제외되지 않음)
        # 실제 데이터 날짜가 대상일과 다르다는 사실은 눈에 띄어야 한다.
        stale_stocks = {
            sid: p for sid, p in price_data.items()
            if p.get("data_date") and
            p["data_date"] != target[("kr_date" if sid.startswith("KR") else "us_date")]
        }
        if stale_stocks:
            print(f"  ⏳ 대상 거래일 데이터 지연 {len(stale_stocks)}종목(직전 확정 종가 사용): "
                  + ", ".join(f"{p.get('name', sid)}({p['data_date']})"
                              for sid, p in stale_stocks.items()))
        try:
            news_data  = news_col.collect(stock_ids)
        except Exception as e:
            logger.error("[COLLECTOR_ERROR] 뉴스 데이터 수집 실패: %s", e)
            raise
        # 출처 현황을 실행 기록에 남긴다 — 클라우드 한국 뉴스가 9월부터 예시 기사였는데
        # (네이버 키 없음 추정) 밖에서 확인할 방법이 없었다
        if getattr(news_col, "sources", None):
            src_count = Counter(news_col.sources.values())
            print("  뉴스 출처: " + ", ".join(f"{k} {v}" for k, v in src_count.most_common()))
            if any(sid.startswith("KR_") for sid in news_col.sources) and not news_col._naver_available():
                _gh_annotation("notice", "NAVER_CLIENT_ID 미설정 — 한국 종목 뉴스는 구글 뉴스 RSS로 수집")
        try:
            macro_data = macro_col.collect(
                target={"KR": target["kr_date"], "US": target["us_date"]}
            )
        except Exception as e:
            logger.error("[COLLECTOR_ERROR] 거시지표 수집 실패: %s", e)
            raise
        # 공시(DART)는 보조 데이터 — DART_API_KEY 미설정 시 빈 결과로 자동 폴백되며,
        # 수집 실패가 전체 파이프라인을 막지 않도록 다른 collector와 달리 raise하지 않음
        try:
            disclosure_data = disclosure_col.collect(stock_ids)
        except Exception as e:
            logger.warning("[COLLECTOR_ERROR] 공시 데이터 수집 실패 (무시하고 계속): %s", e)
            disclosure_data = {}

        # 예정 이벤트 캘린더(FRED 매크로 지표·FOMC/금통위·국내 법정기한·DART IR공시)는
        # disclosure_data를 재사용하는 보조 진단이라 실패해도 파이프라인을 막지 않음
        try:
            event_calendar = build_event_calendar(disclosure_data, days_ahead=14)
        except Exception as e:
            logger.warning("[CALENDAR_ERROR] 이벤트 캘린더 수집 실패 (무시하고 계속): %s", e)
            event_calendar = []
        # 미국 개별 종목 실적 발표·배당락(4주) — 전망 섹션에 쓰고, 14일 안의 것은 일정 블록에도
        company_events: list[dict] = []
        try:
            company_events = get_us_company_events(stocks, days_ahead=28)
            soon = (now_kst().date() + timedelta(days=14)).isoformat()
            event_calendar = sorted(event_calendar + [e for e in company_events if e["date"] <= soon],
                                    key=lambda e: e["date"])
        except Exception as e:
            logger.warning("[CALENDAR_ERROR] 실적·배당 일정 수집 실패 (무시하고 계속): %s", e)
        if event_calendar:
            nearest = event_calendar[0]
            print(f"  이벤트 캘린더: {len(event_calendar)}건(14일 이내) — 가장 가까운: "
                  f"{nearest['date']} {nearest['title']}")

        # ── 데이터 기준일 점검 (휴장일/반영지연 감지) ──
        # 수집된 데이터에 박힌 실제 거래일을 집계 — 주말에 금요일 종가를 "오늘 등락"으로
        # 보고하던 문제의 감시 지점. 요일 계산이 아니라 데이터 자체를 근거로 판단한다.
        data_freshness = summarize_data_freshness(price_data)
        _fresh_label = "당일" if data_freshness["has_fresh_data"] else (
            f"{data_freshness['latest_data_date']} 기준"
            f"({data_freshness['stale_days']}일 전)" if data_freshness["latest_data_date"] else "확인 불가"
        )
        print(f"  데이터 기준일: {_fresh_label}"
              f"{'  ⚠️ 휴장일 실행' if not data_freshness['run_is_trading_day'] else ''}")
        if data_freshness["mixed_dates"]:
            print(f"  ⚠️ 종목별 기준일 혼재: {data_freshness['date_counts']}")
            logger.warning("[DATA_DATE_MIXED] 종목별 데이터 기준일이 다름 — %s",
                           data_freshness["date_counts"])

        real_count = sum(1 for d in price_data.values() if not d.get("_mock"))
        mock_count = len(price_data) - real_count
        disc_count = sum(len(v) for v in disclosure_data.values())
        print(f"  가격 데이터: {len(price_data)}개 종목 (실제:{real_count} / Mock:{mock_count})")
        print(f"  뉴스 데이터: {sum(len(v) for v in news_data.values())}건")
        print(f"  거시 지표: {'실제' if not macro_data.get('_mock') else 'Mock'} 수집 완료")
        print(f"  공시 데이터: {'연동' if disclosure_col.is_configured() else '미연동(DART_API_KEY 없음)'} ({disc_count}건)")
        logger.info("데이터 수집 완료 — 가격:%d(실제%d/Mock%d) 뉴스:%d건 공시:%d건",
                    len(price_data), real_count, mock_count,
                    sum(len(v) for v in news_data.values()), disc_count)

        # ── 수급 수집 실패율 모니터링 (예비 경로가 비공식 소스 — 실패한 종목은 조용히
        # 빠지므로 며칠째 실패 중이어도 사용자가 알 방법이 없었음) ──
        flow_check = check_kr_investor_flow_failure_rate(price_data)
        if flow_check is not None:
            flow_fail, flow_total = flow_check
            fail_rate = flow_fail / flow_total
            print(f"  수급 데이터: {flow_total - flow_fail}/{flow_total}종목 실제 수집 성공 "
                  f"({_summarize_investor_flow_sources(price_data)})")
            if fail_rate >= _SCRAPER_FAILURE_ALERT_THRESHOLD:
                logger.error("[SCRAPER_ERROR] 네이버 수급 수집 실패율 %.0f%% (%d/%d) — 주소·형식 변경 가능성",
                             fail_rate * 100, flow_fail, flow_total)
                if notifier.is_configured():
                    notifier.notify_scraper_failure(
                        "네이버 증권(투자자별 순매매)", flow_fail, flow_total, report_type
                    )

        # ── 포트폴리오 관점 진단 (테마/섹터 집중도·당일 동조화) ──
        # 보조 진단 기능이라 disclosure_col과 동일하게 실패해도 파이프라인을 막지 않음
        try:
            portfolio_summary = build_portfolio_summary(stocks, price_data)
        except Exception as e:
            logger.warning("[PORTFOLIO_ANALYSIS_ERROR] 포트폴리오 집중도 진단 실패 (무시하고 계속): %s", e)
            portfolio_summary = {}
        if portfolio_summary.get("risk_flags"):
            print(f"  포트폴리오 집중 리스크: {len(portfolio_summary['risk_flags'])}건 감지")
            for flag in portfolio_summary["risk_flags"]:
                print(f"    ⚠️  {flag}")

        # ── 시장 전체 테마 강약 스캔 (워치리스트 밖, 섹터/테마 ETF 기준) ──
        # 개별 종목 심층분석과 무관한 가벼운 보조 정보라 실패해도 파이프라인을 막지 않음
        try:
            theme_scan = scan_theme_strength(
                use_mock=use_mock,
                target={"KR": target["kr_date"], "US": target["us_date"]},
            )
        except Exception as e:
            logger.warning("[THEME_SCAN_ERROR] 테마 스캔 실패 (무시하고 계속): %s", e)
            theme_scan = []
        if theme_scan:
            top = theme_scan[0]
            bottom = theme_scan[-1]
            print(f"  테마 스캔: {len(theme_scan)}개 — 최강 {top['name']}({top['change_pct']:+.2f}%) "
                  f"/ 최약 {bottom['name']}({bottom['change_pct']:+.2f}%)")

        # ── Step 2-1: 데이터 품질 검증 ──
        print_section("Step 2-1. 데이터 품질 검증")
        validator       = DataValidator()
        data_quality    = validator.validate(
            price_data, news_data, macro_data, stocks,
            disclosure_connected=disclosure_col.is_configured(),
            target=target, missing_stocks=missing_stocks,
        )
        conf            = data_quality["overall"]["confidence"]
        status          = data_quality["overall"]["status"]
        issues          = data_quality["overall"]["issues"]
        critical_error  = data_quality["overall"].get("critical_data_error", False)
        critical_reasons = data_quality["overall"].get("critical_error_reasons", [])
        print(f"  데이터 신뢰도: {conf:.0f}점 ({status})")
        if critical_error:
            print(f"  🚨 치명적 데이터 오류 감지 — 지수·ETF·대형주 모순으로 시장 판단 보류")
            for reason in critical_reasons:
                print(f"     - {reason}")
                logger.error("[CRITICAL_DATA_ERROR] %s", reason)
        if issues:
            for iss in issues:
                print(f"  ⚠️  {iss}")
                logger.warning("[VALIDATION_WARNING] %s", iss)
        logger.info("데이터 품질 — 신뢰도:%.0f점 (%s)  이슈:%d건  치명적오류:%s",
                    conf, status, len(issues), critical_error)

        # ── 실행 품질 한 줄 요약 → 실행 이력 주석 + (이상 시) 텔레그램 ──
        quality_line, degraded = summarize_run_quality(
            price_data, missing_stocks, target, macro_data, conf, news_data=news_data,
            backup_flow=report_backup_flow(price_data, target["kr_date"]),
        )
        print(f"  실행 품질: {quality_line}")
        logger.info("[RUN_QUALITY] %s", quality_line)
        _gh_annotation(
            "warning" if degraded else "notice",
            f"{date_str} {report_type} — {quality_line}",
        )
        # KIS가 응답하지 않아 그만 불렀으면 이유를 남긴다 — 품질 줄에는 '야후로 받았다'까지만
        # 보여서, 2026-12-30에는 원인을 찾으려고 같은 장애를 재현해야 했다
        kis_note = kis_wait_stop_note()
        if kis_note:
            kis_note += f" · 수급 {_summarize_investor_flow_sources(price_data)}"
            print(f"  ⚠️ {kis_note}")
            _gh_annotation("warning", kis_note)
        # 지연 종목은 야후 응답이 어땠는지도 남긴다 — 로그는 로그인해야 보이고 7일 뒤
        # 지워지지만 주석은 공개 API로 남는다(SanDisk 지연 원인 확정용).
        for sid, p in price_data.items():
            if p.get("gap_diag"):
                logger.info("[STALE_DIAG] %s: %s", sid, p["gap_diag"])
                _gh_annotation("notice", f"지연 진단 {sid}: {p['gap_diag']}")
            if p.get("kis_fill_note"):
                days = p.get("kis_filled") or []
                _gh_annotation("notice", f"KIS 보충 {sid}: " + (f"{', '.join(d[5:] for d in days)} — " if days else "")
                               + str(p["kis_fill_note"]))
            if p.get("withheld"):
                _gh_annotation("notice", f"빈 봉 진단 {sid}: {', '.join(p.get('bar_gaps') or [])} — "
                                         f"{p.get('bar_gap_diag')} · 보류 {'·'.join(p['withheld'])}")
        # 한 시장 전 종목에 똑같이 빠진 날 — 휴장일 달력 쪽 문제일 가능성이 크다
        for mk, days in (getattr(price_col, "calendar_suspects", None) or {}).items():
            _gh_annotation("warning", f"휴장일 달력 확인: {mk} {', '.join(days)} — 달력상 거래일인데 "
                                      f"전 종목 봉이 없음(임시 휴장 미등록 또는 제공처 전체 누락)")
        # 발송하는 실행에서만 알린다 — 로컬 개발 실행마다 알림이 오면 정작
        # 운영 알림이 묻힌다
        if degraded and send_email and notifier.is_configured():
            try:
                notifier.notify_data_gaps(
                    quality_line,
                    [m.get("name", sid) for sid, m in missing_stocks.items()],
                    [f"{p.get('name', sid)}({p['data_date']})" for sid, p in stale_stocks.items()]
                    + [f"{p.get('name', sid)}(등락률 {p['prev_gap_sessions'] + 1}거래일 누적)"
                       for sid, p in price_data.items() if (p.get("prev_gap_sessions") or 0) > 0]
                    + [f"{p.get('name', sid)}(일봉 빈 날 {len(p.get('bar_gaps') or [])}일 — 지표 보류)"
                       for sid, p in price_data.items() if p.get("withheld")],
                    report_type,
                )
            except Exception as e:
                logger.error("[TELEGRAM_NOTIFY_ERROR] 데이터 품질 알림 실패: %s", e)

        # 치명적 오류 시 공포탐욕 지수 산출 보류 — 단일 지표 오류가 시장 심리
        # 판단 전체를 오염시키지 않도록 방어
        if critical_error:
            sentiment = macro_data.setdefault("sentiment", {})
            sentiment["fear_greed_index"] = {"value": None, "label": "판단보류"}
            sentiment["_fear_greed_suppressed"] = True
            sentiment["_fear_greed_suppressed_reason"] = "지수 데이터 이상 감지"

        # ── Step 3: 신호 점수 계산 ──
        print_section("Step 3. 신호 점수 계산")
        scorer = SignalScorer(weights=cfg.user.signal_weights)
        score_results = []

        for stock in stocks:
            sid = stock["id"]
            sr = scorer.score(
                stock_info=stock,
                price_data=price_data.get(sid, {}),
                news_data=news_data.get(sid, []),
                macro_data=macro_data,
            )
            score_results.append(sr)

        print(f"  신호 점수 계산 완료: {len(score_results)}개 종목")

        # ── Step 4: 등급 산정 ──
        print_section("Step 4. 투자 판단 보조 등급 산정")
        analyzer = RatingAnalyzer()
        rating_results = analyzer.analyze_batch(score_results, stocks)
        rating_dicts   = [r.to_dict() for r in rating_results]

        # 표시 순서 적용
        order_map = {sid: i for i, sid in enumerate(cfg.user.display_order)}
        rating_dicts.sort(key=lambda r: order_map.get(r["stock_id"], 999))

        # ── Step 4-1: data_quality 기반 등급 캡 적용 ──
        rating_dicts = apply_grade_cap(rating_dicts, conf, critical_data_error=critical_error)
        capped = [r for r in rating_dicts if r.get("grade_capped")]
        if capped:
            print(f"  ⚠️  등급 제한 적용: {len(capped)}개 종목")
            for r in capped:
                print(f"     {r['name']}: {r['raw_grade']} → {r['grade']}  ({r['cap_reason']})")
                logger.warning("[VALIDATION_WARNING] 등급 캡 적용 — %s: %s→%s (%s)",
                               r["name"], r["raw_grade"], r["grade"], r["cap_reason"])

        # 등급 캡 적용 후(rating_dicts) 기준 분포 — rating_results는 캡 적용 전 원본이라 사용하지 않음
        dist = Counter(r["grade"] for r in rating_dicts)
        dist_str = " | ".join(f"{g}: {n}개" for g, n in dist.items() if n > 0)
        print(f"  등급 분포 (final): {dist_str}")
        print()
        for r in rating_dicts:
            print_rating(r)
        logger.info("등급 산정 완료 — %s", dist_str)

        # ── Step 4-2: 히스토리 저장 & 변화 감지 ──
        tracker = HistoryTracker()
        prev_quality = tracker.get_previous_quality(report_type)
        # 직전 실행이 다룬 데이터 기준일 — 이번 실행과 같으면 새 거래가 없었다는 뜻
        # (주말 중복 리포트 판별). save_today() 전에 읽어야 오늘 것과 안 섞인다.
        prev_report_data_date = tracker.get_last_data_date()
        changes = tracker.get_changes(rating_dicts, report_type)
        changed = [c for c in changes if c["direction"] in ("상승", "하락")]
        if changed:
            print(f"\n  [{CHANGE_EMOJI['상승']} 등급 변화 감지: {len(changed)}개]")
            for c in changed:
                arrow = CHANGE_EMOJI[c["direction"]]
                print(f"    {arrow} {c['name']:16s}  {c['prev_grade']} → {c['curr_grade']}  ({c['score_delta']:+.0f}점)")
        # 같은 한국 거래일을 전날 저녁 결산이 기록한 거래량과 지금(확정) 거래량을 비교한다.
        # 저녁 거래량을 KIS 당일 값으로 바꾼(2026-11-27) 효과를 매일 확인하는 장치 —
        # 어긋나면 실행 결과 주석으로 남긴다. 보조 점검이라 실패해도 계속한다.
        if report_type == "morning":
            try:
                vr = volume_revisions(
                    tracker.get_entry(f"{target['kr_date']}_evening"), price_data, target["kr_date"]
                )
                if vr["revised"]:
                    msg = (f"저녁 기록 거래량이 확정치와 다름 {len(vr['revised'])}/{vr['checked']} — "
                           + ", ".join(f"{r['sid']} {r['evening']:,}→{r['confirmed']:,}"
                                       for r in vr["revised"][:5]))
                    logger.warning("[VOLUME_REVISED] %s", msg)
                    _gh_annotation("warning", msg)
                elif vr["checked"]:
                    print(f"  거래량 재확인: 전날 저녁 기록 {vr['checked']}종목 모두 확정치와 일치")
            except Exception as e:
                logger.warning("[VOLUME_REVISED] 점검 실패 (무시하고 계속): %s", e)

        tracker.save_today(
            rating_dicts, report_type,
            price_data=price_data,
            news_data=news_data,
            data_quality=data_quality,
            session_date=target["kr_date"],   # 계약 C5 — 실행일이 아닌 대상 거래일
            us_session_date=target["us_date"],
        )
        logger.info("이력 저장 완료")

        # ── Step 4-2-1: 등급 정확도 점검 (누적 이력 전체, 엄격 기준) ──
        # 같은 시장 관심종목 평균 대비 초과수익·허용오차 없음·모든 거래일 쌍·순위 상관.
        # 예전 적중률(±2%p 허용, 절대수익, 스냅샷 하나)은 결과를 부풀려 삭제했다 —
        # 같은 데이터로 1거래일 적중률이 예전 방식 69%, 이 방식 47%였다(2026-11-25 점검).
        # 결과는 리포트 본문(등급 적중률·요인 블록)과 실행 기록 주석에 함께 쓴다.
        accuracy_report: dict = {}
        try:
            accuracy_report = audit(tracker.get_all_history(days=3650), factor=split_registry.factor)
            acc_lines = summary_lines(accuracy_report)
            for line in acc_lines:
                print(f"  {line}")
                logger.info("[ACCURACY_AUDIT] %s", line)
            # 기간별 줄을 주석 하나에 — 줄마다 내면 매 실행 6칸을 써서 뒤쪽 주석이 상한에 걸렸다
            if acc_lines:
                _gh_annotation("notice", "\n".join(acc_lines))
        except Exception as e:
            logger.warning("[ACCURACY_AUDIT_ERROR] 정확도 점검 실패 (무시하고 계속): %s", e)
        factor_accuracy = accuracy_report

        # ── Step 4-2-2: 참고 가격대 · 청산 점검 + 지난 가격대 검증 ──
        # 보조 기능이라 실패해도 리포트는 나간다. 순서가 중요하다 — 지난 기록을
        # 이번 일봉으로 먼저 평가한 뒤 새 가격대를 기록해야, 오늘 낸 가격대가
        # 오늘 일봉으로 곧바로 "진입·손절"됐다고 잘못 집계되지 않는다.
        trade_levels: dict = {}
        trade_summary: dict = {}
        lv_records: list[dict] = []
        try:
            lv_tracker = TradeLevelTracker()
            # 한 번만: 2026-12-03 02:24 예비 실행이 미국 12/2 장중 일봉으로 한 평가를 되돌린다
            undone = undo_unfinished_session_evals(lv_tracker)
            if undone:
                _gh_annotation("notice", f"참고 가격대 기록 복구: 미국 12/2 장중 값으로 한 평가·발행 {undone}건을 "
                                         "되돌림 — 이번 실행이 12/2 하루 전체 일봉으로 다시 평가")
            # 한 번만: 2026-12-13 정밀 점검에서 찾은 기록(SCHD 12/9 신호 무효 · 피에스케이 진입가)
            fixed = apply_record_fixes(lv_tracker)
            if fixed:
                _gh_annotation("notice", "참고 가격대 기록 고침(한 번만): " + " · ".join(fixed))
            evaluated = lv_tracker.update(price_data, factor=split_registry.factor)
            trade_levels = build_trade_levels(stocks, price_data, changes, load_holdings(), target)
            attach_price_context(trade_levels, price_data)
            lv_tracker.annotate_signals(trade_levels)
            # 같은 미국 거래일을 다시 계산하는 실행 — 사라진 가격 신호(배당 반영 등)를 기록에서 뺀다
            rechecked = lv_tracker.recheck_price_signals(trade_levels, price_data)
            if rechecked:
                _gh_annotation("notice", "청산 신호 재확인 — 같은 거래일을 다시 계산하자 사라진 가격 신호: "
                                         + " / ".join(rechecked))
            issued = lv_tracker.issue(trade_levels)
            lv_tracker.save()
            lv_records = lv_tracker.records
            trade_summary = lv_tracker.summary()
            # 청산 신호 적중률은 같은 기간 '아무 날이나' 골랐을 때와 비교해야 의미가 있다
            done = [r for r in lv_tracker.records
                    if r["kind"] == "exit" and r["status"] in ("exit_hit", "exit_miss")]
            if done:
                trade_summary["exit"]["base_rate"] = exit_base_rate(
                    tracker.get_all_history(days=3650),
                    sorted({r["stock_id"] for r in done}),
                    min(r["issued_on"] for r in done), max(r["issued_on"] for r in done),
                    factor=split_registry.factor,
                )
            n_entry = sum(1 for v in trade_levels.values() if v["kind"] == "entry" and v.get("available"))
            n_alert = sum(1 for v in trade_levels.values()
                          if v["kind"] == "exit" and v.get("new_signal_keys"))
            print(f"  참고 가격대: 진입 구간 {n_entry}종목 · 신규 청산 점검 신호 {n_alert}종목 "
                  f"(기록 {issued}건 추가 · 지난 기록 {evaluated}건 평가)")
            logger.info("참고 가격대 — 진입 %d · 청산신호 %d · 추가 %d · 평가 %d",
                        n_entry, n_alert, issued, evaluated)
        except Exception as e:
            logger.warning("[TRADE_LEVELS_ERROR] 참고 가격대 산출 실패 (무시하고 계속): %s", e)

        # ── Step 4-2-3: 전망 채점 (로드맵 4단계) ──
        # 지난 전망(80% 범위·손절선 도달 확률)을 이번 일봉으로 먼저 채점하고, 오늘 표에 나갈
        # 손절선 확률을 기록한다. 아침 전망 섹션의 범위는 섹션을 붙일 때 표에 나간 값 그대로
        # 기록한다. 보조 기능이라 실패해도 리포트는 나간다.
        ol_tracker: OutlookTracker | None = None
        ol_done: dict = {}
        ol_issued = {"range": 0, "touch": 0}
        ol_card: dict | None = None
        try:
            ol_tracker = OutlookTracker()
            # 한 번만: 12/16·12/23 저녁, 미국 일봉이 하루 늦게 와 잘못 무효가 된 기록을 다시 연다
            reopened = ol_tracker.reopen_early_voids()
            if reopened:
                _gh_annotation("notice", f"전망 기록 되살림(한 번만): 일봉이 늦게 온 날 무효가 된 "
                                         f"{len(reopened)}건 — " + " · ".join(reopened))
            ol_done = ol_tracker.score(getattr(price_col, "bars", None) or {},
                                       factor=split_registry.factor)
            ol_issued["touch"] = ol_tracker.issue_touches(trade_levels, date_str)
        except Exception as e:
            logger.warning("[OUTLOOK_TRACK_ERROR] 전망 채점 실패 (무시하고 계속): %s", e)
            ol_tracker = None

        # ── Step 4-3: 텔레그램 알림 (치명적 오류 + 등급 변화 + 품질 급락) ──
        if notifier.is_configured():
            try:
                if critical_error:
                    notifier.notify_critical_data_error(critical_reasons, report_type)
                    print(f"  📱 텔레그램 치명적 데이터 오류 알림 발송")
                    logger.error("[CRITICAL_DATA_ERROR] 텔레그램 긴급 알림 발송")

                sent = notifier.notify_grade_changes(
                    changes, data_confidence=conf, report_type=report_type
                )
                if sent:
                    print(f"  📱 텔레그램 등급 변화 알림 발송")
                    logger.info("텔레그램 등급 변화 알림 발송")

                # 품질 급락 알림
                dropped = notifier.notify_quality_drop(conf, prev_quality, report_type)
                if dropped:
                    print(f"  📱 텔레그램 품질 급락 알림 발송")
                    logger.warning("[VALIDATION_WARNING] 텔레그램 품질 급락 알림 발송 — %.0f점", conf)
            except Exception as e:
                logger.error("[TELEGRAM_NOTIFY_ERROR] 텔레그램 알림 실패: %s", e)

        # ── Step 5: Claude API 리포트 생성 ──
        print_section("Step 5. 리포트 생성")
        builder = ReportBuilder()

        try:
            if report_type == "morning":
                print("  아침 브리핑 리포트 생성 중...")
                report_content = builder.build_morning_report(
                    price_data=price_data,
                    news_data=news_data,
                    macro_data=macro_data,
                    ratings=rating_dicts,
                    report_date=date_str,
                    missing_stocks=missing_stocks,
                    target_session=target,
                    grade_changes=changes,
                    data_quality=data_quality,
                    disclosure_data=disclosure_data,
                    accuracy_report=accuracy_report,
                    portfolio_summary=portfolio_summary,
                    stocks=stocks,
                    theme_scan=theme_scan,
                    event_calendar=event_calendar,
                    data_freshness=data_freshness,
                    prev_report_data_date=prev_report_data_date,
                    themes=cfg.themes.themes,
                    factor_accuracy=factor_accuracy,
                    max_tokens=cfg.report.morning.get("max_tokens", 20000),
                )
            else:
                print("  저녁 결산 리포트 생성 중...")
                report_content = builder.build_evening_report(
                    price_data=price_data,
                    news_data=news_data,
                    macro_data=macro_data,
                    ratings=rating_dicts,
                    report_date=date_str,
                    missing_stocks=missing_stocks,
                    target_session=target,
                    grade_changes=changes,
                    data_quality=data_quality,
                    disclosure_data=disclosure_data,
                    accuracy_report=accuracy_report,
                    portfolio_summary=portfolio_summary,
                    stocks=stocks,
                    theme_scan=theme_scan,
                    event_calendar=event_calendar,
                    data_freshness=data_freshness,
                    prev_report_data_date=prev_report_data_date,
                    themes=cfg.themes.themes,
                    factor_accuracy=factor_accuracy,
                    max_tokens=cfg.report.evening.get("max_tokens", 20000),
                )
            print("  리포트 생성 완료")
            logger.info("리포트 생성 완료")
        except Exception as e:
            logger.error("[CLAUDE_API_ERROR] 리포트 생성 실패: %s", e)
            raise

        # 참고 가격대 표는 계산값 그대로 붙인다 (금지 표현 검증 전에 붙여 함께 검사)
        try:
            report_content += format_trade_levels_section(trade_levels, trade_summary)
        except Exception as e:
            logger.warning("[TRADE_LEVELS_ERROR] 참고 가격대 섹션 작성 실패 (무시하고 계속): %s", e)

        # 전망 섹션(움직일 폭·4주 일정·지난 성적) — 아침 브리핑에만, 계산값 그대로 붙인다
        if report_type == "morning":
            try:
                calibration = load_calibration()
                rows = outlook_rows(stocks, price_data, target)
                outlook = format_outlook_section(
                    stocks, price_data, target, company_events, calibration,
                    accuracy_verdict(accuracy_report) if accuracy_report else None, now_kst().date(),
                    rows=rows,
                )
                report_content += outlook
                if outlook and ol_tracker is not None:
                    ol_issued["range"] = ol_tracker.issue_ranges(rows, date_str)
                # 섹션이 실제로 붙었는지 공개 기록으로 확인할 수 있게 한 줄 남긴다
                held = sum(1 for p in price_data.values() if "range" in (p.get("withheld") or []))
                rec = recent_calibration(calibration, now_kst().date())
                rec_note = (f"~{rec['through']}" if rec
                            else "오래돼 생략" if (calibration or {}).get("recent") else "없음")
                _gh_annotation("notice", f"전망 섹션 {'포함' if outlook else '없음'} — 범위 보류 {held} · "
                                         f"4주 일정 {len(company_events)}건 · 재구성 기준 "
                                         f"{str((calibration or {}).get('generated_at') or '없음')[:10]}"
                                         f" · 최근 3개월 {rec_note}")
            except Exception as e:
                logger.warning("[OUTLOOK_ERROR] 전망 섹션 작성 실패 (무시하고 계속): %s", e)
                _gh_annotation("warning", f"전망 섹션 작성 실패: {e}")

        # 전망 성적표 — 한 달에 한 번(그달 첫 아침 브리핑), 계산값 그대로 붙인다.
        # 보냈다는 표시는 메일이 실제로 나간 뒤에 한다(Step 7).
        if report_type == "morning" and ol_tracker is not None:
            try:
                if ol_tracker.card_due(date_str):
                    history_all = tracker.get_all_history(days=3650)
                    card_md, ol_card = ol_tracker.build_card(
                        date_str, lv_records, load_calibration(),
                        exit_base=lambda ids, start, end: exit_base_rate(
                            history_all, ids, start, end, factor=split_registry.factor),
                    )
                    report_content += card_md
            except Exception as e:
                ol_card = None
                logger.warning("[OUTLOOK_CARD_ERROR] 전망 성적표 작성 실패 (무시하고 계속): %s", e)
                _gh_annotation("warning", f"전망 성적표 작성 실패: {e}")
        if ol_tracker is not None:
            try:
                ol_tracker.save()
                line = ol_tracker.summary_line(ol_issued["range"], ol_issued["touch"], ol_done)
                if ol_card:
                    line += f" / 성적표 포함({ol_card['from']}~{ol_card['through']})"
                print(f"  {line}")
                logger.info("[OUTLOOK_TRACK] %s", line)
                _gh_annotation("notice", line)
            except Exception as e:
                logger.warning("[OUTLOOK_TRACK_ERROR] 전망 채점 기록 저장 실패 (무시하고 계속): %s", e)

        # ── Step 5-1: 금지 표현 사후 검증 ──
        # config의 forbidden_expressions가 정의만 되어 있고 아무도 호출하지 않아,
        # 방어 수단이 "시스템 프롬프트로 Claude에게 부탁하기" 하나뿐이었다.
        # 매일 자동 실행되는 파이프라인에는 사람이 확인할 기회가 없으므로 여기서 검증한다.
        # 발송 자체를 막지는 않는다 — 키워드 검사라 오탐 여지가 있고, 리포트가 아예
        # 안 나가는 편이 더 나쁘다. 대신 로그·텔레그램·리포트 본문에 모두 드러낸다.
        try:
            violations = verify_forbidden_expressions(
                report_content, cfg.report.forbidden_expressions
            )
        except Exception as e:
            logger.warning("[FORBIDDEN_CHECK_ERROR] 금지 표현 검증 실패 (무시하고 계속): %s", e)
            violations = []

        if violations:
            exprs = ", ".join(sorted({v["expression"] for v in violations}))
            print(f"  🚨 금지 표현 감지: {len(violations)}건 ({exprs})")
            for v in violations[:5]:
                print(f"     · \"{v['expression']}\" — …{v['context']}…")
            logger.error("[FORBIDDEN_EXPRESSION] 금지 표현 %d건 감지 — %s",
                         len(violations), exprs)
            report_content = (
                f"> 🚨 **자동 검증 경고**: 이 리포트에서 사용이 금지된 표현 "
                f"{len(violations)}건({exprs})이 감지되었습니다. "
                f"해당 문장은 투자 권유가 아니며, 시스템 오류로 간주하고 걸러 읽어주세요.\n\n"
                + report_content
            )
            if notifier.is_configured():
                try:
                    notifier.notify_forbidden_expression(exprs, len(violations), report_type)
                except Exception as e:
                    logger.error("[TELEGRAM_NOTIFY_ERROR] 금지 표현 알림 실패: %s", e)
        else:
            print("  금지 표현 검증: 통과")

        # ── Step 6: 리포트 저장 ──
        print_section("Step 6. 리포트 저장")
        save_dir = cfg.report_save_dir()
        try:
            saved_path = save_report(report_content, report_type, save_dir, date_str)
            print(f"  저장 완료: {saved_path}")
        except Exception as e:
            logger.error("[REPORT_SAVE_ERROR] 리포트 파일 저장 실패: %s", e)
            raise

        # 등급 JSON도 함께 저장 (대시보드 참조용)
        date_prefix = date_str.replace("-", "")   # 발행일 기준 — 실행일이 아니다
        json_path = save_dir / f"{date_prefix}_{report_type}_ratings.json"
        # 뉴스 요약: 파일 크기 제한을 위해 종목당 최대 3건만 저장
        news_summary = {k: v[:3] for k, v in news_data.items() if v}
        json_path.write_text(
            json.dumps(
                {
                    "date": date_str,
                    "type": report_type,
                    "ratings": rating_dicts,
                    "macro": macro_data,
                    "data_quality": data_quality,
                    "price": price_data,
                    "news": news_summary,
                    "disclosures": disclosure_data,
                    "accuracy_report": accuracy_report,
                    "portfolio_summary": portfolio_summary,
                    "theme_scan": theme_scan,
                    "factor_accuracy": factor_accuracy,
                    "event_calendar": event_calendar,
                    "data_freshness": data_freshness,
                    "collected_at": now_kst().strftime("%Y-%m-%d %H:%M KST"),
                },
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
        print(f"  등급 JSON 저장: {json_path}")
        logger.info("파일 저장 완료 — %s", saved_path)

        # ── Step 7: 이메일 발송 (옵션) ──
        if send_email:
            print_section("Step 7. 이메일 발송")
            sender = EmailSender()
            if sender.is_configured():
                try:
                    # 주목 종목(추천/위험/판단보류·당일 등급 변화)만 캔들차트 첨부
                    # — 전종목 첨부 시 이미지 과다로 발송 지연/용량 문제 → Mock 모드는 생략
                    chart_images = generate_report_charts(
                        rating_dicts, changes, price_data,
                        target={"KR": target["kr_date"], "US": target["us_date"]},
                    )
                    if chart_images:
                        print(f"  주목 종목 차트 생성: {len(chart_images)}개 종목")
                    sender.send_report(
                        report_type, report_content, date_str,
                        news_data=news_data, ratings=rating_dicts,
                        chart_images=chart_images,
                    )
                    logger.info("이메일 발송 완료")
                    try:
                        delivery_log.record_sent(report_type, date_str)
                    except Exception as e:
                        # 기록 실패가 발송 성공을 뒤집지는 않는다 — 다음 예비 실행이
                        # 중복 발송할 수 있다는 사실만 남긴다
                        logger.error("[DELIVERY_LOG_ERROR] 발송 기록 저장 실패: %s", e)
                    # 성적표가 실제로 나갔다 — 들어간 기록을 표시해 다음 달에 다시 세지 않는다
                    if ol_card and ol_tracker is not None:
                        try:
                            ol_tracker.commit_card(ol_card)
                            ol_tracker.save()
                            _gh_annotation("notice", f"전망 성적표 발송 — {ol_card['month']}"
                                                     f" ({ol_card['from']}~{ol_card['through']},"
                                                     f" 기록 {len(ol_card['ids'])}건)")
                        except Exception as e:
                            logger.error("[OUTLOOK_CARD_ERROR] 성적표 발송 표시 저장 실패: %s", e)
                except Exception as e:
                    logger.error("[EMAIL_SEND_ERROR] 이메일 발송 실패: %s", e)
                    print(f"  ❌ 이메일 발송 실패: {e}")
            else:
                print("  ⚠️  이메일 설정 미완료 — .env에 SMTP 정보를 입력하세요.")

        # ── 완료 ──
        print(f"\n{BOLD}✅ Market Flow {report_type.upper()} 리포트 완료{RESET}")
        print(f"   데이터 신뢰도: {conf:.0f}점 ({status})")
        print(f"   리포트 파일: {saved_path}\n")
        logger.info("파이프라인 완료 ✅")

    except Exception as exc:
        tb = traceback.format_exc()
        logger.error("파이프라인 실패 ❌\n%s", tb)
        print(f"\n{BOLD}❌ 오류 발생: {exc}{RESET}")
        if notifier.is_configured():
            notifier.notify_error(str(exc), report_type)
        raise


# ── CLI ─────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Market Flow Intelligence System",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
사용 예시:
  python app/main.py --report morning
  python app/main.py --report morning --send-email
  python app/main.py --report evening
  python app/main.py --report evening --send-email
  python app/main.py --report evening --send-email --force   # 이미 보낸 회차 재발송
  streamlit run app/dashboard.py
        """,
    )
    parser.add_argument(
        "--report",
        choices=["morning", "evening"],
        required=True,
        help="리포트 유형: morning(아침) 또는 evening(저녁)",
    )
    parser.add_argument(
        "--send-email",
        action="store_true",
        default=False,
        help="리포트 생성 후 이메일 발송",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="같은 발행일 리포트가 이미 발송됐어도 다시 발송 (수동 재발송용)",
    )
    parser.add_argument(
        "--fallback",
        action="store_true",
        default=False,
        help="예비 실행 — 정시가 지난 가장 최근 회차만, 발송 가능 시간 안에서만 보낸다"
             " (GitHub 예약 실행은 자동으로 이 방식)",
    )

    args = parser.parse_args()
    _force_utf8_console()
    _setup_logging()
    # GitHub이 예약(schedule)으로 띄운 실행은 예비 실행이다 — 정시 발송은 외부 스케줄러가 한다
    fallback = args.fallback or os.getenv("GITHUB_EVENT_NAME") == "schedule"
    try:
        run_pipeline(report_type=args.report, send_email=args.send_email, force=args.force,
                     fallback=fallback)
    finally:
        _flush_held_annotations()      # 상한 때문에 모아 둔 주석 — 실패로 끝나도 낸다


if __name__ == "__main__":
    main()
