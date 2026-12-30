"""실시간 자동매매 루프.

동작 방식 (백테스트와 동일한 규칙):
- 매 거래일 trade_time(기본 09:05)에 '전일까지 확정된 일봉'으로 신호를 계산하고 시장가로 주문한다.
- 장중에는 interval_sec 마다 보유 종목의 손절/익절과 하루 손실 한도를 점검한다.
- 손절/익절 후에는 신호가 한 번 0이 될 때까지 재진입하지 않는다.
- 설정한 symbols 외의 보유 종목은 건드리지 않는다.

슬리브(sleeve): 계좌를 비중별로 나눠 전략을 여러 개 돌릴 수 있다 (예: 장기 70% / 적극 30%).
- 슬리브마다 자기가 산 수량을 장부(state.holdings)에 따로 기록하고, 팔 때도 자기 몫만 판다.
- 슬리브 자금 = 총자산 × 비중, 그중 이미 보유한 평가액을 뺀 만큼만 새로 산다.

안전장치:
- 일시정지(/stop 또는 하루 손실 한도 도달) 중에는 어떤 주문도 내지 않는다. /start 로 해제.
- 오늘 일봉이 없으면 휴장일로 보고 매매하지 않는다.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, replace
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from .broker.base import Account, Broker
from . import review
from .commentary import close_comment, morning_comment
from .config import BotConfig
from .fmt import arrow, b, esc, i, kdate, pct, signed_won, won
from .notify import Notifier
from .risk import exit_reason, position_size
from .strategy import Strategy, with_flow

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
MARKET_OPEN = dtime(9, 0)
MARKET_CLOSE = dtime(15, 30)
CLOSE_REPORT_TIME = dtime(15, 35)
ERROR_NOTIFY_INTERVAL = 1800  # 같은 오류는 30분에 한 번만 알림
HEARTBEAT_SEC = 3600  # 1시간마다 로그에 작동 기록
HISTORY_DAYS = 500  # 신호 계산에 쓰는 일봉·수급 기간. 둘이 같아야 백테스트와 같은 판단이 나온다
DATA_RETRIES = 4  # 시세·수급 조회가 일부 실패하면 점검 주기마다 이 횟수까지 다시 시도한 뒤 나머지만 매매
# 오늘 일봉이 없을 때 휴장으로 단정하는 시각. 새해 첫 거래일·수능일은 10시에 개장한다
HOLIDAY_DECIDE = dtime(10, 30)
HALT_RETRIES = 8  # 서킷브레이커 등 거래 중단으로 주문이 거부되면 점검 주기마다 최대 이 횟수까지 다시 시도
_HALT = re.compile(r"CB|서킷|브레이커|거래\s*중단|거래\s*정지|매매\s*정지")


class NotReady(Exception):
    """아직 매매 판단을 할 수 없음 (개장 전이거나 데이터 조회 실패) → 다음 점검 때 다시."""


def is_halt(message: str) -> bool:
    """증권사 주문 거부 사유가 시장 전체/종목 거래 중단(서킷브레이커 등)인지."""
    return bool(_HALT.search(message or ""))

COMMANDS = [("/status", "간단 상태"), ("/report", "자세한 계좌 보고서"),
            ("/stop", "비상정지 (모든 주문 중단)"), ("/start", "매매 재개"),
            ("/rebalance", "오늘 매매 다시 실행 (장중)"), ("/review", "최근 30일 매도 복기 (잘 팔았나)"),
            ("/export", "기기 이사용 상태 내보내기"), ("/help", "명령 목록")]


def help_html(extra: list[tuple[str, str]] = ()) -> str:
    return f"📖 {b('명령어')}\n" + "\n".join(f"{c} — {esc(d)}" for c, d in [*COMMANDS, *extra])


def is_market_open(now: datetime) -> bool:
    """평일 정규장 시간 여부 (공휴일은 일봉 데이터로 별도 판단)."""
    return now.weekday() < 5 and MARKET_OPEN <= now.time() < MARKET_CLOSE


@dataclass
class Sleeve:
    strategy: Strategy
    symbols: list[str]
    weight: float = 1.0
    name: str = ""  # 여러 개일 때 "장기"/"적극" 등. 하나면 빈 문자열
    universe_top: int = 0  # >0 이면 리밸런싱마다 후보를 코스피 시총 상위 N 으로 자동 갱신

    def key(self, symbol: str) -> str:
        """재진입 금지(blocked) 기록용 키."""
        return f"{self.name}:{symbol}" if self.name else symbol

    @property
    def tag(self) -> str:
        return f"[{self.name}] " if self.name else ""


def keep_awake() -> None:
    """윈도우: 봇이 실행되는 동안 컴퓨터가 절전 모드로 들어가지 않게 한다 (화면은 꺼져도 됨)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        log.info("윈도우 절전 방지 설정")
    except Exception:
        log.warning("윈도우 절전 방지 설정 실패", exc_info=True)


