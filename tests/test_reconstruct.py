"""
과거 재구성 점검 도구(app/engine/reconstruct.py) — 2026-11-30

지켜야 할 것(2026-11-25 정밀 점검에서 정함)
  - 운영 수집기와 같은 일봉을 주면 같은 값이 나온다(계산 순서를 따로 베낀 탓에 어긋나지 않게)
  - 지표 창은 운영과 같은 90봉, 그날 이후 봉은 쓰지 않는다
  - 기간은 봉 순서로 센다(휴장일 달력은 2026년부터만 있다)
  - 매도 신호는 같은 날·같은 시장 기준과 비교한다
  - 결과 파일에 평균 단가 같은 개인 정보가 들어가지 않는다
네트워크는 쓰지 않는다 — 일봉을 직접 만들어 넣는다.
"""
from __future__ import annotations

import json
import math
import random
import sys
import types
from datetime import date, datetime
from unittest.mock import patch

import pytest

pd = pytest.importorskip("pandas")

from app.collectors import price_collector as pc  # noqa: E402
from app.engine import logic_version  # noqa: E402
from app.engine import reconstruct as rc  # noqa: E402
from app.engine.signal_scorer import SignalScorer  # noqa: E402

KR_IDS = ["KR_005930", "KR_000660", "KR_069500", "KR_010120", "KR_015760"]
US_IDS = ["US_NVDA", "US_QQQ", "US_VOO", "US_VST", "US_COHR"]


