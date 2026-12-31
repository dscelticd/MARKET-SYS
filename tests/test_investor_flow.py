"""
수급(외국인/기관/개인 순매매) — 예비 출처(네이버)와 표시 테스트

배경: 수급은 KIS 공식 API가 1순위이고, KIS가 응답하지 않거나 미설정이면 네이버 증권에서 받는다.
      네이버는 finance.naver.com/item/frgn.naver 표를 읽었는데 그 주소가 새 화면으로 넘어가면서
      조용히 끊겼다. KIS가 멈춘 날에만 쓰는 경로라, 2026-12-30 아침 KIS 장애를 살펴보고서야
      드러났다(그대로였다면 그런 날 국내 종목의 수급이 모두 빠졌다).

지켜야 할 것
  1) 새 주소의 값을 부호까지 그대로 읽고, 개인은 추정하지 않고 집계값을 쓴다
  2) 대상일 뒤의 값은 쓰지 않고, 며칠째 멈춘 값이나 이상한 응답은 실패로 본다
  3) KIS가 멈추면 네이버로 이어지고, 둘 다 실패하면 지어내지 않고 비워 둔다
  4) 리포트에는 출처를 적는다 — 네이버 값을 "실측"이나 "추정"으로 적지 않는다
  5) KIS가 정상인 날에도 네이버가 살아 있는지 한 종목으로 확인하고, 끊겼으면 실행 기록에 남긴다
네트워크는 쓰지 않는다.
"""
from __future__ import annotations

import inspect
import sys
import types
from unittest.mock import MagicMock

import pytest
import requests

import app.collectors.price_collector as pc
import app.main as main
from app.collectors.kis_collector import KISUnavailable
from app.main import check_kr_investor_flow_failure_rate
from app.reports.report_builder import _SHARED_NARRATION_RULES, _format_investor_flow_block


def _day(bizdate, foreign, organ, individual) -> dict:
    return {"itemCode": "005930", "bizdate": bizdate, "foreignerPureBuyQuant": foreign,
            "foreignerHoldRatio": "46.60%", "organPureBuyQuant": organ,
            "individualPureBuyQuant": individual, "closePrice": "111,500"}


# 첫 행은 2026-12-29 삼성전자의 실제 값. 세 주체의 합이 0이 아니라서(기타법인 등이 따로 있다)
# 개인을 -(기관+외국인)으로 추정하면 다른 값이 된다.
ROWS = [
    _day("20261229", "-2,039,941", "+141,619", "+2,022,634"),
    _day("20261228", "+100", "-30", "-60"),
    _day("20261224", "+200", "-40", "-150"),
    _day("20261223", "-5", "+5", "0"),
    _day("20261222", "1", "2", "3"),
    _day("20261221", "+1,000,000", "+2,000,000", "+3,000,000"),
]


@pytest.fixture
def naver(monkeypatch):
    """네이버 대신 answer를 돌려준다. calls에 부른 내용이 남는다."""
    server = types.SimpleNamespace(answer=ROWS, status=None, calls=[])

    def get(url, **kwargs):
        server.calls.append((url, kwargs))
        resp = MagicMock()
        if server.status:
            resp.raise_for_status.side_effect = requests.HTTPError(server.status)
        if isinstance(server.answer, Exception):
            resp.json.side_effect = server.answer
        else:
            resp.json.return_value = server.answer
        return resp

    monkeypatch.setattr(pc.requests, "get", get)
    return server


# ── 1) 값 읽기 ───────────────────────────────────────────────────────────────

def test_reads_signed_share_counts_from_the_new_address(naver):
    flow = pc._fetch_investor_flow("005930", "2026-12-29")
    (url, kwargs), = naver.calls
    assert url == "https://m.stock.naver.com/api/stock/005930/trend"
    assert kwargs["params"]["pageSize"] >= 20 and kwargs["timeout"] <= 10
    assert flow["_mock"] is False and flow["_source"] == "naver"
    assert flow["foreign_net_3d"] == -2_039_941 + 100 + 200
    assert flow["institution_net_3d"] == 141_619 - 30 - 40
    assert flow["foreign_net_5d"] == -2_039_941 + 100 + 200 - 5 + 1
    assert flow["institution_net_5d"] == 141_619 - 30 - 40 + 5 + 2


