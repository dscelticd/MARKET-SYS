"""
지표 창 안의 빈 날 — 2026-12-01

실측: 12/1 아침 SanDisk는 마지막 두 봉(11/27·11/30)이 있어 '정상'으로 통과했지만, 분할 뒤 봉
몇 개가 빠진 응답으로 지표를 계산해 운영 기술적 신호가 45였다(전체 일봉으로는 47, 11/20·11/24·
11/25를 빼면 45가 재현된다 — RSI가 실제 39.5 대신 30 아래로 계산된 조합). 지켜야 할 것:
  1) 창 안에서 거래일 달력상 있어야 할 날이 빠졌는지 본다(마지막 봉만이 아니라)
  2) 빠졌으면 날짜 지정으로 다시 받고, 그래도 비면 그 빈 날로 틀어지는 값만 보류한다
     — 기술 지표·지지/저항, 거래량 평균 구간(대상일 앞 5거래일)에 걸리면 거래량 비율도
  3) 한 시장 전 종목에 똑같이 빠진 날은 달력 문제로 보고 보류하지 않는다(따로 알린다)
  4) 리포트·청산 점검·기록이 '보류'를 '이상 없음'으로 바꿔 말하지 않는다
네트워크는 쓰지 않는다.
"""
from __future__ import annotations

import sys
import types
from datetime import date
from unittest.mock import patch

import pytest

pd = pytest.importorskip("pandas")

from app.collectors import price_collector as pc  # noqa: E402
from app.engine.history_tracker import HistoryTracker, _keep_fresher_stocks  # noqa: E402
from app.engine.trade_level_tracker import TradeLevelTracker  # noqa: E402
from app.reports import report_builder as rb  # noqa: E402

TARGET = "2026-11-25"


def _frame(end=TARGET, n=120, drop=(), nan=(), after=None):
    """미국 시간대 일봉. drop은 행을 빼고, nan은 행은 두고 가격을 비운다.
    after={날짜: 종가}는 대상일 뒤의 (진행 중) 봉을 붙인다."""
    idx = pd.bdate_range(end=end, periods=n)
    idx = idx[~idx.strftime("%Y-%m-%d").isin(list(drop))]
    closes = [100.0 + (i % 7) - (i % 3) * 0.5 for i in range(len(idx))]
    df = pd.DataFrame({"Open": closes, "High": [c * 1.01 for c in closes],
                       "Low": [c * 0.99 for c in closes], "Close": closes,
                       "Volume": [1_000_000 + (i % 5) * 10_000 for i in range(len(idx))],
                       "Stock Splits": [0.0] * len(idx)},
                      index=idx.tz_localize("America/New_York"))
    for d in nan:
        df.loc[df.index.strftime("%Y-%m-%d") == d, ["Open", "High", "Low", "Close"]] = float("nan")
    for d, c in (after or {}).items():
        row = pd.DataFrame({"Open": [c], "High": [c], "Low": [c], "Close": [c], "Volume": [1],
                            "Stock Splits": [0.0]},
                           index=pd.DatetimeIndex([pd.Timestamp(d)]).tz_localize("America/New_York"))
        df = pd.concat([df, row])
    return df


def _collect(frames: dict, by_dates: dict | None = None, target=TARGET):
    """frames={sid: 기간 조회 응답}, by_dates={sid: 날짜 지정 응답}(없으면 같은 응답)."""
    by_dates = by_dates or {}
    sym_to_sid = {pc.YFINANCE_MAP[s][0]: s for s in frames}
    calls: list[tuple[str, dict]] = []

    class _T:
        def __init__(self, sym):
            self.sid = sym_to_sid[sym]

        def history(self, **kw):
            calls.append((self.sid, kw))
            if "start" in kw:
                return by_dates.get(self.sid, frames[self.sid])
            return frames[self.sid]

        @property
        def fast_info(self):
            return types.SimpleNamespace(year_high=1.0, year_low=1.0, market_cap=1.0)

        def get_info(self): raise RuntimeError("미사용")
        def get_analyst_price_targets(self, *a, **k): raise RuntimeError("미사용")

    m = types.ModuleType("yfinance"); m.Ticker = _T
    with patch.dict(sys.modules, {"yfinance": m}):
        c = pc.PriceCollector(); c.use_mock = False
        out = c.collect(list(frames), target={"KR": target, "US": target})
    return out, calls, c


