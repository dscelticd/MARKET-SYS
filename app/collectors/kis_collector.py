"""
KIS(한국투자증권) Open API — 국내 종목 투자자별(개인/외국인/기관) 순매수 수집

네이버 금융 스크래핑(비공식, price_collector.py의 _fetch_investor_flow)의 공식 대체
소스. 개인 순매수도 잔차 추정이 아닌 실측값을 직접 제공해 네이버 방식보다 정확하다.

사전 준비: 한국투자증권 계좌 개설(비대면 가능) → 홈페이지/앱에서 오픈API 서비스 신청
→ 앱키(App Key)/앱시크릿(App Secret) 발급. 모의투자 앱키도 실계좌 소유가 필요하다.
market_flow는 시세 조회만 하므로 모의투자 앱키(KIS_ENV=demo, 기본값)로도 동작하지만,
모의투자 서버의 종가는 마감 후 한동안 흔들리는 것이 실측됐다(2026-09-18 삼성전자
15:51 261,000원 → 16:28 260,000원). 확정 종가가 중요하므로 실전 앱키(KIS_ENV=real)를
권장한다 — 조회 전용 TR(FHKST01010400/01010900, FHPTJ04040000)은 두 환경이 같다.

API 참고: https://github.com/koreainvestment/open-trading-api
  - 토큰 발급: POST {base}/oauth2/tokenP (유효 24시간 — 파일 캐싱으로 재발급 최소화)
  - 투자자 매매동향: GET {base}/uapi/domestic-stock/v1/quotations/inquire-investor
    (tr_id=FHKST01010900, 응답 필드 prsn_ntby_qty/frgn_ntby_qty/orgn_ntby_qty)
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

import requests
from app.utils.market_calendar import now_kst

logger = logging.getLogger(__name__)

# ── 응답하지 않는 서버를 계속 기다리지 않는다 ──────────────────────────────────
# 2026-12-25·12-30 아침: KIS 서버가 응답하지 않은 날 GitHub 작업 제한 시간(15분)에 걸려 메일이
# 나가지 않았다. 같은 조건을 재현하면 71번(일봉 15종목 × 4번 시도 · 수급 9 · 지수 2)을 10초씩
# 차례로 기다려 약 13분이 걸린다. 호출마다의 제한 시간과 재시도 횟수만으로는 합계가 묶이지
# 않으므로 기다린 시간의 합계에 한도를 두고, 넘으면 남은 호출은 부르지 않고 바로 실패로
# 돌려준다 — 부르는 쪽은 원래 KIS가 실패하면 다음 출처(야후 등)로 넘어간다.
_TIMEOUT = (5, 10)            # (접속, 응답) 초
_SLOW_SEC = 5.0               # 성공했어도 이보다 오래 걸린 호출은 기다린 시간에 넣는다
_WAIT_BUDGET_SEC = 45.0       # 기다린 시간의 합계 한도 — 한 종목이 4번 모두 시간 초과여도(40초) 견딘다
_FORGET_SEC = 1800.0          # 마지막으로 기다린 지 이만큼 지나면 새로 센다(대시보드처럼 오래 뜬 프로세스)
_wait = {"sec": 0.0, "calls": 0, "last": 0.0}


class KISUnavailable(RuntimeError):
    """KIS가 응답하지 않아 더 부르지 않는다 — 재시도하지 말고 바로 다른 출처로 넘어간다."""


def wait_stop_note() -> str | None:
    """KIS를 그만 부르고 있으면 그 이유 한 줄(실행 기록용), 아니면 None."""
    if _wait["sec"] < _WAIT_BUDGET_SEC:
        return None
    return (f"KIS 무응답·지연 — {_wait['calls']}번에 {_wait['sec']:.0f}초를 기다린 뒤 그만 부름"
            "(시세는 야후 값으로 진행, 국내 지수·수급은 늦거나 빠질 수 있음)")


def _http(method: str, url: str, **kwargs):
    """KIS 호출 하나. 기다린 시간의 합계가 한도를 넘었으면 부르지 않고 KISUnavailable을 낸다."""
    if _wait["calls"] and time.monotonic() - _wait["last"] >= _FORGET_SEC:
        _wait.update(sec=0.0, calls=0)
    note = wait_stop_note()
    if note:
        raise KISUnavailable(note)
    started, answered = time.monotonic(), False
    try:
        resp = getattr(requests, method)(url, timeout=_TIMEOUT, **kwargs)
        answered = True
        return resp
    finally:
        now = time.monotonic()
        if not answered or now - started >= _SLOW_SEC:
            _wait.update(sec=_wait["sec"] + now - started, calls=_wait["calls"] + 1, last=now)
            if wait_stop_note():
                logger.warning("[KIS_STOPPED] %s", wait_stop_note())


_BASE_URLS = {
    "real": "https://openapi.koreainvestment.com:9443",
    "demo": "https://openapivts.koreainvestment.com:29443",
}
_TR_ID_INVESTOR = "FHKST01010900"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_TOKEN_CACHE_FILE = _PROJECT_ROOT / "data" / "cache" / "kis_token.json"
_TOKEN_EXPIRY_BUFFER_SEC = 300  # 만료 5분 전부터는 미리 재발급 (경계값에서 요청 실패 방지)


def _summarize_daily_flows(daily: list[dict]) -> dict:
    """일별 개인/외국인/기관 순매수(주식수) 리스트(최신순) → 3/5/10/20일 누적 요약.
    KIS는 개인 순매수를 실측값으로 직접 제공 — price_collector.py의 네이버 기반
    _summarize_investor_flow()와 달리 잔차 추정이 아니므로 "_est" 접미사를 붙이지 않는다.
    """
    result: dict = {"_mock": False, "_source": "kis"}
    for days in (3, 5, 10, 20):
        window = daily[:days]
        if not window:
            continue
        result[f"institution_net_{days}d"] = sum(d["institution_net"] for d in window)
        result[f"foreign_net_{days}d"] = sum(d["foreign_net"] for d in window)
        result[f"individual_net_{days}d"] = sum(d["individual_net"] for d in window)
    return result


_TR_ID_MARKET_INDEX = "FHPTJ04040000"
_TR_ID_DAILY_PRICE = "FHKST01010400"
# 해외주식 기간별시세(실전·모의 공통) — GET /uapi/overseas-price/v1/quotations/dailyprice
# 공식 예제 koreainvestment/open-trading-api examples_llm/overseas_stock/dailyprice
_TR_ID_US_DAILY = "HHDFS76240000"
# 관심종목의 KIS 거래소 코드 — 2026-12-03 실측(야후 NMS·NGM→NAS, NYQ→NYS, PCX→AMS, 종목마다 한 곳만 응답).
# 모르는 종목은 NAS→NYS→AMS 차례로 시도해 찾은 곳을 기억한다.
_US_EXCHANGE = {"NVDA": "NAS", "QQQ": "NAS", "QTUM": "NAS", "SNDK": "NAS", "SPCX": "NAS",
                "VST": "NYS", "COHR": "NYS", "CIEN": "NYS", "TSM": "NYS", "VOO": "AMS", "SCHD": "AMS"}
# 지수 코드 — FID_INPUT_ISCD가 실제 지수, FID_INPUT_ISCD_1은 시장 구분
_INDEX_CODES = {
    "KOSPI":  ("0001", "KSP"),
    "KOSDAQ": ("1001", "KSQ"),
}


def _is_completed_session(row: dict) -> bool:
    """장 마감이 끝난 실제 거래일 행인지 판별.

    장 시작 전에는 당일 행이 미리 만들어지는데 시가=고가=저가=종가이고 등락률이
    0.00이다(실측: 2026-09-01 08:23 조회 시 9/1 행이 전부 6820.02 = 8/31 종가).
    이 행을 그대로 쓰면 "오늘 지수 0.00%"라는 허위 데이터가 리포트에 들어간다.
    지수의 고가와 저가가 같은 날은 사실상 없으므로 이를 판별 기준으로 삼는다.
    """
    try:
        high = float(row.get("bstp_nmix_hgpr", 0))
        low = float(row.get("bstp_nmix_lwpr", 0))
        price = float(row.get("bstp_nmix_prpr", 0))
    except (TypeError, ValueError):
        return False
    return price > 0 and high != low


class KISCollector:
    def __init__(self) -> None:
        self.app_key = os.getenv("KIS_APP_KEY", "")
        self.app_secret = os.getenv("KIS_APP_SECRET", "")
        self.env = (os.getenv("KIS_ENV") or "demo").strip().lower()
        if self.env not in _BASE_URLS:
            # "prod", "실전" 등으로 잘못 넣으면 예전에는 조용히 모의투자 서버로
            # 붙었다 — 실전 앱키로 모의 서버에 접속하면 토큰 발급부터 실패하고,
            # 원인이 KIS_ENV 오타라는 사실은 어디에도 드러나지 않는다.
            logger.error(
                "[KIS_CONFIG] KIS_ENV=%r 은 알 수 없는 값 — 'real'(실전) 또는 'demo'(모의)만 "
                "허용됩니다. 모의투자 서버로 접속합니다.", self.env,
            )
            self.env = "demo"
        self.base_url = _BASE_URLS[self.env]
        # fetch_daily_bars가 마지막으로 받은 종목별 가장 최근 행 — 거래량만 쓴다(same_day_volume)
        self._latest_row: dict[str, dict | None] = {}
        # fetch_us_daily_bars가 받은 미국 종목의 가장 최근 행(날짜·종가) — 확인용으로만 쓴다(us_latest_close)
        self._us_latest: dict[str, dict] = {}

    def is_configured(self) -> bool:
        return bool(self.app_key and self.app_secret)

    # ── 토큰 발급/캐싱 ───────────────────────────────────────────────────────

    def _read_cached_token(self) -> str | None:
        if not _TOKEN_CACHE_FILE.exists():
            return None
        try:
            data = json.loads(_TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
            if data.get("app_key") != self.app_key:
                return None  # 앱키가 바뀌었으면 캐시 무효
            if data.get("env", "demo") != self.env:
                return None  # 모의↔실전 전환 — 다른 서버가 발급한 토큰은 쓸 수 없다
            if data.get("expires_at", 0) > time.time() + _TOKEN_EXPIRY_BUFFER_SEC:
                return data["access_token"]
        except Exception:
            pass
        return None

    def _write_cached_token(self, token: str, expires_in: int) -> None:
        _TOKEN_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _TOKEN_CACHE_FILE.write_text(
            json.dumps({
                "app_key": self.app_key,
                "env": self.env,
                "access_token": token,
                "expires_at": time.time() + expires_in,
            }),
            encoding="utf-8",
        )

    def get_token(self) -> str | None:
        """접근토큰 발급 — 24시간 유효, 파일 캐싱으로 재사용(짧은 간격 재발급 시
        KIS가 동일 토큰을 반환하지만 불필요한 호출 자체를 줄이기 위해 캐싱).
        """
        if not self.is_configured():
            return None
        cached = self._read_cached_token()
        if cached:
            return cached
        try:
            resp = _http(
                "post",
                f"{self.base_url}/oauth2/tokenP",
                data=json.dumps({
                    "grant_type": "client_credentials",
                    "appkey": self.app_key,
                    "appsecret": self.app_secret,
                }),
                headers={"content-type": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            token = data["access_token"]
            self._write_cached_token(token, int(data.get("expires_in", 86400)))
            return token
        except Exception as e:
            logger.warning("KIS 토큰 발급 실패: %s", e)
            return None

    # ── 투자자별 순매수 조회 ─────────────────────────────────────────────────

    def fetch_investor_flow(self, ticker: str) -> dict:
        """KR 종목 하나의 일별 개인/외국인/기관 순매수(주식수)를 조회해 3/5/10/20일
        누적 요약을 반환. 실패 시 예외를 던져 호출부에서 네이버/Mock으로 폴백하게 함.
        """
        token = self.get_token()
        if not token:
            raise RuntimeError("KIS 토큰 발급 실패 — KIS_APP_KEY/KIS_APP_SECRET 확인 필요")

        resp = _http(
            "get",
            f"{self.base_url}/uapi/domestic-stock/v1/quotations/inquire-investor",
            headers={
                "content-type": "application/json",
                "authorization": f"Bearer {token}",
                "appkey": self.app_key,
                "appsecret": self.app_secret,
                "tr_id": _TR_ID_INVESTOR,
            },
            params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS API 오류: {data.get('msg1', '알 수 없는 오류')}")

        rows = data.get("output", [])
        daily = []
        for r in rows:
            try:
                daily.append({
                    "institution_net": int(r["orgn_ntby_qty"]),
                    "foreign_net": int(r["frgn_ntby_qty"]),
                    "individual_net": int(r["prsn_ntby_qty"]),
                })
            except (KeyError, ValueError, TypeError):
                continue

        if len(daily) < 3:
            raise ValueError(f"KIS 투자자 데이터 부족 (rows={len(daily)})")
        return _summarize_daily_flows(daily)

    # ── 국내 지수 (KOSPI/KOSDAQ) ─────────────────────────────────────────────

    def fetch_market_index(self, name: str, target_date: str | None = None) -> dict:
        """KOSPI/KOSDAQ의 최근 완료된 거래일 지수를 반환.

        yfinance의 ^KS11·^KQ11 피드가 거래일을 통째로 누락하는 사고가 반복돼 도입했다.
        실측(2026-09-01): yfinance ^KS11이 8/27에 멈춰 8/28·8/31 두 거래일을 빠뜨린
        채 "현재 6912.37 (+1.53%)"로 응답했으나, 실제 8/31 종가는 6820.02(-1.34% 누적)였다.
        같은 시점 삼성전자 등 개별 종목은 8/31까지 정상이라 지수만 어긋났고,
        그 결과 리포트가 "미국 하락 + 한국 상승 디커플링"이라는 없는 서사를 만들었다.

        target_date("YYYY-MM-DD")를 주면 **그 거래일 행만** 반환한다. 이것이 없으면
        장중 값이 통과한다 — _is_completed_session()은 장전 자리표시자(시가=고가=저가)
        만 걸러낼 뿐, 개장 3분 뒤의 행은 고가≠저가라 "완료"로 통과하기 때문이다.
        실측(2026-09-02 09:03 실행): 대상 세션이 9/1인데 KOSPI가 9/2 장중값
        6630.53(-3.00%)으로 수집돼, "9월 1일 종가 기준"이라 선언한 리포트에 들어갔다.

        실패 시 예외를 던져 호출부가 yfinance로 폴백하게 한다.
        반환: {"value", "change_pct", "data_date"}
        """
        if name not in _INDEX_CODES:
            raise ValueError(f"지원하지 않는 지수: {name}")
        token = self.get_token()
        if not token:
            raise RuntimeError("KIS 토큰 발급 실패")

        iscd, market = _INDEX_CODES[name]
        today = now_kst().strftime("%Y%m%d")
        resp = _http(
            "get",
            f"{self.base_url}/uapi/domestic-stock/v1/quotations/inquire-investor-daily-by-market",
            headers={
                "content-type": "application/json",
                "authorization": f"Bearer {token}",
                "appkey": self.app_key,
                "appsecret": self.app_secret,
                "tr_id": _TR_ID_MARKET_INDEX,
            },
            params={
                "FID_COND_MRKT_DIV_CODE": "U",
                "FID_INPUT_ISCD": iscd,
                "FID_INPUT_DATE_1": today,
                "FID_INPUT_ISCD_1": market,
                "FID_INPUT_DATE_2": today,
                "FID_INPUT_ISCD_2": market,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("rt_cd") != "0":
            raise RuntimeError(f"KIS 지수 조회 오류: {data.get('msg1', '알 수 없는 오류')}")

        for row in data.get("output") or []:
            if not _is_completed_session(row):
                continue  # 장 시작 전 자리표시자 행 건너뜀
            raw_date = str(row.get("stck_bsop_date", ""))
            if len(raw_date) != 8:
                continue
            bar_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            if target_date and bar_date != target_date:
                continue   # 대상 거래일이 아닌 행(장중 당일 포함)은 쓰지 않는다
            return {
                "value": round(float(row["bstp_nmix_prpr"]), 2),
                "change_pct": round(float(row["bstp_nmix_prdy_ctrt"]), 2),
                "data_date": bar_date,
            }
        raise ValueError(
            f"{name}: {target_date or '완료된'} 거래일 데이터를 찾지 못함"
        )

    def _daily_price_rows(self, ticker: str, retries: int = 3) -> list[dict]:
        """inquire-daily-price 원본 행(최신순, 최대 30거래일). 장중이면 첫 행은 미확정."""
        token = self.get_token()
        if not token:
            raise RuntimeError("KIS 토큰 발급 실패")

        # KIS 데모 서버는 타임아웃이 간헐적으로 발생한다(실측: 연속 호출 3회 중
        # 2회 ReadTimeout, 3회째 성공). 관심종목 7개를 매번 조회해야 하므로
        # 짧은 재시도 없이는 결국 yfinance 폴백으로 도망치는 빈도가 높아져
        # KIS를 쓰는 의미가 줄어든다.
        last_exc: Exception | None = None
        data: dict | None = None
        for attempt in range(retries + 1):
            try:
                resp = _http(
                    "get",
                    f"{self.base_url}/uapi/domestic-stock/v1/quotations/inquire-daily-price",
                    headers={
                        "content-type": "application/json",
                        "authorization": f"Bearer {token}",
                        "appkey": self.app_key,
                        "appsecret": self.app_secret,
                        "tr_id": _TR_ID_DAILY_PRICE,
                    },
                    params={
                        "FID_COND_MRKT_DIV_CODE": "J",
                        "FID_INPUT_ISCD": ticker,
                        "FID_PERIOD_DIV_CODE": "D",
                        "FID_ORG_ADJ_PRC": "0",
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                if data.get("rt_cd") != "0":
                    raise RuntimeError(f"KIS 종목시세 조회 오류: {data.get('msg1', '알 수 없는 오류')}")
                last_exc = None
                break
            except KISUnavailable:
                raise                   # 서버가 응답하지 않는다 — 다시 시도하지 않는다
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(1.5)
        if last_exc is not None or data is None:
            raise last_exc or RuntimeError("KIS 종목시세 조회 실패")
        return data.get("output") or []

    # ── 가장 최근 행은 종가가 아니다 ──────────────────────────────────────────
    # inquire-daily-price의 첫 행(가장 최근 날짜)의 종가 자리에는 "현재가"가
    # 들어 있다. 장중이면 실시간가이고, 장 마감 뒤에는 시간외 단일가(16:00~18:00)
    # 체결가까지 반영된다. 다음 거래일 행이 생길 때 비로소 정규장 공식 종가로
    # 바뀐다. 실측(2026-10-17 토 → 10-19 월, 10/16 종가):
    #     삼성전자   217,000 → 215,500     SK하이닉스 1,265,000 → 1,272,000
    #     LG전자     170,700 → 169,700     LS ELECTRIC  159,000 →   158,600
    # 시가·고가·저가·거래량은 그대로였고 종가만 바뀌었다. 바뀐 값은 yfinance의
    # 정규장 종가와 같다. 그래서 첫 행은 어떤 경우에도 확정 종가로 쓰지 않는다.
    # 그 아래 행은 확정치다(29거래일 모두 yfinance와 일치).

    def fetch_stock_price(
        self, ticker: str, target_date: str | None = None, retries: int = 3
    ) -> dict:
        """국내 개별 종목의 종가를 KIS 공식 API(체결 데이터)로 직접 조회한다.

        yfinance의 국내 종목 종가 발표가 수 시간~다음날까지 늦어지는 사례가 반복
        관측됐다. 실측(2026-09-14~18, 5거래일 연속): 저녁 결산이 한국장 마감
        **9시간 뒤**(00:38 실행)에도 yfinance에 당일 종가가 없어 관심종목 7개
        전부가 "데이터 미도착"으로 리포트에서 빠졌다. 아침 브리핑도 미국장 마감
        4시간 뒤(09:13 실행)에 NVDA·QQQ 같은 초대형주조차 전일 데이터가 없었다
        (13:30 재조회 시점엔 이미 올라와 있었다 — 코드 결함이 아니라 발표 지연이다).

        지수에 KIS를 쓴 것과 같은 이유로 개별 종목에도 KIS를 쓴다. 증권사 자체
        체결 데이터라 제3자 집계 지연이 없다. prev_close는 추정하지 않고 API가
        함께 주는 직전 거래일 행에서 그대로 가져온다.

        target_date("YYYY-MM-DD")를 주면 그 거래일 행만 채택한다 — 오늘 자리의
        행은 장중이면 미확정 값이라 반드시 걸러야 한다(지수 조회에서 겪은 것과
        같은 함정).

        실패 시 예외를 던져 호출부가 yfinance로 폴백하게 한다.
        반환: {"value", "prev_close", "change_pct", "volume", "data_date"}
        """
        rows = self._daily_price_rows(ticker, retries)
        for i, row in enumerate(rows):
            if i == 0:
                continue   # 가장 최근 행 — 현재가·시간외 가격이 섞인 자리 (위 설명)
            raw_date = str(row.get("stck_bsop_date", ""))
            if len(raw_date) != 8:
                continue
            bar_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            if target_date and bar_date != target_date:
                continue   # 대상 거래일이 아닌 행(장중 당일 포함)은 쓰지 않는다
            try:
                close = float(row["stck_clpr"])
            except (KeyError, ValueError, TypeError):
                continue
            if close <= 0:
                continue   # 자리표시자/미확정 행

            prev_close = None
            if i + 1 < len(rows):
                try:
                    pc = float(rows[i + 1]["stck_clpr"])
                    prev_close = pc if pc > 0 else None
                except (KeyError, ValueError, TypeError):
                    prev_close = None

            # 시가·고가·저가도 함께 반환한다. 이게 없으면 호출부(price_collector)가
            # Open=High=Low=Close로 뭉갠 납작한 봉을 만들게 된다 — 캔들 패턴
            # 판정(_classify_candle)이 KIS를 쓴 날마다 매번 도지(십자형)로
            # 잘못 나오는 결과였다. KIS를 개별 종목의 사실상 매번 쓰는
            # 소스로 바꾼 뒤부터는 "가끔의 결함"이 아니라 "상시 결함"이 된다.
            def _num(key: str) -> float | None:
                try:
                    v = float(row.get(key, 0) or 0)
                    return v if v > 0 else None
                except (TypeError, ValueError):
                    return None

            return {
                "value": close,
                "open": _num("stck_oprc"),
                "high": _num("stck_hgpr"),
                "low":  _num("stck_lwpr"),
                "prev_close": prev_close,
                "change_pct": round(float(row.get("prdy_ctrt", 0) or 0), 2),
                "volume": int(float(row.get("acml_vol", 0) or 0)),
                "data_date": bar_date,
            }
        raise ValueError(f"{ticker}: {target_date or '완료된'} 거래일 데이터를 찾지 못함")

    def fetch_daily_bars(
        self, ticker: str, through_date: str, retries: int = 3
    ) -> list[dict]:
        """국내 종목의 최근 확정 일봉(최대 29거래일)을 반환 — 오래된 것부터.

        가장 최근 행은 버린다 — 종가 자리에 현재가·시간외 단일가가 섞여 있다
        (fetch_stock_price 위 설명). through_date("YYYY-MM-DD") 이후의 행과
        시가·고가·저가·종가 중 하나라도 0 이하인 자리표시자 행도 버린다.

        그래서 대상일이 KIS의 가장 최근 행이면(저녁 결산, 다음 거래일 시작 전의
        아침 브리핑) 대상일 봉은 여기 없다. 호출부가 yfinance 정규장 종가 →
        공식 종가(info) → 지연 순으로 채운다. 이 함수가 주는 것은 그 앞 구간의
        확정치다 — yfinance 발표가 늦어 비어 있는 봉을 메우는 데 쓴다.

        수정주가 기준(FID_ORG_ADJ_PRC=0)은 액면분할 등만 반영하고 배당은 반영하지
        않는다 — 국내 HTS·포털 차트와 같은 기준이다. 이어 붙이는 yfinance 쪽도
        auto_adjust=False(배당 미반영)로 받아야 이음매에 단차가 생기지 않는다.
        """
        bars: list[dict] = []
        rows = self._daily_price_rows(ticker, retries)
        self._latest_row[ticker] = rows[0] if rows else None
        for row in rows[1:]:   # 가장 최근 행 제외
            raw_date = str(row.get("stck_bsop_date", ""))
            if len(raw_date) != 8:
                continue
            bar_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
            if bar_date > through_date:
                continue
            try:
                o, h, l, c = (float(row[k]) for k in ("stck_oprc", "stck_hgpr", "stck_lwpr", "stck_clpr"))
            except (KeyError, TypeError, ValueError):
                continue
            if min(o, h, l, c) <= 0:
                continue
            bars.append({
                "date": bar_date, "open": o, "high": h, "low": l, "close": c,
                "volume": int(float(row.get("acml_vol", 0) or 0)),
                "change_pct": round(float(row.get("prdy_ctrt", 0) or 0), 2),
            })
        bars.sort(key=lambda b: b["date"])
        if not bars:
            raise ValueError(f"{ticker}: {through_date}까지의 확정 일봉이 없음")
        return bars

    def same_day_volume(self, ticker: str, date: str) -> int | None:
        """fetch_daily_bars가 방금 받은 가장 최근 행이 date이면 그날 거래량(acml_vol).

        가장 최근 행은 종가 자리에 시간외 가격이 섞여 종가로는 쓰지 않는다. 그러나
        거래량은 시간외 거래가 끝난 뒤 바뀌지 않는다 — 실측(10/17 토 → 10/19 월):
        종가만 바뀌고 시가·고가·저가·거래량은 그대로였다. 반면 yfinance는 같은 날
        저녁 거래량을 시간외 거래를 더한 잠정치로 주고 다음 날 아침 고친다
        (2026-10~11 저녁 157회 중 153회가 확정치보다 컸다, 중앙값 +6%).
        """
        row = self._latest_row.get(ticker)
        if not row:
            return None
        raw = str(row.get("stck_bsop_date", ""))
        if len(raw) != 8 or f"{raw[:4]}-{raw[4:6]}-{raw[6:]}" != date:
            return None
        try:
            vol = int(float(row.get("acml_vol") or 0))
        except (TypeError, ValueError):
            return None
        return vol if vol > 0 else None

    # ── 미국 종목 일봉 ───────────────────────────────────────────────────────
    # 야후가 미국 종목 일봉을 비워 보낼 때 빈 날을 채우는 데 쓴다(price_collector._kis_us_fill).
    # 실측(2026-12-03 09:0x KST, 미국 12/2 정규장 마감 3시간 뒤·시간외 거래 중):
    #   - 가장 최근 행(12/2)은 확정치가 아니다: SanDisk 종가 87.73(정규장 종가 90.07),
    #     거래량 8,549만(확정 1억 1,705만). 국내 inquire-daily-price의 첫 행과 같은 성질이다.
    #   - 그 앞 행은 야후 확정치와 같았다(5종목 11거래일 종가·거래량, SanDisk 분할 뒤 봉 포함).
    #   - 수정주가(MODP=1)는 가격만 반영한다 — 분할 전 거래량은 분할 전 주식 수 그대로다
    #     (SanDisk 11/19: 1,540만 vs 야후 1억 2,320만, 8:1). 배당 반영 기준도 야후와 다를 수 있다
    #     (NVIDIA 전 구간 0.16% 차). 그래서 채울 때 겹치는 날로 기준을 맞춘다.

    def fetch_us_daily_bars(self, symbol: str, retries: int = 2) -> list[dict]:
        """미국 종목의 확정 일봉(수정주가, 오래된 순) — 가장 최근 행은 뺀다.

        반환: [{"date","open","high","low","close","volume"}]. 실패하면 예외.
        """
        token = self.get_token()
        if not token:
            raise RuntimeError("KIS 토큰 발급 실패")
        exchanges = [_US_EXCHANGE[symbol]] if symbol in _US_EXCHANGE else ["NAS", "NYS", "AMS"]
        rows: list[dict] = []
        for excd in exchanges:
            rows = self._us_daily_rows(token, excd, symbol, retries)
            if rows:
                _US_EXCHANGE.setdefault(symbol, excd)
                break
        if rows:
            raw = str(rows[0].get("xymd", ""))
            try:
                self._us_latest[symbol] = {"date": f"{raw[:4]}-{raw[4:6]}-{raw[6:]}",
                                           "close": float(rows[0]["clos"])}
            except (KeyError, TypeError, ValueError):
                self._us_latest.pop(symbol, None)
        bars = []
        for r in rows[1:]:          # 가장 최근 행은 확정치가 아니다
            raw = str(r.get("xymd", ""))
            try:
                bar = {"date": f"{raw[:4]}-{raw[4:6]}-{raw[6:]}",
                       **{k: float(r[k]) for k in ("open", "high", "low")},
                       "close": float(r["clos"]), "volume": int(float(r.get("tvol") or 0))}
            except (KeyError, TypeError, ValueError):
                continue
            if len(raw) == 8 and min(bar["open"], bar["high"], bar["low"], bar["close"]) > 0:
                bars.append(bar)
        return sorted(bars, key=lambda b: b["date"])

    def _us_daily_rows(self, token: str, excd: str, symbol: str, retries: int) -> list[dict]:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = _http(
                    "get",
                    f"{self.base_url}/uapi/overseas-price/v1/quotations/dailyprice",
                    headers={
                        "content-type": "application/json",
                        "authorization": f"Bearer {token}",
                        "appkey": self.app_key,
                        "appsecret": self.app_secret,
                        "tr_id": _TR_ID_US_DAILY,
                    },
                    params={"AUTH": "", "EXCD": excd, "SYMB": symbol, "GUBN": "0", "BYMD": "", "MODP": "1"},
                )
                resp.raise_for_status()
                data = resp.json()
                if data.get("rt_cd") != "0":
                    raise RuntimeError(f"KIS 해외 기간별시세 오류: {data.get('msg1', '알 수 없는 오류')}")
                return data.get("output2") or []
            except KISUnavailable:
                raise                   # 서버가 응답하지 않는다 — 다시 시도하지 않는다
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(1.0)
        raise last_exc or RuntimeError("KIS 해외 기간별시세 조회 실패")

    def us_latest_close(self, symbol: str, date: str) -> float | None:
        """방금 받은 미국 종목의 가장 최근 행이 date면 그 종가 — 다른 출처의 값을 확인할 때만 쓴다.

        이 행 하나로는 확정 종가로 쓰지 않는다(마감 직후엔 시간외 가격이었다 — 위 실측). 야후 공식
        종가(info)와 같은 값일 때 두 출처가 서로를 확인해 주는 용도다.
        """
        row = self._us_latest.get(symbol)
        return row["close"] if row and row.get("date") == date and row.get("close") else None
