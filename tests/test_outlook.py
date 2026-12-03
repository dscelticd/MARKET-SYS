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


def _month(frm, thru, r5, r20):
    return {"from": frm, "through": thru, "ranges": {"5": r5, "20": r20}}


RECENT = {"from": "2026-09-01", "through": "2026-11-30", "months": [
    _month("2026-09-01", "2026-09-30", {"all": 94.5, "KR": 98.8, "US": 91.0, "widen": {"KR": 0.6, "US": 0.8}},
           {"all": 97.8, "KR": 100.0, "US": 96.0, "widen": {"KR": 0.5, "US": 0.7}}),
    _month("2026-10-01", "2026-10-30", {"all": 78.7, "KR": 85.6, "US": 73.6, "widen": {"KR": 0.9, "US": 1.2}},
           {"all": 91.2, "KR": 95.0, "US": 88.3, "widen": {"KR": 0.8, "US": 0.9}}),
    _month("2026-11-02", "2026-11-30", {"all": 64.8, "KR": 71.2, "US": 59.1, "widen": {"KR": 1.04, "US": 1.52}},
           {"all": 60.5, "KR": 76.8, "US": None, "widen": {"KR": 1.17, "US": 2.04}})]}


def test_recent_months_sit_right_after_the_two_year_rate_with_how_much_wider():
    s = _section({"US_CIEN": _p(150.0)}, cal={**CAL, "recent": RECENT})
    lines = s.splitlines()
    two_year = lines.index("- 이 범위에 실제로 들어온 비율(지난 2년 같은 방식): "
                           "5거래일 80%(한국 80% · 미국 80%) · 20거래일 78%(한국 75% · 미국 82%)")
    assert lines[two_year + 1:two_year + 10] == [
        "- 한국 20거래일 범위는 80%보다 자주 벗어났습니다 — 표의 범위보다 넓게 보세요.",
        "- 최근 3개월은 한 달씩 보면 이랬습니다(결론 난 날 기준):",
        "",                                        # 표 앞뒤 빈 줄 — 메일 변환기가 목록과 표를 나눈다
        "| 결론 난 기간 | 5거래일 범위 안 | 20거래일 범위 안 |",
        "|---|---|---|",
        "| 9/1~9/30 | 94% (한국 99 · 미국 91) | 98% (한국 100 · 미국 96) |",
        "| 10/1~10/30 | 79% (한국 86 · 미국 74) | 91% (한국 95 · 미국 88) |",
        "| 11/2~11/30 | 65% (한국 71 · 미국 59) | 60% (한국 77) |",
        "",
    ]
    # 가장 최근 달만, 1.1배 이상(반올림)만 — 한국 5거래일 1.04배는 적지 않는다. 앞선 달의 1.2배도 아니다
    assert lines[two_year + 10] == ("- 가장 최근 한 달(11/2~11/30)에 80%가 범위 안에 들려면 미국 5거래일 범위는"
                                    " 1.5배, 한국 20거래일 범위는 1.2배, 미국 20거래일 범위는 2.0배로 넓혀야"
                                    " 했습니다 — 요즘 같은 장에서는 표의 범위를 그만큼 넓게 보세요.")
    assert lines[two_year + 11].startswith("- 실적 발표·배당락이")


def test_no_widen_line_when_the_latest_month_needed_less_than_1_1_times():
    calm = json.loads(json.dumps({**RECENT, "months": RECENT["months"][:2]}))   # 10월: 미국 5거래일 1.2배
    s = _section({"US_CIEN": _p(150.0)}, cal={**CAL, "recent": calm})
    assert "| 10/1~10/30 | 79% (한국 86 · 미국 74) |" in s and "| 11/2~11/30 |" not in s
    assert "- 가장 최근 한 달(10/1~10/30)에 80%가 범위 안에 들려면 미국 5거래일 범위는 1.2배로 넓혀야 했습니다" in s
    calm["months"][1]["ranges"]["5"]["widen"]["US"] = 1.06                      # 반올림해 1.1배 — 적는다
    assert "들려면 미국 5거래일 범위는 1.1배로" in _section({"US_CIEN": _p(150.0)}, cal={**CAL, "recent": calm})
    calm["months"][1]["ranges"]["5"]["widen"]["US"] = 1.04                      # 1.0배 — 적지 않는다
    assert "넓혀야 했습니다" not in _section({"US_CIEN": _p(150.0)}, cal={**CAL, "recent": calm})


