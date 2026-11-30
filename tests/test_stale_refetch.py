"""
SanDisk 지연 보완 — 2026-11-30

실측: 액면분할(11/20) 뒤 클라우드 실행 7번 중 5번 SanDisk가 11/19 종가에 멈춰 '지연'으로
처리됐다(같은 날 다른 시각·다른 곳에서 받으면 정상). 또 11/28(토) 아침 정상이던 기록이 같은
거래일을 다시 받은 11/30(월) 아침 지연 값으로 덮어써졌다.
  1) 대상일 앞 봉까지 비면 날짜를 지정해 한 번 더 받는다
  2) 그래도 비면 야후 응답이 어땠는지 남긴다(원인 확정용)
  3) 같은 거래일을 다시 받을 때 앞서 정상이던 종목 기록은 지연 값으로 덮어쓰지 않는다
"""
from __future__ import annotations

import sys
import types
from unittest.mock import patch

import pytest

pd = pytest.importorskip("pandas")

from app.collectors import price_collector as pc  # noqa: E402
from app.engine.history_tracker import HistoryTracker, _keep_fresher_stocks  # noqa: E402

TARGET = "2026-11-25"


def _frame(end=TARGET, n=120, nan_after=None, splits=None):
    idx = pd.bdate_range(end=end, periods=n).tz_localize("America/New_York")
    closes = [100.0 + i * 0.1 for i in range(n)]
    df = pd.DataFrame({"Open": closes, "High": [c * 1.01 for c in closes],
                       "Low": [c * 0.99 for c in closes], "Close": closes,
                       "Volume": [1_000] * n, "Stock Splits": [0.0] * n}, index=idx)
    if nan_after:
        df.loc[df.index.strftime("%Y-%m-%d") > nan_after, ["Open", "High", "Low", "Close"]] = float("nan")
    for d, r in (splits or {}).items():
        df.loc[df.index.strftime("%Y-%m-%d") == d, "Stock Splits"] = r
    return df


def _collect(by_period, by_dates, sid="US_SNDK"):
    seen: list[dict] = []

    class _T:
        def __init__(self, sym): pass
        def history(self, **kw):
            seen.append(kw)
            return by_dates if "start" in kw else by_period
        @property
        def fast_info(self):
            return types.SimpleNamespace(year_high=1.0, year_low=1.0, market_cap=1.0)
        def get_info(self): raise RuntimeError("미사용")
        def get_analyst_price_targets(self, *a, **k): raise RuntimeError("미사용")

    m = types.ModuleType("yfinance"); m.Ticker = _T
    with patch.dict(sys.modules, {"yfinance": m}):
        c = pc.PriceCollector(); c.use_mock = False
        row = c.collect([sid], target={"KR": TARGET, "US": TARGET})[sid]
    return row, seen


def test_refetch_by_dates_recovers_bars_the_period_query_dropped():
    full = _frame(splits={"2026-11-20": 8.0})
    gappy = full[full.index.strftime("%Y-%m-%d") <= "2026-11-19"]
    row, seen = _collect(gappy, full)
    assert row["data_date"] == TARGET and row["price_source"] == "yfinance"
    assert row["gap_diag"] is None
    assert any("start" in kw for kw in seen)                       # 두 번째 조회가 있었다
    assert [s["ratio"] for s in row["splits"]] == [8.0]           # 분할도 새 응답에서 읽는다


def test_no_refetch_when_only_bars_are_complete():
    full = _frame()
    row, seen = _collect(full, full)
    assert row["data_date"] == TARGET and len(seen) == 1           # 정상이면 한 번만 받는다


def test_when_both_queries_miss_the_bars_the_stock_is_stale_with_a_diagnosis():
    gappy = _frame(end="2026-11-19", n=115)
    row, _ = _collect(gappy, gappy)
    assert row["price_source"] == "stale" and row["data_date"] == "2026-11-19"
    assert "2026-11-19 이후 행 없음" in row["gap_diag"]
    assert row["gap_diag"].startswith("기간 조회:") and "날짜 조회:" in row["gap_diag"]


def test_diagnosis_tells_empty_close_rows_apart_from_missing_rows():
    nan_rows = _frame(nan_after="2026-11-19")
    row, _ = _collect(nan_rows, nan_rows)
    assert row["price_source"] == "stale"
    assert "2026-11-19 이후 4행 중 종가 빈 행 4" in row["gap_diag"]


# ── 같은 거래일 다시 받을 때 ───────────────────────────────────────────────────

def _entry(price, d, us="2026-11-27"):
    return {"kr_date": "2026-11-27", "us_date": us,
            "grades": {"US_SNDK": "보통"}, "scores": {"US_SNDK": 50.0},
            "closing_prices": {"US_SNDK": price, "US_NVDA": 160.0},
            "price_dates": {"US_SNDK": d, "US_NVDA": us}, "volumes": {"US_SNDK": 1}}


def test_a_fresh_record_is_not_overwritten_by_a_stale_rerun_of_the_same_session():
    prev = _entry(73.61, "2026-11-27")
    new = _entry(94.39, "2026-11-19")
    new["closing_prices"]["US_NVDA"] = 161.0
    assert _keep_fresher_stocks(prev, new) == ["US_SNDK"]
    assert new["closing_prices"]["US_SNDK"] == 73.61 and new["price_dates"]["US_SNDK"] == "2026-11-27"
    assert new["closing_prices"]["US_NVDA"] == 161.0              # 정상 종목은 새 값
    assert new["kept_from_previous_run"] == ["US_SNDK"]


def test_nothing_is_kept_when_the_rerun_is_fresh_or_covers_another_session():
    assert _keep_fresher_stocks(_entry(73.61, "2026-11-27"), _entry(74.0, "2026-11-27")) == []
    other = _entry(94.39, "2026-11-19", us="2026-11-30")
    assert _keep_fresher_stocks(_entry(73.61, "2026-11-27"), other) == []
    legacy = _entry(73.61, "2026-11-27"); legacy.pop("price_dates")
    assert _keep_fresher_stocks(legacy, _entry(94.39, "2026-11-19")) == []


def test_save_today_applies_the_rule_on_the_same_key():
    t = HistoryTracker.__new__(HistoryTracker)
    t._data = {}
    rating = {"stock_id": "US_SNDK", "name": "SanDisk", "grade": "보통", "raw_grade": "보통",
              "total_score": 50.0, "risk_score": 40.0, "data_confidence": 100.0}
    with patch.object(HistoryTracker, "_persist"):
        t.save_today([rating], "morning", session_date="2026-11-27", us_session_date="2026-11-27",
                     price_data={"US_SNDK": {"price": 73.61, "data_date": "2026-11-27"}})
        t.save_today([dict(rating, grade="주의")], "morning", session_date="2026-11-27",
                     us_session_date="2026-11-27",
                     price_data={"US_SNDK": {"price": 94.39, "data_date": "2026-11-19"}})
    e = t._data["2026-11-27_morning"]
    assert e["closing_prices"]["US_SNDK"] == 73.61 and e["grades"]["US_SNDK"] == "보통"