def test_individual_is_the_reported_figure_not_a_residual(naver):
    flow = pc._fetch_investor_flow("005930", "2026-12-29")
    assert flow["individual_net_5d"] == 2_022_634 - 60 - 150 + 0 + 3
    assert flow["individual_net_5d"] != -(flow["foreign_net_5d"] + flow["institution_net_5d"])
    assert not [k for k in flow if k.endswith("_est")]


def test_order_of_the_rows_does_not_matter(naver):
    expected = pc._fetch_investor_flow("005930", "2026-12-29")
    naver.answer = ROWS[::-1]
    assert pc._fetch_investor_flow("005930", "2026-12-29") == expected


def test_without_a_target_the_latest_days_are_used(naver):
    """상태 점검(app/healthcheck.py)은 대상일 없이 부른다."""
    assert pc._fetch_investor_flow("005930")["foreign_net_3d"] == -2_039_941 + 100 + 200


# ── 2) 날짜와 이상한 응답 ────────────────────────────────────────────────────

def test_days_after_the_target_are_not_used(naver):
    flow = pc._fetch_investor_flow("005930", "2026-12-28")
    assert flow["foreign_net_3d"] == 100 + 200 - 5


@pytest.mark.parametrize("blank", ["", "-", None])
def test_a_day_without_figures_yet_is_skipped(naver, blank):
    naver.answer = [_day("20261230", blank, blank, blank)] + ROWS
    assert pc._fetch_investor_flow("005930", "2026-12-30")["foreign_net_3d"] == -2_039_941 + 100 + 200


@pytest.mark.parametrize("newest,target", [
    ("20261229", "2026-12-30"),      # 저녁인데 아직 그날 값이 올라오지 않았다
    ("20261224", "2026-12-28"),      # 사이가 성탄절과 주말뿐이다
])
def test_one_session_behind_is_accepted(naver, newest, target):
    naver.answer = [r for r in ROWS if r["bizdate"] <= newest]
    assert pc._fetch_investor_flow("005930", target)["_source"] == "naver"


@pytest.mark.parametrize("case", ["stale", "unknown_code", "two_days", "error_body", "html", "http_error"])
def test_answers_that_cannot_be_trusted_raise(naver, case):
    if case == "stale":              # 12/28이 통째로 빠졌다 — 며칠째 멈춘 값일 수 있다
        naver.answer = [r for r in ROWS if r["bizdate"] <= "20261224"]
    elif case == "unknown_code":     # 없는 종목에도 200과 빈 목록이 온다
        naver.answer = []
    elif case == "two_days":
        naver.answer = ROWS[:2]
    elif case == "error_body":
        naver.answer = {"code": "NotFound", "message": "잘못된 요청"}
    elif case == "html":             # 주소가 다시 화면으로 바뀌면 JSON이 아니다
        naver.answer = ValueError("Expecting value: line 1 column 1 (char 0)")
    else:
        naver.status = 503
    with pytest.raises(Exception):
        pc._fetch_investor_flow("005930", "2026-12-29")


# ── 3) KIS가 멈춘 날의 수집 경로 ─────────────────────────────────────────────

def _collect_with_kis_down(monkeypatch, target: str) -> dict:
    pd = pytest.importorskip("pandas")
    dates = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29"]
    hist = pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0, "Volume": 1_000_000},
                        index=pd.to_datetime(dates))

    class _Ticker:
        fast_info = types.SimpleNamespace(year_high=200.0, year_low=50.0, market_cap=1e11)

        def __init__(self, sym): pass
        def history(self, **kw): return hist
        def get_analyst_price_targets(self, *a, **k): raise RuntimeError("미사용")

    yf = types.ModuleType("yfinance")
    yf.Ticker = _Ticker
    monkeypatch.setitem(sys.modules, "yfinance", yf)

    def down(*args, **kwargs):
        raise KISUnavailable("KIS 무응답")

    monkeypatch.setattr(pc._kis_collector, "is_configured", lambda: True)
    for name in ("fetch_daily_bars", "fetch_investor_flow"):
        monkeypatch.setattr(pc._kis_collector, name, down)
    c = pc.PriceCollector()
    c.use_mock = False
    return c.collect(["KR_005930"], target={"KR": target, "US": target})


