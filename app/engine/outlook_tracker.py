"""
전망 채점 — 리포트에 낸 '움직일 폭'과 '손절선 도달 확률'이 실제로 맞았는지 매일 기록·채점하고,
한 달에 한 번 아침 브리핑에 성적표를 붙인다 (2026-12-03, 로드맵 4단계 '실시간 채점').

과거 재구성(reconstruct.py)이 지난 2년으로 "이 방식이면 80% 범위에 실제로 80%가 들어온다"를
미리 확인했고, 리포트는 그 숫자를 '지난 2년 같은 방식'으로 함께 적는다. 실제로 낸 전망이 그만큼
맞는지는 운영 기록만이 판정한다 — 이 모듈이 그 기록이다.

기록 (표에 숫자로 나간 것만. 같은 종목·같은 발행일은 한 번)
  범위    아침 브리핑 전망 섹션의 5·20거래일 80% 범위. 발행일은 그 종목 종가의 거래일이다
          (토요일·월요일 아침은 같은 금요일 종가를 보므로 한 번만 센다).
  손절선  참고 가격대 표의 '손절선 도달(20일)' 확률 — 아침·저녁 표 모두. 보유 종목은 현재가에서
          추적 손절선까지, 관찰 종목은 진입 구간 한가운데에서 손절 기준까지(표의 계산이 그렇다).
          '이미 아래'·'—'처럼 확률이 나가지 않은 줄은 기록하지 않는다.

채점 (매 실행, 가격 수집기가 넘긴 종목별 일봉 90봉으로)
  범위    발행일 봉에서 h번째 봉의 종가가 범위 안에 들었나. 과거 재구성(evaluate_ranges)과 같은
          정의다. 같은 일봉 안의 발행일 종가를 기준으로 비율을 재므로 사이에 액면분할이 있어도 단위가
          맞는다. 발행 가격과 그 일봉 종가가 3% 넘게 다르면 데이터 이상으로 보고 무효로 돌린다.
  손절선  보유: 발행일 다음 봉부터 20봉 안에 저가가 선에 닿았나(닿은 날 바로 결론).
          관찰: 발행 뒤 20봉 안에 저가가 구간 한가운데에 처음 닿은 날(그날 포함)부터 20봉 안에 손절
          기준에 닿았나. 한가운데에 닿지 않았으면 '진입 없음' — 표의 확률은 진입을 가정한 값이라
          채점에서 뺀다.
  달력상 거래일인데 봉이 빠졌거나 휴장일·주말에 봉이 있으면 기다린다(다음 실행에 채워질 수 있다).
  진입으로 본 날의 봉이 아직 안 왔거나 빠졌을 때도 같다(2026-12-16·12-23 저녁 미국 일봉 하루 지연).
  결론 날 봉보다 5봉 넘게 지나도 그대로면 무효로 돌려 집계에서 뺀다. 휴장일이 등록되지 않은 해는
  봉 개수로만 센다(과거 재구성과 같다). 끝나지 않은 세션의 봉은 쓰지 않는다(계약 C2).
  미국 일봉은 배당 반영 수정주가라, 결론 전에 배당락이 끼면 비율에 배당만큼(분기 1% 안팎)
  차이가 난다 — 과거 재구성도 같은 일봉을 썼다.

성적표 (월 1회 — 기록을 시작한 달의 다음 달부터, 그달 첫 아침 브리핑)
  지난 성적표 뒤에 결론 난 범위·손절선 기록과, 같은 기간 결론 난 참고 가격대(진입 구간·청산 신호)를
  계산값 그대로 붙인다. 기록마다 어느 성적표에 들어갔는지 남겨 한 번만 센다. 보냈다고 표시하는
  것은 메일이 실제로 나간 뒤다 — 발송에 실패하면 다음 아침에 다시 붙는다.

기록은 data/history/outlook_log.json — 등급 이력과 함께 캐시·data-backup 브랜치로 이어진다.
저장소가 공개라 평균 단가 같은 개인 값은 넣지 않는다(가격·범위·확률만).
"""
from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timedelta
from pathlib import Path