# ── 빈 날 찾기 ───────────────────────────────────────────────────────────────

def test_window_gaps_ignore_holidays_and_extra_bars_but_find_missing_sessions():
    full = _frame()
    assert pc._window_gaps(full.index, "US") == []        # 평일 전부(휴장일 봉이 더 있어도) — 빈 날 없음
    holed = _frame(drop=("2026-11-11", "2026-11-20"))
    assert pc._window_gaps(holed.index, "US") == ["2026-11-11", "2026-11-20"]
    thanksgiving = _frame(drop=("2026-11-26",), end="2026-11-30")
    assert "2026-11-26" not in pc._window_gaps(thanksgiving.index, "US")   # 휴장일은 빈 날이 아니다


def test_days_in_years_without_a_holiday_calendar_are_not_called_gaps():
    # 한국 휴장일은 2026년만 등록돼 있다 — 2025년 날은 거래일인지 알 수 없어 보지 않는다
    idx = pd.DatetimeIndex(["2025-12-26", "2025-12-30", "2026-01-02", "2026-01-06"])
    assert pc._window_gaps(idx, "KR") == ["2026-01-05"]   # 12/29(2025)는 빼고, 1/1(신정)은 휴장


# ── 수집기 ───────────────────────────────────────────────────────────────────

def test_old_gap_withholds_window_indicators_but_keeps_price_and_volume_ratio():
    gappy = _frame(drop=("2026-11-11", "2026-11-12"))
    out, calls, _c = _collect({"US_SNDK": gappy})
    p = out["US_SNDK"]
    assert p["data_date"] == TARGET and p["price_source"] == "yfinance" and p["price"] > 0
    assert p["bar_gaps"] == ["2026-11-11", "2026-11-12"]
    assert p["technical"] is None and p["support_resistance"] is None
    assert p["withheld"] == ["technical", "support_resistance", "range"]
    assert p["sigma_60d"] is None
    assert p["volume_ratio"] is not None                  # 5거래일 평균 구간 밖의 빈 날
    assert any("start" in kw for _s, kw in calls)          # 날짜 지정으로 다시 받아 봤다
    assert p["bar_gap_diag"] == "기간 조회: 행 없음 2(11-11·11-12) / 날짜 조회: 행 없음 2(11-11·11-12)"


def test_recent_gap_also_withholds_the_volume_ratio():
    out, _calls, _c = _collect({"US_SNDK": _frame(drop=("2026-11-20",))})
    p = out["US_SNDK"]
    assert p["withheld"] == ["technical", "support_resistance", "range", "volume_ratio"]
    assert p["volume_ratio"] is None and p["avg_volume_5d"] is None


def test_empty_close_rows_are_gaps_and_the_diagnosis_says_so():
    out, _calls, _c = _collect({"US_SNDK": _frame(nan=("2026-11-11",))})
    p = out["US_SNDK"]
    assert p["bar_gaps"] == ["2026-11-11"]
    assert "종가 빈 행 1(11-11)" in p["bar_gap_diag"]


def test_refetch_by_dates_fills_the_gap_when_it_can():
    out, calls, _c = _collect({"US_SNDK": _frame(drop=("2026-11-11",))}, {"US_SNDK": _frame()})
    p = out["US_SNDK"]
    assert p["bar_gaps"] == [] and not p.get("withheld")
    assert p["technical"] and p["technical"]["rsi_14"] is not None
    assert sum(1 for _s, kw in calls if "start" in kw) == 1


def test_no_refetch_when_the_window_is_complete():
    out, calls, _c = _collect({"US_SNDK": _frame()})
    assert out["US_SNDK"]["bar_gaps"] == [] and len(calls) == 1


