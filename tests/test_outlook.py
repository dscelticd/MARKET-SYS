"""
전망 섹션(app/engine/outlook.py) — 2026-12-01, 3단계

지켜야 할 것
  - 범위 계산이 과거 재구성(evaluate_ranges)과 같은 식이다 — 적중률을 그대로 옮겨 적을 수 있게
  - 방향을 말하지 않는다(범위는 지금 가격에서 위아래 같은 비율)
  - 지연·빈 날·이력 부족 종목은 범위를 지어내지 않고 이유를 적는다
  - 재구성 요약 파일이 없으면 적중률 없이 범위만, 있으면 시장별 적중률과 '자주 벗어남' 경고
  - 저장소에 올리는 요약에는 집계 숫자와 판정 문장만 있다(개인 정보·종목별 수치 없음)
네트워크는 쓰지 않는다.
"""
from __future__ import annotations

import json
import math
import random
import sys
import types
from datetime import date, datetime
from statistics import pstdev
from unittest.mock import patch

import pytest

from app.engine import outlook as ol

TARGET = {"kr_date": "2026-11-30", "us_date": "2026-11-30"}
TODAY = date(2026, 12, 1)


def _walk(n=120, seed=3):
    rnd = random.Random(seed)
    c, out = 100.0, []
    for _ in range(n):
        c *= math.exp(rnd.gauss(0, 0.02))
        out.append(c)
    return out


def test_sigma_matches_the_reconstruction_formula():
    c = _walk()
    lr = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
    i = len(c) - 1                                         # evaluate_ranges와 같은 첨자
    expected = pstdev(lr[i - 60:i]) * math.sqrt(60 / 59)
    assert ol.sigma_daily(c) == pytest.approx(expected, rel=1e-12)
    assert ol.sigma_daily(c[:60]) is None                  # 수익률 60개가 안 되면 내지 않는다


def test_range_is_symmetric_in_log_terms_and_touch_probability_is_sane():
    lo, hi = ol.price_range(100.0, 0.02, 5)
    assert math.log(100 / lo) == pytest.approx(math.log(hi / 100))
    w = ol.Z80 * 0.02 * math.sqrt(20)
    assert ol.touch_probability(100.0, 100.0 * math.exp(-w), 0.02, 20) == pytest.approx(0.2, abs=1e-3)
    assert ol.touch_probability(100.0, 101.0, 0.02, 20) == 1.0      # 이미 선 아래
    assert ol.touch_probability(100.0, None, 0.02, 20) is None


def _p(price, cur="USD", sigma=0.02, d="2026-11-30", **kw):
    row = {"price": price, "currency": cur, "sigma_60d": sigma, "data_date": d, "_mock": False}
    row.update(kw)
    return row


STOCKS = [{"id": "KR_005930", "name": "삼성전자", "sector": "반도체"},
          {"id": "US_CIEN", "name": "Ciena", "sector": "광통신"},
          {"id": "US_SNDK", "name": "SanDisk", "sector": "반도체"},
          {"id": "US_VST", "name": "Vistra", "sector": "전력"},
          {"id": "US_SPCX", "name": "SPCX", "sector": "우주"}]
CAL = {"generated_at": "2026-12-01T11:00:00", "period": {"start": "2024-11-30"},
       "ranges": {"5": {"all": 80.2, "KR": 79.9, "US": 80.5}, "20": {"all": 78.4, "KR": 75.0, "US": 81.5}},
       "entry": {"decided": 377, "win_rate": 40, "avg_r": 0.05, "avg_r_after_cost": 0.0},
       "exit": {"n": 1881, "hit_rate": 41.0, "same_day_base": 41.1},
       "verdicts": {"entry": "진입 참고 가격대의 성과는 0과 구분되지 않습니다",
                    "exit": "매도 신호는 같은 날 아무 종목이나 고른 것보다 나은 정보를 주지 못했습니다"}}
EVENTS = [{"date": "2026-12-10", "category": "earnings", "stock_id": "US_CIEN"},
          {"date": "2027-02-11", "category": "earnings", "stock_id": "US_SNDK"},     # 4주 밖
          {"date": "2026-12-22", "category": "ex_dividend", "stock_id": "US_VST"}]


