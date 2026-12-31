"""
Price Collector — 종목 가격 데이터 수집
USE_MOCK_DATA=false → yfinance 실제 주가
USE_MOCK_DATA=true  → Mock 데이터 (기본값)
교체 포인트: _collect_real() 내부를 다른 API(KIS, Alpha Vantage 등)로 교체 가능
"""
from __future__ import annotations

import logging
import os
import random
import time
from datetime import datetime

import requests

from app.collectors.kis_collector import KISCollector, _summarize_daily_flows
from app.engine.outlook import sigma_daily
from app.utils.market_calendar import covered_years, is_trading_day, market_session_state
from app.utils.market_calendar import now_kst, previous_trading_day

logger = logging.getLogger(__name__)

# 수급(외국인/기관/개인 순매매) 데이터 소스 우선순위:
#   1순위 KIS(한국투자증권 공식 API, KIS_APP_KEY 설정 시)
#   2순위 네이버 증권 (비공식 JSON) — KIS가 멈췄거나 미설정일 때
#   둘 다 실패하면 비워 둔다(Mock 모드에서만 합성값)
# 네이버는 예전에 finance.naver.com/item/frgn.naver 표를 읽었는데, 그 주소가 새 화면으로 넘어가
# 조용히 끊겨 있었다(2026-12-30 확인 — KIS가 멈춘 날에만 쓰는 경로라 드러나지 않았다). 새 주소의
# 값은 같은 날 KIS 공식 값과 9종목 × 20거래일 모두 같았다(개인·외국인·기관).
_NAVER_TREND_URL = "https://m.stock.naver.com/api/stock/{ticker}/trend"
_NAVER_TREND_FIELDS = {"institution_net": "organPureBuyQuant", "foreign_net": "foreignerPureBuyQuant",
                       "individual_net": "individualPureBuyQuant"}
_kis_collector = KISCollector()

# ETF 및 한국 종목은 야후 애널리스트 데이터 제공이 불안정 → 건너뜀
_SKIP_ANALYST_SYMBOLS  = {"QQQ", "VOO", "QTUM", "SCHD"}
_SKIP_ANALYST_SUFFIXES = (".KS", ".KQ")

# 모의 데이터에서 애널리스트 컨센서스를 추가할 US 개별 종목
_MOCK_ANALYST_SIDS = {"US_NVDA", "US_VST", "US_SNDK", "US_COHR", "US_CIEN", "US_SPCX", "TW_TSM"}

# ── 지표 계산 창 ─────────────────────────────────────────────────────────────
# 대상일까지 확정된 마지막 90거래일. 예전에는 yfinance period="90d"에 맡겼는데, 이 값은
# 달력 90일이 아니라 '최근 90봉'을 돌려준다(2026-11-25 실측: 삼성전자 90봉, 첫 봉 7/15).
# 그 해석이 바뀌면 60일선이 조용히 사라진다 — 달력 90일은 약 60봉이고 추석이 끼면
# 59봉이라 60일선이 계산되지 않는다(과거 재구성 시험에서 한국 기술적 신호 40%가 어긋난
# 원인이 이것이었다). 그래서 넉넉히 받아 직접 자른다. 과거 재구성도 이 상수를 쓴다.
HISTORY_BARS = 90
_HISTORY_FETCH_PERIOD = "6mo"


def _last_bars(hist, n: int = HISTORY_BARS):
    """종가가 있는 마지막 n개 봉. 종가가 비어 있는 자리 행은 세지 않는다."""
    if hist is None or "Close" not in getattr(hist, "columns", ()):
        return hist
    return hist[hist["Close"].notna()].iloc[-n:]


def _refetch_by_dates(ticker, sid: str, target_date: str):
    """기간(period) 대신 시작·끝 날짜로 다시 받는다 — 야후가 같은 데이터를 다른 경로로 준다.

    200일이면 지표 창(HISTORY_BARS)보다 넉넉하다. 대상일 뒤의 봉은 호출부가 잘라낸다.
    """
    from datetime import date, timedelta
    t = date.fromisoformat(target_date)
    return ticker.history(
        start=(t - timedelta(days=200)).isoformat(), end=(t + timedelta(days=2)).isoformat(),
        auto_adjust=not sid.startswith("KR_"),
    )


def _gap_diag(raw, last_valid: str | None, target_date: str) -> str:
    """대상일 앞이 비어 있을 때 야후 응답이 실제로 어땠는지 — 원인을 확정하기 위한 한 줄."""
    if raw is None or not len(raw) or "Close" not in raw.columns:
        return "응답 비어 있음"
    rows = [(d, c) for d, c in ((_extract_bar_date(i), c) for i, c in zip(raw.index, raw["Close"]))
            if d and d <= target_date]
    after = [(d, c) for d, c in rows if last_valid is None or d > last_valid]
    if not after:
        return f"{last_valid} 이후 행 없음(마지막 행 {rows[-1][0] if rows else '없음'})"
    empty = sum(1 for _d, c in after if not (c == c) or c <= 0)
    return f"{last_valid} 이후 {len(after)}행 중 종가 빈 행 {empty}(마지막 행 {after[-1][0]})"


# ── 지표 창 안의 빈 날 ───────────────────────────────────────────────────────
# 마지막 봉만 확인하던 빈틈. 실측 2026-12-01 아침: SanDisk 마지막 두 봉(11/27·11/30)은
# 있었지만 분할(11/20) 뒤 봉 몇 개가 빠진 응답으로 지표를 계산해, 운영 기술적 신호가 45였다.
# 전체 일봉으로는 47이고 11/20·11/24·11/25를 빼면 45가 재현된다 — RSI가 실제 39.5 대신
# 30 아래(과매도)로, MACD 히스토그램이 양 대신 음으로 계산된 조합이다.

# 거래량 비율은 대상일 앞 5거래일 평균과 비교한다 — 그 안에 빈 날이 있을 때만 보류한다
_VOLUME_AVG_SESSIONS = 5


def _short_dates(dates: list[str], limit: int = 6) -> str:
    s = "·".join(d[5:] for d in dates[:limit])
    return s + (f" 외 {len(dates) - limit}일" if len(dates) > limit else "")


def _window_gaps(index, market: str) -> list[str]:
    """지표 창(종가가 있는 봉) 안에서 휴장일 달력상 거래일인데 봉이 없는 날.

    휴장일이 등록되지 않은 해의 날은 거래일인지 알 수 없어 보지 않는다 — 모르는 날을
    빈 날로 치면 연초마다 전 종목 지표가 멈춘다.
    """
    from datetime import date, timedelta
    dates = sorted({d for d in (_extract_bar_date(ix) for ix in index) if d})
    if len(dates) < 2:
        return []
    covered = set(covered_years(market))
    have = set(dates)
    out: list[str] = []
    d, end = date.fromisoformat(dates[0]) + timedelta(days=1), date.fromisoformat(dates[-1])
    while d < end:
        if d.year in covered and is_trading_day(d, market) and d.isoformat() not in have:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _holes_diag(raw, holes: list[str]) -> str:
    """빈 날마다 야후 응답에 행이 아예 없었는지, 행은 있는데 종가가 비었는지."""
    if raw is None or not len(raw) or "Close" not in raw.columns:
        return "응답 비어 있음"
    present = {d for d in (_extract_bar_date(ix) for ix in raw.index) if d}
    absent = [d for d in holes if d not in present]
    empty = [d for d in holes if d in present]
    parts = []
    if absent:
        parts.append(f"행 없음 {len(absent)}({_short_dates(absent)})")
    if empty:
        parts.append(f"종가 빈 행 {len(empty)}({_short_dates(empty)})")
    return " · ".join(parts) or "빈 날 모두 있음"


def _sessions_before(d: str, market: str, n: int) -> list[str]:
    """d 앞(당일 제외)의 거래일 n개."""
    from datetime import date
    out, cur = [], date.fromisoformat(d)
    for _ in range(n):
        cur = previous_trading_day(cur, market)
        out.append(cur.isoformat())
    return out


# ── 미국 종목 빈 날을 KIS 확정 일봉으로 채우기 (2026-12-03) ──────────────────
# SanDisk는 분할(11/20) 뒤 클라우드에서 받는 야후 일봉에 6~7거래일이 계속 빠져 아침마다 지표가
# 보류되고 저녁마다 지연이었다. KIS 해외 기간별시세에는 같은 날 봉이 있고 값이 야후 확정치와 같다.
# 겹치는 날의 가격 비율이 일정할 때만(수정주가 기준이 같을 때만) 채운다.
_KIS_FILL_MIN_OVERLAP = 5
_KIS_FILL_PRICE_TOL = 0.0005      # 겹치는 날 야후÷KIS 비율이 중앙값에서 벗어나도 되는 폭(0.05%)
_KIS_FILL_VOLUME_TOL = 0.03       # 거래량 비율 중앙값이 1에서 벗어나도 되는 폭(3%)


def _known_splits(sid: str) -> list[dict]:
    """실행 사이에 저장된 분할 기록(data/history/splits.json) — 야후 응답에 분할 행이 빠져도 쓴다."""
    try:
        from app.engine.splits import SplitRegistry
        return list(SplitRegistry().events.get(sid, []))
    except Exception:
        return []


