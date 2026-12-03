"""
미국 종목 빈 날을 KIS 확정 일봉으로 채우기 — 2026-12-03

실측: SanDisk 분할(11/20) 뒤 클라우드의 야후 일봉에 6~7거래일이 계속 빠져 아침마다 지표 보류, 저녁마다
지연이었다. KIS 해외 기간별시세(HHDFS76240000)에는 같은 날 봉이 있고 값이 야후 확정치와 같았다.
  - KIS의 가장 최근 행은 확정치가 아니다(12/2 마감 3시간 뒤: 종가 87.73 vs 정규장 90.07) — 빼고 쓴다
  - 수정주가는 가격만 반영(분할 전 거래량은 분할 전 주식 수), 배당 반영 기준이 다를 수 있다(NVIDIA 0.16%)
지켜야 할 것: 겹치는 날로 기준을 맞출 수 있을 때만, 빠진 날만, 확정된 행으로 채운다.
네트워크는 쓰지 않는다 — KIS와 야후 모두 가짜로 바꾼다.
"""
from __future__ import annotations

import sys
import types
from unittest.mock import patch

import pytest

pd = pytest.importorskip("pandas")

from app.collectors import kis_collector as kc  # noqa: E402
from app.collectors import price_collector as pc  # noqa: E402

TARGET = "2026-12-02"


def _frame(end=TARGET, n=120, drop=(), nan=(), scale=1.0, split=None):
    """값은 날짜로 정한다 — 끝 날짜가 다른 두 표도 같은 날엔 같은 값이다."""
    idx = pd.bdate_range(end=end, periods=n)
    o = [d.toordinal() for d in idx]
    closes = [(100.0 + (x % 9) - (x % 4) * 0.7) * scale for x in o]
    df = pd.DataFrame({"Open": closes, "High": [c * 1.01 for c in closes], "Low": [c * 0.99 for c in closes],
                       "Close": closes, "Volume": [2_000_000 + (x % 5) * 1000 for x in o],
                       "Stock Splits": [0.0] * n}, index=idx.tz_localize("America/New_York"))
    if split:
        df.loc[df.index.strftime("%Y-%m-%d") == split[0], "Stock Splits"] = split[1]
    df = df[~df.index.strftime("%Y-%m-%d").isin(list(drop))]
    for d in nan:
        df.loc[df.index.strftime("%Y-%m-%d") == d, ["Open", "High", "Low", "Close"]] = float("nan")
    return df


def _kis_bars(full, price_div=1.0, vol_div=None):
    """완전한 일봉 → KIS 확정 행(가장 최근 행은 이미 뺀 상태와 같게 만든다)."""
    out = []
    for ix, r in full.iterrows():
        d = ix.strftime("%Y-%m-%d")
        v = r["Volume"] / (vol_div(d) if vol_div else 1)
        out.append({"date": d, "open": r["Open"] / price_div, "high": r["High"] / price_div,
                    "low": r["Low"] / price_div, "close": r["Close"] / price_div, "volume": int(v)})
    return out


# ── 채우기 규칙 ───────────────────────────────────────────────────────────────

def test_missing_and_empty_close_days_are_filled_on_the_yahoo_basis():
    full = _frame()
    yahoo = _frame(drop=("2026-11-23", "2026-11-24"), nan=("2026-11-20",))
    out, filled, note = pc._kis_us_fill(yahoo, _kis_bars(full, price_div=1.0016), TARGET, [])
    assert filled == ["2026-11-20", "2026-11-23", "2026-11-24"] and "가격 비율 1.0016" in note
    got = out[out.index.strftime("%Y-%m-%d") == "2026-11-23"]["Close"].iloc[0]
    want = full[full.index.strftime("%Y-%m-%d") == "2026-11-23"]["Close"].iloc[0]
    assert got == pytest.approx(want, rel=1e-9)                         # 야후 기준으로 맞췄다
    assert str(out.index.tz) == "America/New_York" and out.index.is_monotonic_increasing
    assert out["Close"].notna().all() and len(out) == len(full)         # 빈 자리 행은 바뀌고 중복 없음


def test_a_basis_change_inside_the_window_means_no_fill():
    full = _frame()
    kis = _kis_bars(full)
    for b in kis:
        if b["date"] < "2026-11-10":                                     # 배당락 전후로 기준이 갈린다
            for k in ("open", "high", "low", "close"):
                b[k] *= 1.004
    out, filled, note = pc._kis_us_fill(_frame(drop=("2026-11-23",)), kis, TARGET, [])
    assert filled == [] and "가격 기준이 어긋남" in note