def test_when_kis_is_down_the_flow_comes_from_naver_for_the_target_day(monkeypatch, naver):
    data = _collect_with_kis_down(monkeypatch, "2026-12-28")
    flow = data["KR_005930"]["investor_flow"]
    assert data["KR_005930"]["data_date"] == "2026-12-28"
    assert flow["_source"] == "naver"
    assert flow["foreign_net_3d"] == 100 + 200 - 5       # 12/29 값이 섞이지 않는다
    assert check_kr_investor_flow_failure_rate(data) == (0, 1)


def test_when_both_fail_the_flow_is_left_out(monkeypatch, naver):
    naver.status = 503
    data = _collect_with_kis_down(monkeypatch, "2026-12-29")
    assert data["KR_005930"]["investor_flow"] == {"_mock": True, "_failed": True}
    assert check_kr_investor_flow_failure_rate(data) == (1, 1)
    assert "수급 데이터 없음" in _format_investor_flow_block(data)


def test_mock_investor_flow_has_consistent_individual_estimate():
    flow = pc._mock_investor_flow()
    assert flow["_mock"] is True
    for days in (3, 5, 10, 20):
        inst = flow[f"institution_net_{days}d"]
        frgn = flow[f"foreign_net_{days}d"]
        indiv = flow[f"individual_net_{days}d_est"]
        assert indiv == -(inst + frgn)


# ── 4) 리포트 표시 ───────────────────────────────────────────────────────────

_FLOW = {"_mock": False, "foreign_net_5d": -5000, "institution_net_5d": -1000}


@pytest.mark.parametrize("flow,label", [
    ({"_source": "kis", "individual_net_5d": 6100}, "개인(실측)"),
    ({"_source": "naver", "individual_net_5d": 6100}, "개인(네이버 집계)"),
    ({"individual_net_5d_est": 6100}, "개인(추정)"),      # Mock 모드에서만 나온다
])
def test_block_names_the_source_of_the_individual_figure(flow, label):
    block = _format_investor_flow_block({
        "KR_005930": {"name": "삼성전자", "investor_flow": {**_FLOW, **flow}},
        "US_NVDA": {"name": "NVIDIA", "investor_flow": {}},
    })
    assert "삼성전자" in block and "외국인-5,000주·기관-1,000주" in block
    assert f"{label}+6,100주" in block
    assert label in _SHARED_NARRATION_RULES               # 쓰는 표시는 서술 규칙에도 설명이 있다
    assert "NVIDIA" not in block                          # 해외 종목은 수급 데이터가 없어 블록에서 제외


def test_naver_figures_reach_the_block(naver):
    flow = pc._fetch_investor_flow("005930", "2026-12-29")
    block = _format_investor_flow_block({"KR_005930": {"name": "삼성전자", "investor_flow": flow}})
    assert "5일누적 외국인-2,039,645주·기관+141,556주·개인(네이버 집계)+2,022,427주" in block


def test_format_investor_flow_block_handles_no_data():
    block = _format_investor_flow_block({"US_NVDA": {"name": "NVIDIA", "investor_flow": {}}})
    assert "수급 데이터 없음" in block


# ── 5) 매 실행 예비 경로 점검 ────────────────────────────────────────────────

_KIS = {"_mock": False, "_source": "kis", "foreign_net_5d": 1}


def _prices(*flows) -> dict:
    ids = ("KR_005930", "KR_000660", "KR_042700")
    return {"US_NVDA": {"name": "NVIDIA"},
            **{sid: {"name": sid, "investor_flow": dict(f)} for sid, f in zip(ids, flows)}}


