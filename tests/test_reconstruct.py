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


def test_widen_needed_is_the_smallest_multiplier_that_puts_80_percent_inside():
    assert rc.widen_needed([0.1 * k for k in range(1, 11)]) == pytest.approx(0.8)   # 10개 중 8개가 0.8 이하
    assert rc.widen_needed([2.0] * 5) == 2.0 and rc.widen_needed([]) is None
    rnd = random.Random(1)
    xs = [abs(rnd.gauss(0, 1.5)) for _ in range(997)]
    k = rc.widen_needed(xs)
    assert sum(x <= k for x in xs) / len(xs) >= 0.8
    assert sum(x <= k * (1 - 1e-12) for x in xs) / len(xs) < 0.8                  # 그보다 작으면 모자란다


def _regime_bars(seed, n=400, end="2026-11-27"):
    """하루 1% → 3%(255~314봉, 흔들림) → 0.8%(315~377봉, 가라앉음) → 4%(378봉~, 마지막 달).
    60일 변동성이 늦게 따라와, 가라앉은 달엔 범위가 넓고 마지막 달엔 좁다."""
    rnd = random.Random(seed)
    c, closes = 100.0, []
    for k in range(n):
        c *= math.exp(rnd.gauss(0, 0.01 if k < 255 else 0.03 if k < 315 else 0.008 if k < 378 else 0.04))
        closes.append(c)
    return pd.DataFrame({"Close": closes}, index=[d.date() for d in pd.bdate_range(end=end, periods=n)])


def test_recent_months_are_split_by_resolution_date_so_calm_and_wild_months_do_not_cancel():
    bars = {sid: _regime_bars(k) for k, sid in enumerate(["KR_005930", "KR_000660", "US_NVDA", "US_VOO"])}
    months = rc.evaluate_recent_ranges(bars, date(2025, 6, 1))
    edges = [(date(2026, 8, 27), date(2026, 9, 27)), (date(2026, 9, 27), date(2026, 10, 27)),
             (date(2026, 10, 27), date(2026, 11, 27))]            # 마지막 봉에서 달력으로 한 달씩, (앞, 뒤]
    assert len(months) == rc.RECENT_MONTHS == 3
    for mo, (lo, hi) in zip(months, edges):
        days = [d for d in bars["US_NVDA"].index if lo < d <= hi]
        assert (mo["from"], mo["through"]) == (days[0].isoformat(), days[-1].isoformat())
        for h in ("5", "20"):
            assert mo[h]["n"] == len(days) * len(bars)           # 결론 난 날 기준 — 발행일이 그 달 앞이어도 센다
            assert set(mo[h]["by_market"]) == set(mo[h]["widen80_by_market"]) == {"KR", "US"}
    calm, wild = months[0], months[-1]
    for h in ("5", "20"):
        assert calm[h]["cover80"] > 90 and calm[h]["widen80"] < 1      # 흔들린 뒤 가라앉은 달 — 범위가 넓었다
        assert wild[h]["cover80"] < 50 and wild[h]["widen80"] > 2      # 마지막 달 — 범위가 좁았다
        assert all(v > 2 for v in wild[h]["widen80_by_market"].values())
        # 석 달을 한 숫자로 묶으면 80% 근처로 보여 마지막 달을 가린다 — 그래서 달마다 낸다
        lumped = sum(mo[h]["cover80"] * mo[h]["n"] for mo in months) / sum(mo[h]["n"] for mo in months)
        assert abs(lumped - 80) < 5
    # 배수를 따로 검산 — 그만큼 넓히면 80%가 들고, 조금이라도 덜 넓히면 모자란다(2026-12-03 정의)
    lo, hi = (d.isoformat() for d in edges[-1])
    for h in (5, 20):
        rows = [r for r in rc._range_rows(bars, date(2025, 6, 1)) if r[2] == h and lo < r[6] <= hi]
        for m, mine in [(None, rows)] + [(m, [r for r in rows if r[0].startswith(m)]) for m in ("KR", "US")]:
            k = wild[str(h)]["widen80"] if m is None else wild[str(h)]["widen80_by_market"][m]
            inside = lambda x: sum(abs(r[5]) <= x * rc.Z80 * r[3] for r in mine) / len(mine)
            assert inside(k + 0.005) >= 0.8 > inside(k - 0.005)
        assert wild[str(h)]["cover80"] == round(sum(abs(r[5]) <= rc.Z80 * r[3] for r in rows) / len(rows) * 100, 1)


def test_months_back_keeps_the_day_or_the_months_last_day():
    assert rc._months_back(date(2026, 12, 3), 1) == date(2026, 11, 3)
    assert rc._months_back(date(2026, 1, 15), 2) == date(2025, 11, 15)
    assert rc._months_back(date(2026, 5, 31), 1) == date(2026, 4, 30)
    assert rc._months_back(date(2028, 3, 31), 1) == date(2028, 2, 29)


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
    assert [m["through"] for m in data["ranges_recent"]][-1] == "2026-11-27" and len(data["ranges_recent"]) == 3
    text = rc.format_summary(s)
    assert "판정:" in text and "과거 데이터로 다시 계산한 결과" in text and "~2026-11-27 결론: 5거래일" in text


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
