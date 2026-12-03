"""
과거 재구성 점검 — 운영과 같은 계산 함수로 지난 기간을 거래일마다 다시 계산해 채점한다.

실행:  python -m app.engine.reconstruct [--years 2] [--from-backup | --history-dir DIR]
결과:  data/reconstructed/summary.json + 화면 요약. 운영 이력(data/history/)과 섞지 않는다.

무엇을 재현하나 — 가격으로 계산하는 부분만
  - 점수 요인 3개: 가격 모멘텀(20%)·거래량(10%)·기술적 신호(15%) — 점수 비중 45%
  - 참고 가격대(진입 구간·손절·목표)와 가격 매도 신호(추적 손절·20일선·저항·RSI 과열)
  - 움직일 폭(변동 범위) 전망 — 방향이 아니라 크기
재현하지 않는 것: 뉴스(15%)·애널리스트(10%)는 과거 시점 자료가 없다. 거시·섹터(30%)는
근사만 가능해 넣지 않는다. 매도 신호 중 '등급 하락'은 등급을 되살릴 수 없어 빠진다.

지키는 규칙(2026-11-25 정밀 점검에서 정했다)
  1. 그날까지 확정된 봉만 쓴다. 지표 창은 운영과 같은 HISTORY_BARS(90봉)다 — 처음 시험을
     달력 90일(약 60봉)로 잡아 60일선이 빠지고 수치를 정정했다.
  2. 기간은 실제 봉 순서로 센다. 휴장일 달력은 2026년부터만 있어 과거 날짜에 쓰면
     추석·성탄절을 거래일로 센다.
  3. 진행 중 세션은 시장별 마지막 확정 세션으로 직접 자른다(yfinance end 동작에 기대지 않음).
  4. 매도 신호는 같은 날·같은 시장 관심종목 전체의 하락 비율과 비교한다 — 아니면 장세
     영향이 섞인다('RSI 과열'이 34% 대 42%로 보였지만 같은 날 기준으로는 33.7% 대 37.0%).
  5. 종목별 수치는 근거가 아니다 — 2년치도 종목당 진입 판정이 수십 건이라, 종목 간 차이가
     우연 범위였다. 묶음 결과를 본다.
  6. 운영 기록과 대조한 결과를 함께 남긴다. 어긋나면 이 결과를 믿지 않는다.
  7. 관심종목은 '지금' 고른 종목이라 과거에 많이 오른 종목 위주다 — 매수 쪽 결과가 좋게 나온다.
"""
from __future__ import annotations

import argparse
import calendar
import json
import logging
import math
import shutil
import subprocess
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean, pstdev, stdev

from app.collectors.price_collector import (
    HISTORY_BARS, YFINANCE_MAP, _calc_support_resistance, _calc_technicals,
    _calc_volatility, _classify_candle, _sanitize_ohlc,
)
from app.engine import logic_version
from app.engine.accuracy_audit import spearman
from app.engine.outlook import CALIBRATION_PATH, calibration_from_summary
from app.engine.signal_scorer import SignalScorer
from app.engine.trade_level_tracker import EXIT_HORIZON, TradeLevelTracker
from app.engine.trade_levels import compute_entry_levels, compute_exit_signals
from app.utils.market_calendar import last_completed_session, now_kst, stock_market

_logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = _PROJECT_ROOT / "data" / "reconstructed"
HISTORY_DIR = _PROJECT_ROOT / "data" / "history"

WARMUP_DAYS = 200                       # 첫 평가일에도 90봉 창이 차도록
COST = {"KR": 0.003, "KR_ETF": 0.001, "US": 0.001}   # 왕복 비용 가정(세금·수수료·호가 차이)
IC_HORIZONS = (1, 5, 10, 20)
RANGE_HORIZONS = (5, 20)
RECENT_MONTHS = 3                       # '최근 3개월' — 결론 난 날(h봉 뒤) 기준 한 달씩 따로 센다
Z80, Z90 = 1.2816, 1.6449
PRICE_FACTORS = ("price_momentum", "volume_signal", "technical_signal")
MIN_CROSS_SECTION = 5                   # 시장 안 순위 상관을 낼 최소 종목 수

SCOPE = "가격 기반 3요인(점수 비중 45%) · 참고 가격대 · 가격 매도 신호 · 변동 범위"
EXCLUDED = ["뉴스(15%)", "애널리스트(10%)", "거시·섹터(30%, 근사만 가능)", "매도 신호 중 '등급 하락'"]
CAVEATS = [
    "과거 데이터로 다시 계산한 결과이며 지난 리포트가 실제로 낸 성적이 아니다",
    "관심종목은 지금 고른 종목이라 과거에 많이 오른 종목 위주다 — 매수 쪽 결과가 좋게 나온다",
    "종목별 수치는 표본이 적어 근거가 아니다 — 전체 묶음 결과를 본다",
    "미국 종목 가격은 배당·분할을 반영한 수정주가라, 그날 화면에 보였던 가격과 다를 수 있다",
]