def _section(price_data, cal=CAL, verdict="1·5·10·20거래일 모두 0과 구분되지 않습니다."):
    return ol.format_outlook_section(STOCKS, price_data, TARGET, EVENTS, cal, verdict, TODAY)


def test_section_rows_ranges_events_and_reasons():
    pdata = {"KR_005930": _p(98700.0, "KRW", 0.021),
             "US_CIEN": _p(150.0),
             "US_SNDK": _p(89.83, sigma=None, withheld=["technical", "support_resistance", "range"]),
             "US_VST": _p(126.87, d="2026-11-27"),
             "US_SPCX": _p(20.0, sigma=None)}
    s = _section(pdata)
    lo, hi = ol.price_range(98700.0, 0.021, 5)
    from app.engine.trade_levels import round_price
    assert f"| 삼성전자 | 98,700원 | {round_price(lo, 'KRW'):,.0f}원 ~ {round_price(hi, 'KRW'):,.0f}원 |" in s
    assert "| Ciena | $150.00 |" in s and "12/10 실적 발표 |" in s
    assert "| SanDisk | $89.83 | 보류(일봉 빈 날) | 보류(일봉 빈 날) |  |" in s   # 2/11 실적은 4주 밖
    assert "| Vistra | $126.87 | 지연(2026-11-27) | 지연(2026-11-27) | 12/22 배당락 |" in s
    assert "| SPCX | $20.00 | —(이력 부족) | —(이력 부족) |" in s


def test_hit_rates_and_past_performance_come_from_the_calibration():
    s = _section({"US_CIEN": _p(150.0)})
    assert "5거래일 80%(한국 80% · 미국 80%) · 20거래일 78%(한국 75% · 미국 82%)" in s
    assert "한국 20거래일 범위는 80%보다 자주 벗어났습니다" in s
    assert "- 등급·점수: 1·5·10·20거래일 모두 0과 구분되지 않습니다." in s
    assert "- 진입 참고 가격대의 성과는 0과 구분되지 않습니다 — 결론 377건, 목표 먼저 40%, 1회 평균 +0.05R(비용 가정 후 +0.00R)" in s
    assert "나은 정보를 주지 못했습니다 — 10거래일 뒤 하락 41.0%, 같은 날 아무 종목 41.1%" in s
    assert "2024-11-30부터" in s and "기준 2026-12-01" in s


def test_without_a_calibration_file_the_ranges_stay_but_no_hit_rates():
    s = _section({"US_CIEN": _p(150.0)}, cal=None, verdict=None)
    assert "| Ciena |" in s and "재구성 요약 파일이 없어 표시하지 않습니다" in s
    assert "### 지난 성적" not in s


def test_nothing_to_show_gives_an_empty_section():
    assert _section({}) == ""


def test_published_calibration_has_only_aggregates(tmp_path):
    from app.engine import reconstruct as rc
    summary = {"generated_at": "2026-12-01T11:00:00", "period": {"start": "2024-11-30"},
               "logic": {"fingerprint": "abc"}, "stocks": {"KR_005930": {"bars": 500}},
               "ranges": {"5": {"cover80": 80.2, "by_market": {"KR": 79.9, "US": 80.5}}},
               "entry": {"all": {"decided": 377, "win_rate": 40, "avg_r": 0.05, "avg_r_after_cost": 0.0,
                                 "unfilled": 248}, "by_stock": {"KR_005930": {"n": 9}}},
               "exit": {"n": 1881, "hit_rate": 41.0, "same_day_base": 41.1, "by_key": {}},
               "fidelity": {"entries": 4}, "verdicts": {"entry": "x"}}
    path = rc.publish_calibration(summary, tmp_path / "cal.json")
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["ranges"] == {"5": {"all": 80.2, "KR": 79.9, "US": 80.5}}
    assert data["stocks"] == 1 and "KR_005930" not in text and "avg_cost" not in text
    assert ol.load_calibration(path)["verdicts"] == {"entry": "x"}
    assert ol.load_calibration(tmp_path / "없음.json") is None


# ── 실적·배당락 일정 ─────────────────────────────────────────────────────────