def _walk(n, seed, end="2026-11-27", tz=None, start_price=100.0, sigma=0.02):
    rnd = random.Random(seed)
    idx = pd.bdate_range(end=end, periods=n)
    if tz:
        idx = idx.tz_localize(tz)
    closes, c = [], start_price
    for _ in range(n):
        c *= math.exp(rnd.gauss(0, sigma))
        closes.append(round(c, 2))
    opens = [round(x * (1 + rnd.uniform(-0.01, 0.01)), 2) for x in closes]
    highs = [round(max(o, x) * (1 + rnd.uniform(0, 0.02)), 2) for o, x in zip(opens, closes)]
    lows = [round(min(o, x) * (1 - rnd.uniform(0, 0.02)), 2) for o, x in zip(opens, closes)]
    vols = [rnd.randint(500_000, 2_000_000) for _ in range(n)]
    return pd.DataFrame({"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
                        index=idx)


def _bars(n=260, end="2026-11-27"):
    return {sid: rc.prepare_bars(_walk(n, k, end=end), date(2030, 1, 1))
            for k, sid in enumerate(KR_IDS + US_IDS)}


# ── 운영 수집기와 같은 값 ─────────────────────────────────────────────────────

def test_features_match_the_live_collector_on_the_same_bars():
    frame = _walk(130, 7, end="2026-11-25", tz="America/New_York")

    class _T:
        def __init__(self, sym): pass
        def history(self, **kw): return frame
        @property
        def fast_info(self):
            return types.SimpleNamespace(year_high=1.0, year_low=1.0, market_cap=1.0)
        def get_info(self): raise RuntimeError("미사용")
        def get_analyst_price_targets(self, *a, **k): raise RuntimeError("미사용")

    m = types.ModuleType("yfinance"); m.Ticker = _T
    with patch.dict(sys.modules, {"yfinance": m}):
        c = pc.PriceCollector(); c.use_mock = False
        live = c.collect(["US_NVDA"], target={"KR": "2026-11-25", "US": "2026-11-25"})["US_NVDA"]
    bars = rc.prepare_bars(frame, date(2026, 11, 25))
    mine = rc.features_at("US_NVDA", bars, len(bars) - 1, SignalScorer())
    for k in ("price", "prev_close", "change_pct", "volume", "volume_ratio", "technical",
              "support_resistance", "day_ohlc", "candle_pattern", "data_date"):
        a, b = live[k], mine[k]
        if isinstance(a, float):
            assert a == pytest.approx(b, rel=1e-9), k
        else:
            assert a == b, k


def test_window_is_the_live_90_bars_and_never_looks_ahead():
    bars = _bars()["KR_005930"]
    i = 200
    seen = []
    real = rc._calc_technicals
    with patch.object(rc, "_calc_technicals", side_effect=lambda c, p: seen.append(len(c)) or real(c, p)):
        base = rc.features_at("KR_005930", bars, i, SignalScorer())
    assert seen == [pc.HISTORY_BARS]
    changed = bars.copy()
    changed.iloc[i + 1:, :4] = changed.iloc[i + 1:, :4] * 1.37
    changed.iloc[i + 1:, 4] = changed.iloc[i + 1:, 4] * 3
    after = rc.features_at("KR_005930", changed, i, SignalScorer())
    assert json.dumps(base, sort_keys=True, default=str) == json.dumps(after, sort_keys=True, default=str)


def test_prepare_bars_drops_broken_rows_and_sessions_after_the_cutoff():
    f = _walk(10, 1, end="2026-11-27")
    f.iloc[3, f.columns.get_loc("Close")] = 0.0          # 0원 봉
    f.iloc[4, f.columns.get_loc("Close")] = float("nan")
    out = rc.prepare_bars(f, date(2026, 11, 25))
    assert len(out) == 6 and max(out.index) == date(2026, 11, 25)
    assert all(isinstance(d, date) for d in out.index)


def test_horizons_count_bars_not_calendar_days():
    idx = [date(2025, 10, 2), date(2025, 10, 10), date(2025, 10, 13)]     # 추석 연휴를 건너뛴 봉
    df = pd.DataFrame({"Close": [100.0, 90.0, 95.0]}, index=idx)
    fwd = rc._forward_down({"KR_005930": df}, 1)
    assert fwd[("KR_005930", "2025-10-02")] is True       # 다음 '봉'(10/10)과 비교한다
    assert fwd[("KR_005930", "2025-10-10")] is False


def test_cutoff_uses_the_last_completed_session_per_market():
    # 운영 달력 함수는 시간대 없는 한국 시각(now_kst)을 받는다
    cut = rc.cutoff_sessions(datetime(2026, 11, 30, 16, 0))
    assert cut == {"KR": date(2026, 11, 30), "US": date(2026, 11, 27)}
    cut = rc.cutoff_sessions(datetime(2026, 11, 30, 10, 0))   # 한국 장중
    assert cut["KR"] == date(2026, 11, 27)


# ── 채점 ─────────────────────────────────────────────────────────────────────

def test_range_coverage_is_about_80_percent_on_a_steady_random_walk():
    bars = {sid: df for sid, df in _bars(400).items()}
    out = rc.evaluate_ranges(bars, date(2025, 9, 1))
    assert 74 <= out["5"]["cover80"] <= 86
    assert out["5"]["cover90"] > out["5"]["cover80"]


def test_exit_signals_are_compared_with_the_same_day_same_market_base():
    idx = [date(2026, 1, d) for d in range(2, 20)]
    falling = pd.DataFrame({"Close": [100.0 - k for k in range(len(idx))]}, index=idx)
    rising = pd.DataFrame({"Close": [100.0 + k for k in range(len(idx))]}, index=idx)
    bars = {"KR_005930": falling, "KR_000660": rising}
    rec = [{"stock_id": "KR_005930", "issued_on": "2026-01-02", "status": "exit_hit"}]
    out = rc.evaluate_exit(rec, {("KR_005930", "2026-01-02"): ["ma20"]}, bars)
    assert out["hit_rate"] == 100.0 and out["same_day_base"] == 50.0   # 그날 한국 2종목 중 1개 하락
    assert out["by_key"]["ma20"]["base"] == 50.0


def test_full_run_writes_a_summary_without_personal_data(tmp_path):
    stocks = {sid: {"id": sid, "sector": "ETF" if sid in ("KR_069500", "US_QQQ", "US_VOO") else "기타"}
              for sid in KR_IDS + US_IDS}
    s = rc.run(years=0.5, bars=_bars(300), history_dir=None, out_dir=tmp_path, stocks=stocks,
               now=datetime(2026, 11, 30, 21, 0))
    saved = (tmp_path / "summary.json").read_text(encoding="utf-8")
    assert "avg_cost" not in saved and "holding" not in saved
    data = json.loads(saved)
    assert data["logic"]["fingerprint"] == logic_version.fingerprint()
    assert data["window_bars"] == 90 and data["excluded"] and data["caveats"]
    for key in ("entry", "exit", "factors", "ranges", "verdicts"):
        assert key in data
    assert data["entry"]["all"]["decided"] >= 1
    text = rc.format_summary(s)
    assert "판정:" in text and "과거 데이터로 다시 계산한 결과" in text


def test_fidelity_matches_records_made_with_the_same_logic():
    bars = _bars(200)
    scorer = SignalScorer()
    d = bars["KR_005930"].index[-1].isoformat()
    p = rc.features_at("KR_005930", bars["KR_005930"], len(bars["KR_005930"]) - 1, scorer)
    fp = logic_version.fingerprint()
    entry = {"date": d, "kr_date": d, "us_date": None, "logic": {"fingerprint": fp},
             "components": {"KR_005930": dict(p["components"]),
                            "KR_000660": {"price_momentum": -999, "volume_signal": 0, "technical_signal": 0}},
             "price_dates": {"KR_005930": d, "KR_000660": "2026-11-01"}}      # 000660은 지연 — 제외
    lv = rc.compute_entry_levels(p)
    trades = []
    if lv.get("available"):
        trades = [{"kind": "entry", "stock_id": "KR_005930", "issued_on": d, "logic": fp,
                   "entry_low": lv["entry_low"] * 8, "entry_high": lv["entry_high"] * 8,
                   "stop": lv["stop"] * 8, "target1": lv["targets"][0] * 8}]
    out = rc.fidelity(bars, scorer, {"k": entry}, trades,
                      split_factor=lambda sid, a, b: 8.0)     # 운영 기록은 분할 전 단위
    assert out["same_logic_only"] is True
    assert out["components"]["technical_signal"] == {"match": 1, "n": 1, "rate": 100.0}
    if trades:
        assert out["entry_levels"]["match"] == out["entry_levels"]["n"] == 1
