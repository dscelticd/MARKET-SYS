"""
KIS 서버가 응답하지 않는 날에도 메일이 나가야 한다 — 2026-12-30 점검

배경: 2026-12-25·12-30 아침, KIS가 응답하지 않아 호출마다 10초씩 기다리다 GitHub 작업 제한 시간
(15분)에 걸렸다. 제한 시간을 넘긴 작업은 '실패'가 아니라 '취소'로 끝나서 오류 알림도 없었다.

지켜야 할 것
  1) 응답 없이 기다린 시간의 합계가 한도를 넘으면 그 실행에서는 KIS를 더 부르지 않는다
  2) 간헐적인 시간 초과(한 종목이 4번 모두 실패)로는 멈추지 않는다
  3) KIS로 나가는 요청은 모두 이 한도를 거친다
  4) 작업 제한 시간에는 여유가 있고, 취소된 실행도 알린다 — 텔레그램이 받아들이는 형식으로
네트워크는 쓰지 않고, 시간도 실제로 기다리지 않는다.
"""
from __future__ import annotations

import re
import textwrap
import time as real_time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

import app.collectors.kis_collector as kc
from app.utils.telegram_notifier import TelegramNotifier

_ROOT = Path(__file__).resolve().parents[1]


class _Clock:
    """실제로 기다리지 않는 시계 — 호출에 걸린 시간과 재시도 대기만 이 시계를 움직인다."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, sec):
        self.now += sec

    time = staticmethod(real_time.time)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(kc, "time", c)
    monkeypatch.setattr(kc, "_wait", {"sec": 0.0, "calls": 0, "last": 0.0})
    return c


@pytest.fixture
def kis(clock, monkeypatch, tmp_path):
    monkeypatch.setenv("KIS_APP_KEY", "k")
    monkeypatch.setenv("KIS_APP_SECRET", "s")
    monkeypatch.setattr(kc, "_TOKEN_CACHE_FILE", tmp_path / "kis_token.json")
    k = kc.KISCollector()
    k._write_cached_token("t", 86400)
    return k


def _server(clock, seconds, answer=None):
    """seconds 초가 걸려 answer(없으면 시간 초과)를 돌려주는 서버. calls에 부른 시각이 남는다."""
    calls = []

    def call(*args, **kwargs):
        assert kwargs["timeout"] == kc._TIMEOUT
        calls.append(clock.now)
        clock.now += seconds(len(calls)) if callable(seconds) else seconds
        result = answer(len(calls)) if callable(answer) else answer
        if result is None:
            raise requests.exceptions.ReadTimeout("read timed out")
        return result

    call.calls = calls
    return call


def _rows():
    resp = MagicMock()
    resp.json.return_value = {"rt_cd": "0", "output": [
        {"stck_bsop_date": d, "stck_oprc": "100", "stck_hgpr": "101", "stck_lwpr": "99",
         "stck_clpr": "100", "acml_vol": "1000"} for d in ("20261229", "20261228", "20261224")]}
    return resp


def _error():
    resp = MagicMock()
    resp.json.return_value = {"rt_cd": "1", "msg1": "초당 거래건수를 초과하였습니다"}
    return resp


def _one_run(k) -> int:
    """아침 실행이 KIS를 부르는 만큼 부른다 — 일봉 15종목 · 수급 9 · 지수 2. 반환: 실패한 조회 수."""
    jobs = ([lambda i=i: k.fetch_daily_bars(f"{i:06d}", "2026-12-29") for i in range(15)]
            + [lambda i=i: k.fetch_investor_flow(f"{i:06d}") for i in range(9)]
            + [lambda n=n: k.fetch_market_index(n) for n in ("KOSPI", "KOSDAQ")])
    failed = 0
    for job in jobs:
        try:
            job()
        except Exception:
            failed += 1
    return failed


# ── 1) 응답하지 않는 서버 ────────────────────────────────────────────────────

def test_without_a_budget_the_same_outage_eats_the_old_job_limit(kis, clock, monkeypatch):
    """한도가 없으면 그날처럼 13분 가까이 기다린다 — 아래 시험이 같은 상황을 본다는 확인."""
    server = _server(clock, 10.0)
    monkeypatch.setattr(kc.requests, "get", server)
    monkeypatch.setattr(kc, "_WAIT_BUDGET_SEC", float("inf"))
    start = clock.now
    assert _one_run(kis) == 26
    assert len(server.calls) == 71 and 12.5 * 60 < clock.now - start < 13.5 * 60


def test_a_dead_server_costs_about_a_minute_and_every_lookup_still_fails_over(kis, clock, monkeypatch, caplog):
    server = _server(clock, 10.0)
    monkeypatch.setattr(kc.requests, "get", server)
    start = clock.now
    with caplog.at_level("WARNING"):
        assert _one_run(kis) == 26                        # 모두 예외 → 부르는 쪽이 다음 출처로 넘어간다
    assert len(server.calls) == 5 and clock.now - start < 60
    assert "5번에 50초" in kc.wait_stop_note()
    assert caplog.text.count("KIS_STOPPED") == 1
    with pytest.raises(kc.KISUnavailable):                # 이어지는 재시도도 바로 끝난다
        kis.fetch_us_daily_bars("NVDA")
    assert len(server.calls) == 5


def test_the_token_request_counts_too(kis, clock, monkeypatch):
    kc._TOKEN_CACHE_FILE.unlink()
    server = _server(clock, 10.0)
    monkeypatch.setattr(kc.requests, "post", server)
    assert _one_run(kis) == 26 and len(server.calls) == 5


# ── 2) 멈추면 안 되는 경우 ───────────────────────────────────────────────────

def test_one_stock_timing_out_four_times_does_not_stop_the_rest(kis, clock, monkeypatch):
    server = _server(clock, lambda n: 10.0 if n <= 4 else 0.1, lambda n: None if n <= 4 else _rows())
    monkeypatch.setattr(kc.requests, "get", server)
    with pytest.raises(requests.exceptions.ReadTimeout):
        kis.fetch_daily_bars("005930", "2026-12-29")
    assert [b["date"] for b in kis.fetch_daily_bars("000660", "2026-12-29")] == ["2026-12-24", "2026-12-28"]
    assert kc.wait_stop_note() is None


def test_quick_answers_and_quick_errors_never_stop_it(kis, clock, monkeypatch):
    server = _server(clock, 0.3, lambda n: _error() if n % 2 else _rows())
    monkeypatch.setattr(kc.requests, "get", server)
    for _ in range(10):
        _one_run(kis)
    assert len(server.calls) > 200 and kc.wait_stop_note() is None


def test_a_server_that_answers_but_crawls_is_also_dropped(kis, clock, monkeypatch):
    """모두 성공해도 한 번에 9초씩이면 실행 전체로는 4분이다 — 같은 한도로 묶는다."""
    server = _server(clock, 9.0, lambda n: _rows())
    monkeypatch.setattr(kc.requests, "get", server)
    _one_run(kis)
    assert len(server.calls) == 5 and kc.wait_stop_note()


def test_a_long_running_process_tries_again_later(kis, clock, monkeypatch):
    """대시보드처럼 오래 떠 있는 프로세스는 한 번의 장애로 계속 KIS를 끊지 않는다."""
    monkeypatch.setattr(kc.requests, "get", _server(clock, 10.0))
    _one_run(kis)
    clock.now += 30 * 60
    monkeypatch.setattr(kc.requests, "get", _server(clock, 0.1, lambda n: _rows()))
    assert kis.fetch_daily_bars("005930", "2026-12-29") and kc.wait_stop_note() is None


# ── 3) 빠져나가는 요청이 없다 ────────────────────────────────────────────────

def test_every_kis_request_goes_through_the_budget():
    src = (_ROOT / "app" / "collectors" / "kis_collector.py").read_text(encoding="utf-8")
    assert not re.findall(r"requests\.(?:get|post|request|Session)\(", src)
    assert src.count("_http(\n") == 5


# ── 4) 작업 제한 시간·취소 알림 ──────────────────────────────────────────────

def _workflow() -> str:
    return (_ROOT / ".github" / "workflows" / "market-flow.yml").read_text(encoding="utf-8")


def _alert_step() -> str:
    return _workflow().split("- name: 오류 알림", 1)[1].split("- name:", 1)[0]


def _markdown_v2_problems(text: str) -> list[str]:
    """텔레그램 MarkdownV2 규칙(core.telegram.org/bots/api#markdownv2-style): `코드` 밖의 예약 문자는
    앞에 \\가 있어야 한다. 하나라도 어기면 메시지 전체가 400으로 거부된다."""
    out, open_marks, i = [], [], 0
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if open_marks and open_marks[-1] == "`":
            if c == "`":
                open_marks.pop()
        elif c in "*_`":
            open_marks.pop() if open_marks and open_marks[-1] == c else open_marks.append(c)
        elif c in "[]()~>#+-=|{}.!":
            out.append(f"{c!r} — {text[max(0, i - 10):i + 5]!r}")
        i += 1
    return out + [f"닫히지 않은 {m}" for m in open_marks]


def test_the_job_limit_leaves_room_for_a_slow_morning():
    assert int(re.search(r"timeout-minutes: (\d+)", _workflow()).group(1)) >= 25


@pytest.mark.parametrize("status,word", [("cancelled", "취소"), ("failure", "실패")])
def test_failed_and_cancelled_runs_send_an_alert_telegram_accepts(monkeypatch, status, word):
    """제한 시간을 넘긴 작업은 '취소'로 끝난다. 워크플로에 적힌 스크립트를 그대로 돌려 본다."""
    step = _alert_step()
    assert "if: failure() || cancelled()" in step and "${{ job.status }}" in step
    script = textwrap.dedent(step.split("<<'PYEOF'\n", 1)[1].split("PYEOF", 1)[0])
    sent = []
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: True)
    monkeypatch.setattr(TelegramNotifier, "_send", lambda self, text: sent.append(text) or True)
    for key, value in {"JOB_STATUS": status, "GITHUB_RUN_NUMBER": "241", "REPORT_TYPE": "morning",
                       "TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": "x"}.items():
        monkeypatch.setenv(key, value)
    exec(compile(script, "market-flow.yml", "exec"), {})
    assert len(sent) == 1 and word in sent[0] and "241" in sent[0]
    assert _markdown_v2_problems(sent[0]) == []
