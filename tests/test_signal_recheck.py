"""
청산 신호 재확인과 2026-12-13 기록 고침 테스트

- 배당락일 밤(한국 아침 브리핑)엔 야후가 배당 반영 전 가격을 준다. 같은 미국 장을 다시 계산한
  실행에서 사라진 가격 신호는 기록에서 빼고, 남는 신호가 없으면 기록을 무효로 돌린다.
- 정밀 점검에서 찾은 두 기록(SCHD 12/9 신호, 피에스케이 진입가 0원)은 한 번만 고친다.
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.engine.trade_level_tracker import RECORD_FIXES, TradeLevelTracker, apply_record_fixes

TEXT = {"trail": "추적 손절선($34.39) 이탈", "ma20": "20일선($35.31) 아래 마감",
        "resistance": "저항 구간 도달(남은 여력 +0.9%)", "rsi_hot": "RSI 과열(72)에서 음봉",
        "grade": "등급 하락(안전→보통)"}


def _lv(keys, date="2026-12-09", sid="US_SCHD", **extra):
    return {sid: {"kind": "exit", "name": "SCHD", "data_date": date, "price": 35.18,
                  "trailing_stop": 34.39, "signals": [TEXT[k] for k in keys],
                  "signal_keys": list(keys), **extra}}


def _p(date="2026-12-09", sid="US_SCHD", ma20=35.05, rsi=55.0, near=3.0):
    return {sid: {"data_date": date, "price": 35.18,
                  "technical": {"ma20": ma20, "rsi_14": rsi},
                  "candle_pattern": {"direction": "음봉"},
                  "support_resistance": {"nearest_resistance_pct": near}}}


def _first_look(t, keys, date="2026-12-09", sid="US_SCHD"):
    """아침 브리핑 — 그 장을 처음 계산해 새로 뜬 신호를 기록한다."""
    t.annotate_signals(_lv([], "2026-12-08", sid))           # 전날은 신호 없음
    lv = _lv(keys, date, sid)
    t.annotate_signals(lv)
    assert t.issue(lv) == 1
    return next(r for r in t.records if r["issued_on"] == date)


# ── 같은 거래일 재확인 ────────────────────────────────────────────────────────

def test_dividend_day_signal_that_vanishes_on_the_second_look_is_voided(tmp_path):
    """실측 2026-12-09 SCHD: 아침엔 배당 반영 전 20일선 $35.31로 '아래 마감'.
    같은 장을 다시 본 저녁엔 반영 가격 20일선 $35.05 — 종가 $35.18이 위라 신호가 없다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    r = _first_look(t, ["ma20"])
    evening = _lv([])
    t.annotate_signals(evening)
    notes = t.recheck_price_signals(evening, _p())
    assert r["status"] == "void" and r["voided_status"] == "pending"
    assert r["signals"] == [] and r["dropped_signals"] == [TEXT["ma20"]]
    assert "배당" in r["void_reason"]
    assert len(notes) == 1 and "기록 무효" in notes[0] and "2026-12-09" in notes[0]
    assert t.issue(evening) == 0                                # 같은 날 기록을 새로 내지 않는다
    t.update({"US_SCHD": {"data_date": "2026-12-10",
                          "day_ohlc": {"open": 35.0, "high": 35.2, "low": 34.3, "close": 34.35}}},
             now=datetime(2026, 12, 11, 7, 10))
    assert r["status"] == "void" and r["age"] == 0              # 무효 기록은 평가하지 않는다


def test_only_the_vanished_price_signal_is_dropped(tmp_path):
    t = TradeLevelTracker(tmp_path / "lv.json")
    r = _first_look(t, ["trail", "ma20"])
    notes = t.recheck_price_signals(_lv(["trail"]), _p())
    assert r["status"] == "pending"
    assert r["signals"] == [TEXT["trail"]] and r["signal_keys"] == ["trail"]
    assert r["dropped_signals"] == [TEXT["ma20"]] and "신호에서 뺌" in notes[0]


def test_exit_records_keep_the_signal_kinds(tmp_path):
    t = TradeLevelTracker(tmp_path / "lv.json")
    r = _first_look(t, ["trail", "grade"])
    assert r["signal_keys"] == ["trail", "grade"]
    assert r["signals"] == [TEXT["trail"], TEXT["grade"]]


def test_a_grade_drop_is_left_alone(tmp_path):
    """등급에는 뉴스·거시처럼 실행마다 바뀌는 입력이 섞여 있다 — 다시 계산해 사라져도 그대로 둔다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    r = _first_look(t, ["grade", "ma20"])
    t.recheck_price_signals(_lv([]), _p())
    assert r["status"] == "pending" and r["signals"] == [TEXT["grade"]]


def test_korean_stocks_are_not_rechecked(tmp_path):
    """한국은 저녁(야후)과 아침(KIS) 출처가 달라 어느 쪽이 맞는지 가릴 수 없다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    r = _first_look(t, ["ma20"], sid="KR_A")
    assert t.recheck_price_signals(_lv([], sid="KR_A"), _p(sid="KR_A")) == []
    assert r["status"] == "pending" and r["signals"] == [TEXT["ma20"]]


