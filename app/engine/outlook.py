"""
전망 섹션 — 움직임의 크기 · 다가오는 일정 · 지난 성적 (2026-12-01, 3단계)

방향(오를지 내릴지)은 쓰지 않는다. 같은 규칙을 지난 2년에 다시 적용해 보니 가격 요인·등급·
매도 신호는 방향을 맞히지 못했다(0과 구분되지 않음). 반면 움직임의 크기는 맞았다 — 최근
60거래일 변동성으로 낸 5거래일 '80% 범위'에 실제로 80.2%가 들어왔다(2024-11~2026-11, 20종목).

그래서 이 섹션은 Claude에게 서술을 맡기지 않는다. 계산한 숫자와 정해진 문장만 리포트 끝에
붙인다 — 생성 모델은 숫자를 옮겨 적다 바꿀 수 있고, 맞히지 못하는 방향을 그럴듯하게 쓸 수 있다.

범위 계산은 과거 재구성(app/engine/reconstruct.py evaluate_ranges)과 같은 식이다:
    σ = 최근 60개 일간 로그수익률의 표본 표준편차
    범위 = 현재가 × exp(∓ z·σ·√h),  z = 1.2816(정규분포 80%)
범위의 '지난 2년 적중률'은 재구성 도구가 만든 config/outlook_calibration.json에서 읽는다
(python -m app.engine.reconstruct --from-backup --publish). 이 파일이 없으면 적중률 없이 범위만 낸다.
같은 파일의 '최근 3개월'(12-03 추가)은 2년 평균이 가리는 요즘 장세를 보인다 — 결론 난 날 기준
한 달씩의 적중률과, 가장 최근 달에 80%가 들려면 범위를 몇 배로 넓혀야 했는지. 마지막 결론일이
RECENT_MAX_AGE일보다 오래되면 더는 최근이 아니므로 싣지 않는다(요약은 한 달에 한 번 갱신한다).

표에 나간 범위는 전망 채점(app/engine/outlook_tracker.py, 4단계)이 그대로 기록해 실제 일봉으로
채점하고, 매달 첫 아침 브리핑에 성적표를 붙인다 — 그래서 표의 줄은 outlook_rows() 한 곳에서 만든다.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist, pstdev

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
CALIBRATION_PATH = _PROJECT_ROOT / "config" / "outlook_calibration.json"

Z80 = 1.2816
SIGMA_RETURNS = 60          # 변동성에 쓰는 일간 수익률 개수
HORIZONS = (5, 20)          # 거래일
EVENT_DAYS = 28             # 일정은 20거래일(약 4주) 안의 것만
RECENT_MAX_AGE = 45         # '최근 3개월'의 마지막 결론일이 이보다 오래되면(일) 싣지 않는다
WIDEN_SHOWN = 1.1           # 이 배수 이상 넓혀야 했던 시장·기간만 '넓게 보세요'에 적는다


# ── 계산 ────────────────────────────────────────────────────────────────────

def sigma_daily(closes) -> float | None:
    """최근 60개 일간 로그수익률의 표본 표준편차. 종가가 61개 미만이거나 0 이하가 있으면 None."""
    c = [float(x) for x in list(closes)[-(SIGMA_RETURNS + 1):]]
    if len(c) < SIGMA_RETURNS + 1 or min(c) <= 0 or any(x != x for x in c):
        return None
    lr = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
    return pstdev(lr) * math.sqrt(SIGMA_RETURNS / (SIGMA_RETURNS - 1))


def price_range(price: float, sigma: float, h: int, z: float = Z80) -> tuple[float, float]:
    """현재가 기준 h거래일 뒤의 z 범위(로그 대칭)."""
    w = z * sigma * math.sqrt(h)
    return price * math.exp(-w), price * math.exp(w)


def touch_probability(start: float, level: float, sigma: float, h: int) -> float | None:
    """start에서 출발해 h거래일 안에 level(아래쪽 선)에 한 번이라도 닿을 확률 — 방향 없는
    무작위 걸음 가정(반사 원리: 2·P(Z > 거리/(σ√h))). 이미 선 아래면 1."""
    if not (start and level and sigma) or start <= 0 or level <= 0 or sigma <= 0:
        return None
    d = math.log(start / level)
    if d <= 0:
        return 1.0
    return min(1.0, 2 * (1 - NormalDist().cdf(d / (sigma * math.sqrt(h)))))


# ── 재구성 요약(지난 성적) ───────────────────────────────────────────────────

def load_calibration(path: Path | None = None) -> dict | None:
    try:
        return json.loads((path or CALIBRATION_PATH).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("[OUTLOOK] 재구성 요약 파일을 읽지 못함 — 적중률 없이 범위만 표시: %s", e)
        return None


def calibration_from_summary(s: dict) -> dict:
    """재구성 결과(summary.json) → 리포트가 읽는 작은 요약. 집계 숫자와 판정 문장만 남긴다
    (종목별 수치·운영 기록 내용·개인 정보 없음)."""
    rg = s.get("ranges") or {}
    e = (s.get("entry") or {}).get("all") or {}
    x = s.get("exit") or {}
    months = [{"from": mo["from"], "through": mo["through"],
               "ranges": {h: {"all": v.get("cover80"), **(v.get("by_market") or {}), "n": v.get("n"),
                              "widen": {"all": v.get("widen80"), **(v.get("widen80_by_market") or {})}}
                          for h, v in mo.items() if h not in ("from", "through")}}
              for mo in s.get("ranges_recent") or []]
    return {
        "description": "과거 재구성 점검 요약 — 리포트 전망 섹션의 범위 적중률과 '지난 성적' 문장. "
                       "갱신: python -m app.engine.reconstruct --from-backup --publish",
        "generated_at": s.get("generated_at"),
        "period": s.get("period"),
        "logic": (s.get("logic") or {}).get("fingerprint"),
        "stocks": len(s.get("stocks") or {}),
        "ranges": {h: {"all": v.get("cover80"), **(v.get("by_market") or {})} for h, v in rg.items()},
        "recent": {"from": months[0]["from"], "through": months[-1]["through"], "months": months}
        if months else None,
        "entry": {k: e.get(k) for k in ("decided", "win_rate", "avg_r", "avg_r_after_cost")},
        "exit": {k: x.get(k) for k in ("n", "hit_rate", "same_day_base")},
        "verdicts": s.get("verdicts") or {},
    }


# ── 리포트 섹션 ─────────────────────────────────────────────────────────────

def _fmt_price(v: float, cur: str | None, is_etf: bool = False) -> str:
    if cur == "KRW":
        from app.engine.trade_levels import round_price
        return f"{round_price(v, cur, is_etf):,.0f}원"
    return f"${v:,.2f}"


def _short_day(d: str) -> str:
    return f"{int(d[5:7])}/{int(d[8:10])}"


def _events_by_stock(events: list[dict] | None, today: date) -> dict[str, list[str]]:
    horizon = (today + timedelta(days=EVENT_DAYS)).isoformat()
    names = {"earnings": "실적 발표", "ex_dividend": "배당락"}
    out: dict[str, list[str]] = {}
    for e in sorted(events or [], key=lambda e: e.get("date", "")):
        sid, kind, d = e.get("stock_id"), e.get("category"), e.get("date", "")
        if sid and kind in names and today.isoformat() <= d <= horizon:
            out.setdefault(sid, []).append(f"{_short_day(d)} {names[kind]}")
    return out


_MARKETS = (("KR", "한국"), ("US", "미국"))


def recent_calibration(cal: dict | None, today: date) -> dict | None:
    """재구성 요약의 '최근 3개월' — 마지막 결론일이 today에서 RECENT_MAX_AGE일 안일 때만."""
    try:
        rec = cal.get("recent") if cal else None
        date.fromisoformat(rec["from"])
        age = (today - date.fromisoformat(rec["through"])).days
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return rec if age <= RECENT_MAX_AGE and isinstance(rec.get("months"), list) and rec["months"] else None


def _cover_parts(rg: dict) -> list[str]:
    """{'5': {'all','KR','US'}, ...} → ['5거래일 80%(한국 80% · 미국 80%)', ...]"""
    parts = []
    for h in (str(x) for x in HORIZONS):
        v = rg.get(h)
        if not v or v.get("all") is None:
            continue
        mk = " · ".join(f"{label} {v[m]:.0f}%" for m, label in _MARKETS if v.get(m) is not None)
        parts.append(f"{h}거래일 {v['all']:.0f}%" + (f"({mk})" if mk else ""))
    return parts


def _hit_line(cal: dict | None, today: date) -> list[str]:
    rg = (cal or {}).get("ranges") or {}
    parts = _cover_parts(rg)
    if not parts:
        return ["- 범위의 지난 적중률: 재구성 요약 파일이 없어 표시하지 않습니다."]
    lines = [f"- 이 범위에 실제로 들어온 비율(지난 2년 같은 방식): {' · '.join(parts)}"]
    low = [f"{'한국' if m == 'KR' else '미국'} {h}거래일" for h, v in rg.items() for m in ("KR", "US")
           if (v or {}).get(m) is not None and v[m] < 77]
    if low:
        lines.append(f"- {', '.join(low)} 범위는 80%보다 자주 벗어났습니다 — 표의 범위보다 넓게 보세요.")
    try:
        lines += _recent_lines(recent_calibration(cal, today))
    except Exception as e:     # 덧붙이는 줄이다 — 문제가 있어도 섹션은 그대로 낸다
        logger.warning("[OUTLOOK] 최근 3개월 적중률을 싣지 못함 (빼고 계속): %s", e)
    return lines


def _recent_lines(rec: dict | None) -> list[str]:
    """최근 3개월을 한 달씩 보여 주는 작은 표와, 가장 최근 달에 80%가 들려면 넓혀야 했던
    배수(WIDEN_SHOWN 이상만) 한 줄. 석 달 합계는 내지 않는다 — 가라앉은 달과 흔들린 달이
    서로 지워져 요즘 장세를 가린다."""
    months = rec["months"] if rec else []
    rows = []
    for mo in months:
        cells = []
        for h in (str(x) for x in HORIZONS):
            v = mo["ranges"].get(h) or {}
            mk = " · ".join(f"{label} {v[m]:.0f}" for m, label in _MARKETS if v.get(m) is not None)
            cells.append("—" if v.get("all") is None else f"{v['all']:.0f}%" + (f" ({mk})" if mk else ""))
        rows.append(f"| {_short_day(mo['from'])}~{_short_day(mo['through'])} | {' | '.join(cells)} |")
    if not rows:
        return []
    out = ["- 최근 3개월은 한 달씩 보면 이랬습니다(결론 난 날 기준):", "",
           "| 결론 난 기간 | 5거래일 범위 안 | 20거래일 범위 안 |", "|---|---|---|", *rows, ""]
    last = months[-1]
    wide = [f"{label} {h}거래일 범위는 {k:.1f}배" for h in (str(x) for x in HORIZONS)
            for m, label in _MARKETS
            if (k := (((last["ranges"].get(h) or {}).get("widen")) or {}).get(m)) is not None
            and round(k, 1) >= WIDEN_SHOWN]
    if wide:
        out.append(f"- 가장 최근 한 달({_short_day(last['from'])}~{_short_day(last['through'])})에 80%가"
                   f" 범위 안에 들려면 {', '.join(wide)}로 넓혀야 했습니다 — 요즘 같은 장에서는 표의 범위를"
                   " 그만큼 넓게 보세요.")
    return out


def outlook_rows(stocks: list[dict], price_data: dict, target: dict) -> list[dict]:
    """전망 표의 줄 — 범위를 낸 종목(status "ok")과 내지 못한 이유(stale·withheld·short).

    리포트 표와 전망 채점(outlook_tracker)이 같은 값을 쓰도록 한 곳에서 만든다 — 표에 나간
    범위와 채점하는 범위가 어긋나면 채점이 의미를 잃는다.
    """
    rows = []
    for s in stocks:
        sid = s["id"]
        p = price_data.get(sid)
        if not p or p.get("missing") or p.get("_mock") or not p.get("price"):
            continue
        want = target.get("kr_date" if sid.startswith("KR") else "us_date")
        sigma = p.get("sigma_60d")
        row = {"stock_id": sid, "name": s.get("name", sid), "price": p["price"],
               "currency": p.get("currency"), "is_etf": s.get("sector") == "ETF",
               "data_date": p.get("data_date"), "sigma": sigma, "ranges": {}}
        if p.get("data_date") != want:
            row["status"] = "stale"
        elif "range" in (p.get("withheld") or []):
            row["status"] = "withheld"
        elif not sigma:
            row["status"] = "short"
        else:
            row["status"] = "ok"
            row["ranges"] = {h: price_range(p["price"], sigma, h) for h in HORIZONS}
        rows.append(row)
    return rows


def format_outlook_section(
    stocks: list[dict], price_data: dict, target: dict, events: list[dict] | None,
    calibration: dict | None, grade_verdict: str | None, today: date,
    rows: list[dict] | None = None,
) -> str:
    """리포트 끝에 붙일 전망 섹션(마크다운). 계산값과 정해진 문장만 쓴다.
    rows — outlook_rows() 결과(채점 기록과 같은 값을 쓰려면 넘긴다). 없으면 여기서 만든다."""
    ev = _events_by_stock(events, today)
    reason = {"withheld": "보류(일봉 빈 날)", "short": "—(이력 부족)"}
    lines = []
    for row in (outlook_rows(stocks, price_data, target) if rows is None else rows):
        cur, is_etf = row["currency"], row["is_etf"]
        if row["status"] == "ok":
            r5, r20 = (" ~ ".join(_fmt_price(x, cur, is_etf) for x in row["ranges"][h]) for h in HORIZONS)
        elif row["status"] == "stale":
            r5 = r20 = f"지연({row['data_date']})"
        else:
            r5 = r20 = reason[row["status"]]
        lines.append(f"| {row['name']} | {_fmt_price(row['price'], cur, is_etf)} | {r5} | {r20} | "
                     f"{' · '.join(ev.get(row['stock_id'], [])) or ''} |")
    if not lines:
        return ""

    out = [
        "", "---", "", "## 🔭 앞으로 볼 것 — 움직일 폭 · 일정 · 지난 성적", "",
        "> 방향(오를지 내릴지)이 아니라 **움직일 폭**입니다. 같은 방식을 지난 2년에 적용했을 때 얼마나"
        " 맞았는지 함께 적습니다. 계산값 그대로이며 매매 지시가 아닙니다.", "",
        "| 종목 | 현재가 | 5거래일 범위 | 20거래일 범위 | 4주 안 일정 |",
        "|---|---|---|---|---|",
        *lines, "",
        "- 범위: 최근 60거래일 변동성으로 계산한 '80% 범위'(지금 가격에서 위아래 같은 비율).",
        *_hit_line(calibration, today),
        "- 실적 발표·배당락이 기간 안에 있으면 범위보다 크게 움직일 수 있습니다"
        " — 이 범위는 일정 효과를 따로 넣지 않았습니다. 일정은 야후 기준 예정일이며 미국 개별 종목만 있습니다.",
        "- 표의 범위와 참고 가격대의 손절선 도달 확률은 기록해 두고 실제 일봉으로 채점합니다"
        " — 성적표는 매달 첫 아침 브리핑에 붙습니다.",
        "",
    ]
    v = (calibration or {}).get("verdicts") or {}
    past = []
    if grade_verdict:
        past.append(f"- 등급·점수: {grade_verdict}")
    e = (calibration or {}).get("entry") or {}
    if v.get("entry") and e.get("decided"):
        past.append(f"- {v['entry']} — 결론 {e['decided']}건, 목표 먼저 {e['win_rate']}%,"
                    f" 1회 평균 {e['avg_r']:+.2f}R(비용 가정 후 {e['avg_r_after_cost']:+.2f}R)")
    x = (calibration or {}).get("exit") or {}
    if v.get("exit") and x.get("n"):
        past.append(f"- {v['exit']} — 10거래일 뒤 하락 {x['hit_rate']}%, 같은 날 아무 종목 {x['same_day_base']}%")
    if past:
        out += ["### 지난 성적", "", *past]
        if calibration:
            per = calibration.get("period") or {}
            out.append(f"- 진입·매도는 같은 규칙을 {per.get('start', '?')}부터 다시 계산한 결과입니다"
                       f"(뉴스·애널리스트·거시 요인 제외, 지금 관심종목 기준이라 생존 편향 있음)."
                       f" 기준 {str(calibration.get('generated_at') or '')[:10]}.")
        out.append("")
    return "\n".join(out) + "\n"