def test_too_few_overlapping_days_means_no_fill():
    full = _frame(n=10)
    out, filled, note = pc._kis_us_fill(_frame(n=10, drop=tuple(
        ix.strftime("%Y-%m-%d") for ix in full.index[:7])), _kis_bars(full), TARGET, [])
    assert filled == [] and "겹치는 날 부족" in note


def test_volume_before_a_split_is_scaled_to_post_split_shares():
    split = ("2026-11-20", 8.0)
    full = _frame(split=split)
    before = lambda d: 8.0 if d < split[0] else 1.0                      # KIS 거래량은 분할 전 주식 수
    yahoo = _frame(split=split, drop=("2026-11-19",))
    out, filled, _ = pc._kis_us_fill(yahoo, _kis_bars(full, vol_div=before), TARGET,
                                     [{"date": split[0], "ratio": 8.0}])
    assert filled == ["2026-11-19"]
    v = out[out.index.strftime("%Y-%m-%d") == "2026-11-19"]["Volume"].iloc[0]
    assert v == pytest.approx(full[full.index.strftime("%Y-%m-%d") == "2026-11-19"]["Volume"].iloc[0], rel=1e-6)


def test_days_after_the_target_or_off_calendar_are_not_filled():
    full = _frame(end="2026-12-04")                                     # 평일마다 봉 — 11/26(휴장)도 있다
    out, filled, _ = pc._kis_us_fill(_frame(end="2026-12-01", drop=("2026-11-26",)), _kis_bars(full), TARGET, [])
    assert filled == ["2026-12-02"]                                      # 12/3·12/4(대상일 뒤), 11/26(추수감사절) 제외


# ── KIS 응답 ──────────────────────────────────────────────────────────────────

def _resp(rows):
    r = types.SimpleNamespace(status_code=200)
    r.raise_for_status = lambda: None
    r.json = lambda: {"rt_cd": "0", "msg1": "정상처리", "output2": rows}
    return r


def _row(d, c, v=1000):
    return {"xymd": d.replace("-", ""), "open": str(c), "high": str(c + 1), "low": str(c - 1),
            "clos": str(c), "tvol": str(v)}


def test_the_latest_kis_row_is_never_used_and_rows_come_back_oldest_first(monkeypatch):
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append(params["EXCD"])
        return _resp([_row("2026-12-02", 87.73), _row("2026-12-01", 93.87), _row("2026-11-30", 89.83)])

    k = kc.KISCollector()
    monkeypatch.setattr(k, "get_token", lambda: "t")
    monkeypatch.setattr(kc.requests, "get", fake_get)
    bars = k.fetch_us_daily_bars("SNDK")
    assert [b["date"] for b in bars] == ["2026-11-30", "2026-12-01"]      # 12/2(가장 최근 행) 제외
    assert bars[-1]["close"] == 93.87 and calls == ["NAS"]


def test_an_unknown_symbol_tries_each_exchange_until_one_answers(monkeypatch):
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append(params["EXCD"])
        return _resp([_row("2026-12-02", 10.0), _row("2026-12-01", 9.0)] if params["EXCD"] == "AMS" else [])

    k = kc.KISCollector()
    monkeypatch.setattr(k, "get_token", lambda: "t")
    monkeypatch.setattr(kc.requests, "get", fake_get)
    monkeypatch.setattr(kc, "_US_EXCHANGE", dict(kc._US_EXCHANGE))
    assert len(k.fetch_us_daily_bars("NEWETF")) == 1 and calls == ["NAS", "NYS", "AMS"]
    k.fetch_us_daily_bars("NEWETF")
    assert calls[-1] == "AMS" and len(calls) == 4                         # 찾은 거래소를 기억한다


# ── 수집기 연결 ───────────────────────────────────────────────────────────────

SPLIT = {"date": "2026-11-20", "ratio": 8.0}


def test_an_unknown_split_means_no_fill_rather_than_wrong_volumes():
    full = _frame(split=("2026-11-20", 8.0))
    yahoo = full[full.index.strftime("%Y-%m-%d") <= "2026-11-19"]                 # 분할을 아무도 모른다
    kis = _FakeKIS(_kis_bars(full[full.index.strftime("%Y-%m-%d") < TARGET], vol_div=_PRE_SPLIT))
    p = _collect(yahoo, kis)
    assert p["kis_filled"] == [] and "거래량 기준이 어긋남" in p["kis_fill_note"]
    assert p["data_date"] == "2026-11-19"