# ── 데이터 ───────────────────────────────────────────────────────────────────

def cutoff_sessions(now: datetime | None = None) -> dict[str, date]:
    """시장별 마지막 확정 세션 — 지금 진행 중인 세션은 쓰지 않는다."""
    now = now or now_kst()
    return {"KR": last_completed_session("KR", now), "US": last_completed_session("US", now)}


def prepare_bars(df, cutoff: date):
    """일봉 정리 — 0원·빈 종가 봉 제거, 날짜 인덱스, 마지막 확정 세션 뒤 봉 제거."""
    cols = [c for c in ("Open", "High", "Low", "Close", "Volume") if c in df.columns]
    out = _sanitize_ohlc(df[cols]).dropna(subset=["Close"]).copy()
    out.index = [i.date() if hasattr(i, "date") else i for i in out.index]
    return out[[d <= cutoff for d in out.index]]


def download_bars(stock_ids: list[str], start: date, cutoff: dict[str, date]) -> dict:
    """yfinance 일봉(한국 배당 미반영·미국 수정주가 — 운영과 같은 기준)."""
    import yfinance as yf
    bars = {}
    for sid in stock_ids:
        if sid not in YFINANCE_MAP:
            continue
        sym = YFINANCE_MAP[sid][0]
        end = cutoff[stock_market(sid)] + timedelta(days=2)
        try:
            df = yf.Ticker(sym).history(start=start.isoformat(), end=end.isoformat(),
                                         auto_adjust=not sid.startswith("KR_"))
            bars[sid] = prepare_bars(df, cutoff[stock_market(sid)])
        except Exception as e:     # 한 종목 실패로 전체를 멈추지 않는다
            _logger.warning("[RECON] %s 일봉 수집 실패: %s", sid, e)
    return bars


# ── 그날의 가격 데이터(운영 수집기와 같은 계산) ─────────────────────────────

def features_at(sid: str, df, i: int, scorer: SignalScorer, window: int = HISTORY_BARS) -> dict | None:
    """i번째 봉 날짜까지의 마지막 window봉으로 운영 수집기와 같은 가격 데이터를 만든다.

    운영 수집기(price_collector._collect_real)의 계산 순서를 그대로 따른다 — 같은 일봉을
    주면 같은 값이 나와야 한다(tests/test_reconstruct.py가 확인).
    """
    win = df.iloc[max(0, i - window + 1): i + 1]
    c = win["Close"]
    if len(c) < 25:
        return None
    price, prev = float(c.iloc[-1]), float(c.iloc[-2])
    vol = win["Volume"].dropna() if "Volume" in win.columns else None
    volume = int(vol.iloc[-1]) if vol is not None and len(vol) else 0
    if vol is not None and len(vol) >= 6:
        avg_vol = float(vol.iloc[-6:-1].mean())
    else:
        avg_vol = float(vol.mean()) if vol is not None and len(vol) else 1.0
    tech = _calc_technicals(c, price)
    tech.update(_calc_volatility(win))
    last = win.iloc[-1]
    ohlc = {k.lower(): float(last[k]) for k in ("Open", "High", "Low", "Close")}
    ok = all(v == v and v > 0 for v in ohlc.values())
    p = {
        "stock_id": sid, "price": price, "prev_close": prev,
        "currency": YFINANCE_MAP[sid][2], "data_date": df.index[i].isoformat(),
        "change_pct": round((price - prev) / prev * 100, 2) if prev else 0.0,
        "volume": volume, "volume_ratio": round(volume / avg_vol, 2) if avg_vol else 1.0,
        "technical": tech, "support_resistance": _calc_support_resistance(win, price),
        "candle_pattern": (_classify_candle(ohlc["open"], ohlc["high"], ohlc["low"], ohlc["close"])
                           if ok else {}),
        "day_ohlc": ohlc if ok else {},
    }
    p["components"] = {f: getattr(scorer, "_" + f)(p) for f in PRICE_FACTORS}
    return p


def build_features(bars: dict, start: date, scorer: SignalScorer) -> dict[date, dict[str, dict]]:
    feat: dict[date, dict[str, dict]] = defaultdict(dict)
    for sid, df in bars.items():
        for i, d in enumerate(df.index):
            if d >= start:
                p = features_at(sid, df, i, scorer)
                if p:
                    feat[d][sid] = p
    return feat


# ── 참고 가격대·매도 신호 — 운영 판정 규칙(TradeLevelTracker) 그대로 ─────────

