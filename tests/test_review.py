from datetime import date, datetime

from tests.test_bot import FixedSignal, make_bot, prices
from trading_bot import review
from trading_bot.bot import KST
from trading_bot.fmt import strip_tags


def test_judge_and_month_end():
    e = {"symbol": "A", "qty": 10, "sell": 100.0}
    assert review.judge(e, 90)[0] == "✅ 잘 팔았음" and review.judge(e, 90)[2] == 100  # 10원 × 10주 아낌
    assert review.judge(e, 110)[0] == "😓 아쉬움" and review.judge(e, 110)[2] == -100
    assert review.judge(e, 101)[0] == "➖ 비슷"
    assert review.is_month_end(date(2026, 12, 31)) and review.is_month_end(date(2026, 10, 30))  # 10/31 토요일
    assert not review.is_month_end(date(2026, 12, 30))
    assert review.exit_kind("매도 신호: 상황 판단 손절: 큰손 이탈") == "손절"
    assert review.exit_kind("매도 신호: 과매수: 어제 RSI 74") == "익절"


def test_sell_is_recorded_and_reviewed_weekly_once(tmp_path):
    bot, broker = make_bot(tmp_path)
    bot.step(datetime(2026, 10, 19, 9, 10, tzinfo=KST))  # A, B 매수
    bot.strategy = FixedSignal(0)
    bot.state.rebalanced = False
    bot.step(datetime(2026, 10, 19, 9, 10, tzinfo=KST))  # 전부 매도 (100원)
    assert {e["symbol"] for e in bot.state.exits} == {"A", "B"}
    for e in bot.state.exits:
        e["date"] = "2026-10-19"  # 매도일 고정
    broker.prices["A"] = prices(90.0)  # 판 뒤 A 는 -10% → 잘 팔았음
    broker.prices["B"] = prices(110.0)  # B 는 +10% → 아쉬움
    friday = datetime(2026, 10, 23, 15, 40, tzinfo=KST)  # 4일 뒤: 아직 복기 대상 아님
    assert bot.review_text(friday, "weekly") == ""
    friday = datetime(2026, 10, 30, 15, 40, tzinfo=KST)
    text = strip_tags(bot.review_text(friday, "weekly"))
    assert "✅ 잘 팔았음 A" in text and "😓 아쉬움 B" in text
    assert "피한 손실 50,000원" in text and "놓친 수익 50,000원" in text
    assert "2건 중 잘 팔았음 1 · 아쉬움 1" in text
    assert bot.review_text(friday, "weekly") == ""  # 한 번만
    assert "10월 매도 결산" in strip_tags(bot.review_text(friday, "monthly"))  # 월말엔 다시 평가


def test_close_report_sends_review_on_friday(tmp_path):
    bot, broker = make_bot(tmp_path)
    sent = []
    bot.notifier.send = lambda text, html=False: sent.append(strip_tags(text))
    bot.state.exits = [{"date": "2026-10-19", "symbol": "A", "qty": 10, "buy": 100.0, "sell": 100.0,
                        "kind": "손절", "reason": "손절"}]
    bot.state.roll("2026-10-30")
    bot.state.start_equity = 1_000_000  # 오늘 장중에 봇이 돌았다는 표시 (마감 보고 조건)
    bot.step(datetime(2026, 10, 30, 15, 40, tzinfo=KST))  # 금요일 + 월말
    assert any("주간 매도 복기" in m for m in sent) and any("10월 매도 결산" in m for m in sent)
    bot.handle_command("/review")
    assert "최근 30일 매도 복기" in sent[-1] or "판 종목이 없습니다" in sent[-1]