def test_recent_months_older_than_45_days_or_broken_are_left_out_but_the_section_stays():
    ok = {**RECENT, "through": "2026-10-17"}                     # 12/1에서 45일 — 아직 싣는다
    assert "- 최근 3개월은 한 달씩" in _section({"US_CIEN": _p(150.0)}, cal={**CAL, "recent": ok})
    old = {**RECENT, "through": "2026-10-16"}                    # 46일 — 더는 최근이 아니다
    for bad in (old, {**RECENT, "through": "언제"}, {**RECENT, "from": None}, {"through": "2026-11-30"},
                {**RECENT, "months": []}, {**RECENT, "months": [{"from": "2026-11-02"}]},
                {**RECENT, "months": [_month("2026-11-02", "2026-11-30", {"all": "69"}, {})]}, ["2026-11-30"]):
        s = _section({"US_CIEN": _p(150.0)}, cal={**CAL, "recent": bad})
        assert "최근 3개월" not in s and "가장 최근 한 달" not in s and "| 결론 난 기간 |" not in s
        assert "| Ciena |" in s and "(지난 2년 같은 방식): 5거래일 80%" in s and "### 지난 성적" in s
    assert ol.recent_calibration({**CAL, "recent": RECENT}, TODAY) is RECENT
    assert ol.recent_calibration({**CAL, "recent": old}, TODAY) is None
    assert ol.recent_calibration(None, TODAY) is None and ol.recent_calibration(["x"], TODAY) is None


def test_without_a_calibration_file_the_ranges_stay_but_no_hit_rates():
    s = _section({"US_CIEN": _p(150.0)}, cal=None, verdict=None)
    assert "| Ciena |" in s and "재구성 요약 파일이 없어 표시하지 않습니다" in s
    assert "### 지난 성적" not in s


def test_nothing_to_show_gives_an_empty_section():
    assert _section({}) == ""


def test_published_calibration_has_only_aggregates(tmp_path):
    from app.engine import reconstruct as rc
    h5 = {"n": 420, "cover80": 64.8, "by_market": {"KR": 71.2, "US": 59.1}, "widen80": 1.31,
          "widen80_by_market": {"KR": 1.04, "US": 1.52}}
    summary = {"generated_at": "2026-12-01T11:00:00", "period": {"start": "2024-11-30"},
               "logic": {"fingerprint": "abc"}, "stocks": {"KR_005930": {"bars": 500}},
               "ranges": {"5": {"cover80": 80.2, "by_market": {"KR": 79.9, "US": 80.5}},
                          "20": {"cover80": 78.4, "by_market": {"KR": 74.9, "US": 81.6}}},
               "ranges_recent": [{"from": "2026-09-04", "through": "2026-10-02", "5": {**h5, "cover80": 94.5}},
                                 {"from": "2026-11-04", "through": "2026-12-03", "5": h5,
                                  "20": {**h5, "cover80": 60.5}}],
               "entry": {"all": {"decided": 377, "win_rate": 40, "avg_r": 0.05, "avg_r_after_cost": 0.0,
                                 "unfilled": 248}, "by_stock": {"KR_005930": {"n": 9}}},
               "exit": {"n": 1881, "hit_rate": 41.0, "same_day_base": 41.1, "by_key": {}},
               "fidelity": {"entries": 4}, "verdicts": {"entry": "x"}}
    path = rc.publish_calibration(summary, tmp_path / "cal.json")
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["ranges"] == {"5": {"all": 80.2, "KR": 79.9, "US": 80.5}, "20": {"all": 78.4, "KR": 74.9, "US": 81.6}}
    cell = {"all": 64.8, "KR": 71.2, "US": 59.1, "n": 420, "widen": {"all": 1.31, "KR": 1.04, "US": 1.52}}
    assert data["recent"] == {"from": "2026-09-04", "through": "2026-12-03", "months": [
        {"from": "2026-09-04", "through": "2026-10-02", "ranges": {"5": {**cell, "all": 94.5}}},
        {"from": "2026-11-04", "through": "2026-12-03", "ranges": {"5": cell, "20": {**cell, "all": 60.5}}}]}
    assert data["stocks"] == 1 and "KR_005930" not in text and "avg_cost" not in text
    assert ol.calibration_from_summary({"ranges": {"5": {"cover80": 80.0}}})["recent"] is None   # 예전 결과
    assert "| 9/4~10/2 | 94% (한국 71 · 미국 59) | — |" in ol.format_outlook_section(        # 20거래일이 빈 달
        STOCKS, {"US_CIEN": _p(150.0)}, TARGET, [], data, None, date(2026, 12, 3))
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