def simulate(feat: dict, stocks: dict) -> dict:
    """날짜순으로 운영과 같이 '그날 봉으로 지난 기록 판정 → 새 가격대 발행'을 되풀이한다.

    운영은 보유 종목에만 매도 신호, 관찰·예정 종목에만 진입 구간을 내지만, 여기서는
    규칙 자체를 채점하려고 모든 종목에 둘 다 낸다.
    """
    tmp = Path(tempfile.mkdtemp(prefix="recon_"))
    try:
        et = TradeLevelTracker(tmp / "entry.json")
        xt = TradeLevelTracker(tmp / "exit.json")
        meta: dict = {}
        xkeys: dict = {}
        for d in sorted(feat):
            day = feat[d]
            pdata = {sid: {"data_date": p["data_date"], "day_ohlc": p["day_ohlc"]}
                     for sid, p in day.items()}
            et.update(pdata)
            xt.update(pdata)
            e_lv, x_lv = {}, {}
            for sid, p in day.items():
                etf = (stocks.get(sid) or {}).get("sector") == "ETF"
                base = {"name": sid, "price": p["price"], "currency": p["currency"],
                        "data_date": p["data_date"]}
                lv = compute_entry_levels(p, etf)
                lv.update(base)
                e_lv[sid] = lv
                meta[(sid, p["data_date"])] = {"etf": etf}
                xv = compute_exit_signals(p, None, None, etf)
                xv.update(base)
                x_lv[sid] = xv
            et.issue(e_lv)
            xt.annotate_signals(x_lv)
            for sid, xv in x_lv.items():
                xkeys[(sid, xv["data_date"])] = list(xv.get("new_signal_keys", xv.get("signal_keys") or []))
            xt.issue(x_lv)
        return {"entry": [r for r in et.records if r["kind"] == "entry"],
                "exit": [r for r in xt.records if r["kind"] == "exit"],
                "meta": meta, "xkeys": xkeys}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _half(d: str) -> str:
    return f"{d[:4]}-{'상' if int(d[5:7]) <= 6 else '하'}"


def _t(values: list[float]) -> float | None:
    if len(values) < 3:
        return None
    sd = stdev(values)
    return round(mean(values) / (sd / math.sqrt(len(values))), 2) if sd else None


def _cost_r(r: dict, meta: dict) -> float | None:
    if r.get("r_multiple") is None or not r.get("fill_price"):
        return None
    risk = r["fill_price"] - r["stop"]
    if risk <= 0:
        return None
    sid = r["stock_id"]
    key = "KR_ETF" if sid.startswith("KR") and (meta.get((sid, r["issued_on"])) or {}).get("etf") \
        else stock_market(sid)
    return r["r_multiple"] - COST[key] * r["fill_price"] / risk


def entry_stats(records: list[dict], meta: dict) -> dict:
    win = sum(r["status"] == "win" for r in records)
    loss = sum(r["status"] == "loss" for r in records)
    done = [r for r in records if r["status"] in ("win", "loss", "expired_open")
            and r.get("r_multiple") is not None]
    rs = [r["r_multiple"] for r in done]
    after = [x for x in (_cost_r(r, meta) for r in done) if x is not None]
    return {"decided": win + loss, "win": win, "loss": loss,
            "win_rate": round(win / (win + loss) * 100) if win + loss else None,
            "avg_r": round(mean(rs), 3) if rs else None,
            "avg_r_after_cost": round(mean(after), 3) if after else None,
            "r_n": len(rs), "unfilled": sum(r["status"] == "expired_unfilled" for r in records)}


def evaluate_entry(records: list[dict], meta: dict) -> dict:
    out = {"all": entry_stats(records, meta)}
    out["by_market"] = {m: entry_stats([r for r in records if stock_market(r["stock_id"]) == m], meta)
                        for m in ("KR", "US")}
    halves = sorted({_half(r["issued_on"]) for r in records})
    out["by_half"] = {h: entry_stats([r for r in records if _half(r["issued_on"]) == h], meta)
                      for h in halves}
    by_month: dict[str, list[float]] = defaultdict(list)
    for r in records:
        if r["status"] in ("win", "loss", "expired_open") and r.get("r_multiple") is not None:
            by_month[r["issued_on"][:7]].append(r["r_multiple"])
    monthly = [mean(v) for _, v in sorted(by_month.items())]
    out["monthly"] = {"months": len(monthly), "positive": sum(v > 0 for v in monthly),
                      "mean": round(mean(monthly), 3) if monthly else None, "t": _t(monthly)}
    out["by_stock"] = {sid: entry_stats([r for r in records if r["stock_id"] == sid], meta)
                       for sid in sorted({r["stock_id"] for r in records})}
    return out