def _kis_us_fill(hist_full, kis_bars: list[dict], target_date: str | None,
                 splits: list[dict]) -> tuple[object, list[str], str]:
    """야후 일봉에서 빠진 날을 KIS 확정 일봉으로 채운다. 반환: (일봉, 채운 날짜, 한 줄 사유).

    - 겹치는 날(둘 다 종가가 있는 날)이 5일 이상이고 야후÷KIS 가격 비율이 ±0.05% 안에서 일정할
      때만 채운다. 그 비율을 곱해 야후의 수정주가 기준에 맞춘다(배당 반영 차이 등).
    - KIS 거래량은 분할을 반영하지 않으므로 그날 뒤의 분할 비율을 곱하고, 겹치는 날 거래량이
      ±3% 안에서 맞을 때만 채운다.
    - 대상일 뒤의 날과 휴장일 달력상 거래일이 아닌 날은 채우지 않는다. 종가가 빈 자리 행은 바꾼다.
    """
    import pandas as pd
    from datetime import date
    from statistics import median

    def _valid(x) -> bool:
        return x == x and x is not None and x > 0

    y_close, y_vol = {}, {}
    for ix, row in hist_full.iterrows():
        d = _extract_bar_date(ix)
        if d and (not target_date or d <= target_date) and _valid(row.get("Close")):
            y_close[d] = float(row["Close"])
            y_vol[d] = float(row.get("Volume") or 0)
    k = {b["date"]: b for b in kis_bars if not target_date or b["date"] <= target_date}
    overlap = [d for d in k if d in y_close]
    if len(overlap) < _KIS_FILL_MIN_OVERLAP:
        return hist_full, [], f"겹치는 날 부족({len(overlap)}일)"
    ratios = [y_close[d] / k[d]["close"] for d in overlap]
    factor = median(ratios)
    worst = max(abs(r / factor - 1) for r in ratios)
    if worst > _KIS_FILL_PRICE_TOL:
        return hist_full, [], f"야후·KIS 가격 기준이 어긋남(최대 {worst * 100:.2f}%) — 채우지 않음"

    def _split_after(d: str) -> float:
        out = 1.0
        for s in splits or []:
            if s.get("date", "") > d and s.get("ratio"):
                out *= float(s["ratio"])
        return out

    vol_r = [y_vol[d] / (k[d]["volume"] * _split_after(d)) for d in overlap
             if k[d]["volume"] > 0 and y_vol.get(d)]
    if not vol_r or abs(median(vol_r) - 1) > _KIS_FILL_VOLUME_TOL:
        return hist_full, [], "야후·KIS 거래량 기준이 어긋남 — 채우지 않음"

    missing = sorted(d for d in k if d not in y_close and is_trading_day(date.fromisoformat(d), "US"))
    if not missing:
        return hist_full, [], "채울 날 없음(KIS에도 없음)"
    tz = getattr(hist_full.index, "tz", None)
    rows, idx = [], []
    for d in missing:
        b = k[d]
        row = {"Open": b["open"] * factor, "High": b["high"] * factor, "Low": b["low"] * factor,
               "Close": b["close"] * factor, "Volume": int(b["volume"] * _split_after(d))}
        for extra in hist_full.columns:
            row.setdefault(extra, 0.0)
        rows.append(row)
        t = pd.Timestamp(d)
        idx.append(t.tz_localize(tz) if tz is not None else t)
    fill = set(missing)
    keep = [_extract_bar_date(ix) not in fill for ix in hist_full.index]
    merged = pd.concat([hist_full[keep], pd.DataFrame(rows, index=pd.DatetimeIndex(idx))[hist_full.columns]])
    return merged.sort_index(), missing, f"KIS로 {len(missing)}일 채움(겹친 {len(overlap)}일, 가격 비율 {factor:.4f})"


def _settle_window_gaps(result: dict[str, dict]) -> dict[str, list[str]]:
    """빈 날 규칙을 적용하고, 휴장일 달력과 어긋나 보이는 날을 시장별로 돌려준다.

    1) 한 시장의 모든 종목(3개 이상)에 똑같이 빠진 날은 데이터가 아니라 달력 문제일
       가능성이 크다(임시공휴일 미등록 등) — 종목의 빈 날에서 빼고 따로 알린다. 그대로
       두면 그날이 창에서 빠질 때까지(90거래일) 전 종목 지표가 멈춘다.
    2) 남은 빈 날이 있는 종목은 창 전체로 계산하는 값(RSI·이동평균·MACD·ATR·지지/저항)을
       싣지 않는다 — 빈 날을 건너뛴 계산은 다른 날의 값을 섞는 대체다(계약 C3).
    3) 빈 날이 거래량 평균 구간(대상일 앞 5거래일)에 있으면 거래량 비율도 싣지 않는다.
    종가·당일 봉은 그대로 둔다. 등락률의 직전 봉 공백은 prev_gap_sessions가 따로 다룬다.
    """
    by_market: dict[str, list[str]] = {}
    for sid, p in result.items():
        if not p.get("missing") and p.get("bar_gaps") is not None:
            by_market.setdefault(_market_of(sid), []).append(sid)
    suspects: dict[str, list[str]] = {}
    for mk, sids in by_market.items():
        if len(sids) < 3:
            continue
        common = set.intersection(*(set(result[s]["bar_gaps"]) for s in sids))
        if common:
            suspects[mk] = sorted(common)
            logger.warning("[CALENDAR_CHECK] %s %s: 달력상 거래일인데 %d종목 모두 봉이 없음 — "
                           "휴장일 등록(또는 제공처 전체 누락) 확인", mk, suspects[mk], len(sids))
    for sid, p in result.items():
        gaps = p.get("bar_gaps")
        if not gaps:
            continue
        mk = _market_of(sid)
        calendar_days = set(suspects.get(mk, ()))
        real = [d for d in gaps if d not in calendar_days]
        p["bar_gaps"] = real
        if not real:
            p["bar_gap_diag"] = None
            continue
        withheld = ["technical", "support_resistance", "range"]
        p["technical"] = None
        p["support_resistance"] = None
        p["sigma_60d"] = None      # 빈 날이 낀 수익률은 하루치가 아니라 변동성이 부풀려진다
        if p.get("data_date") and set(real) & set(
                _sessions_before(p["data_date"], mk, _VOLUME_AVG_SESSIONS)):
            p["volume_ratio"] = None
            p["avg_volume_5d"] = None
            withheld.append("volume_ratio")
        p["withheld"] = withheld
        logger.warning("[BAR_GAP] %s: 지표 창 빈 날 %d일(%s) — %s 보류 · %s",
                       sid, len(real), _short_dates(real), "·".join(withheld), p.get("bar_gap_diag"))
    return suspects


# KIS 당일 거래량을 확정치로 보는 시각. 시간외 거래는 18:00에 끝나지만 집계는 더 늦다 —
# 실측 2026-12-02 18:23 실행의 9종목 거래량이 확정치보다 3~24% 적었다(한국전력
# 1,549,185 → 1,926,357). 20:30 실행(11/30·12/1)은 9종목 모두 확정치와 같았다.
_KR_VOLUME_FINAL_HOUR = 20


def _kr_after_hours_done(target_date: str) -> bool:
    """한국 대상일의 당일 거래량이 확정된 뒤인가(시간외 거래·집계 포함)."""
    now = now_kst()
    today = now.strftime("%Y-%m-%d")
    return target_date < today or (target_date == today and now.hour >= _KR_VOLUME_FINAL_HOUR)


# ── 기술적 지표 헬퍼 ────────────────────────────────────────────────────────

def _calc_rsi(closes, period: int = 14) -> float:
    """RSI(period) 계산 — pandas Series 입력"""
    if len(closes) < period + 1:
        return 50.0
    delta = closes.diff()
    gain  = delta.clip(lower=0)
    loss  = (-delta).clip(lower=0)
    denom = loss.rolling(window=period, min_periods=period).mean()
    denom = denom.where(denom != 0, other=1e-10)   # 0 나누기 방지
    rs    = gain.rolling(window=period, min_periods=period).mean() / denom
    rsi   = 100 - (100 / (1 + rs))
    valid = rsi.dropna()
    return round(float(valid.iloc[-1]), 1) if len(valid) > 0 else 50.0


def _interpret_trend(price: float, ma5, ma20, ma60, macd_hist) -> str:
    """이동평균·MACD → 추세 해석 문자열"""
    bull = 0
    bear = 0
    if ma20 is not None:
        if price > ma20: bull += 1
        else:            bear += 1
    if ma60 is not None:
        if price > ma60: bull += 1
        else:            bear += 1
    if ma5 is not None and ma20 is not None:
        if ma5 > ma20: bull += 1
        else:          bear += 1
    if macd_hist is not None:
        if macd_hist > 0: bull += 1
        else:             bear += 1
    if bull >= 4:   return "강한 상승 추세"
    if bull >= 3:   return "상승 추세"
    if bear >= 4:   return "강한 하락 추세"
    if bear >= 3:   return "하락 추세"
    return "보합/중립"


def _extract_bar_date(index_value) -> str | None:
    """yfinance 히스토리 인덱스(Timestamp) → 'YYYY-MM-DD' 문자열.
    인덱스 타입이 예상과 다르면 조용히 None을 반환해, 기준일을 모른다는 사실이
    잘못된 날짜로 위장되지 않게 한다."""
    try:
        return index_value.date().isoformat()
    except AttributeError:
        try:
            return str(index_value)[:10]
        except Exception:
            return None


def _official_close_from_info(ticker_obj, target_date: str, prior_close: float | None,
                              confirm_close: float | None = None) -> dict | None:
    """일봉의 Close가 NaN일 때 공식 종가를 info 경로로 확보한다 (계약 C2·C3).

    실측(2026-09-19 09:37, 미국장 마감 4시간 반 뒤): 관심종목 미국 11종목
    전부 일봉에 9/18 행은 있는데 Close만 NaN이었다. 그래서 토요일 아침
    브리핑이 "9월 17일(목) 기준" 데이터로 나갔다 — 미국 금요일 종가를 처음
    담아야 하는 회차인데 그 목적을 달성하지 못했고, SanDisk +10.99%,
    Coherent +7.22% 같은 큰 움직임이 통째로 빠졌다.

    같은 시점 get_info()에는 확정 종가가 이미 들어 있었다. 다만 이 필드는
    장중에는 실시간 현재가라, 그대로 믿으면 장중값을 종가로 둔갑시키는
    사고(LG전자 건과 같은 성격)가 된다. 그래서 세 겹으로 검증해 전부
    통과할 때만 채택한다:

      ① marketState가 정규장 진행 중(REGULAR)이 아닐 것 — 장 전(PRE)이면 KIS 가장 최근 행
         종가(confirm_close)와 ±0.05% 안에서 같을 때만(2026-12-03 추가)
      ② regularMarketTime을 거래소 현지 시각으로 환산한 날짜가 대상
         거래일과 일치할 것 — 이 가격이 어느 세션의 것인지 직접 확인한다
      ③ regularMarketPreviousClose가 이미 확정된 직전 거래일 종가와 일치할 것
         — 필드 의미가 바뀌거나 다른 세션을 가리키면 여기서 걸린다

    ③이 자기검증 장치다. 실측으로 11종목 전부 직전 확정 종가와 정확히
    일치하는 것을 확인했고, 어긋나면 채택하지 않고 지연 폴백으로 넘어간다.
    """
    try:
        info = ticker_obj.get_info() or {}
    except Exception:
        return None

    state = str(info.get("marketState") or "")
    if state == "REGULAR":
        return None   # 정규장 진행 중 — 지금 값은 확정 종가가 아니다
    # 장 전(PRE)은 다른 출처(KIS 가장 최근 행 종가)와 같을 때만 받는다(아래). 저녁 결산은 뉴욕
    # 06:30(장 전)에 돌아 이 경로가 늘 거절됐다 — SanDisk가 저녁마다 지연이던 이유 중 하나다.
    if state == "PRE" and not confirm_close:
        return None

    close = info.get("regularMarketPrice")
    prev = info.get("regularMarketPreviousClose")
    ts = info.get("regularMarketTime")
    if not close or not prev or not ts:
        return None

    try:
        from zoneinfo import ZoneInfo
        local = datetime.fromtimestamp(int(ts), tz=ZoneInfo(info.get("exchangeTimezoneName") or "UTC"))
    except Exception:
        return None
    if local.date().isoformat() != target_date:
        return None   # 이 가격이 가리키는 세션이 대상 거래일이 아니다

    if prior_close and abs(float(prev) - prior_close) / prior_close > 0.0005:
        return None   # 자기검증 실패 — 직전 종가가 맞지 않는다

    if state == "PRE" and abs(float(close) - confirm_close) / confirm_close > 0.0005:
        return None   # 두 출처가 다른 값을 말한다 — 받지 않는다

    return {
        "Open":   float(info.get("regularMarketOpen") or close),
        "High":   float(info.get("regularMarketDayHigh") or close),
        "Low":    float(info.get("regularMarketDayLow") or close),
        "Close":  float(close),
        "Volume": int(info.get("regularMarketVolume") or 0),
    }