@pytest.mark.parametrize("keys, lv_extra, p_kw", [
    (["ma20"], {"withheld": "일봉 빈 날 1일 — 지표 보류"}, {}),
    (["ma20"], {}, {"ma20": None}),
    (["trail"], {"trailing_stop": None}, {}),
    (["rsi_hot"], {}, {"rsi": None}),
    (["resistance"], {}, {"near": None}),
])
def test_a_missing_indicator_is_not_a_vanished_signal(tmp_path, keys, lv_extra, p_kw):
    """지표가 비어서 신호가 안 뜬 것은 가격이 정정돼 사라진 것이 아니다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    r = _first_look(t, keys)
    assert t.recheck_price_signals(_lv([], **lv_extra), _p(**p_kw)) == []
    assert r["status"] == "pending" and r["signals"] == [TEXT[k] for k in keys]


def test_a_later_trading_day_is_not_a_second_look(tmp_path):
    """다음 장에 신호가 사라진 것은 정정이 아니라 가격이 움직인 것이다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    r = _first_look(t, ["ma20"])
    assert t.recheck_price_signals(_lv([], date="2026-12-10"), _p(date="2026-12-10")) == []
    assert r["status"] == "pending"


def test_old_records_are_matched_by_their_wording(tmp_path):
    """신호 종류를 남기기 전 기록(실제 SCHD 12/9 기록 모양)은 문구로 종류를 찾는다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    t.records = [{"stock_id": "US_SCHD", "name": "SCHD", "kind": "exit", "issued_on": "2026-12-09",
                  "price_at_signal": 35.18, "signals": ["20일선($35.31) 아래 마감"],
                  "status": "pending", "age": 0}]
    t.recheck_price_signals(_lv([]), _p())
    assert t.records[0]["status"] == "void"


def test_the_corrected_state_carries_to_the_next_day(tmp_path):
    """다시 계산한 상태(신호 없음)에서 다음 장을 이어 본다 — 실측 SCHD 12/10의 20일선은 신규였다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    _first_look(t, ["ma20"])
    evening = _lv([])
    t.annotate_signals(evening)
    t.recheck_price_signals(evening, _p())
    nxt = _lv(["ma20"], date="2026-12-10")
    t.annotate_signals(nxt)
    assert nxt["US_SCHD"]["new_signal_keys"] == ["ma20"]
    assert t.issue(nxt) == 1


# ── 2026-12-13 기록 고침 ──────────────────────────────────────────────────────

def _schd_exit(**kw):
    return {"stock_id": "US_SCHD", "name": "SCHD", "kind": "exit", "issued_on": "2026-12-09",
            "price_at_signal": 35.18, "signals": ["20일선($35.31) 아래 마감"],
            "status": "pending", "age": 2, "last_eval": "2026-12-11", **kw}


def _psk_entry(**kw):
    return {"stock_id": "KR_319660", "name": "피에스케이", "kind": "entry", "issued_on": "2026-11-16",
            "entry_low": 72500.0, "entry_high": 77600.0, "stop": 62300.0, "target1": 135800.0,
            "status": "active", "age": 19, "last_eval": "2026-12-11",
            "filled_on": "2026-11-23", "fill_price": 0.0, **kw}


def test_the_two_records_found_on_dec_13_are_fixed_once(tmp_path):
    t = TradeLevelTracker(tmp_path / "lv.json")
    next_day = _schd_exit(issued_on="2026-12-10", signals=["추적 손절선($34.39) 이탈"])
    t.records = [_schd_exit(), _psk_entry(), next_day]
    assert apply_record_fixes(t) == [fx["tag"] for fx in RECORD_FIXES]
    schd, psk, other = t.records
    assert schd["status"] == "void" and schd["voided_status"] == "pending"
    assert "$35.05" in schd["void_reason"]
    assert psk["fill_price"] == 77000.0 and psk["status"] == "active" and "r_multiple" not in psk
    assert other["status"] == "pending"                          # 다음 날 기록은 그대로
    assert apply_record_fixes(t) == []                           # 한 번만
    t.save()
    assert TradeLevelTracker(tmp_path / "lv.json").repairs == t.repairs   # 다음 실행에도 '이미 함'


def test_the_fixed_entry_concludes_with_an_r_multiple(tmp_path):
    """12/14 저녁 20거래일 만기 — 진입가가 0원이면 R이 빈 채 '기한 만료'로 남는다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    t.records = [_psk_entry()]
    apply_record_fixes(t)
    t.update({"KR_319660": {"data_date": "2026-12-14",
                            "day_ohlc": {"open": 78200, "high": 79000, "low": 77000, "close": 78100}}},
             now=datetime(2026, 12, 14, 20, 30))
    r = t.records[0]
    assert r["status"] == "expired_open" and r["exit_price"] == 78100
    assert r["r_multiple"] == pytest.approx((78100 - 77000) / (77000 - 62300), abs=0.01)


def test_the_fill_fix_recomputes_r_after_the_record_has_concluded(tmp_path):
    """고침이 결론 뒤에 돌아도 R을 다시 낸다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    t.records = [_psk_entry(status="expired_open", resolved_on="2026-12-14",
                            exit_price=78100.0, r_multiple=None)]
    apply_record_fixes(t)
    assert t.records[0]["fill_price"] == 77000.0
    assert t.records[0]["r_multiple"] == pytest.approx(0.07, abs=0.01)


def test_healthy_or_missing_records_are_left_alone(tmp_path):
    """맞는 기록이 없거나 이미 멀쩡하면 손대지 않고 꼬리표만 남긴다."""
    t = TradeLevelTracker(tmp_path / "lv.json")
    t.records = [_psk_entry(fill_price=76000.0)]
    assert apply_record_fixes(t) == []
    assert t.records[0]["fill_price"] == 76000.0
    assert len(t.repairs) == len(RECORD_FIXES)