def test_a_day_missing_for_every_stock_of_a_market_is_a_calendar_question_not_a_gap():
    sids = ["US_NVDA", "US_QQQ", "US_VOO"]
    frames = {s: _frame(drop=("2026-11-11",)) for s in sids}
    out, _calls, c = _collect(frames)
    assert c.calendar_suspects == {"US": ["2026-11-11"]}
    for s in sids:
        assert out[s]["bar_gaps"] == [] and not out[s].get("withheld") and out[s]["technical"]


def test_a_day_missing_for_one_stock_only_is_still_a_gap():
    frames = {"US_NVDA": _frame(drop=("2026-11-11",)), "US_QQQ": _frame(), "US_VOO": _frame()}
    out, _calls, c = _collect(frames)
    assert c.calendar_suspects == {}
    assert out["US_NVDA"]["withheld"] and not out["US_QQQ"].get("withheld")


def test_stale_fallback_never_uses_a_bar_after_the_target_session():
    # 대상일(11/24) 봉이 없고 그 뒤 진행 중 봉(11/25)만 있다 — 지연 종가는 11/23 것이어야 한다
    f = _frame(end="2026-11-23", after={"2026-11-25": 555.0})
    out, _calls, _c = _collect({"US_SNDK": f}, target="2026-11-24")
    p = out["US_SNDK"]
    assert p["price_source"] == "stale" and p["data_date"] == "2026-11-23"
    assert p["price"] != 555.0


# ── 리포트·청산 점검·기록 ─────────────────────────────────────────────────────

def _withheld_row(**kw):
    row = {"name": "SanDisk", "ticker": "SNDK", "price": 89.83, "currency": "USD",
           "change_pct": 5.24, "volume_ratio": None, "technical": None, "support_resistance": None,
           "data_date": "2026-11-30", "bar_gaps": ["2026-11-20", "2026-11-24", "2026-11-25"],
           "withheld": ["technical", "support_resistance", "volume_ratio"]}
    row.update(kw)
    return row


def test_report_blocks_say_the_indicators_were_withheld():
    pdata = {"US_SNDK": _withheld_row()}
    line = rb._format_price_block(pdata)
    assert "거래량비율 보류" in line and "기술 지표 보류(일봉 빈 날 3일)" in line and "RSI" not in line
    block = rb._format_stale_block(pdata, {"kr_date": "2026-12-01", "us_date": "2026-11-30"})
    assert "## 기술 지표 보류 종목" in block
    assert "SanDisk(SNDK) — 빈 날 3일(11/20·11/24·11/25) · 보류: RSI·이동평균·MACD·지지/저항·거래량 비율" in block


def test_exit_check_says_withheld_instead_of_all_clear():
    assert rb._signal_cell({"signals": [], "withheld": "일봉 빈 날 3일 — 지표 보류"}) \
        == "점검 보류(일봉 빈 날 3일 — 지표 보류)"
    assert rb._signal_cell({"signals": []}) == "유지 조건 충족"


def test_withheld_day_leaves_the_exit_signal_state_untouched(tmp_path):
    t = TradeLevelTracker(tmp_path / "levels.json")
    t.signal_state["US_NVDA"] = {"date": "2026-11-27", "keys": ["ma20"], "since": {"ma20": "2026-11-25"},
                                 "prev": [], "prev_since": {}}
    lv = {"kind": "exit", "data_date": "2026-11-30", "signals": [], "signal_keys": [],
          "withheld": "일봉 빈 날 1일 — 지표 보류", "price": 150.0, "name": "NVIDIA"}
    t.annotate_signals({"US_NVDA": lv})
    assert t.signal_state["US_NVDA"]["keys"] == ["ma20"]          # 이어지던 신호가 끝난 것으로 바뀌지 않는다
    assert lv["new_signal_keys"] == []
    assert t.issue({"US_NVDA": lv}) == 0