def overlay_kis_bars(hist, bars: list[dict]):
    """yfinance 일봉 위에 KIS 확정 일봉(fetch_daily_bars 결과)을 덮어쓴다.

    KIS가 준 날짜의 행은 KIS 값으로 바꾸고, yfinance에 없던 날짜는 추가한다.
    그보다 오래된 구간(KIS는 최근 30거래일만 준다)은 yfinance를 그대로 둔다.

    인덱스 시간대를 원본에 맞춘다. yfinance 인덱스는 거래소 시간대가 붙어
    있는데 시간대 없는 날짜를 섞으면 정렬 자체가 실패한다.
    """
    if not bars:
        return hist
    import pandas as pd   # 이 모듈은 pandas를 수집 시점에만 불러온다

    tz = getattr(hist.index, "tz", None)

    def _ts(d: str):
        t = pd.Timestamp(d)
        return t.tz_localize(tz) if tz is not None else t

    kis_dates = {b["date"] for b in bars}
    keep = [_extract_bar_date(ix) not in kis_dates for ix in hist.index]
    kis_df = pd.DataFrame(
        [{"Open": b["open"], "High": b["high"], "Low": b["low"],
          "Close": b["close"], "Volume": b["volume"]} for b in bars],
        index=pd.DatetimeIndex([_ts(b["date"]) for b in bars]),
    )
    cols = ["Open", "High", "Low", "Close", "Volume"]
    base = hist[keep][cols] if len(hist) else hist.reindex(columns=cols)
    return pd.concat([base, kis_df]).sort_index()


def _market_of(stock_id: str) -> str:
    """종목이 속한 시장. 대상 거래일이 시장마다 다를 수 있어 필요하다 —
    저녁 결산에서 한국은 당일, 미국은 직전 세션이 정상이다."""
    return "KR" if stock_id.startswith("KR") else "US"


def _truncate_to_target(hist, target_date: str):
    """대상 거래일까지의 봉만 남긴다 (계약 C2).

    진행 중인 세션의 미완성 봉이 "종가"로 둔갑하던 문제를 끊는 지점이다.
    실측: 2026-09-02 00:36 발송 저녁 결산이 미국 9/1 장중 수치를 "3대 지수
    모두 하락 마감"이라 서술했다. 그 시각 미국장은 22:30~05:00 진행 중이었다.

    여기서 한 번 자르면 종가·등락률·거래량·기술적 지표·지지저항·캔들 패턴이
    전부 같은 기준일 위에서 계산된다 — 뒤쪽 계산을 개별로 손볼 필요가 없다.
    """
    keep = [
        i for i, ix in enumerate(hist.index)
        if (d := _extract_bar_date(ix)) is not None and d <= target_date
    ]
    return hist.iloc[keep]


def _bars_for_scoring(hist, provisional_low_date: str | None = None) -> dict:
    """전망 채점(app/engine/outlook_tracker.py)에 넘길 일봉 — 날짜·저가·종가.

    지표를 계산한 바로 그 창(대상일까지 확정된 마지막 HISTORY_BARS봉)이다. 저가가 비었거나
    0 이하면 None(모름)으로 둔다. provisional_low_date 봉의 저가도 None — 공식 종가(info)로
    만든 봉은 장중 저가가 없으면 종가로 채워져 있어, '손절선에 닿지 않음'을 결론 내는 데 쓰면
    안 된다. 그 날은 다음 실행이 받는 일봉으로 다시 본다."""
    dates: list[str] = []
    lows: list[float | None] = []
    closes: list[float] = []
    if hist is None or "Close" not in getattr(hist, "columns", ()):
        return {"dates": dates, "low": lows, "close": closes}
    low_s = hist["Low"] if "Low" in hist.columns else [None] * len(hist)
    for ix, c, lo in zip(hist.index, hist["Close"], low_s):
        d = _extract_bar_date(ix)
        if d is None or c is None or not (c == c) or c <= 0:
            continue
        ok_low = lo is not None and lo == lo and lo > 0 and d != provisional_low_date
        dates.append(d)
        lows.append(round(float(lo), 4) if ok_low else None)
        closes.append(round(float(c), 4))
    return {"dates": dates, "low": lows, "close": closes}


def _missing_record(
    stock_id: str, ticker: str, name: str, currency: str,
    target_date: str | None, reason: str,
) -> dict:
    """대상 거래일 데이터가 없을 때의 자리. 값을 지어내지 않는다 (계약 C3).

    조용한 대체가 만든 사고 — 2026-09-02 저녁 결산이 LG전자 +7.44%를 9월 1일
    대표 호재로 서술하고 18종목 중 유일한 '안전' 등급을 부여했다. 그 +7.44%는
    8월 31일 수치였고, 실제 9월 1일 LG전자는 하락했다. 전날 급등으로 최고
    등급이 매겨진 것이다.

    이전 거래일 값으로 메우는 것도, Mock으로 메우는 것도 같은 사고를 만든다.
    비어 있다는 사실 자체가 리포트에 실려야 한다.
    """
    return {
        "stock_id":   stock_id,
        "ticker":     ticker,
        "name":       name,
        "currency":   currency,
        "missing":        True,
        "missing_reason": reason,
        "target_date":    target_date,
        "price":       None,
        "change_pct":  None,
        "data_date":   None,
        "_mock":       False,
        "timestamp":   now_kst().isoformat(),
    }


def _calc_technicals(closes, price: float) -> dict:
    """RSI / 이동평균(5·20·60일) / MACD 계산"""
    n = len(closes)

    rsi  = _calc_rsi(closes)
    ma5  = round(float(closes.rolling(5).mean().iloc[-1]),  2) if n >= 5  else None
    ma20 = round(float(closes.rolling(20).mean().iloc[-1]), 2) if n >= 20 else None
    ma60 = round(float(closes.rolling(60).mean().iloc[-1]), 2) if n >= 60 else None

    macd_val = macd_sig = macd_hist = None
    if n >= 35:
        ema12      = closes.ewm(span=12, adjust=False).mean()
        ema26      = closes.ewm(span=26, adjust=False).mean()
        macd_line  = ema12 - ema26
        signal_ln  = macd_line.ewm(span=9, adjust=False).mean()
        histogram  = macd_line - signal_ln
        macd_val   = round(float(macd_line.iloc[-1]),  6)
        macd_sig   = round(float(signal_ln.iloc[-1]),  6)
        macd_hist  = round(float(histogram.iloc[-1]),  6)

    trend = _interpret_trend(price, ma5, ma20, ma60, macd_hist)
    return {
        "rsi_14":          rsi,
        "ma5":             ma5,
        "ma20":            ma20,
        "ma60":            ma60,
        "macd_line":       macd_val,
        "macd_signal":     macd_sig,
        "macd_histogram":  macd_hist,
        "trend_signal":    trend,
    }


def _sanitize_ohlc(hist):
    """0 이하인 시가·고가·저가·종가를 비어 있는 값(NaN)으로 바꾼다.

    실측(2026-11-23 저녁): LG전자 당일 봉의 시가·저가가 0으로 들어와, 참고 가격대
    검증이 청산가 0원(−10.74R)이라는 불가능한 손실을 기록했다. 같은 봉은 캔들
    판정과 ATR(평균 실제 변동폭)도 왜곡한다. 0을 그대로 두면 "가격이 0원까지
    내려갔다"는 뜻이 되므로, 값이 없는 것으로 다룬다.
    """
    cols = [c for c in ("Open", "High", "Low", "Close") if c in getattr(hist, "columns", [])]
    if not cols:
        return hist
    bad = (hist[cols] <= 0)
    if not bad.to_numpy().any():
        return hist
    out = hist.copy()
    for c in cols:
        out.loc[out[c] <= 0, c] = float("nan")
    logger.info("일봉 %d칸이 0 이하라 비어 있는 값으로 처리", int(bad.to_numpy().sum()))
    return out


def _extract_splits(hist) -> list[dict]:
    """yfinance 일봉의 'Stock Splits' 열에서 분할 기록을 꺼낸다.

    KIS 일봉을 덮어쓰면(overlay_kis_bars) 이 열이 사라지므로 덮어쓰기 전에 읽는다.
    실행 사이에 저장된 가격(등급 이력·참고 가격대 기록)은 분할 전 기준이라,
    분할을 모르면 SanDisk(2026-11-20, 8:1)처럼 −89% 같은 가짜 수익률이 생긴다.
    """
    if "Stock Splits" not in getattr(hist, "columns", []):
        return []
    events = []
    for ix, v in hist["Stock Splits"].items():
        try:
            ratio = float(v)
        except (TypeError, ValueError):
            continue
        if ratio and ratio == ratio and abs(ratio - 1.0) > 1e-9:
            d = _extract_bar_date(ix)
            if d:
                events.append({"date": d, "ratio": ratio})
    return events


def _sessions_between(prev_d: str, cur_d: str, market: str) -> int:
    """prev_d와 cur_d 사이(양끝 제외)에 있었던 거래일 수 — 비어 있는 봉의 개수."""
    from datetime import date, timedelta
    d, end, n = date.fromisoformat(prev_d) + timedelta(days=1), date.fromisoformat(cur_d), 0
    while d < end:
        if is_trading_day(d, market):
            n += 1
        d += timedelta(days=1)
    return n


