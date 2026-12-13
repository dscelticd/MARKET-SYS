"""
참고 가격대 검증 — 제시한 진입 구간·손절·목표가 실제로 어떻게 됐는지 기록·집계

리포트가 매일 내놓는 가격대가 쓸모 있는지는 숫자로만 판단할 수 있다. 제시한
뒤의 실제 일봉으로 다음을 판정한다.

진입 참고 구간 (최대 20거래일)
  대기 → 그날 저가가 구간 상단 이하로 내려오면 '진입'으로 본다
         (체결가 = 구간 상단, 갭 하락으로 시가가 더 낮으면 시가)
  진입 → 저가가 손절 기준 이하면 '손절 선도달', 고가가 목표1 이상이면 '목표 선도달'
         같은 날 둘 다 닿으면 손절로 친다 — 장중 순서를 모르므로 보수적으로
         진입한 날에는 목표 도달을 인정하지 않는다(진입 전에 고점이었을 수 있다)
  20거래일 안에 진입하지 않으면 '미진입 만료', 진입 후 미결이면 종가로 평가해 '보유 만료'
  결과는 R 배수로 남긴다 — (청산가 − 체결가) ÷ (체결가 − 손절)

청산 점검 신호 (10거래일)
  신호를 낸 날 종가와 10거래일 뒤 종가를 비교 — 더 낮으면 신호가 맞았다고 본다
  **새로 뜬 신호만** 기록한다. 하락장에서는 같은 신호가 매일 이어지는데, 그걸
  날마다 세면 한 번의 하락을 수십 건의 '적중'으로 부풀리게 된다. 리포트에도
  신규와 지속(언제부터)을 나눠 보여준다.

진입 참고 구간도 종목당 열린 기록은 하나만 둔다 — 매일 비슷한 구간을 새로
기록하면 같은 사건이 겹쳐 집계된다. 앞 기록이 결론 나면 다음 구간을 기록한다.

같은 거래일은 한 번만 평가한다. 저녁 결산(한국 D일)과 다음날 아침 브리핑(한국 D일)이
같은 데이터를 보기 때문이다. 기록은 data/history/에 두어 등급 이력과 함께 실행
사이에 이어지고, 시험 실행(dry_run)에서는 저장되지 않는다.

미국 종목은 같은 장을 아침 브리핑에서 처음, 그날 저녁 결산에서 다시 계산한다. 다시 계산해서
사라진 가격 신호는 처음 계산의 가격이 나중에 정정된 것(배당락일 밤의 배당 반영 전 가격 등)이라
기록에서 뺀다(recheck_price_signals).
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from pathlib import Path

from app.engine import logic_version
from app.utils.market_calendar import now_kst, session_close_kst, stock_market

_logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = _PROJECT_ROOT / "data" / "history" / "trade_levels.json"

ENTRY_HORIZON = 20
EXIT_HORIZON = 10
MIN_SAMPLES = 20   # 이보다 적으면 통계로 제시하지 않는다

_PRICE_FIELDS = ("entry_low", "entry_high", "stop", "target1", "fill_price", "price_at_signal")


def _session_closed(sid: str, d: str, now: datetime) -> bool:
    """그 종목 시장의 d 세션이 now(KST)에 끝나 있는가. 끝나지 않은 날의 봉은 장중 값이다."""
    try:
        close = session_close_kst(stock_market(sid), date.fromisoformat(d))
    except ValueError:
        return False
    return close is None or close <= now


# 2026-12-03 02:24 예비 실행이 진행 중이던 미국 12/2 장의 장중 일봉으로 열린 기록을 평가하고
# 장중 값으로 매도 신호 기록을 냈다. '같은 날은 한 번만 평가' 규칙 때문에 12/2 하루 전체 일봉은
# 다시 보지 않게 되므로, 그 평가를 한 번만 되돌린다(repairs에 남아 다시 돌지 않는다).
INTRADAY_REPAIR = {"tag": "2026-12-03 미국 12/2 장중 평가 되돌림", "market": "US",
                   "day": "2026-12-02", "prev_day": "2026-12-01"}

# 2026-12-13 정밀 점검에서 찾은 기록 두 건 — 한 번만 고친다(repairs에 남아 다시 돌지 않는다).
# ① SCHD 12/9 청산 신호: 배당락일(12/9) 밤 실행(한국 12/10 07:10)에 야후가 배당($0.28) 반영 전
#    가격을 줘서 20일선을 $35.31로 계산했다. 반영 가격으로는 $35.05이고 종가 $35.18이 위라
#    신호가 없었다(같은 날짜를 다시 본 12/10 저녁 실행의 지표 = 재구성). 재발은 recheck_price_signals가 막는다.
# ② 피에스케이 11/16 진입 기록: 11/23 저녁 실행이 시가 0인 깨진 일봉(야후 한국 당일 봉)으로 진입
#    처리해 진입가가 0원으로 남았다. 같은 날 LG전자 손절(청산가 0원)은 11/25 _void_invalid가
#    무효로 돌렸지만 이 건은 열린 기록이라 빠졌다. 확정 일봉(야후, 12/13 조회: 시가 77,000 ·
#    저가 76,500 ≤ 구간 상단 77,600)으로는 진입이 맞고 진입가만 틀렸으므로 진입가를 고친다.
RECORD_FIXES = (
    {"tag": "2026-12-13 SCHD 12/9 청산 신호 무효 — 배당 반영 전 가격",
     "match": {"stock_id": "US_SCHD", "kind": "exit", "issued_on": "2026-12-09"},
     "void": "배당락일(12/9) 밤 야후가 배당 반영 전 가격을 줘 20일선을 $35.31로 계산한 신호"
             " — 반영 가격으로는 20일선 $35.05, 종가 $35.18이 위"},
    {"tag": "2026-12-13 피에스케이 11/23 진입가 0원 → 77,000원",
     "match": {"stock_id": "KR_319660", "kind": "entry", "issued_on": "2026-11-16",
               "filled_on": "2026-11-23"},
     "fill_open": 77000.0},
)

# 가격만으로 정해지는 청산 신호 종류(trade_levels.compute_exit_signals) — 같은 봉을 같은 출처로
# 다시 계산하면 같은 답이 나와야 한다. 등급 하락('grade')은 뉴스·거시처럼 실행마다 바뀌는
# 입력이 섞여 있어 넣지 않는다.
PRICE_SIGNAL_KEYS = ("trail", "ma20", "resistance", "rsi_hot")
# 신호 종류를 기록에 남기기 전(2026-12-13 이전)의 기록은 문구 앞머리로 종류를 찾는다
_SIGNAL_PREFIXES = (("추적 손절선", "trail"), ("20일선", "ma20"), ("저항 구간", "resistance"),
                    ("RSI 과열", "rsi_hot"), ("등급 하락", "grade"))


def _signal_key(key, text: str) -> str | None:
    """기록된 청산 신호 하나의 종류. 모르면 None — 가격 신호로 치지 않는다."""
    if key in PRICE_SIGNAL_KEYS or key == "grade":
        return key
    for prefix, k in _SIGNAL_PREFIXES:
        if str(text).startswith(prefix):
            return k
    return None


def _indicator_ready(key: str, p: dict, lv: dict) -> bool:
    """다시 계산한 쪽에 그 신호의 지표가 실제로 있는가 — 지표가 비어서 신호가 '사라진' 것을
    가격이 정정돼 사라진 것과 섞지 않는다."""
    tech = p.get("technical") or {}
    if key == "trail":
        return lv.get("trailing_stop") is not None
    if key == "ma20":
        return tech.get("ma20") is not None
    if key == "rsi_hot":
        return tech.get("rsi_14") is not None and bool((p.get("candle_pattern") or {}).get("direction"))
    if key == "resistance":
        return (p.get("support_resistance") or {}).get("nearest_resistance_pct") is not None
    return False


def _r_multiple(fill: float, stop: float, exit_price: float) -> float | None:
    """R 배수 = (청산가 − 체결가) ÷ (체결가 − 손절). 위험 폭이 0 이하면 None."""
    risk = fill - stop
    return round((exit_price - fill) / risk, 2) if risk > 0 else None


def _valid_ohlc(o: dict) -> bool:
    """네 값이 모두 있고 0보다 클 때만 그날 봉으로 판정한다. 실측(2026-11-23 LG전자):
    시가·저가가 0인 봉으로 판정해 청산가 0원(−10.74R)이 기록됐다."""
    try:
        return all(float(o[k]) > 0 for k in ("open", "high", "low", "close"))
    except (KeyError, TypeError, ValueError):
        return False


class TradeLevelTracker:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or DEFAULT_PATH
        self.records: list[dict] = []
        self.signal_state: dict[str, dict] = {}   # 종목별 직전 청산 신호 — 신규/지속 판별
        self.repairs: list[str] = []              # 한 번만 하는 복구 — 이미 한 것은 다시 하지 않는다
        self._load()

    # ── 저장 ────────────────────────────────────────────────────────────────

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.records = list(data.get("records", []))
            self.signal_state = dict(data.get("signal_state", {}))
            self.repairs = list(data.get("repairs", []))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            _logger.error("[TRADE_LEVEL_LOG_ERROR] 참고 가격대 기록을 읽지 못함 (%s) — 새로 시작", exc)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 해결된 지 오래된 기록은 정리한다 — 통계에는 최근 기록이면 충분하다
        open_ = [r for r in self.records if r["status"] in ("pending", "active")]
        closed = [r for r in self.records if r["status"] not in ("pending", "active")][-500:]
        self.records = open_ + closed
        self.path.write_text(
            json.dumps({"records": self.records, "signal_state": self.signal_state,
                        "repairs": self.repairs}, ensure_ascii=False, indent=2),
            encoding="utf-8")

    # ── 평가 ────────────────────────────────────────────────────────────────

    def update(self, price_data: dict, factor=None, now: datetime | None = None) -> int:
        """열린 기록을 이번 거래일 일봉으로 평가한다. 평가한 건수를 반환.

        factor(sid, 이전 날짜, 이후 날짜)는 그 사이 액면분할 비율(splits.py). 주면
        분할 전에 낸 가격대를 분할 후 단위로 환산하고, 이미 분할 전 가격으로 결론 난
        기록은 무효로 돌린다.
        """
        if factor is not None:
            self._void_invalid(factor)
        now = now or now_kst()
        n = 0
        for r in self.records:
            if r["status"] not in ("pending", "active"):
                continue
            p = price_data.get(r["stock_id"]) or {}
            d = p.get("data_date")
            if factor is not None and d:
                self._apply_split(r, factor, d)
            ohlc = p.get("day_ohlc") or {}
            if not d or not _valid_ohlc(ohlc) or d <= r["issued_on"] or d <= (r.get("last_eval") or ""):
                continue
            if not _session_closed(r["stock_id"], d, now):
                continue          # 장중 봉 — 평가하면 그날 하루 전체 일봉은 다시 보지 않게 된다
            r["last_eval"] = d
            r["age"] = r.get("age", 0) + 1
            n += 1
            if r["kind"] == "entry":
                self._eval_entry(r, d, ohlc)
            else:
                self._eval_exit(r, d, ohlc)
        return n

    @staticmethod
    def _apply_split(r: dict, factor, d: str) -> None:
        """기록을 낸 뒤 액면분할이 있었으면 가격대를 분할 후 단위로 나눈다(한 번만)."""
        total = factor(r["stock_id"], r["issued_on"], d)
        done = r.get("split_factor", 1.0)
        inc = total / done if done else total
        if abs(inc - 1.0) < 1e-9:
            return
        for k in _PRICE_FIELDS:
            if r.get(k) is not None:
                r[k] = round(r[k] / inc, 4)
        r["split_factor"] = total
        _logger.info("[SPLIT_ADJUST] %s %s 기록을 분할 %.4g:1로 환산", r["stock_id"], r["issued_on"], inc)

    def _void_invalid(self, factor) -> int:
        """깨진 데이터로 결론 난 기록을 무효로 돌린다 — 통계에서 빠지고 사유가 남는다.
          ① 청산가가 0 이하(0원 봉으로 판정)
          ② 기록과 결론 사이에 액면분할이 있었는데 환산 없이 판정됨
        """
        n = 0
        for r in self.records:
            if r["status"] in ("pending", "active", "void", "expired_unfilled"):
                continue
            reason = None
            if r.get("exit_price") is not None and r["exit_price"] <= 0:
                reason = "청산가 0원 — 시가·저가가 0으로 들어온 깨진 일봉으로 판정됨"
            elif (r.get("resolved_on") and not r.get("split_factor")
                  and abs(factor(r["stock_id"], r["issued_on"], r["resolved_on"]) - 1.0) > 1e-9):
                ratio = factor(r["stock_id"], r["issued_on"], r["resolved_on"])
                reason = f"검증 기간 중 액면분할({ratio:g}:1) — 분할 전 가격대로 판정됨"
            if reason:
                r["voided_status"] = r["status"]
                r["status"] = "void"
                r["void_reason"] = reason
                n += 1
                _logger.info("[TRADE_LEVEL_VOID] %s %s %s → 무효: %s",
                             r["stock_id"], r["kind"], r["issued_on"], reason)
        return n

    @staticmethod
    def _resolve(r: dict, status: str, d: str, exit_price: float) -> None:
        r.update(status=status, resolved_on=d, exit_price=exit_price,
                 r_multiple=_r_multiple(r["fill_price"], r["stop"], exit_price))

    def _eval_entry(self, r: dict, d: str, o: dict) -> None:
        if r["status"] == "pending":
            if o["low"] <= r["entry_high"]:
                r.update(status="active", filled_on=d,
                         fill_price=min(r["entry_high"], o["open"]))
                if o["low"] <= r["stop"]:                      # 진입한 날 바로 손절
                    self._resolve(r, "loss", d, min(r["stop"], o["open"]))
                return
            if r["age"] >= ENTRY_HORIZON:
                r.update(status="expired_unfilled", resolved_on=d)
            return
        # active
        if o["low"] <= r["stop"]:
            self._resolve(r, "loss", d, min(r["stop"], o["open"]))
        elif o["high"] >= r["target1"]:
            self._resolve(r, "win", d, max(r["target1"], o["open"]))
        elif r["age"] >= ENTRY_HORIZON:
            self._resolve(r, "expired_open", d, o["close"])

    @staticmethod
    def _eval_exit(r: dict, d: str, o: dict) -> None:
        if r["age"] >= EXIT_HORIZON:
            chg = round((o["close"] / r["price_at_signal"] - 1) * 100, 2)
            r.update(status="exit_hit" if chg < 0 else "exit_miss",
                     resolved_on=d, change_pct=chg)

    # ── 신규/지속 판별 ──────────────────────────────────────────────────────

    def annotate_signals(self, levels: dict[str, dict]) -> None:
        """청산 점검 결과에 신규 신호와 지속 신호(시작일)를 표시한다.

        같은 거래일을 두 번 보는 경우(저녁 결산 → 다음날 아침 브리핑)에는 그 거래일
        이전 상태와 비교해야 한다 — 그렇지 않으면 아침에는 전부 '지속'으로 보인다.
        """
        for sid, lv in levels.items():
            if lv.get("kind") != "exit":
                continue
            if lv.get("withheld"):
                # 일봉 빈 날로 지표를 싣지 않은 날은 신호가 사라진 게 아니라 판단을 못 한
                # 날이다. 상태를 그대로 두고 신규로 세지 않는다 — 고치면 다음 날 지표가
                # 돌아왔을 때 이어지던 신호가 '신규'로 다시 잡혀 기록·적중률이 오염된다.
                lv["new_signal_keys"] = []
                lv["signal_since"] = {}
                continue
            d = lv.get("data_date")
            keys = lv.get("signal_keys") or []
            st = self.signal_state.get(sid)
            if st and st.get("date") == d:
                prev, prev_since = st.get("prev", []), st.get("prev_since", {})
            elif st:
                prev, prev_since = st.get("keys", []), st.get("since", {})
            else:
                # 처음 보는 종목 — 지금 뜬 신호가 오늘 새로 뜬 것인지 몇 주째인지 모른다.
                # 신규로 치면 첫 실행에 이미 진행 중인 하락을 '신호 적중'으로 세게 된다.
                # 시작일 미상의 지속으로 두고 기록하지 않는다.
                prev, prev_since = list(keys), {}
            # 이어지는 신호는 원래 시작일을 물려받는다(처음 볼 때부터 있던 신호는 None = 미상)
            since = {k: (prev_since.get(k) if k in prev else d) for k in keys}
            lv["new_signal_keys"] = [k for k in keys if k not in prev]
            lv["signal_since"] = since
            self.signal_state[sid] = {"date": d, "keys": keys, "since": since,
                                      "prev": prev, "prev_since": prev_since}

    # ── 같은 거래일 재확인 ──────────────────────────────────────────────────

    def recheck_price_signals(self, levels: dict[str, dict], price_data: dict) -> list[str]:
        """같은 미국 거래일을 다시 계산할 때, 처음 계산으로 낸 청산 기록의 가격 신호를 맞춰 본다.

        미국 종목은 아침 브리핑이 그 장을 처음 계산하고, 그날 저녁 결산(토요일 아침 것은 월요일
        아침)이 같은 장을 같은 야후 일봉으로 다시 계산한다. 배당락일 밤에는 야후가 배당 반영 전
        가격을 줘서 지난 종가가 높게 잡힌 채 20일선·추적 손절선을 계산한다(RECORD_FIXES ①).
        같은 봉을 같은 출처로 다시 계산해 사라진 가격 신호는 처음 계산의 가격이 나중에 정정된
        것이므로 기록에서 빼고, 남는 신호가 없으면 기록을 무효로 돌린다.

        - 한국 종목은 하지 않는다 — 저녁(야후)과 아침(KIS) 출처가 달라 어느 쪽이 맞는지 모른다.
        - 등급 하락은 하지 않는다 — 실행마다 바뀌는 뉴스·거시 입력이 섞여 있다.
        - 지표를 보류한 날(withheld)이나 다시 계산한 쪽에 그 지표가 없으면 건드리지 않는다.
        - 다시 계산해서 새로 생긴 신호는 더하지 않는다 — 기록은 처음 리포트에 나간 신호다.
        반환: 고친 기록마다 한 줄.
        """
        notes: list[str] = []
        for r in self.records:
            if r["kind"] != "exit" or r["status"] != "pending" or stock_market(r["stock_id"]) != "US":
                continue
            lv = levels.get(r["stock_id"]) or {}
            p = price_data.get(r["stock_id"]) or {}
            if (lv.get("kind") != "exit" or lv.get("withheld")
                    or lv.get("data_date") != r["issued_on"] or p.get("data_date") != r["issued_on"]):
                continue
            now_keys = set(lv.get("signal_keys") or [])
            texts = list(r.get("signals") or [])
            stored = list(r.get("signal_keys") or [])
            keys = [_signal_key(stored[i] if i < len(stored) else None, t) for i, t in enumerate(texts)]
            gone = {i for i, k in enumerate(keys)
                    if k in PRICE_SIGNAL_KEYS and k not in now_keys and _indicator_ready(k, p, lv)}
            if not gone:
                continue
            dropped = [texts[i] for i in sorted(gone)]
            r["signals"] = [t for i, t in enumerate(texts) if i not in gone]
            if stored:
                r["signal_keys"] = [k for i, k in enumerate(stored) if i not in gone]
            r["dropped_signals"] = list(r.get("dropped_signals") or []) + dropped
            if not r["signals"]:
                r["voided_status"] = r["status"]
                r["status"] = "void"
                r["void_reason"] = ("같은 거래일을 다시 계산하자 사라진 가격 신호 — 처음 계산 때 가격이"
                                    " 정정 전이었다(배당 반영 등)")
            what = " · ".join(dropped)
            outcome = "기록 무효" if r["status"] == "void" else "신호에서 뺌"
            notes.append(f"{r.get('name') or r['stock_id']} {r['issued_on']} {what} → {outcome}")
            _logger.warning("[TRADE_LEVEL_RECHECK] %s", notes[-1])
        return notes

    # ── 발행 ────────────────────────────────────────────────────────────────

    def issue(self, levels: dict[str, dict], now: datetime | None = None) -> int:
        """이번에 제시한 가격대를 기록한다. 같은 종목·같은 거래일은 한 번만,
        진입 구간은 종목당 열린 기록 하나만, 청산 신호는 새로 뜬 것만."""
        seen = {(r["stock_id"], r["kind"], r["issued_on"]) for r in self.records}
        open_entry = {r["stock_id"] for r in self.records
                      if r["kind"] == "entry" and r["status"] in ("pending", "active")}
        now = now or now_kst()
        n = 0
        for sid, lv in levels.items():
            d = lv.get("data_date")
            if not d or (sid, lv["kind"], d) in seen:
                continue
            if not _session_closed(sid, d, now):
                continue          # 장중 값으로 낸 가격대·신호는 기록하지 않는다
            if lv["kind"] == "entry" and lv.get("available") and sid not in open_entry:
                self.records.append({
                    "stock_id": sid, "name": lv.get("name"), "kind": "entry", "issued_on": d,
                    "entry_low": lv["entry_low"], "entry_high": lv["entry_high"],
                    "stop": lv["stop"], "target1": lv["targets"][0],
                    "risk_reward": lv.get("risk_reward"), "status": "pending", "age": 0,
                    "logic": logic_version.fingerprint(),   # 이 가격대를 만든 규칙
                })
                n += 1
            elif lv["kind"] == "exit":
                keys = lv.get("signal_keys") or list(lv.get("signals", []))   # 종류가 없으면 문구로
                new = set(lv.get("new_signal_keys", keys))   # 판별 전이면 전부 신규로 본다
                fresh = [(k, t) for k, t in zip(keys, lv.get("signals", [])) if k in new]
                if not fresh:
                    continue
                self.records.append({
                    "stock_id": sid, "name": lv.get("name"), "kind": "exit", "issued_on": d,
                    "price_at_signal": lv["price"], "signals": [t for _k, t in fresh],
                    # 신호 종류 — 같은 거래일을 다시 계산할 때 가격 신호를 가려낸다(recheck_price_signals)
                    "signal_keys": [k for k, _t in fresh],
                    "status": "pending", "age": 0,
                    "logic": logic_version.fingerprint(),
                })
                n += 1
        return n

    # ── 집계 ────────────────────────────────────────────────────────────────

    def summary(self) -> dict:
        e = [r for r in self.records if r["kind"] == "entry"]
        wins = [r for r in e if r["status"] == "win"]
        losses = [r for r in e if r["status"] == "loss"]
        decided = wins + losses
        rs = [r["r_multiple"] for r in decided + [r for r in e if r["status"] == "expired_open"]
              if r.get("r_multiple") is not None]
        x = [r for r in self.records if r["kind"] == "exit"]
        x_done = [r for r in x if r["status"] in ("exit_hit", "exit_miss")]
        voided = [r for r in self.records if r["status"] == "void"]
        return {
            "void": len(voided),
            "entry": {
                "decided": len(decided), "wins": len(wins), "losses": len(losses),
                "win_rate": round(len(wins) / len(decided) * 100) if decided else None,
                "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
                "pending": sum(1 for r in e if r["status"] == "pending"),
                "active": sum(1 for r in e if r["status"] == "active"),
                "unfilled": sum(1 for r in e if r["status"] == "expired_unfilled"),
                "enough": len(decided) >= MIN_SAMPLES,
            },
            "exit": {
                "decided": len(x_done),
                "hits": sum(1 for r in x_done if r["status"] == "exit_hit"),
                "pending": sum(1 for r in x if r["status"] == "pending"),
                "enough": len(x_done) >= MIN_SAMPLES,
            },
        }


def exit_base_rate(entries, stock_ids, start: str, end: str, factor=None,
                   horizon: int = EXIT_HORIZON) -> dict | None:
    """청산 신호의 비교 기준 — 같은 종목·같은 기간에서 **아무 날이나** 골랐을 때
    horizon거래일 뒤 종가가 더 낮았던 비율.

    신호의 '적중률'만 보면 하락장에서는 어떤 신호든 맞은 것처럼 보인다. 실측
    (2026-10-19~11-10, 관심종목 평균 −18%): 청산 신호 적중 85%(34/40) = 이 기준 85%
    (98/115) — 신호가 준 추가 정보는 0이었다. 등급 이력의 아침 스냅샷(두 시장 날짜가
    같은 것)으로 계산하고, 그 사이 액면분할은 factor로 환산한다.
    """
    from app.engine.accuracy_audit import _nth_trading_day_after, _price, _snapshots
    from app.utils.market_calendar import stock_market
    snaps = {s["date"]: s for s in _snapshots(entries)
             if s.get("report_type") == "morning"}
    n = hits = 0
    for d in sorted(snaps):
        if not (start <= d <= end):
            continue
        later = snaps.get(_nth_trading_day_after(d, horizon))
        if later is None:
            continue
        a, b = snaps[d], later
        unified = all((x.get("us_date") or x.get("data_date") or x["date"]) == x["date"] for x in (a, b))
        for sid in stock_ids:
            p0, p1 = _price(a, sid), _price(b, sid)
            if not p0 or not p1 or (stock_market(sid) == "US" and not unified):
                continue
            if factor is not None:
                p0 = p0 / factor(sid, a["date"], b["date"])
            n += 1
            hits += int(p1 < p0)
    if not n:
        return None
    return {"n": n, "hits": hits, "rate": round(hits / n * 100)}


def undo_unfinished_session_evals(tracker: "TradeLevelTracker", repair: dict = INTRADAY_REPAIR) -> int:
    """repair['day'] 장중 값으로 한 평가를 되돌리고 그 값으로 낸 기록을 지운다(한 번만).

    - 그 시장 종목 중 그날 평가된 기록: 그날 생긴 결론(진입·청산·만료)을 풀고, 마지막 평가일을
      전날(prev_day, 그날 이전에 낸 기록만)로 돌리고 나이를 하나 줄인다 — 다음 실행이 하루 전체
      일봉으로 다시 평가한다.
    - 그날 낸 기록(issued_on == day): 장중 값으로 계산한 가격대·신호라 지운다.
    반환: 손댄 기록 수.
    """
    if repair["tag"] in tracker.repairs:
        return 0
    day, prev = repair["day"], repair["prev_day"]
    keep, n = [], 0
    for r in tracker.records:
        if stock_market(r["stock_id"]) != repair["market"]:
            keep.append(r)
            continue
        if r["issued_on"] == day:
            n += 1
            continue
        if r.get("last_eval") == day:
            if r.get("resolved_on") == day:
                for k in ("resolved_on", "exit_price", "r_multiple", "change_pct"):
                    r.pop(k, None)
                r["status"] = "active" if (r["kind"] == "entry" and r.get("filled_on")
                                           and r["filled_on"] != day) else "pending"
            if r.get("filled_on") == day:
                r.pop("filled_on", None)
                r.pop("fill_price", None)
                r["status"] = "pending"
            r["age"] = max(0, r.get("age", 0) - 1)
            if r["issued_on"] < prev:
                r["last_eval"] = prev
            else:
                r.pop("last_eval", None)
            n += 1
        keep.append(r)
    tracker.records = keep
    tracker.repairs.append(repair["tag"])
    _logger.warning("[TRADE_LEVEL_REPAIR] %s — %d건", repair["tag"], n)
    return n


def apply_record_fixes(tracker: "TradeLevelTracker", fixes=RECORD_FIXES) -> list[str]:
    """정밀 점검에서 찾은 개별 기록을 한 번만 고친다(RECORD_FIXES). 반환: 고친 건의 꼬리표.

    - void: 기록을 무효로 돌리고 사유를 남긴다(원래 상태는 voided_status) — 통계에서 빠진다.
    - fill_open: 진입가가 0 이하로 남은 진입 기록의 진입가를 그날 실제 시가로 다시 낸다
      (진입가 = min(구간 상단, 시가)). 이미 결론 났으면 R도 다시 계산한다.
    맞는 기록이 없어도 꼬리표는 남긴다 — 다음 실행이 다시 찾지 않게.
    """
    done: list[str] = []
    for fx in fixes:
        if fx["tag"] in tracker.repairs:
            continue
        for r in tracker.records:
            if any(r.get(k) != v for k, v in fx["match"].items()):
                continue
            if fx.get("void") and r["status"] != "void":
                r["voided_status"] = r["status"]
                r["status"] = "void"
                r["void_reason"] = fx["void"]
                done.append(fx["tag"])
            if fx.get("fill_open") and r.get("fill_price") is not None and r["fill_price"] <= 0:
                r["fill_price"] = min(r["entry_high"], fx["fill_open"])
                if r.get("exit_price") is not None:
                    r["r_multiple"] = _r_multiple(r["fill_price"], r["stop"], r["exit_price"])
                done.append(fx["tag"])
        tracker.repairs.append(fx["tag"])
        _logger.warning("[TRADE_LEVEL_REPAIR] %s — %s", fx["tag"],
                        "고침" if fx["tag"] in done else "맞는 기록 없음")
    return done