def _forward_down(bars: dict, horizon: int) -> dict[tuple[str, str], bool]:
    """(종목, 날짜) → horizon봉 뒤 종가가 더 낮았는가. 봉 순서로 센다(달력 아님)."""
    out = {}
    for sid, df in bars.items():
        c = df["Close"].tolist()
        for i, d in enumerate(df.index):
            if i + horizon < len(c):
                out[(sid, d.isoformat())] = c[i + horizon] < c[i]
    return out


def evaluate_exit(records: list[dict], xkeys: dict, bars: dict) -> dict:
    """매도 신호 적중(EXIT_HORIZON봉 뒤 하락)을 같은 날·같은 시장 관심종목 전체 비율과 비교."""
    fwd = _forward_down(bars, EXIT_HORIZON)
    day_base: dict[tuple[str, str], list[bool]] = defaultdict(list)
    for (sid, d), v in fwd.items():
        day_base[(stock_market(sid), d)].append(v)
    done = [r for r in records if r["status"] in ("exit_hit", "exit_miss")
            and day_base.get((stock_market(r["stock_id"]), r["issued_on"]))]
    if not done:
        return {"n": 0}
    hit = [r["status"] == "exit_hit" for r in done]
    base = [mean(day_base[(stock_market(r["stock_id"]), r["issued_on"])]) for r in done]
    by_key: dict[str, list[list]] = defaultdict(lambda: [[], []])
    by_month: dict[str, list[float]] = defaultdict(list)
    for r, h, b in zip(done, hit, base):
        for k in xkeys.get((r["stock_id"], r["issued_on"]), []):
            by_key[k][0].append(h)
            by_key[k][1].append(b)
        by_month[r["issued_on"][:7]].append(h - b)
    return {
        "n": len(done), "hit_rate": round(mean(hit) * 100, 1),
        "same_day_base": round(mean(base) * 100, 1),
        "monthly_t": _t([mean(v) for v in by_month.values()]),
        "by_key": {k: {"n": len(h), "hit_rate": round(mean(h) * 100, 1), "base": round(mean(b) * 100, 1)}
                   for k, (h, b) in sorted(by_key.items())},
    }


def evaluate_factors(feat: dict, bars: dict, weights: dict) -> dict:
    """가격 요인과 이후 수익률의 시장 안 순위 상관(초과수익 기준) — 겹침 보정 t."""
    pos = {sid: {d: i for i, d in enumerate(df.index)} for sid, df in bars.items()}
    closes = {sid: df["Close"].tolist() for sid, df in bars.items()}
    ic: dict[tuple[str, int], list[float]] = defaultdict(list)
    for d in sorted(feat):
        for h in IC_HORIZONS:
            rets = {}
            for sid in feat[d]:
                i, c = pos[sid][d], closes[sid]
                if i + h < len(c):
                    rets[sid] = c[i + h] / c[i] - 1
            for m in ("KR", "US"):
                ids = [s for s in rets if stock_market(s) == m]
                if len(ids) < MIN_CROSS_SECTION:
                    continue
                avg = mean(rets[s] for s in ids)
                excess = [rets[s] - avg for s in ids]
                for f in PRICE_FACTORS:
                    v = spearman([feat[d][s]["components"][f] for s in ids], excess)
                    if v is not None:
                        ic[(f, h)].append(v)
                v = spearman([sum(feat[d][s]["components"][f] * weights.get(f, 0) for f in PRICE_FACTORS)
                              for s in ids], excess)
                if v is not None:
                    ic[("combined", h)].append(v)
    out = {}
    for (f, h), v in sorted(ic.items()):
        sd = pstdev(v)
        t = mean(v) / sd * math.sqrt(len(v)) if sd else 0.0
        adj = t / math.sqrt(h)
        out.setdefault(f, {})[str(h)] = {"ic": round(mean(v), 3), "adj_t": round(adj, 2), "n": len(v),
                                         "significant": abs(adj) >= 2 and len(v) >= 20}
    return out


def widen_needed(ratios: list[float], share: float = 0.8) -> float | None:
    """'|실제 움직임| ÷ 범위 반폭' 목록에서, 범위를 몇 배로 넓혀야 share만큼이 안에 드는지 —
    그런 배수 중 가장 작은 값(경험 분위수). 1보다 크면 범위가 좁았고, 작으면 넓었다는 뜻."""
    if not ratios:
        return None
    s = sorted(ratios)
    return s[max(0, math.ceil(round(share * len(s), 9)) - 1)]


def _range_rows(bars: dict, start: date) -> list[tuple]:
    """(sid, 발행일, h, pred60, pred20, 실제 로그수익률, 결론 난 날) — 발행일이 start 이후인 것.
    pred = 그날까지의 60일(보조 20일) 변동성 × √h."""
    rows = []
    for sid, df in bars.items():
        c = df["Close"].tolist()
        lr = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
        for i in range(61, len(c)):
            d = df.index[i]
            if d < start:
                continue
            s60 = pstdev(lr[i - 60:i]) * math.sqrt(60 / 59)
            s20 = pstdev(lr[i - 20:i]) * math.sqrt(20 / 19)
            for h in RANGE_HORIZONS:
                if i + h < len(c):
                    rows.append((sid, d.isoformat(), h, s60 * math.sqrt(h), s20 * math.sqrt(h),
                                 math.log(c[i + h] / c[i]), df.index[i + h].isoformat()))
    return rows


