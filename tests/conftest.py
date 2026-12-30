"""
테스트 공통 — 테스트는 네트워크를 쓰지 않는다.

모듈마다 만들어 두는 KIS 수집기(_kis_collector)는 만들어질 때 환경변수를 읽는다. app.main을
불러오면 .env가 환경변수로 올라오므로, 어떤 테스트 파일이 먼저 불리느냐에 따라 수집기가 '설정됨'이
되어 실제 KIS로 요청이 나갈 수 있었다(2026-12-03 미국 일봉 보충을 넣으며 확인 — 그때까지는 불리는
순서 덕에 미설정이었다). 테스트마다 '미설정'으로 고정하고, KIS가 필요한 테스트는 스스로 바꿔 쓴다.
"""
from __future__ import annotations

import importlib

import pytest

_MODULES = ("app.collectors.price_collector", "app.collectors.theme_scanner",
            "app.reports.chart_generator")


def _markdown_v2_problems(text: str) -> list[str]:
    """텔레그램 MarkdownV2 규칙(core.telegram.org/bots/api#markdownv2-style): `코드` 밖의 예약 문자는
    앞에 \\가 있어야 한다. 하나라도 어기면 메시지 전체가 400으로 거부된다."""
    out, open_marks, i = [], [], 0
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if open_marks and open_marks[-1] == "`":
            if c == "`":
                open_marks.pop()
        elif c in "*_`":
            open_marks.pop() if open_marks and open_marks[-1] == c else open_marks.append(c)
        elif c in "[]()~>#+-=|{}.!":
            out.append(f"{c!r} — {text[max(0, i - 10):i + 5]!r}")
        i += 1
    return out + [f"닫히지 않은 {m}" for m in open_marks]


@pytest.fixture
def markdown_v2_problems():
    """텔레그램에 보내지 않고 문구가 받아들여질지 본다 — 문제 목록을 돌려주는 함수."""
    return _markdown_v2_problems


@pytest.fixture(autouse=True)
def _no_real_kis(monkeypatch):
    for name in _MODULES:
        try:
            mod = importlib.import_module(name)
        except Exception:
            continue
        kis = getattr(mod, "_kis_collector", None)
        if kis is not None:
            monkeypatch.setattr(kis, "is_configured", lambda: False)
    yield
