"""
전망 채점(app/engine/outlook_tracker.py) — 2026-12-03, 로드맵 4단계 '실시간 채점'

지켜야 할 것
  1) 표에 숫자로 나간 것만, 같은 종목·같은 발행일은 한 번 기록한다(값은 표와 같다)
  2) 범위는 발행일 봉에서 h번째 봉의 종가로 채점한다 — 과거 재구성과 같은 정의, 분할이 끼어도 맞다
  3) 빈 날·휴장일 봉이 있으면 기다리고, 오래 그대로면 무효. 미등록 연도는 봉 개수로만 센다
  4) 끝나지 않은 세션의 봉은 쓰지 않는다. 발행 가격과 일봉이 다르면 무효
  5) 손절선: 보유는 다음 봉부터 20봉, 관찰은 구간 한가운데에 닿은 날부터 20봉. 닿지 않으면 '진입 없음'
  6) 성적표는 시작한 달의 다음 달 첫 아침부터 한 달에 한 번, 나간 뒤에만 표시 — 기록은 한 번만 센다
  7) 공개 백업에 개인 값(평균 단가 등)을 남기지 않는다
네트워크는 쓰지 않는다.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta

import pytest

from app.engine import outlook_tracker as ot
from app.engine.outlook import Z80, price_range, touch_probability
from app.engine.outlook_tracker import OutlookTracker, span_problem
from app.utils.market_calendar import is_trading_day

LATE = datetime(2027, 3, 2, 12, 0)          # 모든 세션이 끝난 뒤


def _days(market: str, start: str, n: int) -> list[str]:
    out, cur = [], date.fromisoformat(start)
    while len(out) < n:
        if is_trading_day(cur, market):
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _bars(dates, closes, lows=None):
    return {"dates": list(dates), "close": [float(c) for c in closes],
            "low": list(lows) if lows is not None else [float(c) * 0.995 for c in closes]}


def _row(sid="KR_005930", d="2026-11-02", price=100.0, sigma=0.02, status="ok"):
    return {"stock_id": sid, "name": sid, "price": price, "currency": "KRW", "is_etf": False,
            "data_date": d, "sigma": sigma, "status": status,
            "ranges": {h: price_range(price, sigma, h) for h in (5, 20)} if status == "ok" else {}}


@pytest.fixture
def tr(tmp_path):
    return OutlookTracker(path=tmp_path / "outlook_log.json")


# ── 1) 기록 ──────────────────────────────────────────────────────────────────

def test_ranges_are_recorded_once_per_stock_and_issue_day_with_the_table_values(tr):
    rows = [_row(), _row("US_NVDA", "2026-11-02", 180.0, 0.03), _row("KR_000660", status="stale"),
            _row("US_SNDK", status="withheld"),
            {**_row("KR_066570"), "status": "stale"}]            # 표에 '지연'으로 나간 줄은 값이 있어도 빼야 한다
    assert tr.issue_ranges(rows, "2026-11-03", now=LATE) == 4          # 2종목 × 5·20거래일
    assert tr.issue_ranges(rows, "2026-11-04", now=LATE) == 0          # 같은 발행일(토·월 아침)
    r5 = next(r for r in tr.records if r["stock_id"] == "US_NVDA" and r["h"] == 5)
    lo, hi = price_range(180.0, 0.03, 5)
    assert (r5["lo"], r5["hi"]) == (round(lo, 4), round(hi, 4)) and r5["status"] == "open"
    assert tr.started_on == "2026-11-03"


def test_a_range_built_on_an_unfinished_session_is_not_recorded(tr):
    # 미국 11/2 장은 KST 11/3 06:00에 끝난다 — 그 전의 값은 장중 값이다
    assert tr.issue_ranges([_row("US_NVDA", "2026-11-02")], "2026-11-03",
                           now=datetime(2026, 11, 3, 2, 30)) == 0
    assert tr.started_on is None


def _levels():
    entry = {"kind": "entry", "available": True, "name": "Ciena", "price": 150.0, "data_date": "2026-11-02",
             "entry_low": 140.0, "entry_high": 144.0, "stop": 135.0, "sigma": 0.03, "targets": [170.0]}
    exit_ = {"kind": "exit", "name": "NVIDIA", "price": 180.0, "data_date": "2026-11-02",
             "trailing_stop": 165.0, "sigma": 0.03, "avg_cost": 120.0, "pnl_pct": 50.0,
             "trail_vs_cost_pct": 37.5}
    below = {"kind": "exit", "name": "삼성전자", "price": 95.0, "data_date": "2026-11-02",
             "trailing_stop": 97.0, "sigma": 0.02}
    no_sigma = {"kind": "exit", "name": "VST", "price": 150.0, "data_date": "2026-11-02",
                "trailing_stop": 140.0, "sigma": None}
    closed = {"kind": "entry", "available": False, "name": "SNDK", "price": 90.0, "data_date": "2026-11-02",
              "sigma": 0.05}
    return {"US_CIEN": entry, "US_NVDA": exit_, "KR_005930": below, "US_VST": no_sigma, "US_SNDK": closed}


def test_stop_touch_odds_are_recorded_like_the_table_and_without_private_values(tr):
    assert tr.issue_touches(_levels(), "2026-11-03", now=LATE) == 2      # '이미 아래'·'—'·구간 없음은 빼고
    assert tr.issue_touches(_levels(), "2026-11-03", now=LATE) == 0
    e = next(r for r in tr.records if r["row"] == "entry")
    x = next(r for r in tr.records if r["row"] == "exit")
    assert e["start"] == 142.0 and e["level"] == 135.0
    assert e["prob"] == round(touch_probability(142.0, 135.0, 0.03, 20), 4)
    assert x["start"] == 180.0 and x["prob"] == round(touch_probability(180.0, 165.0, 0.03, 20), 4)
    text = json.dumps(tr.records)
    assert "avg_cost" not in text and "pnl" not in text and "trail_vs_cost" not in text


# ── 2) 범위 채점 ─────────────────────────────────────────────────────────────

def _issued(tr, d="2026-11-02", price=100.0, sigma=0.02, sid="KR_005930"):
    tr.issue_ranges([_row(sid, d, price, sigma)], "2026-11-03", now=LATE)
    return {r["h"]: r for r in tr.records if r["kind"] == "range"}


@pytest.mark.parametrize("c5,status", [(103.0, "hit"), (110.0, "above"), (90.0, "below")])
def test_the_close_h_bars_after_issue_decides_the_range(tr, c5, status):
    recs = _issued(tr)
    dates = _days("KR", "2026-10-30", 10)                 # 10/30, 11/2(발행), 11/3 …
    i0 = dates.index("2026-11-02")
    closes = [100.0] * len(dates)
    closes[i0 + 5] = c5
    done = tr.score({"KR_005930": _bars(dates, closes)}, now=LATE)
    r = recs[5]
    assert r["status"] == status and r["resolved_on"] == dates[i0 + 5]
    assert r["move"] == round(math.log(c5 / 100.0), 5) and r["width"] == round(Z80 * 0.02 * math.sqrt(5), 5)
    assert recs[20]["status"] == "open"                   # 20봉은 아직
    assert done["range"] == 1 and done["hit"] == int(status == "hit")


def test_the_same_definition_as_the_reconstruction_tool(tr):
    """reconstruct.evaluate_ranges: |ln(c[i+h]/c[i])| <= z·σ√h — 경계값도 같은 쪽으로 판정한다."""
    tr.issue_ranges([_row(sigma=0.02)], "2026-11-03", now=LATE)
    dates = _days("KR", "2026-11-02", 8)
    w = Z80 * 0.02 * math.sqrt(5)
    closes = [100.0] * 8
    closes[5] = 100.0 * math.exp(w * 0.999999)
    tr.score({"KR_005930": _bars(dates, closes)}, now=LATE)
    assert next(r for r in tr.records if r["h"] == 5)["status"] == "hit"


def test_not_enough_bars_waits_and_a_later_run_finishes_the_job(tr):
    recs = _issued(tr)
    dates = _days("KR", "2026-11-02", 25)
    closes = [100.0 + i * 0.1 for i in range(25)]
    tr.score({"KR_005930": _bars(dates[:4], closes[:4])}, now=LATE)
    assert recs[5]["status"] == "open"
    tr.score({"KR_005930": _bars(dates[:21], closes[:21])}, now=LATE)
    assert recs[5]["status"] == "hit" and recs[5]["resolved_on"] == dates[5]
    assert recs[20]["status"] == "hit" and recs[20]["resolved_on"] == dates[20]


def test_a_missing_trading_day_waits_then_counts_correctly_once_filled(tr):
    recs = _issued(tr)
    dates = _days("KR", "2026-11-02", 15)
    holey = [d for d in dates[:10] if d != dates[3]]        # 11/5 봉이 빠졌다
    closes = [100.0] * len(holey)
    closes[5] = 130.0                                       # 빈 날 때문에 6번째 거래일인 봉
    tr.score({"KR_005930": _bars(holey, closes)}, now=LATE)
    assert recs[5]["status"] == "open" and "빈 날 11-05" in recs[5]["waiting"]
    full = [100.0] * len(dates)                             # 다음 실행에 빈 날이 채워졌다
    tr.score({"KR_005930": _bars(dates, full)}, now=LATE)
    assert recs[5]["status"] == "hit" and recs[5]["resolved_on"] == dates[5]
    assert "waiting" not in recs[5]


def test_a_gap_that_never_fills_turns_the_record_void_after_the_grace_bars(tr):
    recs = _issued(tr)
    dates = _days("KR", "2026-11-02", 13)
    holey = [d for d in dates if d != dates[2]]
    tr.score({"KR_005930": _bars(holey, [100.0] * len(holey))}, now=LATE)
    assert recs[5]["status"] == "void" and "빈 날" in recs[5]["reason"]


def test_a_bar_on_a_registered_holiday_is_a_data_problem():
    assert span_problem(["2026-12-24", "2026-12-25", "2026-12-28"], "2026-12-23", "2026-12-28",
                        "KR") == "휴장일 봉 12-25"
    assert span_problem(["2026-12-24", "2026-12-28"], "2026-12-23", "2026-12-28", "KR") is None


@pytest.mark.parametrize("covered", [[2026], [2026, 2027]])
def test_the_turn_of_the_year_counts_the_same_registered_or_not(tr, monkeypatch, covered):
    """1/1(휴장)에 봉이 없어도 빈 날로 보지 않는다 — 한국 2027년이 미등록이던 때도, 등록한 뒤에도."""
    import app.utils.market_calendar as mc
    cal = json.loads(mc._HOLIDAYS_PATH.read_text(encoding="utf-8"))
    cal["covered_years"]["KR"] = covered
    cal["markets"]["KR"] = {d: n for d, n in cal["markets"]["KR"].items() if int(d[:4]) in covered}
    monkeypatch.setattr(mc, "_holidays_cache", cal)
    tr.issue_ranges([_row(d="2026-12-28")], "2026-12-29", now=LATE)
    r5 = next(r for r in tr.records if r["h"] == 5)
    dates = ["2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30",       # 12/31 휴장(등록)
             "2027-01-04", "2027-01-05", "2027-01-06"]                     # 1/1 휴장
    tr.score({"KR_005930": _bars(dates, [100.0] * 7)}, now=LATE)
    assert r5["status"] == "hit" and r5["resolved_on"] == "2027-01-06"


def test_unfinished_sessions_are_never_used(tr):
    recs = _issued(tr, sid="US_NVDA")
    dates = _days("US", "2026-11-02", 7)                    # 11/2(발행) … 11/9(5번째)
    now = datetime(2026, 11, 10, 2, 0)                      # 미국 11/9 장이 진행 중(KST 11/10 06:00 마감)
    closes = [100.0] * 7
    closes[5] = 101.0
    tr.score({"US_NVDA": _bars(dates, closes)}, now=now)
    assert recs[5]["status"] == "open"
    tr.score({"US_NVDA": _bars(dates, closes)}, now=datetime(2026, 11, 10, 7, 10))
    assert recs[5]["status"] == "hit" and recs[5]["resolved_on"] == "2026-11-09"


def test_a_split_between_issue_and_outcome_keeps_the_units_right(tr):
    """SanDisk 8:1처럼 — 일봉은 받을 때마다 분할 후 단위로 오고, 기록한 가격은 분할 전 단위다."""
    recs = _issued(tr, sid="US_SNDK", price=800.0, sigma=0.04)
    dates = _days("US", "2026-11-02", 8)
    closes = [100.0, 99.0, 98.0, 97.0, 96.0, 104.0, 103.0, 102.0]      # 분할 후 단위(800/8 = 100)

    def factor(sid, a, b):
        return 8.0 if a < "2026-11-04" <= b else 1.0

    tr.score({"US_SNDK": _bars(dates, closes)}, factor=factor, now=LATE)
    assert recs[5]["status"] == "hit" and recs[5]["move"] == round(math.log(1.04), 5)


def test_an_unknown_split_or_bad_data_is_void_rather_than_scored(tr):
    recs = _issued(tr, sid="US_SNDK", price=800.0, sigma=0.04)
    dates = _days("US", "2026-11-02", 8)
    tr.score({"US_SNDK": _bars(dates, [100.0] * 8)}, now=LATE)          # 분할 기록 없이 1/8 가격
    assert recs[5]["status"] == "void" and "발행 가격" in recs[5]["reason"]


def test_an_issue_day_older_than_the_bar_window_is_void(tr):
    recs = _issued(tr)
    dates = _days("KR", "2026-11-10", 10)
    tr.score({"KR_005930": _bars(dates, [100.0] * 10)}, now=LATE)
    assert recs[5]["status"] == "void" and recs[5]["reason"] == "발행일 봉이 일봉 창 밖"


# ── 5) 손절선 ────────────────────────────────────────────────────────────────

def _touch(tr, row="exit", price=100.0, start=None, level=90.0, sigma=0.02, d="2026-11-02"):
    lv = {"kind": row, "name": "x", "price": price, "data_date": d, "sigma": sigma}
    if row == "exit":
        lv["trailing_stop"] = level
    else:
        mid = start if start is not None else 95.0
        lv.update(available=True, entry_low=mid - 1, entry_high=mid + 1, stop=level)
    tr.issue_touches({"KR_005930": lv}, "2026-11-03", now=LATE)
    return next(r for r in tr.records if r["kind"] == "touch")


def test_exit_stop_touched_inside_twenty_bars_resolves_that_day(tr):
    r = _touch(tr)
    dates = _days("KR", "2026-11-02", 25)
    lows = [99.0] * 25
    lows[7] = 89.5
    tr.score({"KR_005930": _bars(dates, [100.0] * 25, lows)}, now=LATE)
    assert r["status"] == "touched" and r["resolved_on"] == dates[7] and r["low"] == 89.5


def test_exit_stop_untouched_for_twenty_bars_and_the_issue_bar_does_not_count(tr):
    r = _touch(tr)
    dates = _days("KR", "2026-11-02", 25)
    lows = [99.0] * 25
    lows[0] = 80.0                                          # 발행일 자체의 저가 — 발행 전 일이다
    lows[21] = 80.0                                         # 21번째 봉 — 기간 밖
    tr.score({"KR_005930": _bars(dates[:20], [100.0] * 20, lows[:20])}, now=LATE)
    assert r["status"] == "open"                            # 20봉이 아직 다 안 찼다
    tr.score({"KR_005930": _bars(dates, [100.0] * 25, lows)}, now=LATE)
    assert r["status"] == "not_touched" and r["resolved_on"] == dates[20]


def test_an_unknown_low_cannot_prove_the_stop_was_not_touched(tr):
    r = _touch(tr)
    dates = _days("KR", "2026-11-02", 22)
    lows = [99.0] * 22
    lows[20] = None                                         # 공식 종가로 만든 봉 — 저가 모름
    tr.score({"KR_005930": _bars(dates[:21], [100.0] * 21, lows[:21])}, now=LATE)
    assert r["status"] == "open" and "저가 없는 봉" in r["waiting"]
    lows[20] = 98.0                                         # 다음 실행의 일봉
    tr.score({"KR_005930": _bars(dates, [100.0] * 22, lows)}, now=LATE)
    assert r["status"] == "not_touched"


def test_entry_odds_count_from_the_day_the_band_middle_is_reached(tr):
    r = _touch(tr, row="entry", price=100.0, start=95.0, level=90.0)
    dates = _days("KR", "2026-11-02", 40)
    lows = [99.0] * 40
    lows[6] = 94.5                                          # 6번째 봉에 구간 한가운데 도달
    lows[25] = 89.0                                         # 그날부터 20번째 봉(6..25)
    tr.score({"KR_005930": _bars(dates[:10], [100.0] * 10, lows[:10])}, now=LATE)
    assert r["status"] == "open" and r["triggered_on"] == dates[6]
    tr.score({"KR_005930": _bars(dates, [100.0] * 40, lows)}, now=LATE)
    assert r["status"] == "touched" and r["resolved_on"] == dates[25]


def test_entry_trigger_and_stop_on_the_same_day_count_as_touched(tr):
    r = _touch(tr, row="entry", price=100.0, start=95.0, level=90.0)
    dates = _days("KR", "2026-11-02", 10)
    lows = [99.0] * 10
    lows[3] = 88.0
    tr.score({"KR_005930": _bars(dates, [100.0] * 10, lows)}, now=LATE)
    assert r["status"] == "touched" and r["triggered_on"] == r["resolved_on"] == dates[3]


def test_entry_that_never_reaches_the_band_is_left_out_of_the_odds(tr):
    r = _touch(tr, row="entry", price=100.0, start=95.0, level=90.0)
    dates = _days("KR", "2026-11-02", 25)
    tr.score({"KR_005930": _bars(dates, [100.0] * 25, [96.0] * 25)}, now=LATE)
    assert r["status"] == "no_entry" and r["resolved_on"] == dates[20]
    done = tr.score({"KR_005930": _bars(dates, [100.0] * 25, [96.0] * 25)}, now=LATE)
    assert done["open"] == 0


def _entered(tr):
    """6번째 봉에 구간 한가운데에 닿아 진입으로 본 기록. 반환: (기록, 날짜, 저가)."""
    r = _touch(tr, row="entry", price=100.0, start=95.0, level=90.0)
    dates = _days("KR", "2026-11-02", 30)
    lows = [99.0] * 30
    lows[6], lows[25] = 94.5, 89.0                          # 진입, 그날부터 20번째 봉에 손절선
    tr.score({"KR_005930": _bars(dates[:7], [100.0] * 7, lows[:7])}, now=LATE)
    assert r["status"] == "open" and r["triggered_on"] == dates[6]
    return r, dates, lows


def test_a_trigger_bar_that_has_not_arrived_yet_waits_instead_of_turning_void(tr):
    """실측 2026-12-16·12-23 저녁 — 아침에 진입으로 본 날의 봉이, 하루 늦게 온 저녁 일봉에는 없었다."""
    r, dates, lows = _entered(tr)
    tr.score({"KR_005930": _bars(dates[:6], [100.0] * 6, lows[:6])}, now=LATE)
    assert r["status"] == "open" and dates[6] in r["waiting"]
    tr.score({"KR_005930": _bars(dates[:9], [100.0] * 9, lows[:9])}, now=LATE)
    assert r["status"] == "open" and "waiting" not in r     # 봉이 왔다 — 아직 결론은 아니다
    tr.score({"KR_005930": _bars(dates, [100.0] * 30, lows)}, now=LATE)
    assert r["status"] == "touched" and r["resolved_on"] == dates[25]


def test_a_trigger_bar_that_never_comes_is_void_after_the_grace_bars(tr):
    r, dates, lows = _entered(tr)

    def holey(n):                                           # 진입한 날의 봉만 빠진 일봉
        keep = [i for i in range(n) if i != 6]
        return {"KR_005930": _bars([dates[i] for i in keep], [100.0] * len(keep), [lows[i] for i in keep])}

    for n in (8, 7 + ot.GRACE_BARS):                        # 진입일 뒤로 1봉, 5봉
        tr.score(holey(n), now=LATE)
        assert r["status"] == "open" and dates[6] in r["waiting"]
    tr.score(holey(8 + ot.GRACE_BARS), now=LATE)
    assert r["status"] == "void" and r["reason"].startswith("진입으로 본 날")
    assert tr.reopen_early_voids() == []                    # 봉이 정말 빠진 기록은 되살리지 않는다


def test_records_voided_on_a_late_bar_evening_are_reopened_once_and_scored(tr):
    r, dates, lows = _entered(tr)
    r.update(status="void", reason=f"진입으로 본 날 {dates[6]} 봉이 일봉 창에 없음", resolved_on=dates[5])
    assert tr.reopen_early_voids() == ["x 11/2"]
    assert r["status"] == "open" and "reason" not in r and "resolved_on" not in r
    assert tr.reopen_early_voids() == []
    tr.score({"KR_005930": _bars(dates, [100.0] * 30, lows)}, now=LATE)
    assert r["status"] == "touched" and r["resolved_on"] == dates[25]


@pytest.mark.parametrize("change", [
    {"card": "2027-01"},                                    # 이미 성적표에 실렸다
    {"reason": "발행 가격과 일봉이 다름"},                  # 다른 이유로 무효
    {"resolved_on": "2026-11-11"},                          # 진입일 뒤의 봉까지 있었는데 그날만 없다
    {"status": "touched"},
])
def test_other_records_are_never_reopened(tr, change):
    r, dates, _ = _entered(tr)
    r.update({"status": "void", "reason": f"진입으로 본 날 {dates[6]} 봉이 일봉 창에 없음",
              "resolved_on": dates[5], **change})
    before = dict(r)
    assert tr.reopen_early_voids() == [] and r == before


def test_entry_already_inside_the_band_counts_from_the_next_bar(tr):
    r = _touch(tr, row="entry", price=94.0, start=95.0, level=90.0)
    dates = _days("KR", "2026-11-02", 22)
    lows = [93.0] * 22
    lows[0] = 85.0                                          # 발행일 저가는 세지 않는다
    tr.score({"KR_005930": _bars(dates[:5], [94.0] * 5, lows[:5])}, now=LATE)
    assert r["triggered_on"] == "2026-11-02" and r["status"] == "open"
    tr.score({"KR_005930": _bars(dates, [94.0] * 22, lows)}, now=LATE)
    assert r["status"] == "not_touched" and r["resolved_on"] == dates[20]


# ── 6) 성적표 ────────────────────────────────────────────────────────────────

def _resolved_tracker(tmp_path):
    tr = OutlookTracker(path=tmp_path / "outlook_log.json")
    tr.started_on = "2026-12-04"
    base = {"name": "x", "report_date": "2026-12-04", "price": 100.0, "sigma": 0.02, "lo": 90.0, "hi": 110.0}
    for i, st in enumerate(["hit"] * 7 + ["above", "below"]):
        tr.records.append({**base, "kind": "range", "h": 5, "stock_id": "KR_005930" if i % 2 else "US_NVDA",
                           "issued_on": f"2026-12-{4 + i:02d}", "status": st,
                           "resolved_on": f"2026-12-{11 + i:02d}"})
    tr.records.append({**base, "kind": "range", "h": 20, "stock_id": "US_NVDA", "issued_on": "2026-12-04",
                       "status": "open"})
    tr.records.append({**base, "kind": "range", "h": 20, "stock_id": "KR_000660", "issued_on": "2026-12-05",
                       "status": "void", "reason": "빈 날 12-09", "resolved_on": "2026-12-20"})
    for i, (p, st) in enumerate([(0.1, "not_touched"), (0.15, "touched"), (0.3, "not_touched"),
                                 (0.6, "touched"), (0.4, "no_entry")]):
        tr.records.append({**base, "kind": "touch", "h": 20, "row": "exit", "stock_id": f"US_X{i}",
                           "issued_on": "2026-12-04", "start": 100.0, "level": 90.0, "prob": p, "status": st,
                           "resolved_on": "2026-12-30"})
    return tr


def test_the_card_starts_the_month_after_recording_began_and_comes_once_a_month(tmp_path):
    tr = _resolved_tracker(tmp_path)
    assert not tr.card_due("2026-12-28")
    assert tr.card_due("2027-01-02")
    text, payload = tr.build_card("2027-01-02")
    assert text and payload["month"] == "2027-01"
    assert tr.card_due("2027-01-04")                       # 메일이 안 나갔으면 다음 아침에 다시
    tr.commit_card(payload)
    assert not tr.card_due("2027-01-04") and tr.card_due("2027-02-01")
    assert not OutlookTracker(path=tmp_path / "none.json").card_due("2027-01-02")   # 기록이 없으면 내지 않는다


def test_the_card_reports_hits_misses_markets_and_stop_odds(tmp_path):
    tr = _resolved_tracker(tmp_path)
    cal = {"ranges": {"5": {"all": 80.2}, "20": {"all": 78.4}}}
    trades = [
        {"kind": "entry", "stock_id": "US_CIEN", "issued_on": "2026-12-01", "status": "win",
         "resolved_on": "2026-12-10", "r_multiple": 1.5},
        {"kind": "entry", "stock_id": "KR_005930", "issued_on": "2026-12-02", "status": "loss",
         "resolved_on": "2026-12-12", "r_multiple": -1.0},
        {"kind": "entry", "stock_id": "US_VST", "issued_on": "2026-11-01", "status": "loss",
         "resolved_on": "2026-11-20", "r_multiple": -1.0},                 # 기록 시작 전 — 빼야 한다
        {"kind": "exit", "stock_id": "US_NVDA", "issued_on": "2026-12-03", "status": "exit_hit",
         "resolved_on": "2026-12-17"},
        {"kind": "exit", "stock_id": "US_VOO", "issued_on": "2026-12-04", "status": "pending"},
    ]
    asked = []

    def base(ids, start, end):
        asked.append((ids, start, end))
        return {"n": 40, "hits": 22, "rate": 55}

    text, payload = tr.build_card("2027-01-02", trades, cal, exit_base=base)
    assert "12/10~12/30에 결론 난 기록" in text            # 참고 가격대 결론(12/10)도 기간에 든다
    assert "| 5거래일 80% 범위 | 9건 | 범위 안 78% (한국 75% · 미국 80%) — 위로 벗어남 1 · 아래로 1 (표본 적음) |" \
           " 80% · 지난 2년 같은 방식 80% |" in text
    assert "20거래일 80% 범위" not in text                  # 아직 결론 난 20거래일 범위가 없다
    assert "| 손절선 도달(20일) | 4건 | 실제로 닿음 50% (표본 적음) | 표에 낸 확률 평균 29% |" in text
    assert "20% 미만 2건 → 실제 50%(예상 평균 12%) · 20~50% 1건 → 실제 0%(예상 평균 30%)" \
           " · 50% 이상 1건 → 실제 100%(예상 평균 60%)" in text
    assert "진입 없음) 손절선 채점에서 뺀 기록 1건" in text
    assert "참고 진입 구간(같은 기간 결론): 2건 — 목표 먼저 1 · 손절 먼저 1 · 기한 만료 0 · 1회 평균 +0.25R" in text
    assert "청산 점검 신호(같은 기간 결론): 1건 — 10거래일 뒤 하락 100% (같은 종목·기간 아무 날 55%)" in text
    assert asked == [(["US_NVDA"], "2026-12-03", "2026-12-03")]
    assert "무효 1건" in text and "누적(" not in text      # 첫 성적표에는 누적 줄이 없다
    for bad in ("보장", "확실한 수익", "무조건", "반드시"):
        assert bad not in text


def test_each_record_is_counted_in_one_card_and_the_running_total_adds_up(tmp_path):
    tr = _resolved_tracker(tmp_path)
    _, p1 = tr.build_card("2027-01-02")
    tr.commit_card(p1)
    tr.save(today=date(2027, 1, 2))
    tr = OutlookTracker(path=tmp_path / "outlook_log.json")
    assert tr.cards["2027-01"]["agg"]["range"]["5"]["n"] == 9
    nvda20 = next(r for r in tr.records if r["h"] == 20 and r["stock_id"] == "US_NVDA")
    nvda20.update(status="below", resolved_on="2027-01-05")
    text, p2 = tr.build_card("2027-02-01", [
        {"kind": "entry", "stock_id": "US_CIEN", "issued_on": "2026-12-01", "status": "win",
         "resolved_on": "2026-12-10", "r_multiple": 1.5}])           # 지난 성적표에 이미 들어간 기간
    assert "1/5~1/5에 결론 난 기록" in text and "참고 진입 구간" not in text
    assert "| 20거래일 80% 범위 | 1건 | 범위 안 0% (미국 0%) — 위로 벗어남 0 · 아래로 1" in text
    assert "누적(12/4 기록 시작부터): 5거래일 범위 9건 중 78% · 20거래일 범위 1건 중 0%" in text
    assert p2["ids"] == ["range|20||US_NVDA|2026-12-04"]


def test_nothing_resolved_means_no_card_yet(tmp_path):
    tr = OutlookTracker(path=tmp_path / "x.json")
    tr.started_on = "2026-12-04"
    tr.records = [{"kind": "range", "h": 5, "stock_id": "KR_005930", "issued_on": "2026-12-30",
                   "status": "open", "price": 1.0, "sigma": 0.02}]
    assert tr.card_due("2027-01-02") and tr.build_card("2027-01-02") == ("", None)


def test_old_carded_records_are_pruned_but_the_totals_stay(tmp_path):
    tr = _resolved_tracker(tmp_path)
    _, p1 = tr.build_card("2027-01-02")
    tr.commit_card(p1)
    n_before = len(tr.records)
    tr.save(today=date(2028, 3, 1))                          # 400일 넘게 지난 뒤
    tr = OutlookTracker(path=tmp_path / "outlook_log.json")
    assert len(tr.records) == 1 and n_before > 1            # 열린 20거래일 기록만 남는다
    assert tr.cards["2027-01"]["agg"]["range"]["5"]["hit"] == 7


def test_a_broken_log_file_starts_fresh_instead_of_stopping_the_run(tmp_path):
    p = tmp_path / "outlook_log.json"
    p.write_text("{not json", encoding="utf-8")
    tr = OutlookTracker(path=p)
    assert tr.records == [] and tr.cards == {} and tr.started_on is None


def test_summary_line_counts_what_is_still_open_including_todays_records(tr):
    tr.issue_ranges([_row()], "2026-11-03", now=LATE)
    tr.issue_touches(_levels(), "2026-11-03", now=LATE)
    line = tr.summary_line(2, 2, {"range": 3, "hit": 2, "touch": 1, "touched": 0, "no_entry": 1, "void": 0,
                                  "open": 0})
    assert line == ("전망 채점 — 새 기록 범위 2 · 손절선 2 / 이번 결론 범위 3(안 2) · 손절선 1(닿음 0)"
                    " · 진입 없음 1 · 무효 0 / 열린 기록 4")


# ── 가격 수집기가 넘기는 일봉 ────────────────────────────────────────────────

def test_collector_hands_over_dates_lows_and_closes_and_hides_a_provisional_low():
    pd = pytest.importorskip("pandas")
    from app.collectors.price_collector import _bars_for_scoring
    idx = pd.to_datetime(["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"])
    hist = pd.DataFrame({"Open": [1, 1, 1, 1.0], "High": [1, 1, 1, 1.0],
                         "Low": [99.5, float("nan"), 98.123456, 97.0],
                         "Close": [100.0, 101.0, float("nan"), 98.5]}, index=idx)
    b = _bars_for_scoring(hist, provisional_low_date="2026-12-02")
    assert b == {"dates": ["2026-11-27", "2026-11-30", "2026-12-02"],
                 "low": [99.5, None, None], "close": [100.0, 101.0, 98.5]}


def test_module_constants_match_the_report():
    from app.engine import trade_level_tracker
    assert ot.TOUCH_HORIZON == 20 and ot.ENTRY_WAIT == trade_level_tracker.ENTRY_HORIZON