class BotState:
    """재시작해도 유지되어야 하는 상태."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        data = self._load()
        self.date: str = data.get("date", "")
        self.orders: int = data.get("orders", 0)
        self.rebalanced: bool = data.get("rebalanced", False)
        self.close_reported: bool = data.get("close_reported", False)
        self.holiday: bool = data.get("holiday", False)
        self.start_equity: float = data.get("start_equity", 0.0)
        # 봇이 사고판 것만의 손익 (입출금·직접 매매 제외). 실현 손익은 매도 시점 현재가 기준 추정치
        self.realized_today: float = data.get("realized_today", 0.0)
        self.realized_total: float = data.get("realized_total", 0.0)
        self.refs_date: str = data.get("refs_date", "")  # 장부의 오늘 기준가(ref)를 맞춘 날짜
        # 듀얼 모멘텀: 슬리브별 마지막 리밸런싱 달 (YYYY-MM)
        months = data.get("portfolio_month", {})
        self.portfolio_month: dict[str, str] = months if isinstance(months, dict) else {"": months}
        # 슬리브별 보유 장부: {슬리브: {종목: {"qty": 수량, "price": 매수가}}}
        # None = 장부가 없던 이전 버전의 상태 파일 → init_ledger 에서 기존 보유분을 넘겨받음.
        # 새로 시작하는 계좌는 빈 장부로 시작해서, 원래 들고 있던 종목은 절대 건드리지 않는다.
        if "holdings" in data:
            self.holdings: dict[str, dict[str, dict]] | None = data["holdings"] or {}
        else:
            self.holdings = None if data else {}
        # 슬리브별 마지막으로 자동 선정한 후보 종목
        self.universe: dict[str, list[str]] = data.get("universe", {})
        self.blocked: set[str] = set(data.get("blocked", []))
        # 일시정지는 날짜가 바뀌어도 유지 (사람이 /start 로 풀어야 함)
        self.paused: bool = data.get("paused", False)
        self.pause_reason: str = data.get("pause_reason", "")
        # 단타 슬리브 상태 (scalp.ScalpManager 가 관리, 다른 장부와 분리)
        self.scalp: dict = data.get("scalp", {})
        # 오늘 체결 접수된 매매 (보고용): {"side","symbol","qty","buy","sell","pnl","reason"}
        self.trades_today: list[dict] = data.get("trades_today", [])
        self.halt_tries: int = data.get("halt_tries", 0)  # 오늘 거래 중단으로 매매를 다시 시도한 횟수
        # 상황 판단 손절한 종목 → 날짜. RSI 가 회복했다가 새로 과매도가 될 때까지 다시 사지 않는다
        self.cuts: dict[str, str] = data.get("cuts") or {
            e["symbol"]: e["date"] for e in data.get("exits", []) if e.get("kind") == "손절"}
        self.data_tries: int = data.get("data_tries", 0)  # 오늘 데이터 조회 실패로 다시 시도한 횟수
        # 매도 기록 (복기용, review.py): 판 뒤 가격이 어떻게 됐는지 금요일·월말에 평가
        self.exits: list[dict] = data.get("exits", [])

    @property
    def backup(self) -> Path:
        return self.path.with_name(self.path.name + ".bak")

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text())
        except ValueError:
            # 장부를 잃으면 산 종목을 영영 팔지 못한다 → 직전 저장본으로 복구, 그것도 없으면 시작하지 않는다
            if self.backup.exists():
                log.error("상태 파일이 손상돼 직전 저장본으로 복구합니다: %s", self.backup)
                return json.loads(self.backup.read_text())
            raise ValueError(f"상태 파일이 손상됐습니다: {self.path}") from None

    def roll(self, today: str) -> None:
        if self.date != today:
            self.date, self.orders = today, 0
            self.rebalanced = self.close_reported = self.holiday = False
            self.start_equity = 0.0
            self.realized_today = 0.0
            self.trades_today = []
            self.halt_tries = self.data_tries = 0
            self.save()

    def save(self) -> None:
        text = json.dumps({
            "date": self.date, "orders": self.orders, "rebalanced": self.rebalanced,
            "close_reported": self.close_reported, "holiday": self.holiday,
            "start_equity": self.start_equity, "blocked": sorted(self.blocked),
            "realized_today": self.realized_today, "realized_total": self.realized_total,
            "refs_date": self.refs_date,
            "paused": self.paused, "pause_reason": self.pause_reason,
            "portfolio_month": self.portfolio_month, "holdings": self.holdings,
            "universe": self.universe, "scalp": self.scalp, "trades_today": self.trades_today,
            "halt_tries": self.halt_tries, "exits": self.exits,
            "data_tries": self.data_tries, "cuts": self.cuts,
        }, ensure_ascii=False, indent=2)
        # 임시 파일에 다 쓴 뒤 바꿔치기: 저장 도중 앱이 죽어도(안드로이드) 파일이 반쪽이 되지 않는다
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if self.path.exists():
            shutil.copyfile(self.path, self.backup)
        os.replace(tmp, self.path)


def flow_note(df: pd.DataFrame, days: int = 5) -> str:
    """최근 days 일 외국인/기관 순매수 요약."""
    recent = df.tail(days)
    if recent.empty or "foreign" not in recent or recent["foreign"].isna().all():
        return "수급 데이터 없음"
    f, i = recent["foreign"].sum(), recent["institution"].sum()
    return f"외국인 {f:+,.0f}주 · 기관 {i:+,.0f}주"


class TradingBot:
    def __init__(self, broker: Broker, strategy: Strategy | list[Sleeve], config: BotConfig,
                 state_path: str | Path = "bot_state.json", trade_time: dtime = dtime(9, 5),
                 notifier: Notifier | None = None, label: str = "", universe_loader=None,
                 watcher=None, tick_sec: int = 60, scalp_cfg=None):
        self.broker = broker
        # 장중 시세 기록 + 급등 알림 (ticks.TickWatcher). None 이면 끔
        self.watcher = watcher
        self.tick_sec = tick_sec
        self.scalp = None  # 승인형 단타 (scalp.ScalpManager). watcher 가 있어야 동작
        self.sleeves = strategy if isinstance(strategy, list) else [Sleeve(strategy, list(config.symbols))]
        if universe_loader is None:
            from .universe import kospi_top_symbols as universe_loader
        self.universe_loader = universe_loader
        self.names: dict[str, str] = {}
        self.cfg = config
        self.state = BotState(state_path)
        for sl in self.sleeves:  # 재시작 시 마지막 자동 선정 후보 복원
            if sl.universe_top and self.state.universe.get(sl.name):
                sl.symbols = list(self.state.universe[sl.name])
        self.trade_time = trade_time
        self.notifier = notifier or Notifier()
        self.label = label
        self._last_errors: dict[str, float] = {}
        self._prev_closes: dict[str, tuple] = {}  # 종목 -> (날짜, 전일 종가) 하루 캐시
        self.flow_notes: dict[str, str] = {}
        self.reasons: dict[str, str] = {}  # 오늘 판단에서 종목별 매수/매도 이유 (보고용)
        self.priority: dict[str, float] = {}  # 오늘 매수 우선순위 (작을수록 먼저)
        self.halted = ""  # 이번 매매 중 거래 중단(서킷브레이커 등)으로 거부된 사유
        self.failed: list[str] = []  # 이번 매매에서 데이터 조회 실패로 판단 못 한 종목
        self.cut_now: set[str] = set()  # 오늘 상황 판단 손절로 팔 종목
        self.no_entry: set[str] = set()  # 보유 신호지만 새로 사기엔 늦은 종목 (strategy.entry_ok)
        self.settle_wait = 5  # 주문 응답이 끊겼을 때 현금 변화를 확인하기 전 기다리는 시간(초)
        self.unaffordable: list[str] = []  # 이번 매매에서 현금이 모자라 못 산 종목 (보고용)
        if scalp_cfg and scalp_cfg.budget_pct > 0:
            from .scalp import ScalpManager
            self.scalp = ScalpManager(self, scalp_cfg)

    def help(self) -> str:
        from .scalp import SCALP_COMMANDS
        return help_html(SCALP_COMMANDS if self.scalp else ())

    @property
    def strategy(self) -> Strategy:
        return self.sleeves[0].strategy

    @strategy.setter
    def strategy(self, value: Strategy) -> None:
        self.sleeves[0].strategy = value

    def notify(self, text: str, html: bool = False) -> None:
        """텔레그램 전송. html=False 인 일반 문자열은 통째로 이스케이프해서 안전하게 보낸다."""
        body = text if html else esc(text)
        if self.label:
            body = f"{b(f'[{self.label}]')} {body}"
        self.notifier.send(body, html=True)

    def notify_error(self, text: str) -> None:
        key = text[:120]
        now = time.monotonic()
        if now - self._last_errors.get(key, -ERROR_NOTIFY_INTERVAL) >= ERROR_NOTIFY_INTERVAL:
            self._last_errors[key] = now
            self.notify(f"⚠️ 오류: {text}")

    # ---------- 일시정지 ----------
    def pause(self, reason: str) -> None:
        if not self.state.paused:
            self.state.paused, self.state.pause_reason = True, reason
            self.state.save()
            self.notify(f"⛔ {b('매매 일시정지')}\n{esc(reason)}\n\n/start 로 재개할 수 있습니다.", html=True)

    def resume(self) -> None:
        self.state.paused, self.state.pause_reason = False, ""
        self.state.save()
        self.notify(f"▶️ {b('매매를 재개합니다.')}", html=True)

    # ---------- 장부 ----------
    def ledger(self, sleeve: Sleeve) -> dict[str, dict]:
        if self.state.holdings is None:
            self.state.holdings = {}
        return self.state.holdings.setdefault(sleeve.name, {})

    def init_ledger(self, acc: Account) -> None:
        """장부 준비.
        - 장부가 없던 이전 버전에서 넘어올 때: 전략이 하나면 그 종목의 기존 보유분을 장부로 가져온다.
        - 운용 방식을 바꿔 장부 이름이 달라졌으면(전략 하나 ↔ 장기/적극) 그 종목을 가진 슬리브로 옮긴다
          (겹치면 적극 쪽 우선).
        """
        if self.state.holdings is not None:
            names = {sl.name for sl in self.sleeves}
            for old in [k for k in self.state.holdings if k not in names]:
                for sym, h in self.state.holdings.pop(old).items():
                    target = next((sl for sl in reversed(self.sleeves) if sym in sl.symbols), None)
                    if target is None:
                        log.warning("%s: 운용 방식 변경 후 담당 전략이 없어 장부에서 제외 (계좌에는 그대로)", sym)
                        continue
                    cur = self.ledger(target).get(sym)
                    if cur:
                        cur["qty"] += h["qty"]
                    else:
                        self.ledger(target)[sym] = dict(h)
                self.state.save()
            return
        self.state.holdings = {}
        if len(self.sleeves) == 1:
            sl = self.sleeves[0]
            for sym in sl.symbols:
                if pos := acc.positions.get(sym):
                    self.ledger(sl)[sym] = {"qty": pos.qty, "price": pos.avg_price}
        self.state.save()

    def budget(self, sleeve: Sleeve, acc: Account) -> tuple[float, float]:
        """(슬리브 자금, 슬리브가 새로 쓸 수 있는 현금)."""
        equity = self.bot_equity(acc) * sleeve.weight
        held = sum(h["qty"] * (acc.positions[s].current_price if s in acc.positions else h["price"])
                   for s, h in self.ledger(sleeve).items())
        return equity, max(0.0, min(equity - held, acc.cash))

    # ---------- 봇 손익 ----------
    def bot_equity(self, acc: Account) -> float:
        """봇 운용 자산 = 주문 가능 현금(D+2) + 봇 장부 보유 평가액 (+ 단타 보유분).

        증권사 잔고(보유 목록·순자산)는 결제(2영업일) 기준이라 오늘 사고판 종목이 빠지거나 남아 있다.
        현금(D+2 예수금)은 주문 즉시 반영되므로, 현금 + 봇이 직접 기록한 장부로 계산해야 정확하다.
        사용자가 직접 들고 있는 종목은 봇 자금이 아니므로 넣지 않는다.
        """
        value = 0.0
        for sl in self.sleeves:
            for sym, h in self.ledger(sl).items():
                try:
                    value += h["qty"] * self._price(sym, acc)
                except Exception:
                    value += h["qty"] * h["price"]
        if self.scalp:
            for sym, sp in self.state.scalp.get("positions", {}).items():
                try:
                    value += sp["qty"] * self._price(sym, acc)
                except Exception:
                    value += sp["qty"] * sp["price"]
        return acc.cash + value

    def _price(self, symbol: str, acc: Account) -> float:
        pos = acc.positions.get(symbol)
        return pos.current_price if pos else self.broker.current_price(symbol)

    def market_change(self, upto_today: bool) -> float | None:
        """시장(코스피200 추종) 등락률. upto_today=False 면 어제 종가 기준(전전일 대비), True 면 오늘(현재) 기준."""
        from .market import BENCHMARK
        try:
            df = self.broker.daily_ohlcv(BENCHMARK[0], 6)
        except Exception as e:
            log.warning("시장 지수 조회 실패: %s", e)
            return None
        today = datetime.now(KST).date()
        c = df["close"][df.index.date <= today] if upto_today else df["close"][df.index.date < today]
        return float(c.iloc[-1] / c.iloc[-2] - 1) if len(c) >= 2 else None

    def _strategy_frame(self, sym: str, strategy, upto_today: bool, mkt=None) -> pd.DataFrame | None:
        """전략 입력 데이터 (일봉 + 시장 지수 + 수급). 조회 실패 시 None."""
        today = datetime.now(KST).date()
        try:
            df = self.broker.daily_ohlcv(sym, days=HISTORY_DAYS)
        except Exception as e:
            log.warning("%s 일봉 조회 실패: %s", sym, e)
            return None
        df = df[df.index.date <= today] if upto_today else df[df.index.date < today]
        if mkt is not None:
            df = df.join(mkt, how="left")
        if getattr(strategy, "needs_flow", False):
            try:
                df = with_flow(df, self.broker.investor_flow(sym, days=HISTORY_DAYS))
            except Exception as e:
                log.warning("%s 수급 조회 실패: %s", sym, e)
                return None
        return df

    def review_text(self, now: datetime, mode: str) -> str:
        """매도 복기. mode: weekly(금요일, 판 지 5일 이상·미복기분만, 복기 표시) / monthly(이번 달 전부) / recent(/review)."""
        today = now.date()
        self.state.exits = review.prune(self.state.exits, today)
        if mode == "weekly":
            items, title = review.weekly_due(self.state.exits, today), "주간 매도 복기 (판 지 일주일쯤 지난 매도)"
        elif mode == "monthly":
            items, title = review.month_exits(self.state.exits, today), f"{today.month}월 매도 결산"
        else:
            items, title = review.recent(self.state.exits, today), "최근 30일 매도 복기"
        acc = self.broker.account()
        text = review.section(title, items, lambda sym: self._price(sym, acc), self.label_of, today)
        if mode == "weekly":
            for e in items:
                e["weekly_done"] = True
        self.state.save()
        return text

    def morning_comment(self) -> str:
        n_hold = sum(len(self.ledger(sl)) for sl in self.sleeves)
        return morning_comment(self.state.trades_today, self.unaffordable, n_hold, self.label_of,
                               self.market_change(upto_today=False), self.strategy.name, bool(self.halted))

    def close_comment(self, acc: Account) -> str:
        """마감 보고·/report 총평: 오늘 손익 vs 시장, 종목별 등락, 내일 아침 예정 행동."""
        today, realized, _ = self.bot_pnl(acc)
        base = self.state.start_equity or self.bot_equity(acc)
        mkt = None
        if any(getattr(sl.strategy, "guard", 0) for sl in self.sleeves):
            from .market import BENCHMARK
            try:
                mkt = self.broker.daily_ohlcv(BENCHMARK[0], days=HISTORY_DAYS)["close"].rename("mkt")
            except Exception:
                pass
        holdings = []
        for sl in self.sleeves:
            for sym in self.ledger(sl):
                try:
                    cur, prev = self._price(sym, acc), self.prev_close(sym)
                    chg = cur / prev - 1 if prev else None
                except Exception:
                    chg = None
                out = {}
                df = self._strategy_frame(sym, sl.strategy, upto_today=True, mkt=mkt)
                if df is not None and len(df) >= sl.strategy.warmup:
                    try:
                        out = sl.strategy.outlook(df, self._held(sl, sym, df))
                    except Exception:
                        log.exception("%s 전망 계산 실패", sym)
                holdings.append((self.label_of(sym), chg, out))
        slot = self.bot_equity(acc) * (self.strategy.weight if getattr(self.strategy, "portfolio", False)
                                        else self.cfg.risk.max_position_pct)
        return close_comment(today, base, self.market_change(upto_today=True), holdings, acc.cash, slot, realized,
                             live=is_market_open(datetime.now(KST)))

    def prev_close(self, symbol: str) -> float | None:
        """전일 종가 (보고의 '전일 대비' 용). 일봉 마지막 행이 오늘이면 그 앞 행. 조회 실패 시 None."""
        today = datetime.now(KST).date()
        cached = self._prev_closes.get(symbol)
        if cached and cached[0] == today:
            return cached[1]
        try:
            df = self.broker.daily_ohlcv(symbol, 3)
            closes = df.loc[df.index.date < today, "close"] if len(df) else df
            prev = float(closes.iloc[-1]) if len(closes) else None
        except Exception as e:
            log.warning("%s 전일 종가 조회 실패: %s", symbol, e)
            return None
        self._prev_closes[symbol] = (today, prev)
        return prev

    def bot_pnl(self, acc: Account) -> tuple[float, float, float]:
        """(오늘 봇 손익, 오늘 실현, 보유 평가손익(매수가 대비)). 입출금·직접 매매는 포함되지 않는다."""
        today_unrealized = held_unrealized = 0.0
        for sl in self.sleeves:
            for sym, h in self.ledger(sl).items():
                try:
                    cur = self._price(sym, acc)
                except Exception:
                    continue
                today_unrealized += h["qty"] * (cur - h.get("ref", h["price"]))
                held_unrealized += h["qty"] * (cur - h["price"])
        return self.state.realized_today + today_unrealized, self.state.realized_today, held_unrealized

    # ---------- 보고 서식 (HTML) ----------
    def account_section(self, acc: Account) -> str:
        total = self.bot_equity(acc)
        return (f"💰 {b('계좌')} {i('(봇 운용분)')}\n총자산 {b(won(total))} · 현금 {won(acc.cash)}"
                f" · 주식 {won(total - acc.cash)}")

    def pnl_section(self, acc: Account) -> str:
        today, realized, held = self.bot_pnl(acc)
        base = self.state.start_equity or self.bot_equity(acc)
        p = f" ({pct(today / base)})" if base else ""
        return (f"📈 {b('봇 손익')} {i('(입출금·직접 매매 제외)')}\n"
                f"오늘 {arrow(today)} {b(f'{today:+,.0f}원')}{p} · 실현 {realized:+,.0f}원\n"
                f"보유 평가 {signed_won(held)} · 누적 실현 {self.state.realized_total:+,.0f}원")

    def _holdings(self, sleeve: Sleeve, acc: Account) -> list[tuple[str, dict, float]]:
        out = []
        for sym, h in self.ledger(sleeve).items():
            try:
                cur = self._price(sym, acc)
            except Exception:
                cur = h["price"]
            out.append((sym, h, cur))
        return out

    def holding_lines(self, sleeve: Sleeve, acc: Account) -> list[str]:
        """종목당 3줄: 손익 요약 / 매수 단가 × 수량 = 매수금액 / 현재 단가 × 수량 = 평가금액."""
        lines = []
        for sym, h, cur in self._holdings(sleeve, acc):
            qty = h["qty"]
            cost, value = h["price"] * qty, cur * qty
            diff = value - cost
            r = diff / cost if cost else 0.0
            prev = self.prev_close(sym)
            day = ""
            if prev:
                d = (cur - prev) * qty
                day = f"\n  전일 대비 {arrow(d)} {d:+,.0f}원 ({pct(cur / prev - 1)})"
            lines.append(f"{b(self.label_of(sym))} {qty}주 {arrow(diff)} {b(f'{diff:+,.0f}원')} ({pct(r)})\n"
                         f"  매수 {h['price']:,.0f} × {qty} = {won(cost)}\n"
                         f"  현재 {cur:,.0f} × {qty} = {won(value)}{day}")
        return lines

    def _totals(self, sleeve: Sleeve, acc: Account) -> tuple[float, float]:
        """(매수금액 합계, 평가금액 합계)."""
        rows = self._holdings(sleeve, acc)
        return sum(h["price"] * h["qty"] for _, h, _ in rows), sum(cur * h["qty"] for _, h, cur in rows)

    @staticmethod
    def _total_line(cost: float, value: float) -> str:
        diff = value - cost
        return (f"{i('합계')} 매수 {won(cost)} → 평가 {won(value)} · "
                f"{arrow(diff)} {b(f'{diff:+,.0f}원')} ({pct(diff / cost if cost else 0.0)})")

    def holdings_section(self, acc: Account) -> str:
        """봇이 산 종목 (장부 기준). 산 지 2영업일 전엔 계좌 잔고 목록에 안 보일 수 있어 장부로 보여준다."""
        if len(self.sleeves) == 1:
            sl = self.sleeves[0]
            lines = self.holding_lines(sl, acc)
            if lines:
                lines.append(self._total_line(*self._totals(sl, acc)))
            text = f"📦 {b('봇 보유 종목')}\n" + ("\n".join(lines) if lines else "없음")
        else:
            parts = [f"📦 {b('전략별 현황')}"]
            for sl in self.sleeves:
                equity, _ = self.budget(sl, acc)
                cost, value = self._totals(sl, acc)
                parts.append(f"{b(f'[{sl.name}]')} {esc(sl.strategy.name)} {sl.weight:.0%} · "
                             f"투자 {won(value)} / 한도 {won(equity)}")
                lines = self.holding_lines(sl, acc)
                if lines:
                    lines.append(self._total_line(cost, value))
                parts.append("\n".join(lines) if lines else "보유 없음")
            text = "\n".join(parts)
        managed = {sym for sl in self.sleeves for sym in self.ledger(sl)}
        others = [p for p in acc.positions.values() if p.symbol not in managed]
        if others:
            text += ("\n\nℹ️ " + i("봇 관리 외 보유 (직접 매매분·결제 전 표시):") + " "
                     + ", ".join(f"{esc(self.label_of(p.symbol))} {p.qty}주" for p in others))
        return text

    def trades_section(self) -> str:
        """오늘 매매 내역: 매도는 종목별 실현 손익(매수가 대비, 세금·수수료 전), 매수는 금액."""
        trades = self.state.trades_today
        if not trades:
            return ""
        lines = [f"🧾 {b('오늘 매매')}"]
        total = cost_sum = proceeds_sum = 0.0
        for t in trades:
            name, qty = esc(self.label_of(t["symbol"])), t["qty"]
            if t["side"] == "sell":
                cost, pnl = t["buy"] * qty, (t["sell"] - t["buy"]) * qty
                total, cost_sum, proceeds_sum = total + pnl, cost_sum + cost, proceeds_sum + t["sell"] * qty
                lines.append(f"🔵 매도 {name} {qty}주 {arrow(pnl)} {b(f'{pnl:+,.0f}원')} ({pct(pnl / cost if cost else 0.0)})\n"
                             f"  {t['buy']:,.0f} → 약 {t['sell']:,.0f}")
            else:
                lines.append(f"🔴 매수 {name} {t['buy']:,.0f} × {qty} = {won(t['buy'] * qty)}")
            if t.get("reason"):
                lines.append(f"  {i(t['reason'])}")
        if cost_sum:
            fee = cost_sum * self.cfg.commission + proceeds_sum * (self.cfg.commission + self.cfg.sell_tax)
            lines.append(f"{i('매도 합계')} {arrow(total)} {b(f'{total:+,.0f}원')} ({pct(total / cost_sum)})"
                         f" {i('· 세금·수수료 약')} {fee:,.0f}원 별도")
        return "\n".join(lines)

    def account_report(self, acc: Account) -> str:
        parts = [self.account_section(acc), self.pnl_section(acc), self.trades_section(), self.holdings_section(acc)]
        return "\n\n".join(p for p in parts if p)

    # ---------- 주문 헬퍼 ----------
    def _can_order(self) -> bool:
        if self.state.paused:
            return False
        if self.state.orders >= self.cfg.risk.max_orders_per_day:
            self.pause(f"하루 최대 주문 횟수({self.cfg.risk.max_orders_per_day}회) 도달")
            return False
        return True

    def _cash(self) -> float | None:
        try:
            return self.broker.account().cash
        except Exception:
            return None

    def _send(self, side: str, symbol: str, qty: int, price: float):
        """주문을 낸다. 응답이 끊겨 체결 여부를 모르면 현금(D+2)이 움직였는지로 확인한다."""
        before = self._cash()
        res = getattr(self.broker, side)(symbol, qty)
        if res.ok or not res.uncertain:
            return res
        log.warning("%s %s 주문 응답 없음 → 현금 변화로 확인", symbol, side)
        time.sleep(self.settle_wait)
        after = self._cash()
        name = f"{self.label_of(symbol)} {'매수' if side == 'buy' else '매도'} {qty}주"
        if before is None or after is None:
            self.notify(f"⚠️ {name}: 주문 응답이 끊겼고 계좌도 조회되지 않습니다. 나무 앱에서 체결됐는지 꼭 확인해 주세요. "
                        f"봇 장부에는 반영하지 않았습니다.")
            return res
        moved = before - after if side == "buy" else after - before
        if moved >= qty * price * 0.5:
            return replace(res, ok=True, order_id="응답 없음 (현금 변화로 체결 확인)")
        return res

    def _sell(self, sleeve: Sleeve, symbol: str, acc: Account, reason: str) -> bool:
        """슬리브 장부에 있는 자기 몫만 매도."""
        held = self.ledger(sleeve).get(symbol)
        if not held:
            return False
        pos = acc.positions.get(symbol)
        # 산 지 2영업일이 안 된 주식은 잔고(결제 기준)에 안 보일 수 있다 → 장부 수량으로 주문하고
        # 실제 매도 가능 수량 제한은 증권사(매도가능수량 조회)에 맡긴다
        qty = min(held["qty"], pos.qty) if pos else held["qty"]
        if not self._can_order():
            return False
        try:
            sell_price = self._price(symbol, acc)
        except Exception:
            sell_price = held["price"]
        res = self._send("sell", symbol, qty, sell_price)
        if not res.ok and is_halt(res.message):
            self.halted = res.message  # 거래 중단: 주문이 나가지 않았으므로 횟수에 안 셈, 나중에 다시 시도
            log.warning("매도 거부(거래 중단) %s: %s", symbol, res.message)
            return False
        self.state.orders += 1
        if res.ok:
            if res.qty < qty:
                # 증권사가 매도 가능 수량만큼만 받아줌 → 남은 수량은 장부에 두고 계속 관리 (다음 점검 때 재시도)
                held["qty"] -= res.qty
                self.notify(f"ℹ️ {sleeve.tag}{self.label_of(symbol)}: 요청 {qty}주 중 {res.qty}주만 매도 접수. "
                            f"남은 {held['qty']}주는 다음 점검 때 다시 시도합니다.")
            else:
                self.ledger(sleeve).pop(symbol, None)
            self.state.trades_today.append({"side": "sell", "symbol": symbol, "qty": res.qty, "buy": held["price"],
                                            "sell": sell_price, "reason": reason})
            review.record(self.state.exits, datetime.now(KST), symbol, res.qty, held["price"], sell_price, reason)
            self.state.realized_today += res.qty * (sell_price - held.get("ref", held["price"]))
            self.state.realized_total += res.qty * (sell_price - held["price"])
            cost, proceeds = res.qty * held["price"], res.qty * sell_price
            diff = proceeds - cost
            self.notify(f"🔵 {b(f'{sleeve.tag}매도 주문')} {esc(self.label_of(symbol))}\n"
                        f"{res.qty}주 · {esc(reason)}\n"
                        f"매수 {held['price']:,.0f} × {res.qty} = {won(cost)}\n"
                        f"매도 약 {sell_price:,.0f} × {res.qty} = 약 {won(proceeds)}\n"
                        f"{arrow(diff)} {b(f'{diff:+,.0f}원')} ({pct(diff / cost if cost else 0.0)})\n"
                        f"주문번호 {esc(res.order_id)}", html=True)
        elif res.message in ("주문 가능 수량 0", "보유 수량 부족") and not pos:
            # 증권사 기준으로도 팔 수량이 없음 (직접 매도한 경우 등) → 장부 정리
            self.ledger(sleeve).pop(symbol, None)
            self.notify(f"ℹ️ {sleeve.tag}{self.label_of(symbol)}: 계좌에 매도 가능 수량이 없어 장부에서 정리했습니다 "
                        f"(직접 매도하셨나요?)")
        else:
            self.notify_error(f"{sleeve.tag}매도 실패 {self.label_of(symbol)}: {res.message}")
        self.state.save()
        return res.ok

    def _buy(self, sleeve: Sleeve, symbol: str, equity: float, cash: float, weight: float, reason: str = "") -> bool:
        if not self._can_order():
            return False
        price = self.broker.current_price(symbol)
        qty = position_size(equity, cash, price, replace(self.cfg.risk, max_position_pct=weight),
                            self.cfg.commission)
        one = price * (1 + self.cfg.commission)
        if qty <= 0 and self.cfg.risk.max_single_pct and one <= min(cash, equity * self.cfg.risk.max_single_pct):
            qty = 1  # 몫(비중)보다 비싼 종목도 1주는 담는다 (총자산 대비 max_single_pct 이하일 때만)
        if qty <= 0:
            log.info("매수 건너뜀 %s: 현금 부족 (현금 %.0f, 가격 %.0f)", symbol, cash, price)
            self.unaffordable.append(symbol)
            return False
        # 증권사 기준 매수 가능 수량에 맞춘다. 시장가 주문은 증거금을 상한가(+30%) 기준으로 잡기 때문에
        # 현금이 1주 가격은 넘어도 증권사가 0주로 답할 수 있다 → 오류가 아니라 '현금 부족'으로 처리
        if hasattr(self.broker, "buyable_quantity"):
            try:
                limit = int(self.broker.buyable_quantity(symbol))
            except Exception as e:
                log.warning("%s 매수 가능 수량 조회 실패 (봇 계산대로 진행): %s", symbol, e)
                limit = qty
            if limit <= 0:
                log.info("매수 건너뜀 %s: 증권사 매수 가능 수량 0 (시장가 증거금 상한가 기준, 현금 %.0f, 가격 %.0f)",
                         symbol, cash, price)
                self.unaffordable.append(symbol)
                return False
            qty = min(qty, limit)
        res = self._send("buy", symbol, qty, price)
        if not res.ok and is_halt(res.message):
            self.halted = res.message
            log.warning("매수 거부(거래 중단) %s: %s", symbol, res.message)
            return False
        self.state.orders += 1
        if res.ok:
            self.ledger(sleeve)[symbol] = {"qty": res.qty, "price": price, "ref": price,
                                            "day": self.state.date}
            self.state.trades_today.append({"side": "buy", "symbol": symbol, "qty": res.qty, "buy": price,
                                            "reason": reason})
            why = f"이유: {esc(reason)}\n" if reason else ""
            self.notify(f"🔴 {b(f'{sleeve.tag}매수 주문')} {esc(self.label_of(symbol))}\n"
                        f"매수 약 {price:,.0f} × {res.qty} = 약 {won(res.qty * price)}\n{why}"
                        f"주문번호 {esc(res.order_id)}", html=True)
        else:
            self.notify_error(f"{sleeve.tag}매수 실패 {self.label_of(symbol)}: {res.message}")
        self.state.save()
        return res.ok

    # ---------- 매매 로직 ----------
    def _held(self, sleeve: Sleeve, sym: str, df: pd.DataFrame) -> tuple | None:
        """(산 가격, 산 날). 산 날이 없는 예전 장부는 그 가격에 거래된 가장 최근 날로 채운다."""
        h = self.ledger(sleeve).get(sym)
        if not h:
            return None
        if "day" not in h:
            hit = df.index[(df["low"] <= h["price"]) & (h["price"] <= df["high"])]
            h["day"] = str((hit[-1] if len(hit) else df.index[-1]).date())
            self.state.save()
        return h["price"], h["day"]

    def signals_for_today(self, sleeve: Sleeve, today: pd.Timestamp) -> tuple[dict[str, int], bool]:
        """(종목별 목표 포지션, 오늘 거래일 여부). 오늘 일봉이 하나라도 있으면 거래일."""
        strategy = sleeve.strategy
        targets, trading_day = {}, False
        self.failed, self.no_entry, self.cut_now = [], set(), set()
        symbols = list(sleeve.symbols) + [s for s in self.ledger(sleeve) if s not in sleeve.symbols]
        mkt = None
        if getattr(strategy, "guard", 0):  # 상황 판단 손절: 시장(코스피200 추종) 흐름과 비교
            from .market import BENCHMARK
            try:
                mkt = self.broker.daily_ohlcv(BENCHMARK[0], days=HISTORY_DAYS)["close"].rename("mkt")
            except Exception as e:
                # 시장·수급 없이 계산하면 '손절했던 종목'이 보유 신호로 되살아나 되사게 된다 → 판단하지 않는다
                log.warning("시장 지수 조회 실패: %s", e)
                self.failed = symbols
                return {}, False
        for sym in symbols:
            try:
                # RSI·돌파처럼 '진입 후 청산 신호까지 보유'하는 전략은 진입 시점이 수개월 전일 수 있어
                # 넉넉히 받아 백테스트와 같은 상태(보유/미보유)를 재현한다
                df = self.broker.daily_ohlcv(sym, days=HISTORY_DAYS)
            except Exception as e:
                log.warning("%s 일봉 조회 실패: %s", sym, e)
                self.failed.append(sym)
                continue
            trading_day |= bool((df.index >= today).any())
            past = df[df.index < today]  # 장중 미완성 봉 제외
            if mkt is not None:
                past = past.join(mkt, how="left")
            if getattr(strategy, "needs_flow", False):
                try:
                    flow = self.broker.investor_flow(sym, days=HISTORY_DAYS)
                except Exception as e:
                    log.warning("%s 수급 조회 실패: %s", sym, e)
                    self.failed.append(sym)
                    continue
                past = with_flow(past, flow)
                self.flow_notes[sym] = flow_note(past)
            if len(past) < strategy.warmup:
                log.warning("%s: 데이터 부족 (%d봉)", sym, len(past))
                targets[sym] = 0
            else:
                held = self._held(sleeve, sym, past)
                waiting = False
                if held and hasattr(strategy, "held_exit"):
                    why = strategy.held_exit(past, *held).get("sell")
                    targets[sym] = 0 if why else 1
                    if why and why != "overbought":
                        self.cut_now.add(sym)
                else:
                    targets[sym] = int(strategy.signals(past).iloc[-1])
                    if sym in self.state.cuts and hasattr(strategy, "rearmed"):
                        if strategy.rearmed(past, self.state.cuts[sym]):
                            del self.state.cuts[sym]
                        else:
                            targets[sym], waiting = 0, True
                try:
                    self.reasons[sym] = getattr(strategy, "explain", lambda *_: "")(past, targets[sym], held)
                    if waiting:
                        self.reasons[sym] = f"{self.state.cuts[sym]} 손절 → RSI 회복 뒤 새 과매도 신호 대기"
                    if hasattr(strategy, "entry_ok") and not bool(strategy.entry_ok(past).iloc[-1]):
                        self.no_entry.add(sym)
                    if hasattr(strategy, "priority_series"):
                        self.priority[sym] = float(strategy.priority_series(past).iloc[-1])
                except Exception:
                    log.exception("%s 매매 이유 계산 실패", sym)
        return targets, trading_day

    def check_risk(self, acc: Account) -> None:
        """손절/익절 (슬리브 장부의 매수가 기준), 하루 손실 한도 (봇 손익 기준, 입출금 제외)."""
        self.init_ledger(acc)
        if not self.state.start_equity:
            self.state.start_equity = self.bot_equity(acc)
            self.state.save()
        if self.state.refs_date != self.state.date:
            # 하루의 시작: 보유 종목의 오늘 손익 기준가를 현재가로 맞춘다
            for sl in self.sleeves:
                for sym, h in self.ledger(sl).items():
                    try:
                        h["ref"] = self._price(sym, acc)
                    except Exception:
                        h["ref"] = h.get("ref", h["price"])
            self.state.refs_date = self.state.date
            self.state.save()
        # 손절이 먼저: 손실 한도로 멈추기 전에 손실 종목부터 정리
        for sl in self.sleeves:
            for sym, held in list(self.ledger(sl).items()):
                pos = acc.positions.get(sym)
                try:  # 결제 전이라 잔고에 안 보이면 현재가를 따로 조회
                    price = pos.current_price if pos else self.broker.current_price(sym)
                except Exception:
                    log.exception("%s 현재가 조회 실패", sym)
                    continue
                reason = exit_reason(held["price"], price, self.cfg.risk)
                if reason and self._sell(sl, sym, acc, reason):
                    self.state.blocked.add(sl.key(sym))
                    self.state.save()
        limit = self.cfg.risk.max_daily_loss_pct
        today, _, _ = self.bot_pnl(acc)
        if limit and self.state.start_equity and today <= -self.state.start_equity * limit:
            self.pause(f"하루 손실 한도 {limit:.0%} 도달 (봇 손익 {today:+,.0f}원, "
                       f"장 시작 자산 {self.state.start_equity:,.0f}원 기준)")

    def portfolio_targets(self, sleeve: Sleeve, today: pd.Timestamp) -> tuple[dict[str, int], bool, str]:
        """듀얼 모멘텀: (목표 포지션, 거래일 여부, 보고용 모멘텀 요약)."""
        strategy = sleeve.strategy
        closes, trading_day = {}, False
        for sym in sleeve.symbols:
            try:
                df = self.broker.daily_ohlcv(sym, days=strategy.warmup + 30)
            except Exception as e:
                log.exception("%s 일봉 조회 실패", sym)
                self.notify_error(f"{sym} 일봉 조회 실패: {e}")
                continue
            trading_day |= bool((df.index >= today).any())
            closes[sym] = df.loc[df.index < today, "close"]
        if len(closes) < len(sleeve.symbols):
            return {}, trading_day, ""  # 일부 종목 조회 실패 → 다음 점검 때 재시도
        selected = strategy.select(closes)
        mom = strategy.momentum(closes)
        self.reasons.update(strategy.reasons(closes))
        note = "\n".join(f"· {esc(self.label_of(s))} {arrow(mom[s])} {pct(mom[s], 1)}{' ✅' if s in selected else ''}"
                         for s in sorted(mom, key=mom.get, reverse=True))
        return {s: int(s in selected) for s in sleeve.symbols}, trading_day, note

    def refresh_universe(self, sleeve: Sleeve) -> str:
        """후보 종목을 코스피 시총 상위 N 으로 갱신. 보고용 문구 반환."""
        try:
            symbols, names = self.universe_loader(sleeve.universe_top)
        except Exception as e:
            log.exception("후보 종목 갱신 실패")
            self.notify_error(f"{sleeve.tag}후보 종목 자동 갱신 실패, 기존 후보 사용: {e}")
            return ""
        if not symbols:
            return ""
        self.names.update(names)
        added = [s for s in symbols if s not in sleeve.symbols]
        removed = [s for s in sleeve.symbols if s not in symbols]
        sleeve.symbols = list(symbols)
        self.state.universe[sleeve.name] = list(symbols)
        self.state.save()
        head = i(f"후보 갱신: 코스피 시총 상위 {sleeve.universe_top}")
        if not added and not removed:
            return head + " (변동 없음)"
        return (head + "".join([f"\n  편입 {', '.join(esc(self.label_of(s)) for s in added)}" if added else "",
                                f"\n  제외 {', '.join(esc(self.label_of(s)) for s in removed)}" if removed else ""]))

    def label_of(self, symbol: str) -> str:
        return f"{self.names[symbol]}({symbol})" if symbol in self.names else symbol

    def _apply_targets(self, sleeve: Sleeve, targets: dict[str, int], weight: float, reason: str) -> list[str]:
        """목표대로 매도/매수. 사야 했는데 못 산 종목 목록을 반환 (재진입 금지 종목 제외)."""
        for sym, target in targets.items():
            if target == 0 and sleeve.key(sym) in self.state.blocked:
                log.info("%s: 신호 해제로 재진입 금지 해제", sym)
                self.state.blocked.discard(sleeve.key(sym))
        self.state.save()
        acc = self.broker.account()
        for sym, target in targets.items():  # 매도 먼저
            if self.halted:
                break
            if target == 0 and sym in self.ledger(sleeve):
                why = self.reasons.get(sym) or ("후보 종목에서 제외" if sym not in sleeve.symbols else "")
                if self._sell(sleeve, sym, acc, f"{reason}: {why}" if why else reason) and sym in self.cut_now:
                    self.state.cuts[sym] = self.state.date
                    self.state.save()
        acc = self.broker.account()
        # 매수는 우선순위 순 (rsi: RSI 낮은 종목부터). 같으면 후보 목록 순서
        for sym, target in sorted(targets.items(), key=lambda kv: self.priority.get(kv[0], 0.0)):
            if self.halted:
                break  # 거래 중단 중: 나머지 종목도 거부되므로 더 시도하지 않음
            if sym in self.no_entry:
                continue
            if target == 1 and sym not in self.ledger(sleeve) and sleeve.key(sym) not in self.state.blocked:
                equity, cash = self.budget(sleeve, acc)
                if self._buy(sleeve, sym, equity, cash, weight, self.reasons.get(sym, "")):
                    acc = self.broker.account()
        return [s for s, t in targets.items()
                if t == 1 and s not in self.ledger(sleeve) and sleeve.key(s) not in self.state.blocked]

    def rebalance_sleeve(self, sleeve: Sleeve, now: datetime) -> str | None:
        """슬리브 하나의 오늘 매매. 보고용 문구를 반환, 휴장일이면 None."""
        today = pd.Timestamp(now.date())
        strategy = sleeve.strategy
        if getattr(strategy, "portfolio", False):
            month = strategy.period_key(today)
            unit = strategy.period_label
            if self.state.portfolio_month.get(sleeve.name) == month:
                return f"📅 {b(f'{sleeve.tag}이번 {unit} 리밸런싱 완료')} (다음: 다음 {unit} 첫 거래일)"
            universe_note = self.refresh_universe(sleeve) if sleeve.universe_top else ""
            targets, trading_day, note = self.portfolio_targets(sleeve, today)
            if targets and not trading_day:
                return None
            if not targets:
                return f"⚠️ {esc(sleeve.tag)}데이터 조회 실패 — 다음에 재시도"
            for sym in self.ledger(sleeve):  # 후보에서 빠진 보유 종목은 정리
                targets.setdefault(sym, 0)
            missed = self._apply_targets(sleeve, targets, strategy.weight, "리밸런싱 제외")
            if missed:
                # 현금 부족 등으로 못 산 종목이 있으면 완료로 기록하지 않고 다음 거래일에 다시 시도
                return (f"📅 {b(f'{sleeve.tag}{month} 리밸런싱 미완료')} — 못 산 종목: "
                        f"{', '.join(esc(self.label_of(s)) for s in missed)}\n"
                        + i("(현금 부족 등. 다음 거래일 09:05 또는 /rebalance 로 다시 시도)") + "\n"
                        + (f"{universe_note}\n" if universe_note else "")
                        + f"{i(f'최근 {strategy.lookback}거래일 수익률')}\n{note}")
            self.state.portfolio_month[sleeve.name] = month
            self.state.save()
            held = [esc(self.label_of(s)) for s, t in targets.items() if t] or ["없음 (전부 현금)"]
            title = f"{month} {'주간' if unit == '주' else '월간'} 리밸런싱 완료"
            return (f"📅 {b(f'{sleeve.tag}{title}')}\n보유: {', '.join(held)}\n"
                    + (f"{universe_note}\n" if universe_note else "")
                    + f"{i(f'최근 {strategy.lookback}거래일 수익률')}\n{note}")
        self.flow_notes = {}
        targets, trading_day = self.signals_for_today(sleeve, today)
        if self.failed and self.state.data_tries < DATA_RETRIES:
            raise NotReady(f"데이터 조회 실패 {len(self.failed)}종목")
        if targets and not trading_day:
            return None
        if not targets:
            return f"⚠️ {esc(sleeve.tag)}데이터 조회 실패 — 다음에 재시도"
        self._apply_targets(sleeve, targets, self.cfg.risk.max_position_pct, "매도 신호")
        lines = [f"📋 {b(f'{sleeve.tag}신호')}"]
        held = self.ledger(sleeve)
        for s, t in targets.items():
            lines.append(f"{'🟢' if t else '⚪'} {esc(self.label_of(s))} — {'보유' if t else '미보유'}")
            if s in held and self.reasons.get(s):  # 들고 있는 종목은 판단 근거(시장·수급 상황)도 표시
                lines.append(f"   {i(self.reasons[s])}")
        if self.failed:
            lines.append(f"⚠️ {i('조회 실패로 판단 못 한 종목')}: "
                         + ", ".join(esc(self.label_of(s)) for s in self.failed))
        if self.unaffordable:
            lines.append(f"💤 {i('현금 부족으로 못 산 종목')}: "
                         + ", ".join(esc(self.label_of(s)) for s in self.unaffordable))
        if self.flow_notes:
            lines.append(i("수급 (최근 5일 순매수)"))
            lines += [f"· {esc(self.label_of(s))} {esc(n)}" for s, n in self.flow_notes.items()]
        return "\n".join(lines)

    def rebalance(self, now: datetime) -> None:
        self.reasons, self.priority, self.halted, self.unaffordable = {}, {}, "", []
        acc = self.broker.account()
        if self.bot_equity(acc) <= 0:
            # 아무것도 못 사는데 '이번 달 리밸런싱 완료'로 기록되면 자금이 들어와도 다음 달까지 대기하게 됨
            self.notify("⚠️ 계좌 총자산이 0원이라 오늘 매매를 건너뜁니다. "
                        "자금이 들어오면 다음 거래일 09:05에 자동으로 진행합니다.")
            return
        if now.time() < HOLIDAY_DECIDE and self.sleeves[0].symbols:
            try:
                df = self.broker.daily_ohlcv(self.sleeves[0].symbols[0], 3)
            except Exception:
                df = None  # 아래 데이터 조회에서 다시 확인
            if df is not None and not (df.index >= pd.Timestamp(now.date())).any():
                raise NotReady("오늘 일봉이 아직 없음 (늦은 개장이거나 휴장)")
        parts = []
        for sleeve in self.sleeves:
            part = self.rebalance_sleeve(sleeve, now)
            if part is None:
                self.state.holiday = True
                self.state.save()
                self.notify("오늘은 휴장일로 판단되어 매매하지 않습니다. (오늘 일봉 없음)")
                return
            parts.append(part)
        if self.halted:
            self.state.halt_tries += 1
            left = HALT_RETRIES - self.state.halt_tries
            if left > 0:
                self.notify(f"⏸ {b('거래 중단으로 주문이 거부됐습니다')} (서킷브레이커 등)\n{esc(self.halted)}\n"
                            f"{self.cfg.interval_sec // 60}분 뒤 다시 시도합니다 (남은 {left}회).", html=True)
                return
            self.notify(f"⚠️ 거래 중단이 계속돼 오늘 매매를 마칩니다 ({HALT_RETRIES}회 시도). 다음 거래일 09:05에 다시 판단합니다.")
        acc = self.broker.account()
        title = f"☀️ {b('오늘의 매매 완료')} · {kdate(now)}"
        if len(self.sleeves) == 1 and parts[0].startswith("📅"):
            first, _, rest = parts[0].partition("\n")
            title, parts = f"{first} · {kdate(now)}", ([rest] if rest else [])
        try:
            comment = self.morning_comment()
        except Exception:
            log.exception("총평 생성 실패")
            comment = ""
        self.notify("\n\n".join(x for x in [title, *parts, self.account_report(acc), comment] if x), html=True)

    def status_text(self) -> str:
        """/status: 짧은 상태 (살아 있는지, 일시정지, 오늘 주문, 봇 손익 한 줄)."""
        state = (f"⛔ {b('일시정지')} ({esc(self.state.pause_reason)})" if self.state.paused
                 else f"✅ {b('정상 작동')}")
        try:
            acc = self.broker.account()
            today, _, held = self.bot_pnl(acc)
            n = sum(len(self.ledger(sl)) for sl in self.sleeves)
            money = (f"💰 총자산 {b(won(self.bot_equity(acc)))} · 봇 보유 {n}종목\n"
                     f"📈 오늘 {signed_won(today)} · 보유 평가 {signed_won(held)}")
        except Exception as e:
            money = f"계좌 조회 실패: {esc(e)}"
        scalp = f"\n{self.scalp.status_html()}" if self.scalp else ""
        return (f"{state}\n오늘 주문 {self.state.orders}회 · 오늘 매매 {'완료' if self.state.rebalanced else '대기'}\n"
                f"{money}{scalp}\n\n자세히: /report")

    def report_text(self) -> str:
        """/report: 자세한 보고 (전략 구성, 계좌, 봇 손익, 보유 종목)."""
        try:
            acc = self.broker.account()
            body = self.account_report(acc)
            try:
                body += "\n\n" + self.close_comment(acc)
            except Exception:
                log.exception("총평 생성 실패")
        except Exception as e:
            body = f"계좌 조회 실패: {esc(e)}"
        return f"📊 {b('계좌 보고서')} · {kdate(datetime.now(KST))}\n{esc(self.describe())}\n\n{body}"

    def describe(self) -> str:
        lines = [f"{sl.tag}전략 {sl.strategy.name}" + (f" 비중 {sl.weight:.0%}" if sl.name else "")
                 + (f" · 후보 코스피 시총 상위 {sl.universe_top} (매달 자동 갱신)" if sl.universe_top
                    else f" · 종목 {', '.join(self.label_of(s) for s in sl.symbols)}")
                 for sl in self.sleeves]
        if self.watcher:
            lines.append(f"👀 {self.watcher.describe()} ({self.tick_sec}초마다)")
        if self.scalp:
            lines.append(self.scalp.describe())
        return "\n".join(lines)

    def tick(self, now: datetime | None = None) -> None:
        """장중 시세 기록 + 급등 감지. 알림만 보내고 주문은 내지 않는다."""
        now = now or datetime.now(KST)
        if not self.watcher or not is_market_open(now) or self.state.holiday:
            return
        for s in self.watcher.poll(now):
            offer = self.scalp.offer(s.symbol, s.price, now) if self.scalp else None
            tail = offer or i("알림만 보냅니다. 봇은 이 종목을 사지 않습니다.")
            self.notify(f"🚨 {b('급등 감지')} {esc(self.label_of(s.symbol))}\n"
                        f"현재가 {won(s.price)} · 전일 대비 {arrow(s.change)} {pct(s.change)}\n"
                        f"거래량 평소의 {s.vol_ratio:.1f}배\n{tail}", html=True)
        if self.scalp:
            self.scalp.on_tick(now)

    def handle_command(self, cmd: str) -> None:
        if cmd == "/stop":
            if self.state.paused:
                self.notify("이미 일시정지 상태입니다.")
            else:
                self.pause("텔레그램 /stop 명령")
        elif cmd == "/start":
            self.resume()
        elif cmd == "/rebalance":
            # 이번 달 리밸런싱 기록을 지우고, 다음 점검(최대 5분 뒤) 때 오늘 매매를 다시 실행
            self.state.rebalanced = False
            self.state.portfolio_month = {}
            self.state.save()
            self.notify(f"🔁 {b('다음 점검 때(최대 5분 안) 오늘 매매를 다시 실행합니다.')} 장중에만 동작합니다.", html=True)
        elif cmd == "/export":
            from .migrate import export_text
            text = export_text([self.state.path])
            self.notify("📦 기기 이사용 상태입니다 (키·토큰 없음). 아래 다음 메시지 전체를 복사해서 "
                        "새 기기에서 `python -m trading_bot import-state` 에 붙여넣으세요.\n"
                        "⚠️ 가져오기 전에 이 기기의 봇은 꺼야 합니다.")
            self.notifier.send(text)  # 라벨 없이 그대로 (복사하기 쉽게)
        elif cmd == "/status":
            self.notify(self.status_text(), html=True)
        elif cmd == "/report":
            self.notify(self.report_text(), html=True)
        elif cmd == "/review":
            text = self.review_text(datetime.now(KST), "recent")
            self.notify(text or "최근 30일 동안 판 종목이 없습니다.", html=bool(text))
        elif cmd.startswith("/scalp") and self.scalp:
            self.scalp.command(cmd, datetime.now(KST))
        else:
            self.notify(self.help(), html=True)

    def step(self, now: datetime | None = None) -> None:
        now = now or datetime.now(KST)
        self.state.roll(now.date().isoformat())
        if (now.weekday() < 5 and now.time() >= CLOSE_REPORT_TIME and self.state.start_equity
                and not self.state.close_reported and not self.state.holiday):
            self.state.close_reported = True
            self.state.save()
            acc = self.broker.account()
            try:
                comment = "\n\n" + self.close_comment(acc)
            except Exception:
                log.exception("총평 생성 실패")
                comment = ""
            self.notify(f"🌙 {b('장 마감 보고')} · {kdate(now)}\n\n{self.account_report(acc)}{comment}", html=True)
            # 매도 복기: 금요일엔 주간, 월말엔 한 달 결산 (둘 다면 둘 다). 판 게 없으면 보내지 않음
            for mode, due in (("weekly", now.weekday() == 4), ("monthly", review.is_month_end(now.date()))):
                if due:
                    try:
                        text = self.review_text(now, mode)
                        if text:
                            self.notify(text, html=True)
                    except Exception:
                        log.exception("매도 복기 실패")
        if not is_market_open(now) or self.state.holiday or self.state.paused:
            return
        self.check_risk(self.broker.account())
        if not self.state.paused and not self.state.rebalanced and now.time() >= self.trade_time:
            try:
                self.rebalance(now)
            except NotReady as e:
                log.info("매매 보류, 다음 점검 때 다시: %s", e)
                self.state.data_tries += bool(self.failed)
                self.state.save()
                return
            if self.halted and self.state.halt_tries < HALT_RETRIES:
                return  # 거래 중단: 완료로 기록하지 않고 다음 점검 때 다시 시도
            self.state.rebalanced = True
            self.state.save()

    def load_names(self) -> None:
        """종목명 표시용: 나무증권 종목마스터(공개 파일)에서 전 종목 이름을 받는다. 실패해도 코드만 표시."""
        try:
            from .universe import load_master
            self.names.update({x.code: x.name for x in load_master()})
        except Exception as e:
            log.warning("종목명 불러오기 실패 (코드만 표시): %s", e)

    def run_forever(self) -> None:
        self.load_names()
        log.info("자동매매 시작: %s 점검주기=%ds", self.describe(), self.cfg.interval_sec)
        keep_awake()
        paused = (f"\n\n⛔ {b('현재 일시정지 상태')} ({esc(self.state.pause_reason)}) — /start 로 재개"
                  if self.state.paused else "")
        self.notify(f"🤖 {b('자동매매 봇 시작')}\n{esc(self.describe())}{paused}\n\n{self.help()}", html=True)
        next_step = next_tick = 0.0
        next_heartbeat = time.monotonic() + HEARTBEAT_SEC
        while True:
            if self.watcher and time.monotonic() >= next_tick:
                try:
                    self.tick()
                except Exception as e:
                    log.exception("시세 기록 중 오류")
                    self.notify_error(str(e))
                next_tick = time.monotonic() + self.tick_sec
            if time.monotonic() >= next_heartbeat:
                # 꺼진 시각을 나중에 로그로 알 수 있도록 주기적으로 남긴다
                log.info("작동 중 (일시정지=%s)", self.state.paused)
                next_heartbeat = time.monotonic() + HEARTBEAT_SEC
            if time.monotonic() >= next_step:
                try:
                    self.step()
                except Exception as e:
                    log.exception("루프 실행 중 오류")
                    self.notify_error(str(e))
                next_step = time.monotonic() + self.cfg.interval_sec
            if getattr(self.notifier, "conflict", False) and not self.state.paused:
                # 같은 계좌로 두 곳에서 동시에 돌면 주문이 두 번 나가고 장부가 엇갈린다
                self.pause("다른 기기(휴대폰/컴퓨터)에서 같은 봇이 동시에 실행 중입니다. "
                           "한 곳만 남기고 끈 뒤 /start")
            # 다음 점검까지 텔레그램 명령을 기다린다 (롱폴링)
            wait = next_step - time.monotonic()
            if self.watcher:
                wait = min(wait, next_tick - time.monotonic())
            wait = max(1.0, min(wait, 30))
            for cmd in self.notifier.poll_commands(timeout=wait):
                try:
                    self.handle_command(cmd)
                except Exception as e:
                    log.exception("명령 처리 오류")
                    self.notify_error(f"{cmd} 처리 실패: {e}")