def _PRE_SPLIT(d):
    return 8.0 if d < "2026-11-20" else 1.0      # 실제 KIS처럼 분할 전 날짜는 분할 전 주식 수


class _FakeKIS:
    def __init__(self, bars):
        self.bars, self.asked = bars, []

    def is_configured(self):
        return True

    def fetch_us_daily_bars(self, symbol):
        self.asked.append(symbol)
        return self.bars

    def us_latest_close(self, symbol, date):
        return None                                   # 가장 최근 행으로 확인해 줄 값이 없는 경우


def _collect(frame, kis, sid="US_SNDK", target=TARGET, known_splits=()):
    class _T:
        def __init__(self, sym): pass
        def history(self, **kw): return frame
        @property
        def fast_info(self): return types.SimpleNamespace(year_high=1.0, year_low=1.0, market_cap=1.0)
        def get_info(self): raise RuntimeError("미사용")
        def get_analyst_price_targets(self, *a, **k): raise RuntimeError("미사용")

    m = types.ModuleType("yfinance"); m.Ticker = _T
    with patch.dict(sys.modules, {"yfinance": m}), patch.object(pc, "_kis_collector", kis),             patch.object(pc, "_known_splits", lambda _sid: list(known_splits)):
        c = pc.PriceCollector(); c.use_mock = False
        return c.collect([sid], target={"KR": target, "US": target})[sid]


def test_the_sandisk_case_gets_a_full_window_and_its_indicators_back():
    full = _frame(split=("2026-11-20", 8.0))
    post = ("2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01")
    yahoo = _frame(split=("2026-11-20", 8.0), drop=post, nan=("2026-11-20",))     # 클라우드 응답과 같은 모양
    kis = _FakeKIS(_kis_bars(full[full.index.strftime("%Y-%m-%d") < TARGET], vol_div=_PRE_SPLIT))  # 12/2 행 없음
    p = _collect(yahoo, kis)
    assert p["kis_filled"] == ["2026-11-20", *post] and p["bar_gaps"] == []
    assert not p.get("withheld") and p["technical"]["rsi_14"] is not None
    assert p["data_date"] == TARGET and p["price_source"] == "yfinance"           # 대상일은 야후에 있었다


def test_a_stale_evening_moves_up_to_the_last_confirmed_kis_day():
    full = _frame(split=("2026-11-20", 8.0))
    yahoo = full[full.index.strftime("%Y-%m-%d") <= "2026-11-19"]                 # 저녁: 11/19에 멈춤
    kis = _FakeKIS(_kis_bars(full[full.index.strftime("%Y-%m-%d") < TARGET], vol_div=_PRE_SPLIT))
    p = _collect(yahoo, kis, known_splits=[SPLIT])              # 응답엔 분할 행이 없다 — 저장된 기록
    assert p["price_source"] == "stale" and p["data_date"] == "2026-12-01"        # 11/19 → 12/1
    assert p["kis_filled"][-1] == "2026-12-01"


def test_kis_supplies_the_target_bar_when_it_is_confirmed():
    full = _frame(split=("2026-11-20", 8.0))
    yahoo = full[full.index.strftime("%Y-%m-%d") <= "2026-11-19"]
    kis = _FakeKIS(_kis_bars(full, vol_div=_PRE_SPLIT))                           # 대상일 뒤 행이 생긴 뒤
    p = _collect(yahoo, kis, known_splits=[SPLIT])
    assert p["price_source"] == "kis" and p["data_date"] == TARGET


def test_a_failing_confirmation_lookup_does_not_turn_the_stock_missing():
    full = _frame(split=("2026-11-20", 8.0))
    yahoo = full[full.index.strftime("%Y-%m-%d") <= "2026-11-19"]

    class _Broken(_FakeKIS):
        def us_latest_close(self, symbol, date):
            raise RuntimeError("조회 실패")

    p = _collect(yahoo, _Broken(_kis_bars(full[full.index.strftime("%Y-%m-%d") < TARGET], vol_div=_PRE_SPLIT)),
                 known_splits=[SPLIT])
    assert not p.get("missing") and p["price_source"] == "stale" and p["data_date"] == "2026-12-01"


