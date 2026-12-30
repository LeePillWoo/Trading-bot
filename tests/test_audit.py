import json

from trading_bot import audit
from trading_bot.broker.paper import PaperBroker
from trading_bot.data import synthetic_ohlcv

LOG = """2026-11-05 09:08:39,556 INFO trading_bot.notify: [알림] [실전] 🔴 매수 주문 신한지주(055550)
매수 약 89,700 × 2 = 약 179,400원
이유: 11/3 RSI 28로 과매도
주문번호 765574
2026-11-05 09:09:00,000 INFO trading_bot.notify: [알림] [실전] ☀️ 오늘의 매매 완료 · 11/5(목)
2026-11-09 09:28:28,683 INFO trading_bot.notify: [알림] [실전] 🔵 매도 주문 신한지주(055550)
1주 · 매도 신호: 상황 판단 손절
매수 89,700 × 1 = 89,700원
매도 약 80,000 × 1 = 약 80,000원
🔻 -9,700원 (-10.81%)
주문번호 869335
2026-11-09 09:28:43,037 INFO trading_bot.notify: [알림] [실전] ☀️ 오늘의 매매 완료 · 11/9(월)
2026-11-09 09:30:00,000 INFO trading_bot.notify: [알림] [실전] ⚠️ 오류: 호출 유량 초과(429)
"""


def test_history_report(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/trading.log").write_text(LOG)
    (tmp_path / "logs/service.log").write_text(LOG)  # 같은 내용이 두 로그에 있어도 한 번만 센다
    (tmp_path / "bot_state_api_namuh_real.json").write_text(json.dumps(
        {"holdings": {"": {"055550": {"qty": 1, "price": 89700}}}, "realized_total": -9700}))
    orders = audit.parse_orders(LOG + LOG)
    assert [(o["side"], o["qty"], o["price"]) for o in orders] == [("buy", 2, 89700), ("sell", 1, 80000)]
    text = audit.history_report()
    assert "주문 2건" in text and "-9,700원" in text and "상황 판단 손절" in text
    assert "보유중 11-05 신한지주 89,700 × 1" in text and "장부가 다름" not in text
    assert "11/06" in text and "늦게 매매한 날: 11-09 09:28" in text


def test_strategy_report_runs_all_variants(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    codes = [f"{k:06d}" for k in range(8)]
    prices = {s: synthetic_ohlcv(260, seed=k) for k, s in enumerate([*codes, "069500"])}
    for df in prices.values():
        df["foreign"], df["institution"] = 1.0, -2.0
    monkeypatch.setattr("trading_bot.universe.kospi_top_symbols", lambda n: (codes, {}))
    monkeypatch.setattr(audit.time, "sleep", lambda s: None)
    audit.strategy_report(PaperBroker(prices=prices), codes[:4], "rsi", {"flow": 1, "guard": 0.15}, 0.2, 0.35)
    out = capsys.readouterr().out
    for label, *_ in audit.variants({}):
        assert f"\n{label} | " in out
    assert "단순보유 | " in out and "===== 끝" in out


def test_backtest_account_limits():
    from trading_bot.backtest import _account_limits
    from trading_bot.config import RiskConfig
    small = RiskConfig(max_single_pct=0.35, order_margin=1.3)
    assert _account_limits(0, 100_000, 350_000, 200_000, 100_000, small) == 1  # 몫보다 비싸도 1주
    assert _account_limits(0, 100_000, 350_000, 120_000, 100_000, small) == 0  # 증거금 13만원 부족
    assert _account_limits(0, 150_000, 350_000, 350_000, 150_000, small) == 0  # 총자산의 35% 초과
    assert _account_limits(5, 100, 1000, 500, 100, RiskConfig()) == 5  # 기본은 제한 없음
