"""
등급 변화 알림을 보내는 기준 — 2026-12-31 사용자 결정

배경: 한 단계 변화도 모두 알리게 돼 있었는데, 알림 형식이 잘못돼 한 번도 전달되지 않아 몰랐다.
      2026-12-30에 형식을 고치면서 세어 보니 2026-12-01~29 기록 39번 중 37번에 평균 9.8종목이
      갈 상황이었고, 대부분 안전↔보통이었다. 중요한 변화만 보내면 13번에 평균 2.6종목이다.
기준
  1) 추천이 되거나 보통↔주의 경계를 넘으면 — 데이터 신뢰도가 70 이상일 때
  2) 위험이 되거나 두 단계 이상 바뀌면 — 신뢰도와 무관하게
  3) 새로 들어온 종목은 추천·주의·위험일 때만
"""
from __future__ import annotations

import pytest

from app.engine.history_tracker import HistoryTracker
from app.utils.telegram_notifier import TelegramNotifier


def _change(prev: str | None, curr: str) -> dict:
    direction = "신규" if prev is None else HistoryTracker._direction(prev, curr)
    return {"name": f"{prev}→{curr}", "prev_grade": prev, "curr_grade": curr,
            "direction": direction, "score_delta": 1.0}


def _sent(prev: str | None, curr: str, confidence: float) -> bool:
    return bool(TelegramNotifier._filter_significant([_change(prev, curr)], confidence))


@pytest.mark.parametrize("prev,curr", [("안전", "보통"), ("보통", "안전"), ("추천", "안전"), ("위험", "주의")])
def test_other_one_step_changes_are_not_sent(prev, curr):
    assert not _sent(prev, curr, 100)


@pytest.mark.parametrize("prev,curr", [("보통", "주의"), ("주의", "보통"), ("안전", "추천")])
def test_important_one_step_changes_need_reliable_data(prev, curr):
    assert _sent(prev, curr, 100) and _sent(prev, curr, 70)
    assert not _sent(prev, curr, 69)


@pytest.mark.parametrize("prev,curr", [
    ("주의", "위험"), ("보통", "위험"),                       # 위험이 됨
    ("안전", "주의"), ("주의", "안전"), ("보통", "추천"), ("추천", "보통"), ("위험", "보통"),   # 두 단계 이상
])
def test_danger_and_big_jumps_are_sent_even_when_data_is_weak(prev, curr):
    assert _sent(prev, curr, 100) and _sent(prev, curr, 30)


@pytest.mark.parametrize("curr,expected", [("추천", True), ("주의", True), ("위험", True), ("안전", False), ("보통", False)])
def test_new_stocks_are_sent_only_when_the_grade_stands_out(curr, expected):
    assert _sent(None, curr, 100) is expected


def test_only_the_important_ones_are_listed_and_nothing_is_sent_without_them(monkeypatch):
    n = TelegramNotifier()
    n.token = n.chat_id = "x"
    sent = []
    monkeypatch.setattr(n, "_send", lambda text: sent.append(text) or True)
    quiet = [_change("안전", "보통"), _change("보통", "안전"), _change("보통", "보통")]
    assert n.notify_grade_changes(quiet, 100, "evening") == 0 and sent == []
    assert n.notify_grade_changes(quiet + [_change("보통", "주의")], 100, "evening") == 1
    assert "보통→주의" in sent[0] and "안전" not in sent[0]