def _prev_close_from_info(ticker_obj, data_date: str, close: float) -> float | None:
    """직전 거래일 봉이 비어 있을 때, 거래소가 공시한 직전 종가를 info에서 받는다.

    그 info가 정말 data_date 세션을 가리키는지 두 가지로 확인한다 — 세션 날짜
    (거래소 현지 시각 기준)가 같고, 현재가가 우리가 가진 종가와 0.2% 안에서 같을 것.
    하나라도 어긋나면 쓰지 않는다(None).
    """
    try:
        info = ticker_obj.get_info() or {}
    except Exception:
        return None
    px, prev, ts = info.get("regularMarketPrice"), info.get("regularMarketPreviousClose"), info.get("regularMarketTime")
    if not (px and prev and ts and close):
        return None
    try:
        from zoneinfo import ZoneInfo
        local = datetime.fromtimestamp(int(ts), tz=ZoneInfo(info.get("exchangeTimezoneName") or "UTC"))
    except Exception:
        return None
    if local.date().isoformat() != data_date:
        return None
    if abs(float(px) - close) / close > 0.002:
        return None
    return float(prev)


def _calc_volatility(hist, atr_window: int = 14, high_window: int = 22) -> dict:
    """ATR(평균 실제 변동폭)과 최근 고가 — 참고 가격대(trade_levels)의 손절폭·
    추적 손절선 계산에 쓴다. 이력이 부족하면 None."""
    try:
        h = hist[["High", "Low", "Close"]].dropna()
        if len(h) < atr_window + 1:
            return {"atr14": None, "high_22d": None}
        prev_close = h["Close"].shift(1)
        tr = (h["High"] - h["Low"]).combine(
            (h["High"] - prev_close).abs(), max).combine((h["Low"] - prev_close).abs(), max)
        atr = float(tr.iloc[-atr_window:].mean())
        high = float(h["High"].iloc[-high_window:].max())
        return {"atr14": round(atr, 4), "high_22d": round(high, 4)}
    except Exception as e:
        logger.debug("변동성 계산 실패: %s", e)
        return {"atr14": None, "high_22d": None}


def _classify_candle(open_: float, high: float, low: float, close: float) -> dict:
    """당일 캔들 모양(장대양봉/장대음봉/도지/망치형/유성형/일반형) 자동 판별.
    body_ratio = 몸통 / 전체 변동폭. 그림자 비교는 몸통 대비 배수로 판단.
    """
    total_range = high - low
    body = abs(close - open_)
    direction = "양봉" if close >= open_ else "음봉"

    if total_range <= 0:
        return {"pattern": "보합", "direction": direction, "body_ratio": 0.0}

    body_ratio = round(body / total_range, 2)
    upper_shadow = high - max(open_, close)
    lower_shadow = min(open_, close) - low

    if body_ratio < 0.1:
        pattern = "도지"
    elif body_ratio > 0.6:
        pattern = "장대양봉" if direction == "양봉" else "장대음봉"
    elif lower_shadow > body * 2 and upper_shadow < body * 0.5:
        pattern = "망치형"
    elif upper_shadow > body * 2 and lower_shadow < body * 0.5:
        pattern = "유성형"
    else:
        pattern = "일반형"

    return {"pattern": pattern, "direction": direction, "body_ratio": body_ratio}


def _mock_candle_ohlc(price: float, prev_close: float) -> tuple[float, float, float, float]:
    """Mock 모드용 당일 OHLC 합성 — prev_close를 시가, price를 종가로 근사"""
    open_ = prev_close
    close = price
    extra_hi = abs(close - open_) * random.uniform(0.1, 0.7) + open_ * 0.002
    extra_lo = abs(close - open_) * random.uniform(0.1, 0.7) + open_ * 0.002
    high = max(open_, close) + extra_hi
    low  = min(open_, close) - extra_lo
    return open_, high, low, close


def _detect_swing_points(high_s, low_s, window: int = 5) -> tuple[list, list]:
    """스윙 고점/저점 탐지 — 좌우 window개 봉보다 고점/저점이면 스윙 포인트로 인정.
    반환: ([(index, price), ...] 고점, [(index, price), ...] 저점)
    """
    n = len(high_s)
    swing_highs: list[tuple[int, float]] = []
    swing_lows:  list[tuple[int, float]] = []
    for i in range(window, n - window):
        h_win = high_s.iloc[i - window: i + window + 1]
        l_win = low_s.iloc[i - window: i + window + 1]
        if high_s.iloc[i] >= h_win.max():
            swing_highs.append((i, float(high_s.iloc[i])))
        if low_s.iloc[i] <= l_win.min():
            swing_lows.append((i, float(low_s.iloc[i])))
    return swing_highs, swing_lows


def _cluster_zones(points: list[tuple[int, float]], n_bars: int, tolerance_pct: float = 1.5) -> list[dict]:
    """근접한 스윙 포인트를 하나의 지지/저항 zone으로 묶고 강도점수(0~100)를 매긴다.
    강도점수 = 터치 횟수(25점/회) + 최근 20봉 이내 터치 시 가산(15점), 100점 상한.
    """
    if not points:
        return []
    ordered = sorted(points, key=lambda p: p[1])
    clusters: list[list[tuple[int, float]]] = [[ordered[0]]]
    for idx, price in ordered[1:]:
        cluster_mid = sum(p for _, p in clusters[-1]) / len(clusters[-1])
        if cluster_mid and abs(price - cluster_mid) / cluster_mid * 100 <= tolerance_pct:
            clusters[-1].append((idx, price))
        else:
            clusters.append([(idx, price)])

    zones = []
    for cluster in clusters:
        prices  = [p for _, p in cluster]
        idxs    = [i for i, _ in cluster]
        touches = len(cluster)
        recent  = (n_bars - 1 - max(idxs)) <= 20
        strength = min(100, touches * 25 + (15 if recent else 0))
        zones.append({
            "low":      round(min(prices), 2),
            "high":     round(max(prices), 2),
            "touches":  touches,
            "strength": strength,
        })
    return zones


def _calc_support_resistance(hist, price: float) -> dict:
    """일봉 High/Low 기반 스윙 고점/저점 클러스터링으로 지지·저항 박스와 손익비를 계산한다.
    손익비 = 저항까지 상승여력% / 지지까지 하락위험% — 2.0 이상이면 기준 충족으로 표시.
    (매수·매도 지시가 아닌 조건부 참고 지표 — report_builder.py에서 "~검토 가능한 자리" 형태로만 서술)
    """
    try:
        hl = hist[["High", "Low"]].dropna()
        if len(hl) < 15:
            return {}
        high_s = hl["High"].reset_index(drop=True)
        low_s  = hl["Low"].reset_index(drop=True)
        n = len(high_s)

        swing_highs, swing_lows = _detect_swing_points(high_s, low_s)
        resistance_pts = [(i, p) for i, p in swing_highs if p > price]
        support_pts    = [(i, p) for i, p in swing_lows  if p < price]

        resistance_zones = sorted(_cluster_zones(resistance_pts, n), key=lambda z: z["low"])
        support_zones    = sorted(_cluster_zones(support_pts, n),    key=lambda z: -z["high"])

        nearest_resistance = resistance_zones[0] if resistance_zones else None
        nearest_support    = support_zones[0]    if support_zones    else None

        upside_pct   = round((nearest_resistance["low"]  - price) / price * 100, 1) if nearest_resistance else None
        downside_pct = round((price - nearest_support["high"]) / price * 100, 1)    if nearest_support    else None

        risk_reward = None
        if upside_pct is not None and downside_pct is not None and downside_pct > 0:
            risk_reward = round(upside_pct / downside_pct, 2)

        return {
            "resistance_zones":       resistance_zones[:2],
            "support_zones":          support_zones[:2],
            "nearest_resistance_pct": upside_pct,
            "nearest_support_pct":    downside_pct,
            "risk_reward_ratio":      risk_reward,
            "risk_reward_meets_bar":  bool(risk_reward is not None and risk_reward >= 2.0),
        }
    except Exception as e:
        logger.debug("지지/저항 계산 실패: %s", e)
        return {}


def _mock_support_resistance(price: float) -> dict:
    """Mock 모드용 지지/저항 — 현재가 기준 랜덤 오프셋으로 합성 (실제 스윙 탐지 아님)"""
    resistance_low = round(price * random.uniform(1.02, 1.08), 2)
    support_high   = round(price * random.uniform(0.92, 0.98), 2)
    upside_pct     = round((resistance_low - price) / price * 100, 1)
    downside_pct   = round((price - support_high) / price * 100, 1)
    risk_reward    = round(upside_pct / downside_pct, 2) if downside_pct > 0 else None

    return {
        "resistance_zones": [{
            "low": resistance_low, "high": round(resistance_low * 1.01, 2),
            "touches": random.randint(1, 3), "strength": random.randint(30, 70),
        }],
        "support_zones": [{
            "low": round(support_high * 0.99, 2), "high": support_high,
            "touches": random.randint(1, 3), "strength": random.randint(30, 70),
        }],
        "nearest_resistance_pct": upside_pct,
        "nearest_support_pct":    downside_pct,
        "risk_reward_ratio":      risk_reward,
        "risk_reward_meets_bar":  bool(risk_reward is not None and risk_reward >= 2.0),
    }


def _parse_naver_trend(rows: list[dict], through_date: str | None = None) -> list[dict]:
    """네이버 증권의 일별 투자자별 순매매(주식수, "-2,039,941" 같은 글자)를 최신순으로 읽는다.
    through_date("YYYY-MM-DD") 뒤의 날과 값이 비어 있는 날은 버린다."""
    daily = []
    for r in rows:
        raw = str(r.get("bizdate") or "")
        day = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        if len(raw) != 8 or (through_date and day > through_date):
            continue
        try:
            daily.append({"date": day, **{k: int(str(r[f]).replace(",", ""))
                                          for k, f in _NAVER_TREND_FIELDS.items()}})
        except (KeyError, ValueError):
            continue
    return sorted(daily, key=lambda d: d["date"], reverse=True)