def _cover(rs, k=3, z=Z80):
    return round(mean(abs(r[5]) <= z * r[k] for r in rs) * 100, 1) if rs else None


def _widen(rs):
    w = widen_needed([abs(r[5]) / (Z80 * r[3]) if r[3] > 0 else (0.0 if r[5] == 0 else math.inf) for r in rs])
    return round(w, 2) if w is not None and math.isfinite(w) else None


def _months_back(d: date, k: int) -> date:
    """d에서 달력 k개월 전 같은 날(그달에 없는 날이면 그달 마지막 날)."""
    y, m = divmod(d.year * 12 + d.month - 1 - k, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def evaluate_recent_ranges(bars: dict, start: date) -> list[dict]:
    """최근 RECENT_MONTHS개월의 범위 적중률을 결론 난 날(h봉 뒤) 기준 한 달씩 — 오래된 달부터.

    2년 평균이 가리는 요즘 장세를 보이려는 것이다. 석 달을 한 숫자로 묶으면 가라앉은 달
    (범위가 넓었던 달)과 흔들린 달이 서로 지워진다 — 2026-12-03 확인: 5거래일 범위가 9/4~10/2
    결론 95%·10/5~11/3 79%·11/4~12/3 65%였는데 석 달 합계로는 79%였다. 그래서 달마다 따로 낸다.
    widen80 — 그 달에 80%가 범위 안에 들려면 범위(로그 반폭)를 몇 배로 넓혀야 했는지."""
    rows = _range_rows(bars, start)
    through = max((r[6] for r in rows), default=None)
    if not through:
        return []
    t = date.fromisoformat(through)
    out = []
    for k in reversed(range(RECENT_MONTHS)):
        lo, hi = _months_back(t, k + 1).isoformat(), _months_back(t, k).isoformat()   # (lo, hi]
        g = [r for r in rows if lo < r[6] <= hi]
        if not g:
            continue
        month = {"from": min(r[6] for r in g), "through": max(r[6] for r in g)}
        for h in RANGE_HORIZONS:
            rs = [r for r in g if r[2] == h]
            if rs:
                by_m = {m: [r for r in rs if stock_market(r[0]) == m] for m in ("KR", "US")}
                month[str(h)] = {"n": len(rs), "cover80": _cover(rs),
                                 "by_market": {m: _cover(x) for m, x in by_m.items()},
                                 "widen80": _widen(rs),
                                 "widen80_by_market": {m: _widen(x) for m, x in by_m.items()}}
        out.append(month)
    return out


def evaluate_ranges(bars: dict, start: date) -> dict:
    """'움직일 폭' 전망의 실제 적중률 — 그날까지의 60일(보조 20일) 변동성으로 h봉 뒤
    80%·90% 범위를 내고, 실제로 그 안에 들어온 비율. 방향은 말하지 않는다."""
    rows = _range_rows(bars, start)
    cover = _cover
    out = {}
    for h in RANGE_HORIZONS:
        rs = [r for r in rows if r[2] == h]
        if not rs:
            continue
        by_stock: dict[str, list] = defaultdict(list)
        for r in rs:
            by_stock[r[0]].append(r)
        hi, lo = [], []
        for g in by_stock.values():
            g = sorted(g, key=lambda r: r[3])
            third = len(g) // 3
            if third:
                lo += [abs(r[5]) for r in g[:third]]
                hi += [abs(r[5]) for r in g[-third:]]
        out[str(h)] = {
            "n": len(rs), "cover80": cover(rs), "cover90": cover(rs, z=Z90),
            "cover80_20d_vol": cover(rs, k=4),
            "by_market": {m: cover([r for r in rs if stock_market(r[0]) == m]) for m in ("KR", "US")},
            "by_half": {hf: cover([r for r in rs if _half(r[1]) == hf])
                        for hf in sorted({_half(r[1]) for r in rs})},
            "skill": {"big_days_move": round(mean(hi) * 100, 1) if hi else None,
                      "small_days_move": round(mean(lo) * 100, 1) if lo else None},
            "up_share": round(mean(r[5] > 0 for r in rs) * 100),
        }
    return out


# ── 운영 기록과 대조 ─────────────────────────────────────────────────────────

def fidelity(bars: dict, scorer: SignalScorer, history: dict, trade_records: list[dict],
             split_factor=None, stocks: dict | None = None) -> dict:
    """같은 날짜를 재구성해 운영 기록과 맞춰 본다. 지금과 같은 로직 지문으로 계산된 기록이
    있으면 그것만, 없으면 최근 30일 기록을 쓴다. 지연(대상일이 아닌 가격) 종목은 뺀다."""
    fp = logic_version.fingerprint()
    entries = [e for e in history.values() if (e.get("logic") or {}).get("fingerprint") == fp]
    same_logic = bool(entries)
    if not entries:
        recent = sorted(history.values(), key=lambda e: e.get("date", ""))[-60:]
        entries = recent
    pos = {sid: {d.isoformat(): i for i, d in enumerate(df.index)} for sid, df in bars.items()}
    cache: dict[tuple[str, str], dict | None] = {}

    def feat(sid, d):
        if (sid, d) not in cache:
            i = pos.get(sid, {}).get(d)
            cache[(sid, d)] = features_at(sid, bars[sid], i, scorer) if i is not None else None
        return cache[(sid, d)]

    comp = {f: [0, 0] for f in PRICE_FACTORS}
    comp_examples: list[str] = []
    gap_days = 0
    for e in entries:
        pdates = e.get("price_dates") or {}
        holes = e.get("bar_gaps") or {}
        for sid, c in (e.get("components") or {}).items():
            if sid not in bars:
                continue
            want = (e.get("kr_date") or e.get("date")) if stock_market(sid) == "KR" else e.get("us_date")
            d = pdates.get(sid, want)
            if not d or d != want:
                continue          # 지연 종목이거나 미국 날짜를 모르는 옛 기록
            if holes.get(sid):
                gap_days += 1     # 운영이 받은 일봉에 빈 날이 있어 지표를 보류한 날 — 로직 비교가 아니다
                continue
            p = feat(sid, d)
            if not p:
                continue
            for f in PRICE_FACTORS:
                if c.get(f) is None:
                    continue
                comp[f][1] += 1
                same = abs(c[f] - p["components"][f]) <= 0.5
                comp[f][0] += same
                if not same and len(comp_examples) < 5:
                    comp_examples.append(f"{sid} {d} {f} 운영 {c[f]} / 재구성 {p['components'][f]}")
    lv = [0, 0]
    examples: list[str] = []
    recs = [r for r in trade_records if r.get("kind") == "entry"]
    if same_logic:
        recs = [r for r in recs if r.get("logic") == fp] or recs[-40:]
    else:
        recs = recs[-40:]
    for r in recs:
        sid = r["stock_id"]
        if sid not in bars:
            continue
        p = feat(sid, r["issued_on"])
        if not p:
            continue
        mine = compute_entry_levels(p, ((stocks or {}).get(sid) or {}).get("sector") == "ETF")
        if not mine.get("available"):
            continue
        k = split_factor(sid, r["issued_on"], max(d.isoformat() for d in bars[sid].index)) if split_factor else 1.0
        pairs = [(mine["entry_low"], r["entry_low"]), (mine["entry_high"], r["entry_high"]),
                 (mine["stop"], r["stop"]), (mine["targets"][0], r["target1"])]
        ok = all(abs(a * k / b - 1) < 0.002 for a, b in pairs if b)
        lv[1] += 1
        lv[0] += ok
        if not ok and len(examples) < 5:
            examples.append(f"{sid} {r['issued_on']}")
    return {
        "same_logic_only": same_logic, "entries": len(entries),
        "components": {f: {"match": a, "n": n, "rate": round(a / n * 100, 1) if n else None}
                       for f, (a, n) in comp.items()},
        # 어긋난 건은 종목·날짜까지 — 2026-12-01 SanDisk 1건(45 vs 47)을 찾는 데 손이 많이 갔다
        "component_mismatch_examples": comp_examples,
        "skipped_gap_days": gap_days,
        "entry_levels": {"match": lv[0], "n": lv[1], "mismatch_examples": examples},
    }


def load_history_dir(path: Path) -> tuple[dict, list, object]:
    """운영 기록(등급 이력·참고 가격대 기록·분할 기록)을 읽는다. 없으면 빈 값."""
    from app.engine.splits import SplitRegistry

    def _json(name, default):
        try:
            return json.loads((path / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default
    history = _json("ratings_history.json", {})
    trades = (_json("trade_levels.json", {}) or {}).get("records", [])
    reg = SplitRegistry(path / "splits.json") if (path / "splits.json").exists() else None
    return history, trades, (reg.factor if reg else None)


def fetch_backup(dest: Path) -> Path:
    """클라우드 백업 브랜치(data-backup)의 운영 기록을 dest로 꺼낸다(저장소는 건드리지 않음)."""
    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "fetch", "-q", "origin", "data-backup"], cwd=_PROJECT_ROOT, check=True)
    for name in ("ratings_history.json", "trade_levels.json", "splits.json"):
        out = subprocess.run(["git", "show", f"origin/data-backup:{name}"], cwd=_PROJECT_ROOT,
                             capture_output=True)
        if out.returncode == 0:
            (dest / name).write_bytes(out.stdout)
    return dest


# ── 판정 문장 ────────────────────────────────────────────────────────────────

def verdicts(s: dict) -> dict[str, str]:
    """요약 숫자를 정해진 규칙으로 한 문장씩 판정한다(리포트에 그대로 쓸 수 있게)."""
    out = {}
    e = s.get("entry") or {}
    mt = (e.get("monthly") or {}).get("t")
    after = (e.get("all") or {}).get("avg_r_after_cost")
    if mt is not None and mt >= 2 and (after or 0) > 0:
        out["entry"] = "진입 참고 가격대가 비용을 빼고도 플러스 쪽으로 기운 근거가 있습니다(생존 편향 감안 필요)"
    elif mt is not None and mt <= -2:
        out["entry"] = "진입 참고 가격대가 마이너스 쪽으로 기운 근거가 있습니다"
    else:
        out["entry"] = "진입 참고 가격대의 성과는 0과 구분되지 않습니다"
    x = s.get("exit") or {}
    xt = x.get("monthly_t")
    if x.get("n") and xt is not None and xt >= 2:
        out["exit"] = "매도 신호 뒤 실제로 내린 비율이 같은 날 기준보다 높았습니다"
    elif x.get("n") and xt is not None and xt <= -2:
        out["exit"] = "매도 신호 뒤 오히려 덜 내렸습니다 — 같은 날 기준보다 나빴습니다"
    else:
        out["exit"] = "매도 신호는 같은 날 아무 종목이나 고른 것보다 나은 정보를 주지 못했습니다"
    sig = [f"{f} {h}일" for f, hs in (s.get("factors") or {}).items()
           for h, v in hs.items() if v.get("significant")]
    out["factors"] = ("가격 요인 중 이후 수익률과 관계가 확인된 것: " + ", ".join(sig)) if sig \
        else "가격 요인 3개 모두 이후 수익률과의 관계가 0과 구분되지 않습니다"
    rg = (s.get("ranges") or {}).get("5") or {}
    c80 = rg.get("cover80")
    if c80 is not None:
        state = "맞았습니다" if abs(c80 - 80) <= 3 else ("좁았습니다" if c80 < 77 else "넓었습니다")
        out["ranges"] = f"5거래일 '80% 범위' 전망은 실제로 {c80:.0f}%가 범위 안에 들어 {state}"
    fid = s.get("fidelity")
    if fid:
        rate = (fid["components"].get("technical_signal") or {}).get("rate")
        lv = fid["entry_levels"]
        ok = (rate is None or rate >= 95) and (not lv["n"] or lv["match"] / lv["n"] >= 0.9)
        out["fidelity"] = ("운영 기록과 일치 — 이 결과를 운영 규칙의 성적으로 볼 수 있습니다" if ok
                           else "운영 기록과 어긋남 — 원인을 찾기 전에는 이 결과를 믿지 마세요")
    return out


# ── 실행 ────────────────────────────────────────────────────────────────────

def run(years: float = 2, bars: dict | None = None, history_dir: Path | None = None,
        out_dir: Path | None = OUT_DIR, now: datetime | None = None,
        stocks: dict | None = None) -> dict:
    from app.utils.config_loader import get_config
    cfg = get_config()
    stocks = stocks or {s["id"]: s for s in cfg.watchlist.stocks}
    scorer = SignalScorer(weights=cfg.user.signal_weights)
    cutoff = cutoff_sessions(now)
    start = min(cutoff.values()) - timedelta(days=int(365.25 * years))
    if bars is None:
        ids = [sid for sid in stocks if sid in YFINANCE_MAP]
        bars = download_bars(ids, start - timedelta(days=WARMUP_DAYS), cutoff)
    feat = build_features(bars, start, scorer)
    sim = simulate(feat, stocks)
    summary: dict = {
        "generated_at": (now or now_kst()).isoformat(),
        "logic": logic_version.current(),
        "period": {"start": start.isoformat(), "end": {m: d.isoformat() for m, d in cutoff.items()}},
        "window_bars": HISTORY_BARS,
        "scope": SCOPE, "excluded": EXCLUDED, "caveats": CAVEATS,
        "assumptions": {"round_trip_cost": COST, "exit_horizon_bars": EXIT_HORIZON},
        "stocks": {sid: {"bars": len(df), "first": df.index[0].isoformat() if len(df) else None,
                         "last": df.index[-1].isoformat() if len(df) else None}
                   for sid, df in bars.items()},
        "entry": evaluate_entry(sim["entry"], sim["meta"]),
        "exit": evaluate_exit(sim["exit"], sim["xkeys"], bars),
        "factors": evaluate_factors(feat, bars, scorer.weights),
        "ranges": evaluate_ranges(bars, start),
        "ranges_recent": evaluate_recent_ranges(bars, start),
    }
    if history_dir is not None:
        history, trades, factor = load_history_dir(Path(history_dir))
        if history:
            summary["fidelity"] = fidelity(bars, scorer, history, trades, factor, stocks)
    summary["verdicts"] = verdicts(summary)
    if out_dir is not None:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                              encoding="utf-8")
    return summary


