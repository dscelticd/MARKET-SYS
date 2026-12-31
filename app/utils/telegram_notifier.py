"""
Telegram Notifier — 중요한 등급 변화가 있을 때만 텔레그램으로 알림 발송

알림 기준 (2026-12-31 결정 — 중요한 변화만):
  - 추천이 됨, 보통↔주의 경계를 넘음 — 데이터 신뢰도가 70 이상일 때
  - 위험이 됨, 두 단계 이상 바뀜 — 신뢰도와 무관
  - 새로 들어온 종목이 추천·주의·위험
  안전↔보통처럼 한 단계만 오간 변화는 알리지 않는다. 한 단계 변화를 모두 알리면 2026-12-01~29
  기록으로 39번 중 37번에 평균 9.8종목이 가고, 이 기준이면 13번에 평균 2.6종목이 간다.

문구를 고칠 때: MarkdownV2라서 *굵게*·_기울임_·`코드` 표시 말고는 예약 문자(- . | + ! ( ) 등) 앞에
\\가 있어야 한다. 하나라도 빠지면 텔레그램이 메시지 전체를 거부하고, 실패는 로그에만 남는다.
2026-12-30까지 날짜의 '-' 때문에 9종 중 6종이 그랬다. tests/test_telegram_format.py가 확인한다.

━━━ 텔레그램 봇 설정 방법 ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  [Step 1] 봇 생성
    1. 텔레그램 앱 → @BotFather 검색 → 대화 시작
    2. /newbot 입력 → 봇 이름 입력 (예: MyMarketFlowBot)
    3. 발급된 토큰 복사 (예: 123456789:AAFxxxxxx...)

  [Step 2] Chat ID 확인
    1. 생성한 봇과 대화 시작 (아무 메시지나 전송)
    2. 브라우저에서 아래 URL 접속:
       https://api.telegram.org/bot{YOUR_TOKEN}/getUpdates
    3. "chat":{"id": 숫자} 값이 CHAT_ID

  [Step 3] .env 파일에 추가
    TELEGRAM_BOT_TOKEN=123456789:AAFxxxxxx...
    TELEGRAM_CHAT_ID=987654321

  [Step 4] 테스트 (선택)
    python -c "
    from dotenv import load_dotenv; load_dotenv()
    from app.utils.telegram_notifier import TelegramNotifier
    n = TelegramNotifier()
    print('설정됨:', n.is_configured())
    n.send_message('Market Flow 텔레그램 연동 테스트')
    "

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from app.utils.market_calendar import now_kst

logger = logging.getLogger(__name__)

GRADE_ORDER = {"추천": 5, "안전": 4, "보통": 3, "주의": 2, "위험": 1, "판단보류": 0}


class TelegramNotifier:
    """
    사용법:
        notifier = TelegramNotifier()
        if notifier.is_configured():
            notifier.notify_grade_changes(changes, data_confidence=80.0)
    """

    def __init__(self) -> None:
        self.token   = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "")

    def is_configured(self) -> bool:
        return bool(self.token and self.chat_id)

    # ── 등급 변화 알림 ───────────────────────────────────────────────────────

    def notify_grade_changes(
        self,
        changes: list[dict],
        data_confidence: float = 50.0,
        report_type: str = "morning",
    ) -> int:
        """
        중요한 등급 변화만 필터링해 알림 발송.
        반환값: 발송된 알림 수
        """
        if not self.is_configured():
            logger.info("텔레그램 미설정 — 알림 스킵")
            return 0

        alerts = self._filter_significant(changes, data_confidence)
        if not alerts:
            return 0

        message = self._build_message(alerts, data_confidence, report_type)
        success = self._send(message)
        return 1 if success else 0

    def notify_quality_drop(
        self,
        current_quality: float,
        prev_quality: float | None,
        report_type: str = "morning",
    ) -> bool:
        """
        data_quality 급락 또는 낮은 신뢰도 경고를 발송합니다.

        발송 조건:
          - prev_quality 대비 20점 이상 하락
          - current_quality < 50 (절대 기준 경고)

        반환값: 발송됐으면 True
        """
        if not self.is_configured():
            return False

        reasons: list[str] = []
        if prev_quality is not None and (prev_quality - current_quality) >= 20:
            reasons.append(
                f"직전 실행 대비 {prev_quality - current_quality:.0f}점 하락 "
                f"({prev_quality:.0f} → {current_quality:.0f}점)"
            )
        if current_quality < 50:
            reasons.append(f"신뢰도 {current_quality:.0f}점 — 50점 미만 경고 수준")

        if not reasons:
            return False

        now   = _now_text()
        label = "📅 아침" if report_type == "morning" else "🌙 저녁"
        lines = [
            f"⚠️ *Market Flow {label} 데이터 품질 경고*",
            f"일시: {now}",
            "",
        ]
        for reason in reasons:
            lines.append(f"• {_escape(reason)}")
        lines += [
            "",
            f"현재 신뢰도: *{current_quality:.0f}점*",
            "_등급이 자동 조정되었을 수 있습니다\\. 리포트를 확인하세요\\._",
        ]
        return self._send("\n".join(lines))

    def notify_critical_data_error(
        self, reasons: list[str], report_type: str = "morning"
    ) -> bool:
        """
        지수·ETF·대형주 데이터 간 모순(예: KOSPI 급락인데 대형주 급등) 등
        치명적 데이터 오류 감지 시 긴급 경고를 발송합니다.

        반환값: 발송됐으면 True
        """
        if not self.is_configured():
            return False
        now   = _now_text()
        label = "📅 아침" if report_type == "morning" else "🌙 저녁"
        lines = [
            f"🚨 *Market Flow {label} 치명적 데이터 오류 감지*",
            f"일시: {now}",
            "",
            "지수·ETF·대형주 데이터 간 모순이 감지되어 시장 판단을 보류했습니다\\.",
            "",
        ]
        for reason in reasons:
            lines.append(f"• {_escape(reason)}")
        lines += [
            "",
            "_모든 종목의 최종 등급이 \\*판단보류\\*로 처리되었습니다\\. "
            "외부 데이터 소스를 확인하세요\\._",
        ]
        return self._send("\n".join(lines))

    def notify_scraper_failure(
        self, source: str, fail_count: int, total_count: int, report_type: str = "morning"
    ) -> bool:
        """비공식 스크래핑 소스(예: 네이버 금융 수급)의 실패율이 높을 때 발송.
        개별 종목의 일시적 네트워크 오류가 아니라 페이지 구조 자체가 바뀌었을
        가능성을 사용자에게 알리기 위한 용도 — 실패한 종목의 수급은 리포트에서
        조용히 빠지기 때문에, 이 알림이 없으면 사용자는 스크래핑이 며칠째
        실패 중인지 전혀 알 수 없다.

        반환값: 발송됐으면 True
        """
        if not self.is_configured():
            return False
        now   = _now_text()
        label = "📅 아침" if report_type == "morning" else "🌙 저녁"
        fail_pct = (fail_count / total_count * 100) if total_count else 0
        lines = [
            f"⚠️ *Market Flow {label} 데이터 수집 실패율 경고*",
            f"일시: {now}",
            "",
            f"소스: {_escape(source)}",
            f"실패: *{fail_count}/{total_count}종목* \\({fail_pct:.0f}%\\)",
            "",
            "_비공식 소스라 주소나 형식이 바뀌었을 수 있습니다\\. "
            "실패한 종목의 수급은 리포트에 싣지 않으며, 발송은 정상 진행됩니다\\._",
        ]
        return self._send("\n".join(lines))

    def notify_forbidden_expression(
        self, expressions: str, count: int, report_type: str = "morning"
    ) -> bool:
        """생성된 리포트에 사용 금지 표현이 감지됐을 때 발송.

        금지 표현("무조건 매수", "확실한 수익" 등)은 투자 권유로 읽힐 수 있어
        시스템 프롬프트에서 금지하고 있지만, 그건 요청일 뿐 강제가 아니다.
        자동 실행 파이프라인에는 사람이 확인할 기회가 없으므로 즉시 알린다.

        반환값: 발송됐으면 True
        """
        if not self.is_configured():
            return False
        now   = _now_text()
        label = "📅 아침" if report_type == "morning" else "🌙 저녁"
        lines = [
            f"🚨 *Market Flow {label} 리포트 금지 표현 감지*",
            f"일시: {now}",
            "",
            f"감지: *{count}건*",
            f"표현: {_escape(expressions)}",
            "",
            "_해당 문장은 투자 권유가 아니며 시스템 오류입니다\\. "
            "리포트 상단에도 경고가 함께 표시됩니다\\._",
        ]
        return self._send("\n".join(lines))

    def notify_data_gaps(
        self, quality_line: str, missing: list[str], stale: list[str],
        report_type: str = "morning",
    ) -> bool:
        """대상 거래일 데이터가 빠지거나(결측) 이전 날짜로 대체된(지연) 종목이 있을 때.

        리포트 본문에도 안내 블록이 붙지만, 메일을 열어봐야 안다. 9/14~18처럼
        며칠째 반복되는 문제는 운영자가 바로 알아야 한다.
        """
        if not self.is_configured():
            return False
        label = "📅 아침" if report_type == "morning" else "🌙 저녁"
        lines = [f"⏳ *Market Flow {label} 리포트 데이터 공백*", _escape(quality_line), ""]
        if missing:
            lines.append(f"결측: {_escape(', '.join(missing))}")
        if stale:
            lines.append(f"지연: {_escape(', '.join(stale))}")
        lines += ["", "_리포트는 발송되며, 해당 종목은 본문에 결측·지연으로 표시됩니다\\._"]
        return self._send("\n".join(lines))

    def notify_calendar_gap(self, message: str) -> bool:
        """다음 해 휴장일이 등록되지 않았을 때 — 연말 45일 전부터 실행마다."""
        if not self.is_configured():
            return False
        return self._send("📅 *Market Flow 휴장일 달력 갱신 필요*\n" + _escape(message))

    def notify_missed_reports(self, missed: list[tuple[str, str]]) -> bool:
        """발송 기록이 없는 회차를 알린다.

        실행 자체가 없었던 회차(러너 미배정 등)는 그 실행이 스스로 알릴 수 없다.
        실측 2026-10-05 저녁 — GitHub이 러너를 배정하지 못해 취소됐고, 같은
        작업 안에 있던 실패 알림도 돌지 않아 아무도 몰랐다. 다음 실행이 대신 알린다.
        """
        if not self.is_configured() or not missed:
            return False
        now = _now_text()
        names = {"morning": "아침 브리핑", "evening": "저녁 결산"}
        lines = [
            "⚠️ *Market Flow 리포트 누락 감지*",
            f"일시: {now}",
            "",
            *[f"• {_escape(d)} {names.get(t, t)}" for t, d in missed],
            "",
            "_위 회차는 발송 기록이 없습니다\\. GitHub Actions 실행 이력에서 "
            "취소·실패 여부를 확인하세요\\._",
        ]
        return self._send("\n".join(lines))

    def notify_error(self, error_msg: str, report_type: str = "morning") -> None:
        """파이프라인 오류 알림"""
        if not self.is_configured():
            return
        now = _now_text()
        msg = (
            f"🚨 *Market Flow 오류 알림*\n"
            f"일시: {now}\n"
            f"리포트: {_escape(report_type)}\n"
            f"오류: `{_escape(error_msg[:200])}`"
        )
        self._send(msg)

    # ── 내부 헬퍼 ────────────────────────────────────────────────────────────

    @staticmethod
    def _filter_significant(
        changes: list[dict], data_confidence: float
    ) -> list[dict]:
        """알림 가치 있는 변화만 추출"""
        result = []
        for c in changes:
            direction = c.get("direction", "유지")

            # 신규 등재 — 등급이 추천/주의/위험일 때만
            if direction == "신규":
                if c["curr_grade"] in ("추천", "주의", "위험"):
                    result.append(c)
                continue

            # 유지는 알림 불필요
            if direction == "유지":
                continue

            prev_ord = GRADE_ORDER.get(c.get("prev_grade", "보통"), 3)
            curr_ord = GRADE_ORDER.get(c["curr_grade"], 3)
            steps    = abs(curr_ord - prev_ord)

            # 위험 등급 진입은 무조건 알림
            if c["curr_grade"] == "위험":
                result.append(c)
                continue

            # 한 단계 변화는 신뢰도가 높고, 추천이 되거나 보통↔주의 경계를 넘을 때만
            line = GRADE_ORDER["보통"]
            if data_confidence >= 70 and (
                    c["curr_grade"] == "추천" or (prev_ord >= line) != (curr_ord >= line)):
                result.append(c)
                continue

            # 신뢰도 낮아도 2단계 이상 급변은 알림
            if steps >= 2:
                result.append(c)

        return result

    @staticmethod
    def _build_message(
        alerts: list[dict], data_confidence: float, report_type: str
    ) -> str:
        now   = _now_text()
        label = "📅 아침" if report_type == "morning" else "🌙 저녁"

        lines = [
            f"📊 *Market Flow {label} 등급 변화 알림*",
            f"일시: {now}  \\|  신뢰도: {data_confidence:.0f}점",
            "",
        ]

        for c in alerts:
            direction = c.get("direction", "")
            name      = _escape(c["name"])
            curr      = c["curr_grade"]
            delta     = _escape(f"{c.get('score_delta', 0):+.0f}점")

            if direction == "신규":
                lines.append(f"🆕 *{name}* 신규 등재: \\[{_escape(curr)}\\]")
            elif direction == "상승":
                prev = c.get("prev_grade", "?")
                lines.append(
                    f"📈 *{name}* 등급 상승: {_escape(prev)} → *{_escape(curr)}*"
                    f"  \\({delta}\\)"
                )
            elif direction == "하락":
                prev = c.get("prev_grade", "?")
                lines.append(
                    f"📉 *{name}* 등급 하락: {_escape(prev)} → *{_escape(curr)}*"
                    f"  \\({delta}\\)"
                )

        lines.append("")
        lines.append("_투자 판단 보조 등급입니다\\. 실제 투자 결정은 본인 책임입니다\\._")
        return "\n".join(lines)

    def _send(self, text: str) -> bool:
        """텔레그램 Bot API로 메시지 발송. 성공 시 True 반환."""
        url     = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = json.dumps({
            "chat_id":    self.chat_id,
            "text":       text,
            "parse_mode": "MarkdownV2",
        }).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    logger.info("텔레그램 알림 발송 성공")
                    return True
                logger.warning("텔레그램 응답 이상: %s", resp.status)
                return False
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            logger.error("텔레그램 HTTP 오류 %s: %s", e.code, body[:200])
            return False
        except Exception as exc:
            logger.error("텔레그램 발송 실패: %s", exc)
            return False


def _now_text() -> str:
    """알림에 적는 현재 시각 — 날짜의 '-'도 예약 문자라 이스케이프해서 준다."""
    return _escape(now_kst().strftime("%Y-%m-%d %H:%M"))


def _escape(text: str) -> str:
    """MarkdownV2 특수문자 이스케이프"""
    special = r"\_*[]()~`>#+-=|{}.!"
    for ch in special:
        text = text.replace(ch, f"\\{ch}")
    return text
