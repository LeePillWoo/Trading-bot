"""전체 점검(2026-12)에서 찾은 문제들의 재현 테스트."""
import json
from datetime import datetime

import pandas as pd
import pytest
import requests

from tests.test_bot import MONDAY_0910, FixedSignal, make_bot, prices
from tests.test_namuh import Resp, make
from trading_bot.bot import KST, BotState, TradingBot
from trading_bot.broker.base import OrderResult
from trading_bot.broker.paper import PaperBroker
from trading_bot.config import BotConfig, RiskConfig
from trading_bot.fmt import strip_tags


def quiet(bot):
    sent = []
    bot.notifier.send = lambda text, html=False: sent.append(strip_tags(text))
    return sent


# 1. 상태 파일: 저장 도중 앱이 죽어도 장부를 잃지 않는다
def test_state_survives_interrupted_save(tmp_path):
    path = tmp_path / "s.json"
    st = BotState(path)
    st.holdings = {"": {"A": {"qty": 1, "price": 100.0}}}
    st.save()
    st.save()
    path.write_text('{"date": "2026-')  # 쓰다 만 파일
    assert BotState(path).holdings == {"": {"A": {"qty": 1, "price": 100.0}}}


def test_corrupt_state_without_backup_refuses_to_start(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{broken")
    with pytest.raises(ValueError):  # 빈 장부로 조용히 시작하면 보유 종목을 잃어버린다
        BotState(path)


# 2. 주문 응답이 끊겼을 때 (체결됐는지 모름): 같은 주문을 또 내지 않는다
class LostReply(PaperBroker):
    executed = True

    def buy(self, symbol, qty, price=0):
        self.tries = getattr(self, "tries", 0) + 1
        if self.executed:
            super().buy(symbol, qty, price)
        return OrderResult(symbol, "buy", qty, price, ok=False, message="응답 없음", uncertain=True)

    def sell(self, symbol, qty, price=0):
        self.tries = getattr(self, "tries", 0) + 1
        if self.executed:
            super().sell(symbol, qty, price)
        return OrderResult(symbol, "sell", qty, price, ok=False, message="응답 없음", uncertain=True)


@pytest.mark.parametrize("executed", [True, False])
def test_lost_buy_reply_is_reconciled_with_cash(tmp_path, executed):
    broker = LostReply(cash=1_000_000, prices={"A": prices()}, commission=0, sell_tax=0)
    broker.executed = executed
    bot = TradingBot(broker, FixedSignal(1), BotConfig(symbols=["A"], risk=RiskConfig(max_position_pct=0.5)),
                     state_path=tmp_path / "s.json")
    bot.settle_wait = 0
    quiet(bot)
    bot.step(MONDAY_0910)
    assert ("A" in bot.ledger(bot.sleeves[0])) is executed
    assert broker.tries == 1


def test_lost_sell_reply_is_reconciled_with_cash(tmp_path):
    broker = LostReply(cash=0, prices={"A": prices()}, commission=0, sell_tax=0)
    from trading_bot.broker.base import Position
    broker.positions["A"] = Position("A", 100, 100.0, 100.0)
    bot = TradingBot(broker, FixedSignal(0), BotConfig(symbols=["A"]), state_path=tmp_path / "s.json")
    bot.settle_wait = 0
    bot.state.holdings = {"": {"A": {"qty": 100, "price": 90.0, "ref": 90.0}}}
    quiet(bot)
    bot.step(MONDAY_0910)
    assert bot.ledger(bot.sleeves[0]) == {} and bot.state.realized_total == 1000


def test_namuh_timeout_is_reported_as_uncertain(tmp_path):
    b = make(tmp_path)
    orig = b.session.post

    def post(url, **kw):
        if "/order/" in url:
            raise requests.ReadTimeout("timeout")
        return orig(url, **kw)

    b.session.post = post
    res = b.buy("005930", 1)
    assert not res.ok and res.uncertain


# 3. 매도 가능 수량 '조회 실패'를 '팔 수량 없음'으로 오해해 장부를 지우지 않는다
def test_failed_sellable_lookup_keeps_ledger(tmp_path):
    class B(PaperBroker):
        def sell(self, symbol, qty, price=0):
            return OrderResult(symbol, "sell", qty, price, ok=False, message="A 매도가능수량 조회 실패: 일시 오류")

    bot = TradingBot(B(cash=0, prices={"A": prices()}), FixedSignal(0), BotConfig(symbols=["A"]),
                     state_path=tmp_path / "s.json")
    bot.state.holdings = {"": {"A": {"qty": 1, "price": 100.0}}}
    quiet(bot)
    bot.step(MONDAY_0910)
    assert "A" in bot.ledger(bot.sleeves[0])


# 4. 시세/수급 조회가 일부 실패하면 그 종목을 빼고 끝내지 않고 다시 시도한다
def test_partial_data_failure_retries_before_trading(tmp_path):
    bot, broker = make_bot(tmp_path)
    quiet(bot)
    orig, state = broker.daily_ohlcv, {"fail": True}

    def flaky(symbol, days=120):
        if symbol == "B" and state["fail"]:
            raise RuntimeError("호출 유량 초과(429)")
        return orig(symbol, days)

    broker.daily_ohlcv = flaky
    bot.step(MONDAY_0910)
    assert not bot.state.rebalanced and broker.positions == {}
    state["fail"] = False
    bot.step(MONDAY_0910)
    assert bot.state.rebalanced and set(broker.positions) == {"A", "B"}


def test_partial_data_failure_eventually_trades_the_rest(tmp_path):
    bot, broker = make_bot(tmp_path)
    sent = quiet(bot)
    orig = broker.daily_ohlcv
    broker.daily_ohlcv = lambda s, days=120: (_ for _ in ()).throw(RuntimeError("x")) if s == "B" else orig(s, days)
    for _ in range(6):
        bot.step(MONDAY_0910)
    assert bot.state.rebalanced and set(broker.positions) == {"A"}
    assert any("판단 못 한 종목" in m for m in sent)


def test_flow_failure_does_not_rebuy_a_stock_cut_by_flow(tmp_path):
    """수급 조회가 실패하면 '큰손 이탈 손절'이 사라져 방금 손절한 종목을 되사는 문제."""
    from tests.test_new_strategies import _guard_df
    from trading_bot.strategy import make_strategy
    df = _guard_df([-0.03] * 6, [-0.03] * 6, flow=-1000.0)
    today = df.index[-1] + pd.offsets.BDay(1)
    df.loc[today] = df.iloc[-1]
    mkt = df[["open", "high", "low", "close", "volume"]].assign(close=df["mkt"])

    class B(PaperBroker):
        def investor_flow(self, symbol, days=120):
            raise RuntimeError("수급 조회 실패")

    broker = B(cash=1_000_000, prices={"A": df[["open", "high", "low", "close", "volume"]], "069500": mkt})
    bot = TradingBot(broker, make_strategy("rsi", guard=0.1, flow=1),
                     BotConfig(symbols=["A"], risk=RiskConfig(stop_loss_pct=0)), state_path=tmp_path / "s.json")
    quiet(bot)
    now = datetime(today.year, today.month, today.day, 9, 10, tzinfo=KST)
    for _ in range(6):
        bot.step(now)
    assert broker.positions == {}


# 5. 후보에서 빠진 보유 종목도 계속 판단해서 판다
def test_holding_outside_candidates_is_still_managed(tmp_path):
    from trading_bot.broker.base import Position
    broker = PaperBroker(cash=0, prices={"A": prices(), "OLD": prices()}, commission=0, sell_tax=0)
    broker.positions["OLD"] = Position("OLD", 10, 100.0, 100.0)
    bot = TradingBot(broker, FixedSignal(0), BotConfig(symbols=["A"]), state_path=tmp_path / "s.json")
    bot.state.holdings = {"": {"OLD": {"qty": 10, "price": 100.0}}}
    quiet(bot)
    bot.step(MONDAY_0910)
    assert "OLD" not in broker.positions


# 6. D+2 현금이 정확히 0원이면 0원으로 읽는다 (오늘 예수금으로 착각하지 않음)
def test_zero_d2_cash_is_zero(tmp_path):
    b = make(tmp_path)
    b._post = lambda *a, **k: {"Output_0": {"nxt2_dd_dca": "0", "dca": "500000", "nas_amt": "0"}, "Output_1": []}
    assert b.account().cash == 0


# 7. 새해 첫 거래일은 10시 개장: 09:05에 오늘 일봉이 없다고 바로 휴장 처리하지 않는다
def test_late_open_is_not_treated_as_holiday(tmp_path):
    bot, broker = make_bot(tmp_path)
    sent = quiet(bot)
    full = {s: df.copy() for s, df in broker.prices.items()}
    broker.prices = {s: df.iloc[:-1] for s, df in full.items()}  # 아직 오늘 봉 없음
    bot.step(MONDAY_0910)
    assert not bot.state.holiday and not bot.state.rebalanced and sent == []
    broker.prices = full
    bot.step(datetime(2026, 10, 19, 10, 5, tzinfo=KST))
    assert set(broker.positions) == {"A", "B"}


def test_real_holiday_is_decided_later(tmp_path):
    bot, broker = make_bot(tmp_path)
    quiet(bot)
    broker.prices = {s: df.iloc[:-1] for s, df in broker.prices.items()}
    bot.step(datetime(2026, 10, 19, 10, 35, tzinfo=KST))
    assert bot.state.holiday and broker.positions == {}


# 8. 실매매도 백테스트와 같은 기간의 수급을 봐야 같은 판단이 나온다
def test_live_flow_covers_the_same_window_as_prices(tmp_path):
    from trading_bot.strategy import make_strategy
    asked = {}

    class B(PaperBroker):
        def daily_ohlcv(self, symbol, days=120):
            asked["price"] = days
            return super().daily_ohlcv(symbol, days)

        def investor_flow(self, symbol, days=120):
            asked["flow"] = days
            idx = self.prices[symbol].index
            return pd.DataFrame({"foreign": 1.0, "institution": 1.0}, index=idx)

    broker = B(prices={"A": prices(), "069500": prices()})
    bot = TradingBot(broker, make_strategy("rsi", guard=0.15, flow=1), BotConfig(symbols=["A"]),
                     state_path=tmp_path / "s.json")
    bot.signals_for_today(bot.sleeves[0], pd.Timestamp("2026-10-19"))
    assert asked["flow"] >= asked["price"]