def format_summary(s: dict) -> str:
    e, x = s["entry"]["all"], s["exit"]
    lines = [
        f"과거 재구성 점검 ({s['scope']})",
        f"기간 {s['period']['start']} ~ 한국 {s['period']['end']['KR']} · 미국 {s['period']['end']['US']}"
        f" · {len(s['stocks'])}종목 · 로직 {s['logic']['fingerprint']}",
    ]
    if s.get("fidelity"):
        f = s["fidelity"]
        rates = " · ".join(f"{k} {v['rate']}%({v['n']})" for k, v in f["components"].items() if v["n"])
        lv = f["entry_levels"]
        lines.append(f"운영 기록 대조{'(같은 로직)' if f['same_logic_only'] else '(최근 기록)'}: {rates}"
                     f" · 진입 가격대 {lv['match']}/{lv['n']}"
                     + (f" · 일봉 빈 날로 뺀 종목·일 {f['skipped_gap_days']}" if f.get("skipped_gap_days") else ""))
        for ex in f.get("component_mismatch_examples") or []:
            lines.append(f"  어긋남: {ex}")
    def _r(v):
        return f"{v:+.2f}R" if v is not None else "—"

    lines += [
        f"진입 참고 가격대: 결론 {e['decided']}건, 승률 {e['win_rate']}%, 1회 평균 {_r(e['avg_r'])}"
        f" (비용 가정 후 {_r(e['avg_r_after_cost'])}), 미체결 {e['unfilled']}건"
        if e.get("decided") else "진입 참고 가격대: 결론 난 기록 없음",
        (f"매도 신호: {x['n']}건, {EXIT_HORIZON}거래일 뒤 실제 하락 {x['hit_rate']}%"
         f" vs 같은 날 기준 {x['same_day_base']}%") if x.get("n") else "매도 신호: 결론 난 기록 없음",
    ]
    rg = s.get("ranges") or {}
    if rg:
        lines.append("변동 범위 적중: " + " · ".join(
            f"{h}거래일 80%→{v['cover80']}%, 90%→{v['cover90']}%" for h, v in rg.items()))
    for mo in s.get("ranges_recent") or []:
        lines.append(f"  {mo['from']}~{mo['through']} 결론: " + " · ".join(
            f"{h}거래일 {v['cover80']}%(한국 {v['by_market']['KR']} · 미국 {v['by_market']['US']},"
            f" 80%가 들려면 범위 ×{v['widen80']})" for h, v in mo.items() if h not in ("from", "through")))
    lines.append("판정:")
    lines += [f"  - {v}" for v in s.get("verdicts", {}).values()]
    lines.append("제외: " + ", ".join(s["excluded"]))
    lines += [f"주의: {c}" for c in s["caveats"]]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="과거 재구성 점검 — 가격으로 계산하는 부분만")
    ap.add_argument("--years", type=float, default=2)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--from-backup", action="store_true",
                     help="클라우드 백업 브랜치의 운영 기록과 대조한다")
    src.add_argument("--history-dir", type=Path, default=None,
                     help="운영 기록 폴더(기본: data/history)")
    ap.add_argument("--out", type=Path, default=OUT_DIR)
    ap.add_argument("--publish", action="store_true",
                    help="리포트 전망 섹션이 읽는 요약(config/outlook_calibration.json)도 쓴다 — 저장소에 올릴 파일")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    history_dir = args.history_dir or HISTORY_DIR
    if args.from_backup:
        history_dir = fetch_backup(Path(tempfile.mkdtemp(prefix="recon_backup_")))
    s = run(years=args.years, history_dir=history_dir, out_dir=args.out)
    print(format_summary(s))
    print(f"\n저장: {Path(args.out) / 'summary.json'}")
    if args.publish:
        publish_calibration(s)
        print(f"전망 섹션 요약: {CALIBRATION_PATH} (저장소에 올려야 클라우드 리포트에 반영됩니다)")


def publish_calibration(s: dict, path: Path | None = None) -> Path:
    """재구성 결과에서 리포트가 쓰는 집계 숫자와 판정 문장만 골라 저장한다."""
    path = path or CALIBRATION_PATH
    path.write_text(json.dumps(calibration_from_summary(s), ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")
    return path


if __name__ == "__main__":
    main()