from app.engine.outlook import HORIZONS, Z80, touch_probability
from app.utils.market_calendar import (
    covered_years, is_trading_day, now_kst, session_close_kst, stock_market,
)

_logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = _PROJECT_ROOT / "data" / "history" / "outlook_log.json"

TOUCH_HORIZON = 20      # 표의 '손절선 도달(20일)'
ENTRY_WAIT = 20         # 관찰 종목이 구간 한가운데에 닿기를 기다리는 봉 수(참고 가격대 진입 기한과 같다)
GRACE_BARS = 5          # 결론 날 봉 뒤로 이만큼 지나도 봉이 맞지 않으면 무효
PRICE_TOLERANCE = 0.03  # 발행 가격과 일봉 종가의 허용 차이(배당 수정 분은 넉넉히 들어온다)
KEEP_DAYS = 400         # 성적표에 들어간 뒤 이만큼 지난 기록은 정리한다(누적은 성적표 합계로 남는다)
MIN_SAMPLES = 20        # 이보다 적으면 비율 옆에 '표본 적음'
PROB_BUCKETS = (("lt20", "20% 미만", 0.0, 0.2), ("20to50", "20~50%", 0.2, 0.5),
                ("ge50", "50% 이상", 0.5, 1.01))

_OPEN = "open"
_NO_TRIGGER_BAR = "진입으로 본 날"


def _session_closed(market: str, d: str, now: datetime) -> bool:
    try:
        close = session_close_kst(market, date.fromisoformat(d))
    except ValueError:
        return False
    return close is None or close <= now


def span_problem(bar_dates: list[str], start: str, end: str, market: str) -> str | None:
    """(start, end] 사이의 봉 날짜가 달력과 맞는지. 맞으면 None, 아니면 이유 한 줄.

    휴장일이 등록된 해는 거래일마다 봉이 있어야 하고 휴장일에는 없어야 한다. 등록되지 않은
    해는 주말 봉만 본다(평일이 비어도 미등록 휴장일일 수 있다)."""
    have = {d for d in bar_dates if start < d <= end}
    cov = set(covered_years(market))
    missing, extra = [], []
    cur, last = date.fromisoformat(start) + timedelta(days=1), date.fromisoformat(end)
    while cur <= last:
        iso = cur.isoformat()
        known = cur.year in cov
        trading = is_trading_day(cur, market) if known else cur.weekday() < 5
        if trading and known and iso not in have:
            missing.append(iso)
        elif not trading and iso in have:
            extra.append(iso)
        cur += timedelta(days=1)
    if not (missing or extra):
        return None
    parts = []
    if missing:
        parts.append("빈 날 " + ", ".join(d[5:] for d in missing))
    if extra:
        parts.append("휴장일 봉 " + ", ".join(d[5:] for d in extra))
    return " · ".join(parts)


def _pct(a: int, n: int) -> str:
    return f"{a / n * 100:.0f}%" if n else "—"


def _short(d: str | None) -> str:
    return f"{int(d[5:7])}/{int(d[8:10])}" if d else "?"


