"""전체 점검: 실제 거래내역 분석 + 지금 전략의 재검증. 조회만 하고 주문은 내지 않는다.

전략 재검증은 '과거에 우연히 잘 맞은 설정'을 고르지 않도록 네 가지로 본다.
- 전반 / 후반으로 나눈 성적 (한쪽에서만 좋으면 우연)
- 지금 후보와 겹치지 않는 다른 종목 20개 (고를 때 쓰지 않은 종목)
- 40종목에서 무작위로 뽑은 묶음 여러 개
- 실제 계좌 크기 (1주 단위, 시장가 증거금 1.3배)
지금 후보는 '오늘 기준 대형주'라 모든 수익률이 실제보다 좋게 나온다. 설정끼리의 비교로만 쓴다.
"""
from __future__ import annotations

import json
import pickle
import random
import re
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from .backtest import run_backtest
from .config import BotConfig, RiskConfig
from .strategy import make_strategy, with_flow

_NUM = r"([\d,]+)"
_ORDER = re.compile(
    r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d):\d\d.*?(🔵|🔴) (?:\[[^\]]+\] )?(?:매도|매수) 주문 (.+?)\s*$\n"
    r"((?:(?!^\d{4}-\d\d-\d\d ).*\n?)*)", re.M)


def _n(s: str) -> float:
    return float(s.replace(",", ""))


def parse_orders(text: str) -> list[dict]:
    """로그의 매수·매도 알림에서 주문을 뽑는다 (같은 주문이 여러 로그에 있으면 한 번만)."""
    out, seen = [], set()
    for day, hm, side, who, body in _ORDER.findall(text):
        m = re.search(r"(\w{6})\)?$", who)
        prices = re.search((r"매도 약 " if side == "🔵" else r"매수 약 ") + _NUM + r" × " + _NUM, body)
        if not m or not prices:
            continue
        order = (re.search(r"주문번호 (.+)", body) or [None, ""])[1].strip()
        key = (day, order or hm, m[1], side)
        if key in seen:
            continue
        seen.add(key)
        reason = re.search(r"^\d+주 · (.+)$", body, re.M) if side == "🔵" else re.search(r"^이유: (.+)$", body, re.M)
        out.append({"day": day, "time": hm, "side": "sell" if side == "🔵" else "buy", "symbol": m[1],
                    "name": who.split("(")[0], "price": _n(prices[1]), "qty": int(_n(prices[2])),
                    "reason": reason[1] if reason else ""})
    return sorted(out, key=lambda o: (o["day"], o["time"]))


def round_trips(orders: list[dict]) -> tuple[list[dict], dict]:
    """매수와 매도를 먼저 산 것부터 짝짓는다. (완료된 거래, 아직 보유 중인 매수)."""
    lots, done = defaultdict(list), []
    for o in orders:
        if o["side"] == "buy":
            lots[o["symbol"]].append(dict(o))
            continue
        left = o["qty"]
        while left > 0 and lots[o["symbol"]]:
            lot = lots[o["symbol"]][0]
            q = min(left, lot["qty"])
            done.append({"symbol": o["symbol"], "name": o["name"], "qty": q, "buy": lot["price"], "sell": o["price"],
                         "in": lot["day"], "out": o["day"], "reason": o["reason"]})
            left -= q
            lot["qty"] -= q
            if not lot["qty"]:
                lots[o["symbol"]].pop(0)
    return done, {s: v for s, v in lots.items() if v}