def test_company_events_skip_etfs_and_korean_stocks_and_keep_four_weeks():
    from app.collectors import calendar_collector as cc
    cals = {"CIEN": {"Earnings Date": [date(2026, 12, 10)]},
            "NVDA": {"Ex-Dividend Date": datetime(2026, 12, 2, 0, 0), "Earnings Date": [date(2027, 2, 25)]},
            "SNDK": RuntimeError("야후 실패")}
    asked: list[str] = []

    class _T:
        def __init__(self, sym): self.sym = sym; asked.append(sym)
        @property
        def calendar(self):
            v = cals.get(self.sym, {})
            if isinstance(v, Exception):
                raise v
            return v

    m = types.ModuleType("yfinance"); m.Ticker = _T
    stocks = [{"id": "US_CIEN", "sector": "광통신"}, {"id": "US_NVDA", "sector": "반도체"},
              {"id": "US_SNDK", "sector": "반도체"}, {"id": "US_QQQ", "sector": "ETF"},
              {"id": "KR_005930", "sector": "반도체"}]
    with patch.dict(sys.modules, {"yfinance": m}), \
            patch.object(cc, "now_kst", return_value=datetime(2026, 12, 1, 7, 10)):
        ev = cc.get_us_company_events(stocks, days_ahead=28)
    assert [(e["date"], e["category"], e["stock_id"]) for e in ev] == [
        ("2026-12-02", "ex_dividend", "US_NVDA"), ("2026-12-10", "earnings", "US_CIEN")]
    assert set(asked) == {"CIEN", "NVDA", "SNDK"}            # ETF·국내 종목은 묻지 않는다


# ── 참고 가격대 표 ───────────────────────────────────────────────────────────

def test_trade_level_table_shows_the_stop_touch_probability():
    from app.reports.report_builder import format_trade_levels_section
    w = ol.Z80 * 0.02 * math.sqrt(20)
    entry = {"kind": "entry", "available": True, "name": "Ciena", "price": 150.0, "currency": "USD",
             "entry_low": 99.0, "entry_high": 101.0, "stop": 100.0 * math.exp(-w), "targets": [130.0],
             "target_basis": "저항 구간", "risk_reward": 2.5, "meets_bar": True, "distance_pct": -33.0,
             "sigma": 0.02}
    exit_ = {"kind": "exit", "name": "NVIDIA", "price": 150.0, "currency": "USD", "trailing_stop": 140.0,
             "signals": [], "sigma": None}
    below = {"kind": "exit", "name": "삼성전자", "price": 191700.0, "currency": "KRW", "trailing_stop": 197900.0,
             "signals": [], "sigma": 0.04}
    s = format_trade_levels_section({"US_CIEN": entry, "US_NVDA": exit_, "KR_005930": below}, {})
    assert "| 삼성전자 | 191,700원 | 197,900원 | 이미 아래 |" in s
    assert "| 손익비 | 손절선 도달(20일) |" in s and "| 2.5 ✅ | 약 20% |" in s
    assert "| NVIDIA | $150.00 | $140.00 | — | 유지 조건 충족 |" in s      # 변동성이 없으면 비운다


def test_pipeline_attaches_volatility_and_withheld_notes_to_trade_levels():
    from app.main import attach_price_context
    levels = {"US_CIEN": {"kind": "entry", "available": True},
              "US_SNDK": {"kind": "entry", "available": False, "reason": "변동성(ATR) 계산에 필요한 이력 부족"},
              "US_NVDA": {"kind": "exit"}}
    pdata = {"US_CIEN": {"sigma_60d": 0.021},
             "US_SNDK": {"sigma_60d": None, "withheld": ["technical"], "bar_gaps": ["2026-11-20"]},
             "US_NVDA": {"sigma_60d": 0.03, "withheld": ["technical"], "bar_gaps": ["a", "b"]}}
    attach_price_context(levels, pdata)
    assert levels["US_CIEN"]["sigma"] == 0.021 and "withheld" not in levels["US_CIEN"]
    assert levels["US_SNDK"]["reason"] == "일봉 빈 날 1일 — 지표 보류"
    assert levels["US_NVDA"]["withheld"] == "일봉 빈 날 2일 — 지표 보류" and levels["US_NVDA"]["sigma"] == 0.03