def test_history_keeps_the_gap_days_and_a_kept_record_drops_the_stale_runs_extras():
    t = HistoryTracker.__new__(HistoryTracker)
    t._data = {}
    rating = {"stock_id": "US_SNDK", "name": "SanDisk", "grade": "보통", "raw_grade": "보통",
              "total_score": 50.0, "risk_score": 40.0, "data_confidence": 100.0}
    with patch.object(HistoryTracker, "_persist"):
        t.save_today([rating], "morning", session_date="2026-11-30", us_session_date="2026-11-30",
                     price_data={"US_SNDK": _withheld_row()})
    assert t._data["2026-11-30_morning"]["bar_gaps"] == {"US_SNDK": ["2026-11-20", "2026-11-24", "2026-11-25"]}

    prev = {"kr_date": "2026-11-27", "us_date": "2026-11-27", "closing_prices": {"US_SNDK": 85.36},
            "price_dates": {"US_SNDK": "2026-11-27"}, "bar_gaps": {}}
    new = {"kr_date": "2026-11-27", "us_date": "2026-11-27", "closing_prices": {"US_SNDK": 94.39},
           "price_dates": {"US_SNDK": "2026-11-19"}, "bar_gaps": {"US_SNDK": ["2026-11-18"]},
           "top_news": {"US_SNDK": {"headline": "x"}}}
    assert _keep_fresher_stocks(prev, new) == ["US_SNDK"]
    assert new["closing_prices"]["US_SNDK"] == 85.36
    assert "US_SNDK" not in new["bar_gaps"] and "US_SNDK" not in new["top_news"]


def test_run_quality_line_names_the_withheld_stock():
    from app.main import summarize_run_quality
    pdata = {"US_SNDK": dict(_withheld_row(), price_source="yfinance")}
    line, degraded = summarize_run_quality(pdata, {}, {"kr_date": "2026-12-01", "us_date": "2026-11-30"})
    assert "빈 봉 1(US_SNDK 3일)" in line and degraded


def test_validator_counts_withheld_stocks_as_partial():
    from app.utils.data_validator import DataValidator
    pdata = {"US_SNDK": dict(_withheld_row(), _mock=False)}
    q = DataValidator._check_price(pdata, [{"id": "US_SNDK"}], {"kr_date": "2026-12-01", "us_date": "2026-11-30"})
    assert q["holes"] == ["US_SNDK"] and q["status"] == "부분"


# ── 과거 재구성 대조 ──────────────────────────────────────────────────────────

def test_fidelity_skips_stock_days_whose_live_bars_had_gaps_and_names_mismatches():
    from app.engine import logic_version
    from app.engine import reconstruct as rc
    from app.engine.signal_scorer import SignalScorer
    bars = {"US_SNDK": rc.prepare_bars(_frame(end="2026-11-30"), date(2030, 1, 1)),
            "US_NVDA": rc.prepare_bars(_frame(end="2026-11-30"), date(2030, 1, 1))}
    scorer = SignalScorer()
    d = "2026-11-30"
    real = rc.features_at("US_NVDA", bars["US_NVDA"], len(bars["US_NVDA"]) - 1, scorer)["components"]
    entry = {"date": "2026-12-01", "kr_date": "2026-12-01", "us_date": d,
             "logic": {"fingerprint": logic_version.fingerprint()},
             "components": {"US_SNDK": {"price_momentum": 0, "volume_signal": 0, "technical_signal": 50},
                            "US_NVDA": dict(real, technical_signal=real["technical_signal"] + 9)},
             "price_dates": {"US_SNDK": d, "US_NVDA": d},
             "bar_gaps": {"US_SNDK": ["2026-11-20"]}}
    out = rc.fidelity(bars, scorer, {"k": entry}, [])
    assert out["skipped_gap_days"] == 1
    assert out["components"]["technical_signal"] == {"match": 0, "n": 1, "rate": 0.0}
    assert out["component_mismatch_examples"][0].startswith("US_NVDA 2026-11-30 technical_signal")
