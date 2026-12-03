"""
예비 실행 발송 시각·끝나지 않은 세션 — 2026-12-03

실측: GitHub 예약(예비 실행)이 19~22시간 밀려 도착해 실행 시각의 '오늘' 회차를 정시보다 먼저 보냈다.
  - 12/2 18:23 — 12/1 저녁 예약이 12/2 저녁 결산을 18:28에 발송(시간외 거래량 확정 전)
  - 12/3 02:24 — 12/2 아침 예약이 12/3 아침 브리핑을 02:31에 발송. 아침 기준선(오늘 09:00)이 실행
    시각보다 미래라 진행 중이던 미국 12/2 장을 '끝난 세션'으로 잡아, 장중 가격 11종목이 종가로
    발송·기록되고 참고 가격대 기록이 장중 일봉으로 평가됐다. 정시 실행은 '이미 발송됨'으로 멈췄다.
지켜야 할 것
  1) 대상 세션은 '지금' 끝나 있어야 한다(아침 기준선이 미래여도)
  2) 예비 실행은 정시가 지난 가장 최근 회차만, 발송 가능 시간 안에서만 보낸다
  3) 끝나지 않은 세션의 값은 가격대 평가·발행과 이력에 '종가'로 남지 않는다
  4) 이번에 장중 값으로 한 평가는 한 번만 되돌린다
"""
from __future__ import annotations

import sys
from datetime import date, datetime
from unittest.mock import patch

import pytest

from app.utils import delivery_log as dl
from app.utils.market_calendar import resolve_target_session


# ── 1) 대상 세션 ──────────────────────────────────────────────────────────────

def test_an_early_morning_run_never_targets_a_session_still_in_progress():
    t = resolve_target_session("morning", datetime(2026, 12, 3, 2, 24))      # 미국 12/2 장중(현지 12:24)
    assert t["us_date"] == "2026-12-01" and t["kr_date"] == "2026-12-02"
    assert t["report_date"] == "2026-12-03"


def test_on_time_and_late_morning_runs_are_unchanged():
    on_time = resolve_target_session("morning", datetime(2026, 12, 3, 7, 10))
    late = resolve_target_session("morning", datetime(2026, 12, 3, 11, 30))   # 한국장 진행 중
    for t in (on_time, late):
        assert t["us_date"] == "2026-12-02" and t["kr_date"] == "2026-12-02"


# ── 2) 예비 실행 ──────────────────────────────────────────────────────────────

def _late(rt, *dt):
    from app.main import fallback_too_late
    return fallback_too_late(rt, datetime(*dt))


def test_the_two_runs_that_went_out_early_would_now_stay_quiet():
    msg = _late("evening", 2026, 12, 2, 18, 23)
    assert msg and "12-01 20:40" in msg                     # 맡을 회차는 12/1 저녁 — 이미 지났다
    assert _late("morning", 2026, 12, 3, 2, 24)              # 12/2 아침 회차의 발송 가능 시간이 지났다


def test_a_fallback_inside_the_window_still_rescues_a_missed_slot():
    assert _late("morning", 2026, 12, 3, 8, 30) is None
    assert _late("evening", 2026, 12, 3, 21, 10) is None


def test_weekend_slots_follow_the_cron_days():
    assert dl.fallback_slot("morning", datetime(2026, 12, 6, 8, 0))[0] == date(2026, 12, 5)   # 일요일 아침 없음
    assert dl.fallback_slot("evening", datetime(2026, 12, 5, 21, 0))[0] == date(2026, 12, 4)  # 토요일 저녁 없음
    assert _late("morning", 2026, 12, 7, 2, 0)                                                  # 월 새벽 → 토 아침, 지남


def test_a_late_fallback_stops_before_collecting_anything():
    import app.main as m
    with patch.object(m, "now_kst", return_value=datetime(2026, 12, 3, 2, 24)), \
            patch.object(m, "resolve_target_session", side_effect=AssertionError("수집까지 가면 안 된다")), \
            patch.object(m, "_setup_logging"):
        m.run_pipeline("morning", send_email=True, fallback=True)