def _fetch_investor_flow(ticker: str, through_date: str | None = None) -> dict:
    """KR 종목의 개인/외국인/기관 순매매 수급 데이터 수집 (네이버 증권 — 비공식 소스).
    실패(주소·형식 변경·네트워크 오류·데이터 부족·며칠째 멈춘 값) 시 예외를 던지고, 호출부는
    그 종목의 수급을 비워 둔다.
    """
    resp = requests.get(
        _NAVER_TREND_URL.format(ticker=ticker),
        params={"pageSize": 30},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=10,
    )
    resp.raise_for_status()
    daily = _parse_naver_trend(resp.json(), through_date)
    if len(daily) < 3:
        raise ValueError(f"수급 데이터 파싱 실패 또는 부족 (rows={len(daily)})")
    if through_date and _sessions_between(daily[0]["date"], through_date, "KR") >= 1:
        raise ValueError(f"수급이 {daily[0]['date']}에 멈춰 있음 (대상일 {through_date})")
    return _summarize_daily_flows(daily, source="naver")


def check_backup_flow(price_data: dict[str, dict], target_date: str | None) -> tuple[str | None, str | None]:
    """예비 수급(네이버)이 살아 있는지 본다. 반환: ("정상"·"끊김", 끊긴 이유) — 볼 것이 없으면 (None, None).

    KIS가 응답하지 않는 날에만 쓰는 경로라, 끊겨도 그날까지 아무도 모른다(2026-12-30에 그렇게
    드러났다). 이번 실행이 네이버 값을 이미 썼으면 그것으로 확인된 것이고, 아니면 국내 종목
    하나만 받아 본다. 받은 값은 버린다 — 리포트에 쓰는 값은 바뀌지 않는다.
    """
    flows = {sid: p.get("investor_flow") or {} for sid, p in price_data.items() if sid.startswith("KR_")}
    if any(f.get("_source") == "naver" for f in flows.values()):
        return "정상", None
    real = [sid for sid, f in flows.items() if f and (f.get("_failed") or not f.get("_mock"))]
    if not real:                     # Mock 모드이거나 국내 종목이 없다
        return None, None
    ticker, reason = real[0][3:], None
    for attempt in range(2):         # 잠깐의 통신 오류를 끊긴 것으로 보지 않게 한 번 더 받아 본다
        if attempt:
            time.sleep(2)
        try:
            _fetch_investor_flow(ticker, target_date)
            return "정상", None
        except Exception as e:
            reason = f"{ticker} {type(e).__name__}: {str(e)[:120]}"
    return "끊김", reason


def _mock_investor_flow() -> dict:
    """Mock 모드 / 실데이터 수집 실패 시 합성 수급 데이터"""
    result: dict = {"_mock": True}
    for days in (3, 5, 10, 20):
        inst = random.randint(-2_000_000, 2_000_000)
        frgn = random.randint(-3_000_000, 3_000_000)
        result[f"institution_net_{days}d"] = inst
        result[f"foreign_net_{days}d"] = frgn
        result[f"individual_net_{days}d_est"] = -(inst + frgn)
    return result


def _fetch_analyst_data(ticker_obj, sym: str, current_price: float) -> dict:
    """애널리스트 목표주가·추천등급 수집 (ETF·한국 종목 제외)"""
    if sym in _SKIP_ANALYST_SYMBOLS or any(sym.endswith(s) for s in _SKIP_ANALYST_SUFFIXES):
        return {}
    try:
        info         = ticker_obj.info
        target_mean  = info.get("targetMeanPrice")
        target_high  = info.get("targetHighPrice")
        target_low   = info.get("targetLowPrice")
        rec          = (info.get("recommendationKey") or "").lower()
        num_analysts = int(info.get("numberOfAnalystOpinions") or 0)
        if not target_mean:
            return {}
        upside = round((float(target_mean) - current_price) / current_price * 100, 1)
        return {
            "target_mean":   round(float(target_mean), 2),
            "target_high":   round(float(target_high), 2) if target_high else None,
            "target_low":    round(float(target_low),  2) if target_low  else None,
            "upside_pct":    upside,
            "recommendation": rec,
            "num_analysts":  num_analysts,
        }
    except Exception as e:
        logger.debug("애널리스트 데이터 수집 실패 (%s): %s", sym, e)
        return {}

# yfinance 심볼 매핑 (stock_id → yfinance 심볼, 한국명, 통화)
YFINANCE_MAP: dict[str, tuple[str, str, str]] = {
    # ── 한국 ────────────────────────────────────────────────────────────────
    "KR_005930": ("005930.KS", "삼성전자",     "KRW"),
    "KR_000660": ("000660.KS", "SK하이닉스",   "KRW"),
    "KR_069500": ("069500.KS", "KODEX 200",    "KRW"),
    "KR_010120": ("010120.KS", "LS ELECTRIC",  "KRW"),
    "KR_015760": ("015760.KS", "한국전력",      "KRW"),
    "KR_066570": ("066570.KS", "LG전자",        "KRW"),
    "KR_138080": ("138080.KQ", "오이솔루션",    "KRW"),   # 광통신 (KOSDAQ)
    "KR_042700": ("042700.KS", "한미반도체",    "KRW"),   # 반도체 후공정 장비 (KOSPI)
    "KR_319660": ("319660.KQ", "피에스케이",    "KRW"),   # 반도체 전공정 장비 (KOSDAQ)
    # ── 미국 ────────────────────────────────────────────────────────────────
    "US_NVDA":   ("NVDA",  "NVIDIA",              "USD"),
    "US_QQQ":    ("QQQ",   "Invesco QQQ",         "USD"),
    "US_VOO":    ("VOO",   "Vanguard S&P500 ETF", "USD"),
    "US_QTUM":   ("QTUM",  "Defiance Quantum ETF","USD"),
    "US_VST":    ("VST",   "Vistra Energy",        "USD"),
    "US_SCHD":   ("SCHD",  "Schwab Dividend ETF", "USD"),
    "US_SNDK":   ("SNDK",  "SanDisk",             "USD"),
    "US_COHR":   ("COHR",  "Coherent Corp",        "USD"),  # 광통신
    "US_CIEN":   ("CIEN",  "Ciena",               "USD"),   # 광통신
    "US_SPCX":   ("SPCX",  "SpaceX",              "USD"),   # 우주항공
    # ── 대만 ────────────────────────────────────────────────────────────────
    "TW_TSM":    ("TSM",   "TSMC",                "USD"),
}

# Mock 기준 가격 (실제 API 연결 전 테스트용 — USE_MOCK_DATA=true 또는 yfinance 실패 시 사용)
_BASE_PRICES: dict[str, dict] = {
    # ── 한국 ────────────────────────────────────────────────────────────────
    "KR_005930": {"ticker": "005930", "name": "삼성전자",    "base": 58000,   "currency": "KRW", "market_cap_b": 346000},
    "KR_000660": {"ticker": "000660", "name": "SK하이닉스",  "base": 185000,  "currency": "KRW", "market_cap_b": 135000},
    "KR_069500": {"ticker": "069500", "name": "KODEX 200",   "base": 37000,   "currency": "KRW", "market_cap_b": 12000},
    "KR_010120": {"ticker": "010120", "name": "LS ELECTRIC", "base": 280000,  "currency": "KRW", "market_cap_b": 6800},
    "KR_015760": {"ticker": "015760", "name": "한국전력",     "base": 22000,   "currency": "KRW", "market_cap_b": 14000},
    "KR_066570": {"ticker": "066570", "name": "LG전자",       "base": 95000,   "currency": "KRW", "market_cap_b": 15500},
    "KR_138080": {"ticker": "138080", "name": "오이솔루션",   "base": 53000,   "currency": "KRW", "market_cap_b": 2100},
    "KR_042700": {"ticker": "042700", "name": "한미반도체",   "base": 199000,  "currency": "KRW", "market_cap_b": 19000},
    "KR_319660": {"ticker": "319660", "name": "피에스케이",   "base": 120000,  "currency": "KRW", "market_cap_b": 1700},
    # ── 미국 ────────────────────────────────────────────────────────────────
    "US_NVDA":   {"ticker": "NVDA",  "name": "NVIDIA",              "base": 135.0,  "currency": "USD", "market_cap_b": 3310},
    "US_QQQ":    {"ticker": "QQQ",   "name": "Invesco QQQ",         "base": 490.0,  "currency": "USD", "market_cap_b": 310},
    "US_VOO":    {"ticker": "VOO",   "name": "Vanguard S&P500 ETF", "base": 520.0,  "currency": "USD", "market_cap_b": 540},
    "US_QTUM":   {"ticker": "QTUM",  "name": "Defiance Quantum ETF","base": 65.0,   "currency": "USD", "market_cap_b": 2},
    "US_VST":    {"ticker": "VST",   "name": "Vistra Energy",        "base": 120.0,  "currency": "USD", "market_cap_b": 48},
    "US_SCHD":   {"ticker": "SCHD",  "name": "Schwab Dividend ETF", "base": 27.0,   "currency": "USD", "market_cap_b": 62},
    "US_SNDK":   {"ticker": "SNDK",  "name": "SanDisk",             "base": 50.0,   "currency": "USD", "market_cap_b": 10},
    "US_COHR":   {"ticker": "COHR",  "name": "Coherent Corp",        "base": 85.0,   "currency": "USD", "market_cap_b": 20},
    "US_CIEN":   {"ticker": "CIEN",  "name": "Ciena",               "base": 75.0,   "currency": "USD", "market_cap_b": 12},
    "US_SPCX":   {"ticker": "SPCX",  "name": "SpaceX",              "base": 161.0,  "currency": "USD", "market_cap_b": 390},
    # ── 대만 ────────────────────────────────────────────────────────────────
    "TW_TSM":    {"ticker": "TSM",   "name": "TSMC",                "base": 192.0,  "currency": "USD", "market_cap_b": 995},
}


