"""매도 복기: 판 종목이 그 뒤 어떻게 됐는지 보고 '잘 팔았나'를 평가한다.

- 매도할 때마다 기록(state.exits)을 남긴다.
- 금요일 마감 보고: 판 지 5일 이상 지났고 아직 복기 안 한 매도를 평가 (한 번만).
- 월말(그 달 마지막 평일) 마감 보고: 그 달에 판 것 전부를 지금 가격으로 다시 평가.
- /review: 최근 30일 매도를 지금 가격으로 평가 (언제든).

평가 기준 (매도가 대비 지금 가격, 수수료 무시):
  2% 넘게 더 빠짐 → ✅ 잘 팔았음 (피한 손실)
  2% 넘게 다시 오름 → 😓 아쉬움 (들고 있었으면 벌었을 금액)
  그 사이 → ➖ 비슷
"""
from __future__ import annotations

from datetime import date, datetime

import pandas as pd

from .fmt import arrow, b, esc, i

THRESHOLD = 0.02
WEEKLY_MIN_DAYS = 5
KEEP_DAYS = 120


def exit_kind(reason: str) -> str:
    r = reason or ""
    if "손절" in r:
        return "손절"
    if "과매수" in r or "익절" in r:
        return "익절"
    return "매도"


def is_month_end(d: date) -> bool:
    """그 달 마지막 평일 (공휴일은 무시)."""
    return d.weekday() < 5 and (pd.Timestamp(d) + pd.offsets.BDay(1)).month != d.month


def prune(exits: list[dict], today: date) -> list[dict]:
    return [e for e in exits if (today - date.fromisoformat(e["date"])).days <= KEEP_DAYS]


def judge(e: dict, now_price: float) -> tuple[str, float, float]:
    """(판정 아이콘+문구, 매도 후 등락률, 금액). 금액 > 0 이면 판 덕분에 피한 손실, < 0 이면 놓친 수익."""
    chg = now_price / e["sell"] - 1
    saved = (e["sell"] - now_price) * e["qty"]
    if chg <= -THRESHOLD:
        return "✅ 잘 팔았음", chg, saved
    if chg >= THRESHOLD:
        return "😓 아쉬움", chg, saved
    return "➖ 비슷", chg, saved


def review_lines(exits: list[dict], price_of, label, today: date) -> tuple[list[str], float, dict]:
    """평가 줄 목록, 합계 금액, 판정별 개수."""
    lines, total, counts = [], 0.0, {}
    for e in exits:
        try:
            px = float(price_of(e["symbol"]))
        except Exception:
            continue
        verdict, chg, saved = judge(e, px)
        total += saved
        counts[verdict] = counts.get(verdict, 0) + 1
        days = (today - date.fromisoformat(e["date"])).days
        d = date.fromisoformat(e["date"])
        money = (f"피한 손실 {saved:,.0f}원" if saved > 0 else f"놓친 수익 {-saved:,.0f}원") if abs(chg) >= THRESHOLD else \
            f"{-saved:+,.0f}원 차이"
        lines.append(f"{verdict} {esc(label(e['symbol']))} · {d.month}/{d.day} {e['kind']} ({days}일 전)\n"
                     f"  판 가격 {e['sell']:,.0f} → 지금 {px:,.0f} ({arrow(chg)} {chg:+.1%}) · {money}")
    return lines, total, counts


def section(title: str, exits: list[dict], price_of, label, today: date) -> str:
    lines, total, counts = review_lines(exits, price_of, label, today)
    if not lines:
        return ""
    good, bad = counts.get("✅ 잘 팔았음", 0), counts.get("😓 아쉬움", 0)
    summary = (f"{len(lines)}건 중 잘 팔았음 {good} · 아쉬움 {bad} · 비슷 {len(lines) - good - bad}. "
               + (f"판 덕분에 합계 {total:,.0f}원 아낌." if total > 0 else
                  f"들고 있었으면 합계 {-total:,.0f}원 더 벌었음." if total < 0 else "합계 차이 없음."))
    return "\n".join([f"🔍 {b(title)}", *lines, f"{i('정리')} {esc(summary)}"])


def weekly_due(exits: list[dict], today: date) -> list[dict]:
    return [e for e in exits if not e.get("weekly_done")
            and (today - date.fromisoformat(e["date"])).days >= WEEKLY_MIN_DAYS]


def month_exits(exits: list[dict], today: date) -> list[dict]:
    return [e for e in exits if date.fromisoformat(e["date"]).strftime("%Y-%m") == today.strftime("%Y-%m")]


def recent(exits: list[dict], today: date, days: int = 30) -> list[dict]:
    return [e for e in exits if (today - date.fromisoformat(e["date"])).days <= days]


def record(exits: list[dict], now: datetime, symbol: str, qty: int, buy: float, sell: float, reason: str) -> None:
    exits.append({"date": now.date().isoformat(), "symbol": symbol, "qty": int(qty), "buy": float(buy),
                  "sell": float(sell), "kind": exit_kind(reason), "reason": reason[:120]})