class OutlookTracker:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or DEFAULT_PATH
        self.started_on: str | None = None       # 첫 기록의 발행일(리포트 날짜) — 첫 성적표는 그다음 달
        self.records: list[dict] = []
        self.cards: dict[str, dict] = {}         # "2027-01" → 그 성적표의 집계(누적은 이 합계)
        self._load()

    # ── 저장 ────────────────────────────────────────────────────────────────

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.started_on = data.get("started_on")
            self.records = list(data.get("records", []))
            self.cards = dict(data.get("cards", {}))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            _logger.error("[OUTLOOK_LOG_ERROR] 전망 채점 기록을 읽지 못함 (%s) — 새로 시작", exc)

    def save(self, today: date | None = None) -> None:
        today = today or now_kst().date()
        cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
        self.records = [r for r in self.records
                        if not (r.get("card") and (r.get("resolved_on") or "") < cutoff)]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({"started_on": self.started_on, "records": self.records, "cards": self.cards},
                       ensure_ascii=False, indent=1),
            encoding="utf-8")

    # ── 기록 ────────────────────────────────────────────────────────────────

    def _keys(self) -> set[tuple]:
        return {(r["kind"], r.get("h"), r.get("row"), r["stock_id"], r["issued_on"]) for r in self.records}

    def _start(self, report_date: str) -> None:
        if not self.started_on:
            self.started_on = report_date

    def issue_ranges(self, rows: list[dict], report_date: str, now: datetime | None = None) -> int:
        """전망 표에서 범위가 숫자로 나간 줄(outlook_rows의 status "ok")을 기록한다."""
        now = now or now_kst()
        seen, n = self._keys(), 0
        for row in rows:
            sid, d = row.get("stock_id"), row.get("data_date")
            if row.get("status") != "ok" or not d or not row.get("sigma"):
                continue
            if not _session_closed(stock_market(sid), d, now):
                continue          # 장중 값으로 낸 범위는 기록하지 않는다
            for h in HORIZONS:
                if ("range", h, None, sid, d) in seen:
                    continue
                lo, hi = row["ranges"][h]
                self.records.append({
                    "kind": "range", "h": h, "stock_id": sid, "name": row.get("name"),
                    "issued_on": d, "report_date": report_date, "price": row["price"],
                    "sigma": round(row["sigma"], 6), "lo": round(lo, 4), "hi": round(hi, 4),
                    "status": _OPEN,
                })
                n += 1
        if n:
            self._start(report_date)
        return n

    def issue_touches(self, levels: dict[str, dict], report_date: str, now: datetime | None = None) -> int:
        """참고 가격대 표의 '손절선 도달(20일)' 확률이 숫자로 나간 줄을 기록한다.
        표(report_builder._touch_cell)와 같은 출발점·선·변동성으로 같은 확률을 계산한다."""
        now = now or now_kst()
        seen, n = self._keys(), 0
        for sid, lv in levels.items():
            d, sigma, price = lv.get("data_date"), lv.get("sigma"), lv.get("price")
            if not d or not sigma or not price:
                continue
            if lv.get("kind") == "entry":
                if not lv.get("available"):
                    continue
                row, start, level = "entry", (lv["entry_low"] + lv["entry_high"]) / 2, lv.get("stop")
            elif lv.get("kind") == "exit":
                row, start, level = "exit", price, lv.get("trailing_stop")
            else:
                continue
            if not level or start <= level:      # 표에 '이미 아래'로 나간 줄
                continue
            prob = touch_probability(start, level, sigma, TOUCH_HORIZON)
            if prob is None or ("touch", TOUCH_HORIZON, row, sid, d) in seen:
                continue
            if not _session_closed(stock_market(sid), d, now):
                continue
            self.records.append({
                "kind": "touch", "h": TOUCH_HORIZON, "row": row, "stock_id": sid, "name": lv.get("name"),
                "issued_on": d, "report_date": report_date, "price": price,
                "start": round(start, 4), "level": round(level, 4), "sigma": round(sigma, 6),
                "prob": round(prob, 4), "status": _OPEN,
            })
            n += 1
        if n:
            self._start(report_date)
        return n

    # ── 채점 ────────────────────────────────────────────────────────────────

    def score(self, bars: dict[str, dict], factor=None, now: datetime | None = None) -> dict:
        """열린 기록을 종목별 일봉으로 채점한다. 이번에 결론 난 것의 요약을 돌려준다.

        bars[sid] = {"dates": [...], "low": [...], "close": [...]} — 대상일까지 확정된 봉
        (price_collector가 지표 계산에 쓴 바로 그 창). low가 None인 봉은 저가를 모른다.
        factor(sid, 이전 날짜, 이후 날짜)는 액면분할 비율(splits.py) — 발행 가격 대조에만 쓴다.
        """
        now = now or now_kst()
        done = {"range": 0, "hit": 0, "touch": 0, "touched": 0, "no_entry": 0, "void": 0}
        for r in self.records:
            if r["status"] != _OPEN:
                continue
            b = bars.get(r["stock_id"])
            if not b or not b.get("dates"):
                continue
            before = r["status"]
            try:
                if r["kind"] == "range":
                    self._score_range(r, b, factor, now)
                else:
                    self._score_touch(r, b, factor, now)
            except Exception as e:      # 한 기록의 문제로 나머지 채점을 멈추지 않는다
                _logger.warning("[OUTLOOK_SCORE] %s %s %s 채점 실패: %s",
                                r["stock_id"], r["kind"], r["issued_on"], e)
                continue
            if r["status"] == before:
                continue
            if r["status"] == "void":
                done["void"] += 1
            elif r["kind"] == "range":
                done["range"] += 1
                done["hit"] += int(r["status"] == "hit")
            elif r["status"] == "no_entry":
                done["no_entry"] += 1
            else:
                done["touch"] += 1
                done["touched"] += int(r["status"] == "touched")
        done["open"] = sum(1 for r in self.records if r["status"] == _OPEN)
        return done

    @staticmethod
    def _void(r: dict, reason: str, on: str | None = None) -> None:
        r.update(status="void", reason=reason, resolved_on=on or r.get("resolved_on") or r["issued_on"])
        _logger.info("[OUTLOOK_VOID] %s %s %s → 무효: %s", r["stock_id"], r["kind"], r["issued_on"], reason)

    def reopen_early_voids(self) -> list[str]:
        """일봉이 아직 오지 않은 날을 '없어진 봉'으로 보고 무효로 돌린 기록을 다시 연다. 반환: 연 기록.

        2026-12-16·12-23 저녁에 야후가 미국 일봉을 하루 늦게 줬다. 그날 아침에 이미 진입으로 본 날의
        봉이 저녁 창에는 없었고, 예전 규칙은 그 자리에서 무효로 돌렸다(9건). 무효로 돌릴 때의 마지막
        봉(resolved_on)이 진입일보다 앞이면 그 경우다. 지금 규칙으로는 생기지 않으니 한 번만 고쳐진다.
        성적표에 이미 실린 기록은 두 번 세지 않게 건드리지 않는다."""
        opened = []
        for r in self.records:
            trig = r.get("triggered_on")
            if (r["status"] != "void" or r.get("card") or not trig
                    or not str(r.get("reason") or "").startswith(_NO_TRIGGER_BAR)
                    or (r.get("resolved_on") or "") >= trig):
                continue
            r["status"] = _OPEN
            r.pop("reason", None)
            r.pop("resolved_on", None)
            opened.append(f"{r.get('name') or r['stock_id']} {_short(r['issued_on'])}")
            _logger.info("[OUTLOOK_REOPEN] %s %s 진입일 %s — 다시 채점", r["stock_id"], r["issued_on"], trig)
        return opened

    def _anchor(self, r: dict, b: dict, factor, now: datetime) -> tuple[int, int] | None:
        """발행일 봉의 자리와 쓸 수 있는 마지막 봉의 자리. 발행일 봉이 없거나 발행 가격과 맞지
        않으면 None(무효로 돌렸거나 기다린다)."""
        dates, market = b["dates"], stock_market(r["stock_id"])
        last = len(dates) - 1
        while last >= 0 and not _session_closed(market, dates[last], now):
            last -= 1
        if last < 0:
            return None
        if r["issued_on"] not in dates:
            if dates[0] > r["issued_on"]:
                self._void(r, "발행일 봉이 일봉 창 밖", dates[last] if last >= 0 else None)
            elif sum(1 for d in dates[:last + 1] if d > r["issued_on"]) > r["h"] + GRACE_BARS:
                self._void(r, "발행일 봉 없음", dates[last])
            return None
        i0 = dates.index(r["issued_on"])
        c0 = b["close"][i0]
        f = factor(r["stock_id"], r["issued_on"], dates[last]) if factor is not None else 1.0
        if not c0 or c0 <= 0 or abs(c0 * f / r["price"] - 1) > PRICE_TOLERANCE:
            self._void(r, f"발행 가격 {r['price']:g}와 그날 일봉 종가 {c0}×{f:g}가 다름", dates[last])
            return None
        return i0, last

    def _wait_or_void(self, r: dict, b: dict, end_idx: int, last: int, problem: str) -> None:
        if last - end_idx > GRACE_BARS:
            self._void(r, problem, b["dates"][last])
        else:
            r["waiting"] = problem

    def _score_range(self, r: dict, b: dict, factor, now: datetime) -> None:
        a = self._anchor(r, b, factor, now)
        if a is None:
            return
        i0, last = a
        j = i0 + r["h"]
        if j > last:
            return
        dates, market = b["dates"], stock_market(r["stock_id"])
        problem = span_problem(dates, dates[i0], dates[j], market)
        if problem:
            self._wait_or_void(r, b, j, last, problem)
            return
        c0, c1 = b["close"][i0], b["close"][j]
        if not c1 or c1 <= 0:
            self._wait_or_void(r, b, j, last, f"{dates[j][5:]} 종가 없음")
            return
        move = math.log(c1 / c0)
        width = Z80 * r["sigma"] * math.sqrt(r["h"])
        r.pop("waiting", None)
        r.update(status="hit" if abs(move) <= width else ("above" if move > 0 else "below"),
                 resolved_on=dates[j], close=round(c1, 4), move=round(move, 5), width=round(width, 5))

    def _score_touch(self, r: dict, b: dict, factor, now: datetime) -> None:
        a = self._anchor(r, b, factor, now)
        if a is None:
            return
        i0, last = a
        dates, lows, market = b["dates"], b["low"], stock_market(r["stock_id"])
        c0 = b["close"][i0]
        # 발행 가격 기준 선의 비율을 같은 일봉 안의 발행일 종가에 옮긴다(분할이 끼어도 맞는다)
        level_at = c0 * r["level"] / r["price"]

        def first_at_or_below(lo_i: int, hi_i: int, mark: float) -> tuple[int | None, bool]:
            """lo_i..hi_i(쓸 수 있는 봉까지) 중 저가가 mark 이하인 첫 자리, 저가를 모르는 봉이 있었는지."""
            unknown = False
            for k in range(lo_i, min(hi_i, last) + 1):
                low = lows[k]
                if low is None or not low > 0:
                    unknown = True
                    continue
                if low <= mark:
                    return k, unknown
            return None, unknown

        start_idx = i0 + 1
        if r["row"] == "entry":
            trig = r.get("triggered_on")
            if trig == r["issued_on"] or (not trig and r["start"] >= r["price"]):
                # 발행할 때 이미 구간 한가운데 아래 — 진입을 발행 시점으로 보고 다음 봉부터 센다
                r["triggered_on"] = r["issued_on"]
            elif trig:
                if trig not in dates:
                    # 아직 안 왔거나(야후가 하루 늦게 준 실행) 중간에 빠진 봉이다. 다음 실행에 채워질 수
                    # 있으니 다른 빈 봉처럼 기다리고, 그 뒤로 5봉 넘게 지나도 없을 때만 무효로 돌린다.
                    problem = f"{_NO_TRIGGER_BAR} {trig} 봉이 일봉 창에 없음"
                    if sum(1 for d in dates[:last + 1] if d > trig) > GRACE_BARS:
                        self._void(r, problem, dates[last])
                    else:
                        r["waiting"] = problem
                    return
                r.pop("waiting", None)
                start_idx = dates.index(trig)
            else:
                mid_at = c0 * r["start"] / r["price"]
                t, unknown = first_at_or_below(i0 + 1, i0 + ENTRY_WAIT, mid_at)
                if t is None:
                    end = i0 + ENTRY_WAIT
                    if end > last:
                        return
                    problem = span_problem(dates, dates[i0], dates[end], market)
                    if unknown:
                        problem = (problem + " · " if problem else "") + "저가 없는 봉"
                    if problem:
                        self._wait_or_void(r, b, end, last, problem)
                        return
                    r.pop("waiting", None)
                    r.update(status="no_entry", resolved_on=dates[end])
                    return
                problem = span_problem(dates, dates[i0], dates[t], market)
                if problem:
                    self._wait_or_void(r, b, t, last, problem)
                    return
                r["triggered_on"] = dates[t]
                start_idx = t
        end = start_idx + TOUCH_HORIZON - 1
        k, unknown = first_at_or_below(start_idx, end, level_at)
        if k is not None:
            problem = span_problem(dates, dates[i0], dates[k], market)
            if problem:
                self._wait_or_void(r, b, k, last, problem)
                return
            r.pop("waiting", None)
            r.update(status="touched", resolved_on=dates[k], low=round(lows[k], 4))
            return
        if end > last:
            return
        problem = span_problem(dates, dates[i0], dates[end], market)
        if unknown:
            problem = (problem + " · " if problem else "") + "저가 없는 봉"
        if problem:
            self._wait_or_void(r, b, end, last, problem)
            return
        r.pop("waiting", None)
        r.update(status="not_touched", resolved_on=dates[end])

    # ── 성적표 ──────────────────────────────────────────────────────────────

    def card_due(self, report_date: str) -> bool:
        """그달 첫 아침 브리핑인가 — 기록을 시작한 달에는 내지 않는다(결론 난 것이 거의 없다)."""
        if not self.started_on:
            return False
        month = report_date[:7]
        return month > self.started_on[:7] and month > max(self.cards, default="")

    def _resolved_uncarded(self) -> list[dict]:
        return [r for r in self.records if r["status"] not in (_OPEN,) and not r.get("card")]

    @staticmethod
    def _aggregate(recs: list[dict]) -> dict:
        agg: dict = {"range": {}, "touch": {"n": 0, "touched": 0, "prob_sum": 0.0, "no_entry": 0,
                                            "buckets": {k: [0, 0, 0.0] for k, *_ in PROB_BUCKETS}},
                     "void": 0}
        for h in HORIZONS:
            agg["range"][str(h)] = {"n": 0, "hit": 0, "above": 0, "below": 0,
                                    "by_market": {"KR": [0, 0], "US": [0, 0]}}
        for r in recs:
            if r["status"] == "void":
                agg["void"] += 1
            elif r["kind"] == "range":
                g = agg["range"][str(r["h"])]
                g["n"] += 1
                if r["status"] == "hit":
                    g["hit"] += 1
                else:
                    g[r["status"]] += 1
                m = g["by_market"][stock_market(r["stock_id"])]
                m[0] += 1
                m[1] += int(r["status"] == "hit")
            elif r["status"] == "no_entry":
                agg["touch"]["no_entry"] += 1
            else:
                t = agg["touch"]
                hit = int(r["status"] == "touched")
                t["n"] += 1
                t["touched"] += hit
                t["prob_sum"] = round(t["prob_sum"] + r["prob"], 4)
                for key, _label, lo, hi in PROB_BUCKETS:
                    if lo <= r["prob"] < hi:
                        bk = t["buckets"][key]
                        bk[0] += 1
                        bk[1] += hit
                        bk[2] = round(bk[2] + r["prob"], 4)
        return agg

    @staticmethod
    def _merge(a: dict, b: dict) -> dict:
        out = json.loads(json.dumps(a))
        for h, g in b["range"].items():
            o = out["range"].setdefault(h, {"n": 0, "hit": 0, "above": 0, "below": 0,
                                            "by_market": {"KR": [0, 0], "US": [0, 0]}})
            for k in ("n", "hit", "above", "below"):
                o[k] += g[k]
            for m, (n, hit) in g["by_market"].items():
                o["by_market"][m][0] += n
                o["by_market"][m][1] += hit
        t, u = out["touch"], b["touch"]
        for k in ("n", "touched", "no_entry"):
            t[k] += u[k]
        t["prob_sum"] = round(t["prob_sum"] + u["prob_sum"], 4)
        for k, v in u["buckets"].items():
            tb = t["buckets"][k]
            tb[0] += v[0]
            tb[1] += v[1]
            tb[2] = round(tb[2] + v[2], 4)
        out["void"] += b["void"]
        return out

    def build_card(self, report_date: str, trade_records: list[dict] | None = None,
                   calibration: dict | None = None, exit_base=None) -> tuple[str, dict | None]:
        """성적표 마크다운과, 메일이 나간 뒤 commit_card()에 넘길 표시 정보.
        결론 난 것이 하나도 없으면 ("", None) — 성적표를 내지 않고 다음 아침에 다시 본다.

        exit_base(stock_ids, start, end) → {"n","hits","rate"} | None — 청산 신호 적중률의 비교 기준
        (trade_level_tracker.exit_base_rate를 이력으로 묶어 넘긴다)."""
        recs = self._resolved_uncarded()
        prev = max(self.cards, default=None)
        since = self.cards[prev]["through"] if prev else None
        plan_recs = [t for t in (trade_records or [])
                     if t.get("resolved_on") and t["status"] in ("win", "loss", "expired_open",
                                                                 "exit_hit", "exit_miss")
                     and (since is None or t["resolved_on"] > since)
                     and (self.started_on is None or t["resolved_on"] >= self.started_on)]
        if not recs and not plan_recs:
            return "", None
        agg = self._aggregate(recs)
        days = [r["resolved_on"] for r in recs] + [t["resolved_on"] for t in plan_recs]
        first, through = min(days), max(days)
        total = agg
        for c in self.cards.values():
            total = self._merge(total, c["agg"])

        cal_rg = (calibration or {}).get("ranges") or {}
        lines = [
            "", "---", "",
            f"## 📋 전망 채점 성적표 ({_short(first)}~{_short(through)}에 결론 난 기록)", "",
            "> 리포트에 낸 '움직일 폭'(80% 범위)과 '손절선 도달 확률'을 실제 일봉으로 채점한 결과입니다."
            " 한 달에 한 번, 계산값 그대로 붙입니다. 범위 안 비율이 80%, 실제로 닿은 비율이 표에 낸 확률"
            " 근처면 계산이 실제와 맞는다는 뜻이고, 크게 벗어나면 표의 숫자를 그만큼 넓게(또는 좁게)"
            " 읽으셔야 합니다.", "",
            "| 전망 | 결론 난 기록 | 실제 | 기준 |",
            "|---|---|---|---|",
        ]
        for h in (str(x) for x in HORIZONS):
            g = agg["range"][h]
            if not g["n"]:
                continue
            mk = " · ".join(f"{label} {_pct(g['by_market'][m][1], g['by_market'][m][0])}"
                            for m, label in (("KR", "한국"), ("US", "미국")) if g["by_market"][m][0])
            base = (cal_rg.get(h) or {}).get("all")
            lines.append(
                f"| {h}거래일 80% 범위 | {g['n']}건 | 범위 안 {_pct(g['hit'], g['n'])}"
                f"{' (' + mk + ')' if mk else ''} — 위로 벗어남 {g['above']} · 아래로 {g['below']}"
                f"{' (표본 적음)' if g['n'] < MIN_SAMPLES else ''} | 80%"
                f"{f' · 지난 2년 같은 방식 {base:.0f}%' if base is not None else ''} |")
        t = agg["touch"]
        if t["n"]:
            lines.append(
                f"| 손절선 도달(20일) | {t['n']}건 | 실제로 닿음 {_pct(t['touched'], t['n'])}"
                f"{' (표본 적음)' if t['n'] < MIN_SAMPLES else ''} | 표에 낸 확률 평균 "
                f"{t['prob_sum'] / t['n'] * 100:.0f}% |")
        lines.append("")
        if t["n"]:
            parts = [f"{label} {bk[0]}건 → 실제 {_pct(bk[1], bk[0])}(예상 평균 {bk[2] / bk[0] * 100:.0f}%)"
                     for key, label, *_ in PROB_BUCKETS if (bk := t["buckets"][key])[0]]
            lines.append("- 손절선 확률 구간별: " + " · ".join(parts))
        if t["no_entry"]:
            lines.append(f"- 관찰 종목 중 구간 한가운데에 닿지 않아(진입 없음) 손절선 채점에서 뺀 기록 {t['no_entry']}건")
        plan = self._plan_lines(plan_recs, exit_base)
        if plan:
            lines += plan
        tot_parts = []
        for h in (str(x) for x in HORIZONS):
            g = total["range"][h]
            if g["n"]:
                tot_parts.append(f"{h}거래일 범위 {g['n']}건 중 {_pct(g['hit'], g['n'])}")
        tt = total["touch"]
        if tt["n"]:
            tot_parts.append(f"손절선 {tt['n']}건 — 예상 평균 {tt['prob_sum'] / tt['n'] * 100:.0f}%,"
                             f" 실제 {_pct(tt['touched'], tt['n'])}")
        if tot_parts and self.cards:
            lines.append(f"- 누적({_short(self.started_on)} 기록 시작부터): " + " · ".join(tot_parts))
        if agg["void"]:
            lines.append(f"- 무효 {agg['void']}건: 일봉이 빠졌거나 발행 가격과 일봉이 맞지 않아 집계에서 뺐습니다.")
        lines.append("- 범위와 손절선 확률은 방향을 가정하지 않은 값입니다. 한쪽으로만 많이 벗어났다면 그 기간에"
                     " 한 방향 흐름이 이어졌다는 뜻이고, 하락이 이어진 기간에는 손절선에 표의 확률보다 자주 닿습니다.")
        lines.append("- 같은 날의 여러 종목은 같은 시장 움직임에 함께 흔들려, 건수만큼 독립적인 표본이 아닙니다."
                     " 한 달 결과는 흐름만 보시고, 판정은 누적이 쌓일수록 단단해집니다.")
        lines.append("")
        payload = {"month": report_date[:7], "shown_in": report_date, "from": first, "through": through,
                   "agg": agg, "ids": [self._rid(r) for r in recs]}
        return "\n".join(lines) + "\n", payload

    @staticmethod
    def _plan_lines(plan_recs: list[dict], exit_base) -> list[str]:
        entries = [t for t in plan_recs if t["kind"] == "entry"]
        exits = [t for t in plan_recs if t["kind"] == "exit"]
        out = []
        if entries:
            wins = sum(1 for t in entries if t["status"] == "win")
            losses = sum(1 for t in entries if t["status"] == "loss")
            rs = [t["r_multiple"] for t in entries if t.get("r_multiple") is not None]
            avg = f" · 1회 평균 {sum(rs) / len(rs):+.2f}R" if rs else ""
            out.append(f"- 참고 진입 구간(같은 기간 결론): {len(entries)}건 — 목표 먼저 {wins} · 손절 먼저 {losses}"
                       f" · 기한 만료 {len(entries) - wins - losses}{avg}")
        if exits:
            hits = sum(1 for t in exits if t["status"] == "exit_hit")
            base_txt = ""
            if exit_base is not None:
                try:
                    base = exit_base(sorted({t["stock_id"] for t in exits}),
                                     min(t["issued_on"] for t in exits), max(t["issued_on"] for t in exits))
                except Exception as e:
                    _logger.info("[OUTLOOK_CARD] 청산 신호 비교 기준 계산 실패: %s", e)
                    base = None
                if base:
                    base_txt = f" (같은 종목·기간 아무 날 {base['rate']}%)"
            out.append(f"- 청산 점검 신호(같은 기간 결론): {len(exits)}건 — 10거래일 뒤 하락 {_pct(hits, len(exits))}{base_txt}")
        return out

    @staticmethod
    def _rid(r: dict) -> str:
        return f"{r['kind']}|{r.get('h')}|{r.get('row') or ''}|{r['stock_id']}|{r['issued_on']}"

    def commit_card(self, payload: dict) -> None:
        """성적표가 실제로 나간 뒤 — 들어간 기록에 표시하고 집계를 남긴다(누적은 이 합계)."""
        ids = set(payload["ids"])
        for r in self.records:
            if self._rid(r) in ids:
                r["card"] = payload["month"]
        self.cards[payload["month"]] = {k: payload[k] for k in ("shown_in", "from", "through", "agg")}

    # ── 실행 기록 한 줄 ──────────────────────────────────────────────────────

    def summary_line(self, issued_ranges: int, issued_touches: int, done: dict) -> str:
        """실행 기록 주석 한 줄 — 새로 기록한 것, 이번에 결론 난 것, 아직 열린 것(새 기록 포함)."""
        still_open = sum(1 for r in self.records if r["status"] == _OPEN)
        return (f"전망 채점 — 새 기록 범위 {issued_ranges} · 손절선 {issued_touches} / 이번 결론 범위 "
                f"{done.get('range', 0)}(안 {done.get('hit', 0)}) · 손절선 {done.get('touch', 0)}"
                f"(닿음 {done.get('touched', 0)}) · 진입 없음 {done.get('no_entry', 0)} · 무효 {done.get('void', 0)}"
                f" / 열린 기록 {still_open}")