class PriceCollector:
    def __init__(self) -> None:
        self.use_mock = os.getenv("USE_MOCK_DATA", "true").lower() == "true"
        # 마지막 수집에서 한 시장 전 종목에 똑같이 빠진 날 — 휴장일 달력 점검용
        self.calendar_suspects: dict[str, list[str]] = {}
        # 마지막 수집의 종목별 일봉(날짜·저가·종가) — 전망 채점용. 리포트 JSON에는 넣지 않는다
        self.bars: dict[str, dict] = {}

    def collect(
        self,
        stock_ids: list[str] | None = None,
        target: dict[str, str] | None = None,
    ) -> dict[str, dict]:
        """target — 시장별 대상 거래일 {"KR": "2026-09-01", "US": "2026-09-01"}.
        resolve_target_session()이 확정한 값을 그대로 받는다 (계약 C1)."""
        targets = stock_ids or list(_BASE_PRICES.keys())
        if self.use_mock:
            logger.info("PriceCollector: Mock 모드")
            return self._collect_mock(targets)
        logger.info(
            "PriceCollector: 실제 데이터 모드 (yfinance) — 대상 거래일 %s",
            target or "미지정",
        )
        return self._collect_real(targets, target)

    # ── 실제 데이터 ──────────────────────────────────────────────────────────

    def _collect_real(
        self, stock_ids: list[str], target: dict[str, str] | None = None
    ) -> dict[str, dict]:
        try:
            import pandas as pd
            import yfinance as yf
        except ImportError:
            logger.warning("yfinance 미설치 → Mock 폴백")
            return self._collect_mock(stock_ids)

        result: dict[str, dict] = {}
        self.bars = {}

        for sid in stock_ids:
            if sid not in YFINANCE_MAP:
                # Mock으로 메우면 지어낸 값이 실제 리포트에 섞인다 (계약 C3)
                logger.warning("%s: YFINANCE_MAP 미등록 → 결측 처리", sid)
                result[sid] = _missing_record(
                    sid, sid, sid, "KRW", None, "심볼 매핑 없음"
                )
                continue

            sym, name, currency = YFINANCE_MAP[sid]
            target_date = (target or {}).get(_market_of(sid))
            display_ticker = sym.replace(".KS", "").replace(".KQ", "")
            try:
                ticker = yf.Ticker(sym)
                # 지표 창은 대상일까지 확정된 마지막 HISTORY_BARS봉 — 넉넉히 받아 아래에서
                # 직접 자른다(HISTORY_BARS 설명 참고).
                # 국내 종목은 배당 미반영(auto_adjust=False)으로 받는다 — 위에
                # 덮어쓸 KIS 일봉이 배당을 반영하지 않는 수정주가(국내 HTS·포털
                # 차트 기준)라, 기준을 맞추지 않으면 이음매에 단차가 생긴다.
                hist_full = ticker.history(
                    period=_HISTORY_FETCH_PERIOD, auto_adjust=not sid.startswith("KR_"),
                )
                # 분할은 예전과 같은 범위(최근 HISTORY_BARS행)에서, KIS 덮어쓰기 전에 읽는다
                splits = _extract_splits(hist_full.iloc[-HISTORY_BARS:])
                kis_same_day_volume: int | None = None
                raw_full = hist_full                      # 진단용 원본(정리 전)
                hist_full = _sanitize_ohlc(hist_full)
                hist = hist_full

                # 계약 C2 - 대상 거래일 이후의 봉을 잘라낸다.
                if target_date:
                    hist = _truncate_to_target(hist, target_date)

                close_s = hist["Close"].dropna() if "Close" in hist.columns else None

                # 반드시 dropna() 이후의 close_s로 판정해야 한다. 원본 hist의
                # 마지막 인덱스를 보면 안 된다 - yfinance는 종가가 아직 확정되지
                # 않은 날에도 Close=NaN인 자리 행을 준다(비미국 거래소에서 흔하다).
                latest_bar = (
                    _extract_bar_date(close_s.index[-1])
                    if close_s is not None and len(close_s) else None
                )

                # 대상일 앞의 봉까지 비어 있거나(지연) 지표 창 안에 빈 날이 있으면 — 실측
                # 2026-11-25~12-01 SanDisk: 액면분할(11/20) 뒤 클라우드 저녁 실행은 매번
                # 11/19에 멈췄고, 아침 실행은 마지막 봉은 있어도 중간 봉이 빠지곤 했다.
                # 같은 데이터를 다른 조회 방식(기간 대신 시작·끝 날짜)으로 한 번 더 받고,
                # 그래도 비면 야후 응답이 어땠는지 남겨 원인을 확정한다.
                mk = _market_of(sid)
                gap_diag = None
                raw_first, retry_raw, refetched = raw_full, None, False
                holes = (_window_gaps(_last_bars(hist).index, mk)
                         if close_s is not None and len(close_s) else [])
                stale_gap = bool(target_date and latest_bar and latest_bar < target_date
                                 and _sessions_between(latest_bar, target_date, mk) >= 1)
                if stale_gap or holes:
                    first_diag = _gap_diag(raw_full, latest_bar, target_date) if stale_gap else None
                    r_latest, r_holes = None, None
                    refetched = True
                    try:
                        retry_raw = _refetch_by_dates(ticker, sid, target_date or latest_bar)
                        retry = _sanitize_ohlc(retry_raw)
                        r_hist = _truncate_to_target(retry, target_date) if target_date else retry
                        r_close = r_hist["Close"].dropna() if "Close" in r_hist.columns else None
                        if r_close is not None and len(r_close):
                            r_latest = _extract_bar_date(r_close.index[-1])
                            r_holes = _window_gaps(_last_bars(r_hist).index, mk)
                    except Exception as e:
                        logger.info("%s: 날짜 지정 재조회 실패: %s", sid, e)
                    # 더 최근까지 왔거나, 같은 날까지 오면서 빈 날이 적으면 바꾼다
                    if r_latest and (r_latest > latest_bar or (
                            r_latest == latest_bar and r_holes is not None and len(r_holes) < len(holes))):
                        logger.info("[REFETCH] %s: 기간 조회 %s까지·빈 날 %d → 날짜 지정 재조회 %s까지·빈 날 %d",
                                    sid, latest_bar, len(holes), r_latest, len(r_holes or []))
                        splits = _extract_splits(retry_raw.iloc[-HISTORY_BARS:])
                        raw_full, hist_full, hist, close_s, latest_bar = retry_raw, retry, r_hist, r_close, r_latest
                    if stale_gap and latest_bar != target_date:
                        gap_diag = (f"기간 조회: {first_diag} / 날짜 조회: "
                                    + (_gap_diag(retry_raw, latest_bar, target_date)
                                       if retry_raw is not None else "실패"))

                # 국내 종목은 대상일이 마감된 뒤라면 yfinance 응답 여부와
                # 무관하게 **항상 KIS를 먼저 시도**해 확정치로 덮어쓴다.
                #
                # 원래는 "yfinance가 대상일 데이터를 안 주면" KIS로 재시도하는
                # 구조였다. 그런데 yfinance가 대상일과 날짜가 일치하는 행을
                # 주더라도 그 값 자체가 아직 확정 전(장 마감 직후 몇 분간
                # 정산 중인 값)인 사례가 실측됐다: 2026-09-18 15:48(마감 18분
                # 뒤) 삼성전자가 +2.87%로 수집됐는데, 5분 뒤 재조회하니
                # +3.37%(KIS와 일치)로 바뀌어 있었다. "날짜가 맞으면 신선하다"
                # 는 판정 자체에 구멍이 있었던 것 — 그래서 날짜 일치 여부로
                # KIS 시도를 게이트하지 않는다.
                #
                # 방어 장치: target_date가 정상적으로 계산됐다면(resolve_
                # target_session) 이미 마감된 세션만 가리키지만, 혹시라도
                # 당일 개장 중인 날짜가 넘어오면 KIS의 "당일 행"은 아직
                # 확정 종가가 아니라 실시간 체결가다 — 그걸 확정 종가로
                # 받아들이면 LG전자 사고와 같은 성격의 오염이 재발한다.
                # 이 종목의 대상일 종가가 실제로 어디서 왔는지 — 실행 이력 주석과
                # 품질 알림이 이 값을 집계한다(kis / info / yfinance / stale)
                price_source = "yfinance"
                kr_session_open = (
                    target_date == now_kst().strftime("%Y-%m-%d")
                    and market_session_state("KR") != "마감"
                )
                if target_date and sid.startswith("KR_") and kr_session_open:
                    logger.debug(
                        "%s: 대상일 %s이 아직 개장 중(KR 세션=%s) — KIS 조회 보류",
                        sid, target_date, market_session_state("KR"),
                    )
                elif target_date and sid.startswith("KR_") and _kis_collector.is_configured():
                    # KIS 확정 일봉(가장 최근 행 제외)으로 과거 구간을 채운다.
                    # KIS의 가장 최근 행은 종가 자리에 현재가 — 장 마감 뒤엔
                    # 시간외 단일가 — 가 들어 있어 쓰지 않는다(실측 10/16 삼성전자:
                    # 토요일 KIS 217,000 → 월요일 215,500, yfinance는 처음부터
                    # 215,500). 그래서 대상일이 KIS의 가장 최근 행이면(저녁 결산 등)
                    # 대상일 봉은 아래로 이어지는 yfinance 정규장 종가 → 공식 종가
                    # (info) → 지연 순서로 채워진다. 다음 거래일이 시작돼 대상일
                    # 행이 확정되면 그때는 KIS 값을 쓴다.
                    try:
                        kis_bars = _kis_collector.fetch_daily_bars(
                            display_ticker, through_date=target_date
                        )
                        hist_full = overlay_kis_bars(hist_full, kis_bars)
                        hist = _truncate_to_target(hist_full, target_date)
                        close_s = hist["Close"].dropna()
                        latest_bar = _extract_bar_date(close_s.index[-1]) if len(close_s) else None
                        if kis_bars[-1]["date"] == target_date:
                            price_source = "kis"
                            logger.info(
                                "%s: KIS 확정 일봉 %d개로 대상 거래일 %s까지 교체",
                                sid, len(kis_bars), target_date,
                            )
                        else:
                            logger.info(
                                "%s: 대상일 %s은 KIS에서 아직 미확정(시간외 반영 가능) — "
                                "직전 확정 일봉 %d개만 교체, 대상일은 정규장 종가 소스 사용",
                                sid, target_date, len(kis_bars),
                            )
                            # 종가는 못 쓰지만 거래량은 시간외 거래가 끝나면 그대로다 — 아래에서 쓴다
                            kis_same_day_volume = _kis_collector.same_day_volume(
                                display_ticker, target_date
                            )
                    except Exception as e:
                        logger.debug("%s: KIS 일봉 조회 실패 → yfinance 값 사용: %s", sid, e)

                # 미국 종목 — 야후가 비워 보낸 날(지연·창 안 빈 날)을 KIS 확정 일봉으로 채운다.
                # KIS의 가장 최근 행은 확정치가 아니라 빼므로, 대상일이 KIS의 가장 최근 행이면
                # 대상일 봉은 채워지지 않고 아래 공식 종가(info) → 지연 순서로 간다.
                kis_filled: list[str] = []
                kis_fill_note = None
                if (not sid.startswith("KR_") and _kis_collector.is_configured()
                        and close_s is not None and len(close_s)):
                    still_holes = _window_gaps(_last_bars(hist).index, mk)
                    still_stale = bool(target_date and latest_bar and latest_bar < target_date
                                       and _sessions_between(latest_bar, target_date, mk) >= 1)
                    if still_holes or still_stale:
                        try:
                            us_bars = _kis_collector.fetch_us_daily_bars(sym)
                            # 분할: 이번 야후 응답에 보인 것 + 저장된 기록(응답에 분할 행이 빠질 수 있다)
                            known = {e["date"]: e for e in [*_known_splits(sid), *splits] if e.get("date")}
                            filled_full, kis_filled, kis_fill_note = _kis_us_fill(
                                hist_full, us_bars, target_date, list(known.values()))
                            if kis_filled:
                                hist_full = filled_full
                                hist = _truncate_to_target(hist_full, target_date) if target_date else hist_full
                                close_s = hist["Close"].dropna()
                                latest_bar = _extract_bar_date(close_s.index[-1]) if len(close_s) else None
                                if target_date and latest_bar == target_date and target_date in kis_filled:
                                    price_source = "kis"
                        except Exception as e:
                            kis_fill_note = f"KIS 조회 실패: {e}"
                        logger.info("[KIS_US] %s: %s", sid, kis_fill_note)

                if target_date and latest_bar != target_date:
                    # KIS도 실패(또는 시도 안 함)했고 yfinance도 대상일 종가가
                    # 없다. 실측(2026-09-14~18, 5거래일 연속): 한국장 마감
                    # 9시간 뒤에도, 미국장 마감 4시간 뒤에도 최신 봉이 없었다 —
                    # 발표 지연이지 데이터 자체가 없는 게 아니다. 이걸 바로
                    # 결측 처리하면 관심종목 절반 이상이 매일 리포트에서
                    # 통째로 빠진다(실제로 그랬다).
                    #
                    # 계약 C3 - 정말 데이터가 없으면(결측) 메우지 않는다.
                    # 단, "대상일 데이터가 아직 없다"와 "직전 거래일까지는
                    # 실제로 확보돼 있다"는 다르다. hist_full(절단 전 원본)에
                    # 실제 완결된 이전 거래일 종가가 있다면 그것으로 대체하되
                    # - LG전자 사고처럼 그 값을 대상일 종가인 척 하지 않는다.
                    # data_date를 정직하게 실제 날짜로 남기고 "지연(stale)"
                    # 상태로 리포트에 전달해, 프롬프트가 "오늘 등락"으로
                    # 서술하지 못하게 명시적으로 알린다.
                    # 대상일까지만 본다 — 원본에는 대상일 뒤의 진행 중 세션 봉(장중 현재가)이
                    # 있을 수 있다. 예약이 밀려 한국 장중에 돈 실행에서 전날 봉이 비면
                    # 그 장중 가격이 '지연 종가'로 쓰일 수 있었다(계약 C2).
                    prior_src = _truncate_to_target(hist_full, target_date)
                    prior = (
                        prior_src["Close"].dropna()
                        if "Close" in prior_src.columns else None
                    )

                    # 지연 폴백으로 물러나기 전에, 공식 종가가 info 경로에
                    # 이미 와 있는지 확인한다. 일봉 Close만 NaN이고 실제
                    # 확정 종가는 나와 있는 경우가 흔하다(실측 2026-09-19:
                    # 미국 11종목 전부 이 상태였고, 그 탓에 토요일 아침
                    # 브리핑이 미국 금요일 종가를 담지 못했다).
                    info_bar = None
                    if prior is not None and len(prior) >= 1:
                        confirm = None      # 확인값 조회 실패는 '확인값 없음'일 뿐 — 종목을 결측으로 만들지 않는다
                        if not sid.startswith("KR_") and _kis_collector.is_configured():
                            try:
                                confirm = _kis_collector.us_latest_close(sym, target_date)
                            except Exception as e:
                                logger.info("%s: KIS 확인값 조회 실패: %s", sid, e)
                        info_bar = _official_close_from_info(
                            ticker, target_date, float(prior.iloc[-1]), confirm_close=confirm,
                        )
                    if info_bar is not None:
                        older_mask = [
                            (d := _extract_bar_date(ix)) is not None and d < target_date
                            for ix in hist_full.index
                        ]
                        hist = pd.concat([
                            hist_full[older_mask],
                            pd.DataFrame([info_bar], index=[pd.Timestamp(target_date)]),
                        ])
                        close_s = hist["Close"].dropna()
                        latest_bar = target_date
                        price_source = "info"
                        logger.info(
                            "%s: 일봉 Close가 비어 있어 공식 종가(info)로 대상 거래일 %s 값 확보",
                            sid, target_date,
                        )

                if target_date and latest_bar != target_date:
                    if prior is None or len(prior) < 2:
                        result[sid] = _missing_record(
                            sid, display_ticker, name, currency, target_date,
                            f"대상 거래일 종가 미도착 (최신 종가 {latest_bar or '없음'}), "
                            "직전 거래일 데이터도 부족",
                        )
                        continue
                    logger.warning(
                        "%s(%s): 대상 거래일 %s 종가 미도착 (최신 종가 %s) -> "
                        "지연 상태로 직전 확정 종가 사용, 목표일 종가로 위장하지 않음",
                        sid, sym, target_date, latest_bar or "없음",
                    )
                    hist = prior_src
                    close_s = prior
                    latest_bar = _extract_bar_date(close_s.index[-1])
                    price_source = "stale"

                # 지표 창 — 대상일까지 확정된 마지막 HISTORY_BARS봉(종가 있는 봉만)
                if hist is not None and "Close" in hist.columns:
                    hist = _last_bars(hist)
                    close_s = hist["Close"]

                # 창 안의 빈 날 — 지표를 낼지는 전 종목을 받은 뒤 정한다(_settle_window_gaps)
                bar_gaps = _window_gaps(hist.index, mk) if hist is not None else []
                bar_gap_diag = None
                if bar_gaps:
                    bar_gap_diag = "기간 조회: " + _holes_diag(raw_first, bar_gaps)
                    if refetched:
                        bar_gap_diag += " / 날짜 조회: " + (
                            _holes_diag(retry_raw, bar_gaps) if retry_raw is not None else "실패")

                if close_s is None or len(close_s) < 2:
                    raise ValueError("종가 데이터 부족")

                # 대상일 거래량의 출처. 저녁 결산처럼 대상일이 KIS의 가장 최근 행이면 종가는
                # yfinance 정규장 종가를 쓰지만 거래량은 KIS 당일 행을 쓴다 — yfinance의 같은 날
                # 저녁 거래량은 시간외 거래가 더해진 잠정치라 다음 날 아침 줄어든다(2026-10~11
                # 저녁 157회 중 153회가 확정치보다 컸다, 중앙값 +6%). 5일 평균은 확정치라
                # 잠정치와 섞으면 거래량 비율이 부풀었다.
                volume_source = "kis" if price_source == "kis" else "yfinance"
                if (kis_same_day_volume and price_source in ("yfinance", "info")
                        and latest_bar == target_date and _kr_after_hours_done(target_date)
                        and "Volume" in hist.columns):
                    yf_volume = hist["Volume"].iloc[-1]
                    hist = hist.copy()
                    hist.iloc[-1, hist.columns.get_loc("Volume")] = kis_same_day_volume
                    volume_source = "kis"
                    logger.info("%s: 대상일 거래량을 KIS 당일 값으로 (yfinance 잠정 %s → %s)",
                                sid, yf_volume, kis_same_day_volume)
                # 같은 날 받은 yfinance 한국 거래량은 잠정치다 — 리포트에 '잠정'으로 표시한다
                volume_provisional = bool(
                    sid.startswith("KR_") and volume_source == "yfinance"
                    and latest_bar == now_kst().strftime("%Y-%m-%d")
                )
                vol_s = hist["Volume"].dropna() if "Volume" in hist.columns else None

                # 종가·직전 종가는 모두 정규장 확정치다 — KIS 확정 일봉이거나,
                # 둘이 일치함을 확인한 yfinance 정규장 종가다(29거래일 대조).
                price      = float(close_s.iloc[-1])
                prev_close = float(close_s.iloc[-2])
                change     = price - prev_close
                change_pct = round((change / prev_close) * 100, 2) if prev_close else 0.0

                # 이 가격이 "실제로 언제 종가인지" — 주말·휴장일에 금요일 종가를
                # 당일 등락률로 오인해 보고하던 문제의 핵심 수정점. yfinance 인덱스가
                # 진짜 거래일을 주는데 기존에는 버리고 now_kst()만 남기고 있었다.
                # 심볼마다 반영 시점이 달라(같은 실행에서 삼성전자=금, KOSPI=목 관측)
                # 종목별로 개별 기록한다.
                data_date = _extract_bar_date(close_s.index[-1])
                prev_data_date = _extract_bar_date(close_s.index[-2])

                # 바로 앞 봉이 정말 직전 거래일인지 확인한다. 중간 봉이 비면 등락률이
                # 며칠치 누적인데도 하루 등락으로 보인다 — 실측(SanDisk 8:1 분할 직후):
                # 11/23 실제 +10.69%가 −7.08%로, 11/24 실제 약 −11.1%가 −17.42%로
                # 기록됐다(직전 봉이 11/19였다). 거래소가 공시한 직전 종가를 info에서
                # 검증해 받으면 그것을 쓰고, 못 받으면 "N거래일 누적"으로 표시한다.
                prev_close_source = "series"
                prev_gap_sessions = 0
                if target_date and data_date and prev_data_date:
                    mk = _market_of(sid)
                    gap = _sessions_between(prev_data_date, data_date, mk)
                    if gap > 0:
                        fixed = _prev_close_from_info(ticker, data_date, price)
                        if fixed:
                            prev_close = fixed
                            change = price - prev_close
                            change_pct = round((change / prev_close) * 100, 2)
                            prev_data_date = previous_trading_day(
                                datetime.strptime(data_date, "%Y-%m-%d").date(), mk
                            ).isoformat()
                            prev_close_source = "info"
                            logger.info("%s: 직전 봉 %d개 공백 — 공시 직전 종가(info)로 등락률 계산",
                                        sid, gap)
                        else:
                            prev_gap_sessions = gap
                            logger.warning(
                                "[PREV_GAP] %s: 직전 거래일 봉 %d개 공백 — 등락률이 %s→%s 누적",
                                sid, gap, prev_data_date, data_date,
                            )

                volume  = int(vol_s.iloc[-1]) if (vol_s is not None and not vol_s.empty) else 0
                # 5일 평균 거래량 (6d→90d로 바꿨으므로 최근 5거래일만 사용)
                avg_vol = float(vol_s.iloc[-6:-1].mean()) if (vol_s is not None and len(vol_s) >= 6) else (float(vol_s.mean()) if (vol_s is not None and not vol_s.empty) else 1.0)
                vol_ratio = round(volume / avg_vol, 2) if avg_vol else 1.0

                try:
                    fi       = ticker.fast_info
                    high_52w = float(getattr(fi, "year_high",   price * 1.4))
                    low_52w  = float(getattr(fi, "year_low",    price * 0.6))
                    mktcap   = round(float(getattr(fi, "market_cap", 0)) / 1e9, 1)
                except Exception:
                    high_52w, low_52w, mktcap = price * 1.4, price * 0.6, 0.0

                # 기술적 지표 (RSI·MA·MACD)
                technical = _calc_technicals(close_s, price)
                technical.update(_calc_volatility(hist))

                # 지지/저항 박스 + 손익비 (스윙 고점/저점 클러스터링)
                support_resistance = _calc_support_resistance(hist, price)

                # 당일 캔들 패턴 (장대양봉/도지/일반형 등)
                day_ohlc: dict = {}
                candle_pattern = {}
                try:
                    last_row = hist.iloc[-1]
                    vals = {k.lower(): float(last_row[k]) for k in ("Open", "High", "Low", "Close")}
                    # 참고 가격대 검증(trade_level_tracker)이 "그날 진입 구간·손절·목표에
                    # 닿았는가"를 판정하는 데 쓴다 — 종가만으로는 장중 터치를 알 수 없다.
                    # 네 값이 모두 온전할 때만 쓴다. 하나라도 비면(0 → NaN 처리 포함)
                    # 그날 봉으로 판정하지 않는 편이 틀린 판정보다 낫다.
                    if all(v == v and v > 0 for v in vals.values()):
                        day_ohlc = vals
                        candle_pattern = _classify_candle(
                            vals["open"], vals["high"], vals["low"], vals["close"],
                        )
                    else:
                        logger.info("%s: 당일 봉 값이 온전하지 않아 캔들·검증 판정 생략 %s", sid, vals)
                except Exception as e:
                    logger.debug("캔들 패턴 판별 실패 (%s): %s", sid, e)

                # 애널리스트 컨센서스 (US 개별 종목만, ETF·KR 제외)
                analyst = _fetch_analyst_data(ticker, sym, price)

                # ticker 표시용 정리 (.KS/.KQ 제거)
                display_ticker = sym.replace(".KS", "").replace(".KQ", "")

                # 수급(외국인/기관/개인 순매매) — KRX 시장 구조상 KR 종목에만 존재
                # KIS(공식) → 네이버(비공식) 순으로 시도하고, 둘 다 실패하면 비워 둔다
                investor_flow: dict = {}
                if sid.startswith("KR_"):
                    if _kis_collector.is_configured():
                        try:
                            investor_flow = _kis_collector.fetch_investor_flow(display_ticker)
                        except Exception as e:
                            logger.debug("KIS 수급 수집 실패 (%s): %s → 네이버 폴백", sid, e)
                    if not investor_flow:
                        try:
                            investor_flow = _fetch_investor_flow(display_ticker, target_date)
                        except Exception as e:
                            # 실패를 무작위 숫자로 메우지 않는다 — 예전엔 _mock_investor_flow()의
                            # random 값이 리포트 수급 블록에 실제 수치처럼 실렸다. '_mock' 표시는
                            # 스크래핑 실패율 감시(check_kr_investor_flow_failure_rate)가 센다.
                            logger.debug("수급 데이터 수집 실패 (%s): %s → 없음으로 표시", sid, e)
                            investor_flow = {"_mock": True, "_failed": True}

                try:     # 채점용 보조 자료 — 실패해도 이 종목 수집 결과는 그대로 둔다
                    self.bars[sid] = _bars_for_scoring(
                        hist, target_date if price_source == "info" else None)
                except Exception as e:
                    logger.warning("%s: 전망 채점용 일봉 정리 실패 (채점만 건너뜀): %s", sid, e)
                result[sid] = {
                    "stock_id":      sid,
                    "ticker":        display_ticker,
                    "name":          name,
                    "price":         round(price, 2),
                    "prev_close":    round(prev_close, 2),
                    "change":        round(change, 2),
                    "change_pct":    change_pct,
                    "volume":        volume,
                    "avg_volume_5d": int(avg_vol),
                    "volume_ratio":  vol_ratio,
                    "high_52w":      round(high_52w, 2),
                    "low_52w":       round(low_52w,  2),
                    "market_cap_b":  mktcap,
                    "currency":      currency,
                    "timestamp":     now_kst().isoformat(),
                    "data_date":      data_date,       # 종가의 실제 거래일
                    "prev_data_date": prev_data_date,  # change_pct 비교 대상 거래일
                    "prev_close_source": prev_close_source,  # series / info
                    "prev_gap_sessions": prev_gap_sessions,  # >0이면 등락률이 그만큼 누적
                    "price_source":  price_source,     # kis / info / yfinance / stale
                    "volume_source": volume_source,    # kis / yfinance — 대상일 거래량의 출처
                    "volume_provisional": volume_provisional,  # True면 같은 날 받은 잠정치
                    "gap_diag":      gap_diag,         # 대상일 앞 봉이 비었을 때 야후 응답 진단
                    # 최근 60거래일 일간 로그수익률 표준편차 — 전망 섹션의 변동 범위(app/engine/outlook.py)
                    "sigma_60d":     sigma_daily(close_s.tolist()),
                    "kis_filled":    kis_filled,       # 야후가 비워 보내 KIS 확정 일봉으로 채운 날(미국)
                    "kis_fill_note": kis_fill_note,    # 채움 결과·사유 한 줄
                    "bar_gaps":      bar_gaps,         # 지표 창 안에서 봉이 빈 거래일
                    "bar_gap_diag":  bar_gap_diag,     # 그 빈 날의 야후 응답 진단
                    "splits":        splits,           # [{"date", "ratio"}] — 90일 안의 분할
                    "_mock":         False,
                    "technical":     technical,
                    "analyst":       analyst,
                    "support_resistance": support_resistance,
                    "investor_flow": investor_flow,
                    "candle_pattern": candle_pattern,
                    "day_ohlc":      day_ohlc,
                }
            except Exception as e:
                # Mock 폴백은 지어낸 값을 실제 리포트에 넣는다 (계약 C3).
                # 수집 실패는 실패로 보고하고, 등급 산정에서 빠지게 한다.
                logger.warning("%s(%s) 실제 데이터 실패: %s → 결측 처리", sid, sym, e)
                result[sid] = _missing_record(
                    sid, sym.replace(".KS", "").replace(".KQ", ""),
                    name, currency, target_date, f"수집 실패: {e}",
                )

        self.calendar_suspects = _settle_window_gaps(result)
        return result

    # ── Mock 데이터 ──────────────────────────────────────────────────────────

    def _collect_mock(self, stock_ids: list[str]) -> dict[str, dict]:
        result: dict[str, dict] = {}
        timestamp = now_kst().isoformat()
        # Mock도 실제 데이터와 같은 기준일 규칙을 따르게 한다 — 주말에 Mock 모드로
        # 돌려도 "금요일 종가" 상태가 재현돼야 휴장일 처리 경로를 테스트할 수 있음
        _today = now_kst().date()
        _mock_data_date = (_today if is_trading_day(_today) else previous_trading_day(_today))
        mock_data_date = _mock_data_date.isoformat()
        mock_prev_date = previous_trading_day(_mock_data_date).isoformat()
        for sid in stock_ids:
            if sid not in _BASE_PRICES:
                continue
            bi  = _BASE_PRICES[sid]
            chg = round(random.uniform(-4.0, 4.0), 2)
            price = round(bi["base"] * (1 + chg / 100), 2)
            avg_vol   = random.randint(3_000_000, 50_000_000)
            vol_ratio = round(random.uniform(0.5, 2.5), 2)

            # Mock 기술적 지표 — RSI 범위를 극단값 포함(25~78)으로 확대해 과매도/과매수 신호 테스트 가능
            ma20_offset = random.uniform(-0.06, 0.06)
            ma20 = round(bi["base"] * (1 + ma20_offset), 2)
            technical = {
                "rsi_14":         round(random.uniform(25, 78), 1),
                "ma5":            round(price * random.uniform(0.98, 1.02), 2),
                "ma20":           ma20,
                "ma60":           round(bi["base"] * random.uniform(0.88, 1.08), 2),
                "macd_line":      round(random.uniform(-3, 3), 4),
                "macd_signal":    round(random.uniform(-3, 3), 4),
                "macd_histogram": round(random.uniform(-1.5, 1.5), 4),
                "trend_signal":   random.choice(
                    ["상승 추세", "상승 추세", "보합/중립", "보합/중립", "하락 추세"]
                ),
            }

            # Mock 애널리스트 컨센서스 (US 개별 종목만)
            analyst: dict = {}
            if sid in _MOCK_ANALYST_SIDS:
                upside = round(random.uniform(8, 32), 1)
                analyst = {
                    "target_mean":    round(bi["base"] * (1 + upside / 100), 2),
                    "target_high":    round(bi["base"] * (1 + upside / 100 + 0.12), 2),
                    "target_low":     round(bi["base"] * 0.88, 2),
                    "upside_pct":     upside,
                    "recommendation": random.choice(["buy", "buy", "outperform", "hold"]),
                    "num_analysts":   random.randint(10, 40),
                }

            result[sid] = {
                "stock_id": sid,
                "ticker": bi["ticker"],
                "name": bi["name"],
                "price": price,
                "prev_close": bi["base"],
                "change": round(price - bi["base"], 2),
                "change_pct": chg,
                "volume": int(avg_vol * vol_ratio),
                "avg_volume_5d": avg_vol,
                "volume_ratio": vol_ratio,
                "high_52w": round(bi["base"] * 1.45, 2),
                "low_52w":  round(bi["base"] * 0.60, 2),
                "market_cap_b": bi["market_cap_b"],
                "currency": bi["currency"],
                "timestamp": timestamp,
                "data_date":      mock_data_date,
                "prev_data_date": mock_prev_date,
                "_mock": True,
                "technical": technical,
                "analyst":   analyst,
                "support_resistance": _mock_support_resistance(price),
                "investor_flow": _mock_investor_flow() if sid.startswith("KR_") else {},
                "candle_pattern": _classify_candle(*_mock_candle_ohlc(price, bi["base"])),
            }
        return result