@pytest.fixture
def notes(monkeypatch):
    """실행 기록에 남는 주석 — (종류, 내용)."""
    out = []
    monkeypatch.setattr(main, "_gh_annotation", lambda level, message: out.append((level, message)))
    monkeypatch.setattr(pc.time, "sleep", lambda sec: None)
    return out


def test_a_normal_day_still_asks_naver_for_one_stock(naver, notes):
    data = _prices(_KIS, _KIS, _KIS)
    before = {sid: dict(p.get("investor_flow") or {}) for sid, p in data.items()}
    assert main.report_backup_flow(data, "2026-12-29") == "정상"
    assert [url for url, _ in naver.calls] == ["https://m.stock.naver.com/api/stock/005930/trend"]
    assert notes == []
    # 받은 값은 확인에만 쓴다 — 리포트에 실리는 KIS 값은 그대로다
    assert {sid: p.get("investor_flow") or {} for sid, p in data.items()} == before


def test_a_run_that_already_used_naver_needs_no_extra_request(naver, notes):
    used = {"_mock": False, "_source": "naver"}
    assert main.report_backup_flow(_prices(_KIS, used), "2026-12-29") == "정상"
    assert naver.calls == [] and notes == []


@pytest.mark.parametrize("data", [
    {"US_NVDA": {"name": "NVIDIA"}},
    {"KR_005930": {"investor_flow": {"_mock": True, "foreign_net_5d": 1}}},      # Mock 모드
    {"KR_005930": {"name": "삼성전자"}},
])
def test_nothing_to_check_makes_no_request(naver, notes, data):
    assert main.report_backup_flow(data, "2026-12-29") is None
    assert naver.calls == [] and notes == []


@pytest.mark.parametrize("flows", [
    (_KIS, _KIS),                                                 # KIS는 정상 — 이번 리포트는 멀쩡하다
    (_KIS, {"_mock": True, "_failed": True}),                     # 한 종목은 둘 다 실패했다
    ({"_mock": True, "_failed": True},) * 3,                      # 모두 둘 다 실패했다 — 이유가 남아야 한다
])
def test_a_broken_backup_leaves_one_warning_with_the_reason(naver, notes, flows):
    naver.answer = ValueError("Expecting value: line 1 column 1 (char 0)")
    assert main.report_backup_flow(_prices(*flows), "2026-12-29") == "끊김"
    assert len(naver.calls) == 2                                  # 한 번 더 받아 보고 판단한다
    (level, message), = notes
    assert level == "warning"
    assert "예비 수급(네이버) 끊김" in message and "005930 ValueError: Expecting value" in message


def test_stale_figures_also_count_as_broken(naver, notes):
    naver.answer = [r for r in ROWS if r["bizdate"] <= "20261224"]
    assert main.report_backup_flow(_prices(_KIS), "2026-12-29") == "끊김"
    assert "2026-12-24에 멈춰 있음" in notes[0][1]


def test_one_hiccup_is_not_reported_as_broken(naver, notes, monkeypatch):
    real, tries = pc.requests.get, []

    def flaky(url, **kwargs):
        tries.append(url)
        if len(tries) == 1:
            raise requests.ConnectionError("reset by peer")
        return real(url, **kwargs)

    monkeypatch.setattr(pc.requests, "get", flaky)
    assert main.report_backup_flow(_prices(_KIS), "2026-12-29") == "정상"
    assert len(tries) == 2 and notes == []


def test_the_check_itself_can_never_stop_the_run(notes, monkeypatch):
    def boom(*args):
        raise RuntimeError("점검 코드 오류")
    monkeypatch.setattr(main, "check_backup_flow", boom)
    assert main.report_backup_flow(_prices(_KIS), "2026-12-29") is None


def test_every_run_does_the_check():
    assert 'backup_flow=report_backup_flow(price_data, target["kr_date"])' in inspect.getsource(main.run_pipeline)
