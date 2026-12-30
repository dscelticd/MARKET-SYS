"""
텔레그램 알림의 형식 — 실제로 보내지 않고, 텔레그램이 받아들일 문구인지 확인한다

배경: 알림은 MarkdownV2로 보낸다. 예약 문자 하나만 이스케이프가 빠져도 텔레그램은 메시지 전체를
      400으로 거부하고, 그 사실은 로그에만 남는다. 2026-12-30 점검에서 9종 중 6종이 날짜의 '-'
      때문에 한 번도 전달될 수 없는 상태였다(등급 변화·품질 경고·치명적 오류·수집 실패율·금지 표현·
      실행 오류). 새 알림을 더하면 여기에도 넣어야 한다 — 빠뜨리면 첫 시험이 실패한다.
"""
from __future__ import annotations

import inspect
import re
from datetime import datetime

import pytest

from app.utils import telegram_notifier as tn

_CHANGES = [
    {"name": "S&P500 ETF (SPY)", "direction": "상승", "prev_grade": "보통", "curr_grade": "추천", "score_delta": 7.4},
    {"name": "BRK.B", "direction": "하락", "prev_grade": "안전", "curr_grade": "위험", "score_delta": -12.0},
    {"name": "한미반도체_우", "direction": "신규", "prev_grade": None, "curr_grade": "주의", "score_delta": 0.0},
]

# 알림 이름 → (인자, 읽는 사람이 봐야 할 내용)
CASES = {
    "notify_grade_changes": ((_CHANGES, 82.0), [
        "신뢰도: 82점", "보통 → *추천*  (+7점)", "안전 → *위험*  (-12점)", "S&P500 ETF (SPY)", "[주의]"]),
    "notify_quality_drop": ((40.0, 80.0), ["40점 하락 (80 → 40점)", "50점 미만"]),
    "notify_critical_data_error": ((["KOSPI -3.1%인데 대형주 +2.0% (KODEX200 포함)"],),
                                   ["KOSPI -3.1%인데 대형주 +2.0%"]),
    "notify_scraper_failure": (("네이버 증권(투자자별 순매매)", 8, 9), ["8/9종목", "(89%)"]),
    "notify_forbidden_expression": (("무조건 매수, 100% 확실한 수익!", 2), ["2건", "100% 확실한 수익!"]),
    "notify_data_gaps": (("2026-12-30 KR 9/9 (yfinance 9) · 지수 3/5", ["LG전자"], ["SNDK"]),
                         ["LG전자", "SNDK"]),
    "notify_calendar_gap": (("KR 2028년 휴장일 미등록 — config/market_holidays.json",),
                            ["config/market_holidays.json"]),
    "notify_missed_reports": (([("morning", "2026-12-30"), ("evening", "2026-12-29")],),
                              ["2026-12-30 아침 브리핑", "2026-12-29 저녁 결산"]),
    "notify_error": (("ReadTimeout: read timed out (10.0s) — https://example.com/a?b=1#c {x|y}",),
                     ["ReadTimeout: read timed out"]),
}
# 다른 내용과 함께 현재 시각을 적는 알림 — 이스케이프가 빠졌던 자리다
_WITH_TIME = {"notify_grade_changes", "notify_quality_drop", "notify_critical_data_error",
              "notify_scraper_failure", "notify_forbidden_expression", "notify_missed_reports", "notify_error"}


@pytest.fixture
def notifier(monkeypatch):
    monkeypatch.setattr(tn, "now_kst", lambda: datetime(2026, 12, 30, 7, 10))
    n = tn.TelegramNotifier()
    n.token = n.chat_id = "x"
    n.sent = []
    monkeypatch.setattr(n, "_send", lambda text: n.sent.append(text) or True)
    return n


def test_every_alert_is_covered():
    assert set(CASES) == {name for name in dir(tn.TelegramNotifier) if name.startswith("notify_")}


@pytest.mark.parametrize("report_type", ["morning", "evening"])
@pytest.mark.parametrize("name", sorted(CASES))
def test_alert_is_accepted_and_readable(notifier, markdown_v2_problems, name, report_type):
    args, expected = CASES[name]
    method = getattr(notifier, name)
    takes_type = "report_type" in inspect.signature(method).parameters
    method(*args, **({"report_type": report_type} if takes_type else {}))
    text, = notifier.sent
    assert markdown_v2_problems(text) == []
    shown = re.sub(r"\\(.)", r"\1", text)          # 받는 사람에게는 이스케이프가 보이지 않는다
    for part in expected + (["2026-12-30 07:10"] if name in _WITH_TIME else []):
        assert part in shown


@pytest.mark.parametrize("text", [
    "일시: 2026-12-30", "신뢰도 80점 | 정상", "(7점)", "\\(+7점\\)", "끝났습니다.", "*닫히지 않은 굵게"])
def test_the_checker_itself_catches_what_telegram_rejects(markdown_v2_problems, text):
    assert markdown_v2_problems(text)


def test_the_checker_accepts_escaped_text_and_code(markdown_v2_problems):
    assert markdown_v2_problems("*굵게* _기울임\\._ 2026\\-12\\-30 `코드 안은 a-b.c 그대로`") == []