def test_scheduled_github_runs_are_treated_as_fallbacks(monkeypatch):
    import app.main as m
    seen = {}
    monkeypatch.setattr(m, "run_pipeline", lambda **kw: seen.update(kw))
    monkeypatch.setattr(m, "_setup_logging", lambda: None)
    monkeypatch.setattr(m, "_force_utf8_console", lambda: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--report", "morning", "--send-email"])
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    m.main()
    assert seen["fallback"] is True
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")     # 외부 스케줄러의 정시 실행
    m.main()
    assert seen["fallback"] is False


# ── 3) 끝나지 않은 세션의 값 ──────────────────────────────────────────────────

_OHLC = {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5}


def test_trade_levels_are_not_evaluated_or_issued_from_an_unfinished_session(tmp_path):
    from app.engine.trade_level_tracker import TradeLevelTracker
    t = TradeLevelTracker(tmp_path / "lv.json")
    t.records = [{"stock_id": "US_NVDA", "kind": "exit", "issued_on": "2026-11-20", "status": "pending",
                  "age": 3, "price_at_signal": 150.0, "last_eval": "2026-12-01"}]
    pdata = {"US_NVDA": {"data_date": "2026-12-02", "day_ohlc": _OHLC}}
    assert t.update(pdata, now=datetime(2026, 12, 3, 2, 24)) == 0            # 미국 12/2 장중
    assert t.records[0]["last_eval"] == "2026-12-01"
    assert t.update(pdata, now=datetime(2026, 12, 3, 7, 10)) == 1            # 마감 뒤
    lv = {"US_NVDA": {"kind": "exit", "data_date": "2026-12-02", "signals": ["x"], "signal_keys": ["ma20"],
                      "new_signal_keys": ["ma20"], "price": 151.6, "name": "NVIDIA"}}
    assert t.issue(lv, now=datetime(2026, 12, 3, 2, 24)) == 0
    assert t.issue(lv, now=datetime(2026, 12, 3, 7, 10)) == 1


def test_the_intraday_evaluations_of_dec_2_are_undone_once(tmp_path):
    from app.engine.trade_level_tracker import TradeLevelTracker, undo_unfinished_session_evals
    t = TradeLevelTracker(tmp_path / "lv.json")
    t.records = [
        {"stock_id": "US_CIEN", "kind": "entry", "issued_on": "2026-11-12", "status": "active",
         "filled_on": "2026-11-20", "fill_price": 250.0, "stop": 90.0, "target1": 400.0,
         "age": 14, "last_eval": "2026-12-02"},
        {"stock_id": "US_VOO", "kind": "exit", "issued_on": "2026-11-17", "status": "exit_miss",
         "resolved_on": "2026-12-02", "change_pct": 0.3, "age": 10, "last_eval": "2026-12-02"},
        {"stock_id": "US_SCHD", "kind": "exit", "issued_on": "2026-12-01", "status": "pending",
         "age": 1, "last_eval": "2026-12-02"},
        {"stock_id": "US_QTUM", "kind": "entry", "issued_on": "2026-11-27", "status": "active",
         "filled_on": "2026-12-02", "fill_price": 120.0, "age": 3, "last_eval": "2026-12-02"},
        {"stock_id": "US_QQQ", "kind": "exit", "issued_on": "2026-12-02", "status": "pending", "age": 0},
        {"stock_id": "KR_005930", "kind": "exit", "issued_on": "2026-11-20", "status": "pending",
         "age": 8, "last_eval": "2026-12-02"},                          # 한국 12/2는 끝난 세션 — 그대로
    ]
    assert undo_unfinished_session_evals(t) == 5
    by = {(r["stock_id"], r["issued_on"]): r for r in t.records}
    assert ("US_QQQ", "2026-12-02") not in by                            # 장중 값으로 낸 기록은 지운다
    cien = by[("US_CIEN", "2026-11-12")]
    assert (cien["status"], cien["last_eval"], cien["age"]) == ("active", "2026-12-01", 13)
    voo = by[("US_VOO", "2026-11-17")]
    assert voo["status"] == "pending" and "resolved_on" not in voo and "change_pct" not in voo
    assert "last_eval" not in by[("US_SCHD", "2026-12-01")]               # 12/2 전에는 평가된 적 없다
    qtum = by[("US_QTUM", "2026-11-27")]
    assert qtum["status"] == "pending" and "filled_on" not in qtum and "fill_price" not in qtum
    assert by[("KR_005930", "2026-11-20")]["last_eval"] == "2026-12-02"
    # 다음 실행이 12/2 하루 전체 일봉으로 다시 평가한 뒤 — 복구가 또 돌면 정상 평가를 되돌린다
    t.update({"US_CIEN": {"data_date": "2026-12-02", "day_ohlc": _OHLC}}, now=datetime(2026, 12, 3, 20, 30))
    assert by[("US_CIEN", "2026-11-12")]["last_eval"] == "2026-12-02"
    assert undo_unfinished_session_evals(t) == 0                          # 한 번만
    assert by[("US_CIEN", "2026-11-12")]["last_eval"] == "2026-12-02"
    t.save()
    assert TradeLevelTracker(tmp_path / "lv.json").repairs == t.repairs   # 다음 실행에도 '이미 함'


def test_history_does_not_keep_an_unfinished_session_price_as_a_close():
    from app.engine.history_tracker import HistoryTracker
    t = HistoryTracker.__new__(HistoryTracker)
    t._data = {"2026-12-02_morning": {
        "generated_at": "2026-12-03T02:26:00", "kr_date": "2026-12-02", "us_date": "2026-12-02",
        "price_dates": {"US_CIEN": "2026-12-02", "KR_005930": "2026-12-02"}}}
    with patch.object(HistoryTracker, "_persist") as persist:
        t._repair_unfinished_session_prices()
    e = t._data["2026-12-02_morning"]
    assert e["price_dates"] == {"US_CIEN": None, "KR_005930": "2026-12-02"}
    assert e["unfinished_prices"] == {"US_CIEN": "2026-12-02"} and persist.called


def test_volume_counts_as_final_only_after_twenty_hundred():
    from app.collectors import price_collector as pc
    with patch.object(pc, "now_kst", return_value=datetime(2026, 12, 2, 18, 23)):
        assert pc._kr_after_hours_done("2026-12-02") is False         # 실측: 이 시각 거래량은 확정 전
    with patch.object(pc, "now_kst", return_value=datetime(2026, 12, 2, 20, 30)):
        assert pc._kr_after_hours_done("2026-12-02") is True