def history_report(log_dir: str = "logs", state_glob: str = "bot_state_api_*.json") -> str:
    files = sorted(Path(log_dir).glob("*.log*"))
    text = "\n".join(f.read_text(encoding="utf-8", errors="replace") for f in files)
    orders = parse_orders(text)
    done, open_lots = round_trips(orders)
    cfg = BotConfig()
    lines = ["===== 1. 실제 거래내역 ====="]
    days = sorted(set(re.findall(r"^(\d{4}-\d\d-\d\d) ", text, re.M)))
    if days:
        lines.append(f"로그 기간 {days[0]} ~ {days[-1]} · 주문 {len(orders)}건 (오래된 로그는 지워져 빠질 수 있음)")
    gross = cost_total = 0.0
    wins = 0
    for t in done:
        pnl = (t["sell"] - t["buy"]) * t["qty"]
        fee = t["buy"] * t["qty"] * cfg.commission + t["sell"] * t["qty"] * (cfg.commission + cfg.sell_tax)
        gross, cost_total, wins = gross + pnl, cost_total + fee, wins + (pnl > fee)
        held = (date.fromisoformat(t["out"]) - date.fromisoformat(t["in"])).days
        lines.append(f"{t['in'][5:]}→{t['out'][5:]} {t['name'][:7]} {t['qty']}주 {t['sell'] / t['buy'] - 1:+.1%} "
                     f"{pnl:+,.0f}원 ({held}일) {t['reason'][:46]}")
    if done:
        lines.append(f"완료 {len(done)}건 · 이익 {wins}건 · 손익 {gross:+,.0f}원 - 비용 약 {cost_total:,.0f}원 "
                     f"= {gross - cost_total:+,.0f}원")
    for lots in open_lots.values():
        for o in lots:
            lines.append(f"보유중 {o['day'][5:]} {o['name'][:7]} {o['price']:,.0f} × {o['qty']} · {o['reason'][:46]}")
    for f in sorted(Path(".").glob(state_glob)):
        st = json.loads(f.read_text())
        led = {s: h["qty"] for sl in (st.get("holdings") or {}).values() for s, h in sl.items()}
        logged = {s: sum(o["qty"] for o in v) for s, v in open_lots.items()}
        lines.append(f"장부 {led} · 누적 실현 {st.get('realized_total', 0):+,.0f}원 · 일시정지 {st.get('paused')}")
        if logged != led:
            lines.append(f"⚠️ 로그로 계산한 보유 {logged} 와 장부가 다름 (로그가 잘렸거나 장부 오류)")
    traded = set(re.findall(r"^(\d{4}-\d\d-\d\d) .*(?:오늘의 매매 완료|리밸런싱)", text, re.M))
    if days:
        missing = [d.strftime("%m/%d") for d in pd.bdate_range(days[0], days[-1]) if d.date().isoformat() not in traded]
        lines.append(f"매매 보고가 없는 평일: {', '.join(missing) or '없음'} (공휴일 포함)")
    late = [f"{d[5:]} {t}" for d, t in re.findall(
        r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d):.*오늘의 매매 완료", text, re.M) if t > "09:15"]
    if late:
        lines.append("늦게 매매한 날: " + ", ".join(sorted(set(late))))
    errs = defaultdict(int)
    for m in re.findall(r"⚠️ 오류: (.{0,40})", text):
        errs[re.sub(r"[\d,]+", "#", m)[:34]] += 1
    for k, v in sorted(errs.items(), key=lambda kv: -kv[1])[:6]:
        lines.append(f"오류 {v}회: {k}")
    return "\n".join(lines)


# ---------- 전략 재검증 ----------
def variants(params: dict) -> list[tuple[str, str, dict]]:
    """(이름, 전략, 파라미터). 지금 설정에서 한 가지씩만 바꾼다."""
    v = [("현재", "rsi", dict(params))]
    for name, change in [("손절끔", {"guard": 0}), ("손절10", {"guard": 0.10}), ("손절20", {"guard": 0.20}),
                         ("수급무시", {"flow": 0}), ("RSI25↓", {"oversold": 25}), ("RSI35↓", {"oversold": 35}),
                         ("매도60", {"overbought": 60}), ("매도80", {"overbought": 80}),
                         ("늦은매수X", {"entry_max": 45})]:
        v.append((name, "rsi", {**params, **change}))
    return v + [("추세sma", "sma", {}), ("돌파", "breakout", {}), ("월모멘텀", "dual_momentum", {"top_n": 5}),
                ("월모멘+필터", "dual_momentum", {"top_n": 5, "market_ma": 120})]


def _period(eq: pd.Series) -> tuple[float, float]:
    return float(eq.iloc[-1] / eq.iloc[0] - 1), float((eq / eq.cummax() - 1).min())


def evaluate(data: dict, name: str, params: dict, risk: RiskConfig, cash: float = 1e7) -> dict:
    res = run_backtest(data, make_strategy(name, **params), cash=cash, risk=risk, slippage=0.001)
    eq, mid = res.equity, len(res.equity) // 2
    return {"all": _period(eq), "h1": _period(eq.iloc[:mid + 1]), "h2": _period(eq.iloc[mid:]),
            "n": len([t for t in res.trades if t.exit_price is not None]), "eq": eq, "bench": res.benchmark}


def load(broker, symbols: list[str], days: int = 990, cache: str = ".cache/audit.pkl") -> dict:
    path = Path(cache)
    data = {}
    if path.exists() and datetime.fromtimestamp(path.stat().st_mtime).date() == date.today():
        data = pickle.loads(path.read_bytes())
    mkt = None
    for k, s in enumerate(symbols, 1):
        if s in data:
            continue
        if mkt is None:
            mkt = broker.daily_ohlcv("069500", days)["close"].rename("mkt")
        try:
            data[s] = with_flow(broker.daily_ohlcv(s, days), broker.investor_flow(s, days)).join(mkt, how="left")
        except Exception as e:
            print(f"({s} 데이터 없음: {e})")
        print(f"\r데이터 {k}/{len(symbols)}", end="", flush=True)
        time.sleep(0.2)  # 봇이 같이 돌고 있으므로 호출을 천천히
    print()
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(pickle.dumps(data))
    return {s: data[s] for s in symbols if s in data}


def strategy_report(broker, symbols: list[str], strategy: str, params: dict, max_position: float,
                    max_single: float, live_cash: float = 350_000) -> None:
    from .universe import kospi_top_symbols
    top, names = kospi_top_symbols(80)
    other = [s for s in top if s not in symbols][:20]
    data = load(broker, symbols + other)
    print("\n===== 2. 전략 재검증 =====")
    for s, df in data.items():
        jump = df["close"].pct_change().abs()
        if (jump > 0.31).any():
            print(f"⚠️ {names.get(s, s)}({s}) {jump.idxmax().date()} 하루 {jump.max():.0%}: 액면분할 등이 보정 안 된 데이터 → 제외")
    data = {s: df for s, df in data.items() if not (df["close"].pct_change().abs() > 0.31).any()}
    cur, oth = ({s: data[s] for s in group if s in data} for group in (symbols, other))
    risk = RiskConfig(max_position_pct=max_position, stop_loss_pct=0)
    live = RiskConfig(max_position_pct=max_position, stop_loss_pct=0, max_single_pct=max_single, order_margin=1.3)
    rng, pool = random.Random(7), sorted(data)
    subsets = [rng.sample(pool, min(20, len(pool))) for _ in range(5)]
    first = next(iter(cur.values())).index
    print(f"{first[0].date()} ~ {first[-1].date()} · 지금 후보 {len(cur)} · 다른 종목 {len(oth)}")
    print("수익률%/최대낙폭% (거래수) · 묶음=무작위 5묶음 중 '현재'보다 나은 수")
    print("설정 | 지금후보 | 전반 | 후반 | 다른종목 | 35만원 | 묶음")
    base_sub, f = None, lambda x: f"{x[0] * 100:.0f}/{x[1] * 100:.0f}"
    rows = variants(params) if strategy == "rsi" else [("현재", strategy, params), *variants({})]
    bench = {}
    for label, name, p in rows:
        a, o = evaluate(cur, name, p, risk), evaluate(oth, name, p, risk)
        lv = evaluate(cur, name, p, live, live_cash)
        subs = [evaluate({s: data[s] for s in ss}, name, p, risk)["all"][0] for ss in subsets]
        base_sub = base_sub or subs
        better = "-" if label == "현재" else f"{sum(x > y for x, y in zip(subs, base_sub))}/5"
        print(f"{label} | {f(a['all'])} ({a['n']}) | {f(a['h1'])} | {f(a['h2'])} | {f(o['all'])} | {f(lv['all'])} | {better}",
              flush=True)
        if label == "현재":
            bench = {"a": a, "o": o}
    for label, w in (("단순보유", 0.0), ("보유반+현재반", 0.5)):
        out = []
        for r in (bench["a"], bench["o"]):
            eq = w * r["eq"] / r["eq"].iloc[0] + (1 - w) * r["bench"] / r["bench"].iloc[0]
            mid = len(eq) // 2
            out.append((_period(eq), _period(eq.iloc[:mid + 1]), _period(eq.iloc[mid:])))
        (a, h1, h2), (o, _, _) = out
        print(f"{label} | {f(a)} | {f(h1)} | {f(h2)} | {f(o)} | - | -")
