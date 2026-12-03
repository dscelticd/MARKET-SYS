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
