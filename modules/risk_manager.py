"""리스크 관리 — 서킷브레이커, 종목별 차단, 일일손실 한도."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from .config import Config

logger = logging.getLogger(__name__)


@dataclass
class RiskState:
    """리스크 관련 전역/종목별 상태."""
    # 서킷브레이커
    circuit_breaker_until: float = 0.0
    stop_loss_times: list[float] = field(default_factory=list)

    # 종목별 연속 손실
    consecutive_losses: dict[str, int] = field(default_factory=dict)       # symbol_key → count
    per_symbol_block_until: dict[str, float] = field(default_factory=dict)  # symbol_key → epoch

    # 빠른 손실
    quick_loss_times: dict[str, list[float]] = field(default_factory=dict)  # symbol_key → [epoch]

    # 쿨다운
    cooldown_until: dict[str, float] = field(default_factory=dict)  # symbol_key → epoch

    # 일일 집계
    daily_realized_pnl_krw: float = 0.0
    daily_realized_pnl_usd: float = 0.0
    daily_trade_count: int = 0
    daily_loss_limit_hit: bool = False
    last_trading_date: str = ""

    def reset_daily_if_needed(self) -> None:
        today = date.today().strftime("%Y-%m-%d")
        if self.last_trading_date != today:
            self.daily_realized_pnl_krw = 0.0
            self.daily_realized_pnl_usd = 0.0
            self.daily_trade_count = 0
            self.daily_loss_limit_hit = False
            self.last_trading_date = today
            logger.info("일일 리스크 카운터 초기화 | date=%s", today)


class RiskManager:
    """리스크 관리 판단 엔진."""

    def __init__(self, cfg: Config, state: RiskState):
        self.cfg = cfg
        self.state = state

    # ─────────────────────────────────────────────
    # 신규 진입 가능 여부
    # ─────────────────────────────────────────────

    def can_enter(self, symbol_key: str) -> tuple[bool, str]:
        """
        신규 진입 가능 여부 종합 판단.
        Returns: (가능 여부, 불가 사유)
        """
        self.state.reset_daily_if_needed()
        now = time.time()

        # 1. 전역 서킷브레이커
        if self.cfg.circuit_breaker_enabled and now < self.state.circuit_breaker_until:
            remaining = self.state.circuit_breaker_until - now
            return False, f"전역 서킷브레이커 활성 (남은 시간: {remaining:.0f}초)"

        # 2. 일일 손실 한도
        if self.state.daily_loss_limit_hit:
            return False, "일일 손실 한도 도달"

        # 3. 일일 거래 횟수 한도
        if self.state.daily_trade_count >= self.cfg.daily_max_trades:
            return False, f"일일 거래 횟수 한도 ({self.state.daily_trade_count}/{self.cfg.daily_max_trades})"

        # 4. 종목별 차단
        block_until = self.state.per_symbol_block_until.get(symbol_key, 0.0)
        if now < block_until:
            remaining = block_until - now
            return False, f"종목별 차단 활성 (남은 시간: {remaining:.0f}초)"

        # 5. 쿨다운
        cooldown_until = self.state.cooldown_until.get(symbol_key, 0.0)
        if now < cooldown_until:
            remaining = cooldown_until - now
            return False, f"쿨다운 활성 (남은 시간: {remaining:.0f}초)"

        # 6. 빠른 손실 차단
        if self.cfg.quick_loss_block_enabled:
            ok, reason = self._check_quick_loss(symbol_key)
            if not ok:
                return False, reason

        return True, ""

    # ─────────────────────────────────────────────
    # 진입/청산 이벤트 처리
    # ─────────────────────────────────────────────

    def on_entry(self, symbol_key: str) -> None:
        """매수 체결 시 호출."""
        self.state.reset_daily_if_needed()
        self.state.daily_trade_count += 1
        logger.info("매수 체결 | symbol=%s | 일일거래횟수=%d", symbol_key, self.state.daily_trade_count)

    def on_partial_exit(
        self,
        symbol_key: str,
        realized_pnl_krw: float = 0.0,
        realized_pnl_usd: float = 0.0,
    ) -> None:
        """
        부분익절 체결 시 호출 (#7).
        포지션이 종료되지 않으므로 쿨다운/손절카운터/연속손실 초기화 없음.
        일일 손익 집계만 반영.
        """
        self.state.reset_daily_if_needed()
        self.state.daily_realized_pnl_krw += realized_pnl_krw
        self.state.daily_realized_pnl_usd += realized_pnl_usd
        # 일일 손실 한도 체크
        if (self.state.daily_realized_pnl_krw <= -abs(self.cfg.daily_max_loss_krw) or
                self.state.daily_realized_pnl_usd <= -abs(self.cfg.daily_max_loss_usd)):
            self.state.daily_loss_limit_hit = True
        logger.info(
            "부분익절 | symbol=%s | realized_krw=%.0f | realized_usd=%.2f",
            symbol_key, realized_pnl_krw, realized_pnl_usd,
        )

    def on_exit(
        self,
        symbol_key: str,
        is_stop_loss: bool,
        realized_pnl_krw: float = 0.0,
        realized_pnl_usd: float = 0.0,
        hold_sec: float = 0.0,
    ) -> None:
        """청산 체결 시 호출."""
        self.state.reset_daily_if_needed()
        now = time.time()

        # 일일 손익 누적
        self.state.daily_realized_pnl_krw += realized_pnl_krw
        self.state.daily_realized_pnl_usd += realized_pnl_usd

        # 일일 손실 한도 체크
        if (self.state.daily_realized_pnl_krw <= -abs(self.cfg.daily_max_loss_krw) or
                self.state.daily_realized_pnl_usd <= -abs(self.cfg.daily_max_loss_usd)):
            self.state.daily_loss_limit_hit = True
            logger.warning(
                "일일 손실 한도 도달 | KRW=%.0f | USD=%.2f",
                self.state.daily_realized_pnl_krw, self.state.daily_realized_pnl_usd
            )

        if is_stop_loss:
            self._on_stop_loss(symbol_key, hold_sec, now)
        else:
            # 정상 청산 쿨다운
            self.state.cooldown_until[symbol_key] = now + self.cfg.cooldown_after_exit_sec
            # 연속 손실 카운터 초기화
            self.state.consecutive_losses[symbol_key] = 0

    def _on_stop_loss(self, symbol_key: str, hold_sec: float, now: float) -> None:
        """손절 시 처리."""
        # 손절 후 긴 쿨다운
        self.state.cooldown_until[symbol_key] = now + self.cfg.cooldown_after_stop_loss_sec

        # 서킷브레이커 카운트
        self.state.stop_loss_times.append(now)
        # window 밖 제거
        window_start = now - self.cfg.circuit_breaker_window_sec
        self.state.stop_loss_times = [t for t in self.state.stop_loss_times if t >= window_start]

        if (self.cfg.circuit_breaker_enabled and
                len(self.state.stop_loss_times) >= self.cfg.circuit_breaker_max_stops):
            self.state.circuit_breaker_until = now + self.cfg.circuit_breaker_cooldown_sec
            logger.warning(
                "전역 서킷브레이커 발동 | %d회 손절 / %.0f초 내 | 쿨다운: %.0f초",
                len(self.state.stop_loss_times),
                self.cfg.circuit_breaker_window_sec,
                self.cfg.circuit_breaker_cooldown_sec,
            )

        # 종목별 연속 손실
        if self.cfg.per_symbol_loss_block_enabled:
            losses = self.state.consecutive_losses.get(symbol_key, 0) + 1
            self.state.consecutive_losses[symbol_key] = losses
            if losses >= self.cfg.per_symbol_max_consecutive_loss:
                self.state.per_symbol_block_until[symbol_key] = now + self.cfg.per_symbol_block_sec
                logger.warning(
                    "종목별 차단 발동 | symbol=%s | 연속손실=%d | 차단: %.0f초",
                    symbol_key, losses, self.cfg.per_symbol_block_sec,
                )

        # 빠른 손실 기록
        if self.cfg.quick_loss_block_enabled and hold_sec <= self.cfg.quick_loss_threshold_sec:
            times = self.state.quick_loss_times.setdefault(symbol_key, [])
            times.append(now)
            window_start = now - self.cfg.quick_loss_window_sec
            self.state.quick_loss_times[symbol_key] = [t for t in times if t >= window_start]

    def _check_quick_loss(self, symbol_key: str) -> tuple[bool, str]:
        """빠른 손실 차단 체크."""
        times = self.state.quick_loss_times.get(symbol_key, [])
        now = time.time()
        window_start = now - self.cfg.quick_loss_window_sec
        recent = [t for t in times if t >= window_start]
        if len(recent) >= self.cfg.quick_loss_max_count:
            return False, f"빠른손실차단 {len(recent)}/{self.cfg.quick_loss_max_count}회"
        return True, ""

    # ─────────────────────────────────────────────
    # 상태 직렬화 (state_store용)
    # ─────────────────────────────────────────────

    def to_dict(self) -> dict:
        s = self.state
        return {
            "circuit_breaker_until": s.circuit_breaker_until,
            "stop_loss_times": s.stop_loss_times,
            "consecutive_losses": s.consecutive_losses,
            "per_symbol_block_until": s.per_symbol_block_until,
            "quick_loss_times": {k: v for k, v in s.quick_loss_times.items()},
            "cooldown_until": s.cooldown_until,
            "daily_realized_pnl_krw": s.daily_realized_pnl_krw,
            "daily_realized_pnl_usd": s.daily_realized_pnl_usd,
            "daily_trade_count": s.daily_trade_count,
            "daily_loss_limit_hit": s.daily_loss_limit_hit,
            "last_trading_date": s.last_trading_date,
        }

    @classmethod
    def state_from_dict(cls, data: dict) -> RiskState:
        s = RiskState()
        s.circuit_breaker_until = float(data.get("circuit_breaker_until", 0.0))
        s.stop_loss_times = [float(t) for t in data.get("stop_loss_times", [])]
        s.consecutive_losses = {k: int(v) for k, v in data.get("consecutive_losses", {}).items()}
        s.per_symbol_block_until = {k: float(v) for k, v in data.get("per_symbol_block_until", {}).items()}
        s.quick_loss_times = {k: [float(t) for t in v] for k, v in data.get("quick_loss_times", {}).items()}
        s.cooldown_until = {k: float(v) for k, v in data.get("cooldown_until", {}).items()}
        s.daily_realized_pnl_krw = float(data.get("daily_realized_pnl_krw", 0.0))
        s.daily_realized_pnl_usd = float(data.get("daily_realized_pnl_usd", 0.0))
        s.daily_trade_count = int(data.get("daily_trade_count", 0))
        s.daily_loss_limit_hit = bool(data.get("daily_loss_limit_hit", False))
        s.last_trading_date = str(data.get("last_trading_date", ""))
        return s
