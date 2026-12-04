"""
GitHub Actions 주석 상한 — 2026-12-04

실측: GitHub은 한 단계(step)에 주석을 종류별로 처음 10개만 남긴다. 2026-12-03 저녁 실행은 notice를
12개 냈고, 뒤에 낸 '참고 가격대 기록 복구'·'전망 채점'이 보이지 않았다(기록 자체는 정상 저장).
정확도 점검이 매 실행 6칸을 쓰고 있었다 — 이제 주석 하나로 낸다.
지켜야 할 것
  1) 여러 줄 메시지는 주석 하나로, 글자 그대로(%, 줄바꿈) 보인다
  2) 종류별 9개까지는 바로 내고, 그 뒤는 마지막 한 칸에 묶는다 — GitHub이 버리는 줄이 없다
  3) 실행이 실패로 끝나도 묶은 주석은 나간다
"""
from __future__ import annotations

import sys

import pytest

import app.main as m


def _github_keeps(out: str, cap: int = 10) -> list[tuple[str, str]]:
    """GitHub 러너가 남기는 주석 — 종류별 처음 cap개. 데이터는 러너와 같은 순서로 되돌린다."""
    kept, count = [], {}
    for line in out.splitlines():
        if not line.startswith("::"):
            continue
        level, _, data = line[2:].partition("::")
        count[level] = count.get(level, 0) + 1
        if count[level] <= cap:
            kept.append((level, data.replace("%0D", "\r").replace("%0A", "\n").replace("%25", "%")))
    return kept


@pytest.fixture
def actions(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(m, "_annotation_sent", {})
    monkeypatch.setattr(m, "_annotation_held", {})


def test_a_multi_line_message_is_one_annotation_shown_exactly(actions, capsys):
    msg = "정확도 점검 — 양수 41%, 기존 ±2%p 기준\n판정 — 글자 그대로 %0A·%25"
    m._gh_annotation("notice", msg)
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1                         # 워크플로 명령 한 줄
    assert _github_keeps(out) == [("notice", msg)]


def test_past_nine_a_level_is_held_and_sent_together_so_github_drops_nothing(actions, capsys):
    notes = [f"주석 {i}" for i in range(14)]
    for n in notes:
        m._gh_annotation("notice", n)
    m._gh_annotation("warning", "경고 하나")                    # 종류마다 따로 센다
    first = capsys.readouterr().out
    assert first.count("::notice::") == 9 and first.count("::warning::") == 1   # 열 번째 칸은 남겨 둔다
    m._flush_held_annotations()
    kept = _github_keeps(first + capsys.readouterr().out)
    notices = [t for lv, t in kept if lv == "notice"]
    assert len(notices) == 10
    assert notices[:9] == notes[:9]
    assert notices[9].splitlines()[1:] == notes[9:]          # 묶음 — 낸 순서 그대로
    assert ("warning", "경고 하나") in kept


def test_nine_or_fewer_go_out_as_they_come_and_nothing_is_added_at_the_end(actions, capsys):
    for i in range(9):
        m._gh_annotation("notice", f"n{i}")
    m._flush_held_annotations()
    assert [t for _, t in _github_keeps(capsys.readouterr().out)] == [f"n{i}" for i in range(9)]


def test_local_runs_print_no_annotations(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(m, "_annotation_sent", {})
    monkeypatch.setattr(m, "_annotation_held", {})
    for i in range(12):
        m._gh_annotation("notice", f"n{i}")
    m._flush_held_annotations()
    assert "::" not in capsys.readouterr().out


def test_held_annotations_still_go_out_when_the_run_fails(actions, monkeypatch, capsys):
    def failing_run(**kw):
        for i in range(11):
            m._gh_annotation("notice", f"n{i}")
        raise RuntimeError("수집 실패")

    monkeypatch.setattr(m, "run_pipeline", failing_run)
    monkeypatch.setattr(m, "_setup_logging", lambda: None)
    monkeypatch.setattr(m, "_force_utf8_console", lambda: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--report", "morning"])
    with pytest.raises(RuntimeError):
        m.main()
    kept = _github_keeps(capsys.readouterr().out)
    assert len(kept) == 10 and kept[-1][1].splitlines()[1:] == ["n9", "n10"]