def test_complete_yahoo_data_never_asks_kis_and_korean_stocks_never_do():
    kis = _FakeKIS([])
    _collect(_frame(), kis)
    assert kis.asked == []


def test_quality_line_reports_the_fill_without_calling_it_degraded():
    from app.main import summarize_run_quality
    pdata = {"US_SNDK": {"data_date": TARGET, "price_source": "yfinance", "_mock": False,
                         "kis_filled": ["2026-11-20", "2026-11-23"]}}
    line, degraded = summarize_run_quality(pdata, {}, {"kr_date": "2026-12-03", "us_date": TARGET})
    assert "KIS 보충 1(US_SNDK 2일)" in line and degraded is False


# ── 저녁(뉴욕 장 전): 야후 공식 종가를 KIS 가장 최근 행으로 확인 ─────────────────

def _info_ticker(**over):
    from datetime import datetime as _dt, timezone as _tz
    ts = int(_dt(2026, 12, 2, 21, 0, tzinfo=_tz.utc).timestamp())          # 12/2 16:00 ET
    info = {"marketState": "PRE", "regularMarketPrice": 90.07, "regularMarketPreviousClose": 93.87,
            "regularMarketTime": ts, "regularMarketOpen": 89.0, "regularMarketDayHigh": 92.8,
            "regularMarketDayLow": 86.01, "regularMarketVolume": 117_051_960,
            "exchangeTimezoneName": "America/New_York"}
    info.update(over)
    return types.SimpleNamespace(get_info=lambda: info)


def test_pre_market_official_close_needs_a_matching_kis_close():
    f = pc._official_close_from_info
    assert f(_info_ticker(), TARGET, 93.87) is None                                  # 확인값 없음 → 예전처럼 거절
    assert f(_info_ticker(), TARGET, 93.87, confirm_close=87.73) is None             # 다른 값(시간외 가격) → 거절
    bar = f(_info_ticker(), TARGET, 93.87, confirm_close=90.07)
    assert bar and bar["Close"] == 90.07 and bar["Volume"] == 117_051_960
    assert f(_info_ticker(marketState="REGULAR"), TARGET, 93.87, confirm_close=90.07) is None   # 장중은 무조건 거절


def test_the_latest_kis_close_is_only_offered_for_its_own_date(monkeypatch):
    k = kc.KISCollector()
    monkeypatch.setattr(k, "get_token", lambda: "t")
    monkeypatch.setattr(kc.requests, "get", lambda *a, **kw: _resp(
        [_row("2026-12-02", 90.07), _row("2026-12-01", 93.87)]))
    k.fetch_us_daily_bars("SNDK")
    assert k.us_latest_close("SNDK", "2026-12-02") == 90.07
    assert k.us_latest_close("SNDK", "2026-12-01") is None and k.us_latest_close("NVDA", "2026-12-02") is None


def test_a_stale_sandisk_evening_becomes_fresh_when_both_sources_agree():
    full = _frame(split=("2026-11-20", 8.0))
    yahoo = full[full.index.strftime("%Y-%m-%d") <= "2026-11-19"]                 # 저녁: 11/19에 멈춤
    prev = float(full[full.index.strftime("%Y-%m-%d") == "2026-12-01"]["Close"].iloc[0])

    class _KIS(_FakeKIS):
        def us_latest_close(self, symbol, date):
            return 90.07 if date == TARGET else None

    kis = _KIS(_kis_bars(full[full.index.strftime("%Y-%m-%d") < TARGET], vol_div=_PRE_SPLIT))

    class _T:
        def __init__(self, sym): pass
        def history(self, **kw): return yahoo
        @property
        def fast_info(self): return types.SimpleNamespace(year_high=1.0, year_low=1.0, market_cap=1.0)
        def get_info(self): return _info_ticker(regularMarketPreviousClose=prev).get_info()
        def get_analyst_price_targets(self, *a, **k): raise RuntimeError("미사용")

    m = types.ModuleType("yfinance"); m.Ticker = _T
    with patch.dict(sys.modules, {"yfinance": m}), patch.object(pc, "_kis_collector", kis), \
            patch.object(pc, "_known_splits", lambda _sid: [SPLIT]):
        c = pc.PriceCollector(); c.use_mock = False
        p = c.collect(["US_SNDK"], target={"KR": TARGET, "US": TARGET})["US_SNDK"]
    assert p["price_source"] == "info" and p["data_date"] == TARGET and p["price"] == 90.07
    assert p["bar_gaps"] == [] and not p.get("withheld")
