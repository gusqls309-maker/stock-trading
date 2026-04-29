"""전략 로직 — 진입 점수, 매도 판단, 청산 사유 분류."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .config import Config
from .indicators import (
    calc_atr,
    calc_obi,
    calc_rsi_wilder,
    calc_spread_pct,
    calc_volume_ratio,
    calc_domestic_net_pnl_pct,
    calc_overseas_net_pnl_pct,
    ma,
    ma_prev,
    required_candle_count,
    gap_pct,
)
from .types import Candle, ExitReason, ScoreResult, SellSignal, Symbol

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 진입 점수 계산
# ─────────────────────────────────────────────

def compute_score(
    *,
    symbol: Symbol,
    candles: list[Candle],         # 현재 타임프레임
    htf_candles: list[Candle],     # 상위 타임프레임
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    cfg: Config,
    prev_close: float = 0.0,
) -> ScoreResult:
    """
    진입 점수 계산.
    최대 100점 기준:
    - HTF 추세:  30점
    - 현재 추세: 30점
    - 눌림목:    20점
    - RSI:       15점
    - 거래대금:  15점
    - 스프레드:  10점
    - OBI:       ±5점
    - MA 근접도: 5점
    """
    result = ScoreResult(symbol=symbol, total=0.0)
    details: list[str] = []

    if len(candles) < required_candle_count(cfg.ma_short_period, cfg.ma_long_period, cfg.rsi_period):
        result.detail = "캔들 데이터 부족"
        return result

    closes = [c.close for c in candles]
    current_price = closes[-1]

    # ── HTF 추세 (30점) ─────────────────────────────
    htf_score = 0.0
    if len(htf_candles) >= required_candle_count(cfg.htf_ma_short_period, cfg.htf_ma_long_period):
        htf_closes = [c.close for c in htf_candles]
        htf_short = ma(htf_closes, cfg.htf_ma_short_period, cfg.use_ema)
        htf_long = ma(htf_closes, cfg.htf_ma_long_period, cfg.use_ema)
        htf_short_prev = ma_prev(htf_closes, cfg.htf_ma_short_period, cfg.use_ema)
        htf_long_prev = ma_prev(htf_closes, cfg.htf_ma_long_period, cfg.use_ema)

        if htf_short > htf_long:
            htf_score = 30.0
            result.htf_trend_ok = True     # ← 하드필터 boolean
            details.append(f"HTF상승추세(+{htf_score:.0f})")
        else:
            details.append("HTF하락추세(+0)")
    result.htf_trend = htf_score

    # ── 현재 추세 (30점) ───────────────────────────
    cur_score = 0.0
    short_ma = ma(closes, cfg.ma_short_period, cfg.use_ema)
    long_ma = ma(closes, cfg.ma_long_period, cfg.use_ema)
    short_ma_prev = ma_prev(closes, cfg.ma_short_period, cfg.use_ema)
    long_ma_prev = ma_prev(closes, cfg.ma_long_period, cfg.use_ema)

    if short_ma > long_ma:
        cur_score = 30.0
        result.cur_trend_ok = True         # ← 하드필터 boolean
        details.append(f"현재상승추세(+{cur_score:.0f})")
    else:
        details.append("현재하락추세(+0)")
    result.cur_trend = cur_score

    # ── 눌림목 (20점) ──────────────────────────────
    pullback_score = 0.0
    ma_ref = long_ma if long_ma > 0 else short_ma
    if ma_ref > 0:
        ratio = (current_price - ma_ref) / ma_ref
        if -cfg.pullback_max_below_ma_pct <= ratio <= cfg.pullback_max_above_ma_pct:
            pullback_score = 20.0
            result.pullback_ok = True      # ← 하드필터 boolean
            details.append(f"눌림목OK(+{pullback_score:.0f})")
        else:
            details.append(f"눌림목NG(ratio={ratio:.3f})")
    result.pullback = pullback_score

    # ── RSI (15점) ─────────────────────────────────
    rsi_score = 0.0
    try:
        rsi = calc_rsi_wilder(closes, cfg.rsi_period)
        if cfg.rsi_buy_min <= rsi <= cfg.rsi_buy_max:
            rsi_score = 15.0
            result.rsi_ok = True           # ← 하드필터 boolean
            details.append(f"RSI={rsi:.1f}OK(+{rsi_score:.0f})")
        else:
            details.append(f"RSI={rsi:.1f}NG")
    except ValueError:
        details.append("RSI데이터부족")
    result.rsi = rsi_score

    # ── 거래대금/거래량 (15점) ──────────────────────
    vol_score = 0.0
    try:
        vol_ratio = calc_volume_ratio(candles, cfg.volume_lookback)
        if vol_ratio >= cfg.volume_min_ratio:
            vol_score = 15.0
            result.volume_ok = True        # ← 하드필터 boolean
            details.append(f"거래량비율={vol_ratio:.2f}OK(+{vol_score:.0f})")
        else:
            details.append(f"거래량비율={vol_ratio:.2f}NG")
    except Exception:
        details.append("거래량데이터부족")
    result.volume = vol_score

    # ── 스프레드 (10점) ────────────────────────────
    spread_score = 0.0
    if bids and asks:
        bid_price = bids[0][0] if bids else current_price
        ask_price = asks[0][0] if asks else current_price
        spread = calc_spread_pct(bid_price, ask_price)
        if spread <= cfg.max_spread_pct:
            spread_score = 10.0
            result.spread_ok = True        # ← 하드필터 boolean
            details.append(f"스프레드={spread:.4f}OK(+{spread_score:.0f})")
        else:
            details.append(f"스프레드={spread:.4f}NG")
    result.spread = spread_score

    # ── OBI (±5점) ────────────────────────────────
    obi_score = 0.0
    if bids and asks:
        obi = calc_obi(bids, asks, cfg.obi_depth)
        if obi > 0.1:
            obi_score = 5.0
            details.append(f"OBI={obi:.2f}매수우세(+{obi_score:.0f})")
        elif obi < -0.1:
            obi_score = -5.0
            details.append(f"OBI={obi:.2f}매도우세({obi_score:.0f})")
    result.obi = obi_score

    # ── MA 근접도 (5점) ────────────────────────────
    proximity_score = 0.0
    if ma_ref > 0:
        dist = abs(current_price - ma_ref) / ma_ref
        if dist <= 0.005:
            proximity_score = 5.0
        elif dist <= 0.010:
            proximity_score = 2.5
        details.append(f"MA근접={dist:.3f}(+{proximity_score:.0f})")
    result.ma_proximity = proximity_score

    # ── 갭 필터 ────────────────────────────────────
    if prev_close > 0:
        g = gap_pct(candles[0].open if candles else current_price, prev_close)
        if abs(g) > cfg.max_gap_pct:
            result.total = 0.0
            result.detail = f"갭 과대({g:.1%}) — 진입 차단"
            return result

    total = htf_score + cur_score + pullback_score + rsi_score + vol_score + spread_score + obi_score + proximity_score
    result.total = max(0.0, total)
    result.detail = " | ".join(details)
    return result


# ─────────────────────────────────────────────
# 매도 판단
# ─────────────────────────────────────────────

def check_sell_signal(
    *,
    symbol: Symbol,
    candles: list[Candle],
    htf_candles: list[Candle],
    state,                            # PositionState (순환 import 방지로 타입 생략)
    current_price: float,
    cfg: Config,
    hold_sec: float = 0.0,            # 외부에서 계산된 값 우선 사용
    fx_rate: float = 1.0,
) -> SellSignal:
    """
    매도 조건 판단.
    우선순위: 손절/방어 > 브레이크이븐 > 트레일링 > 익절 > 추세이탈 > 타임스탑
    """
    avg_buy_price        = state.avg_buy_price
    max_price_since_entry= state.max_price_since_entry or avg_buy_price
    breakeven_activated  = state.breakeven_activated
    partial_exited       = state.partial_exited
    candles_since_entry  = state.candles_since_entry
    entry_time           = state.entry_time

    # 수수료 결정
    if symbol.market_type == "domestic":
        buy_fee_rate  = cfg.domestic_buy_fee_rate
        sell_fee_rate = cfg.domestic_sell_fee_rate
        tax_rate      = cfg.domestic_tax_rate
    else:
        buy_fee_rate  = cfg.overseas_buy_fee_rate
        sell_fee_rate = cfg.overseas_sell_fee_rate
        tax_rate      = 0.0
    if avg_buy_price <= 0 or current_price <= 0:
        return SellSignal(ok=False, reason="가격 정보 없음")

    # 순손익률 계산
    if symbol.market_type == "domestic":
        net_pnl = calc_domestic_net_pnl_pct(
            current_price, avg_buy_price, buy_fee_rate, sell_fee_rate, tax_rate,
            cfg.slippage_buffer_pct
        )
    else:
        net_pnl = calc_overseas_net_pnl_pct(
            current_price, avg_buy_price, buy_fee_rate, sell_fee_rate,
            cfg.overseas_additional_sell_cost, cfg.slippage_buffer_pct
        )

    gross_pnl = (current_price - avg_buy_price) / avg_buy_price

    # 최소 보유시간 체크 (외부에서 계산된 hold_sec 우선, 없으면 entry_time으로 계산)
    if hold_sec <= 0 and entry_time > 0:
        hold_sec = time.time() - entry_time
    if hold_sec < cfg.min_hold_sec:
        if net_pnl > cfg.stop_loss_pct:
            return SellSignal(ok=False, reason=f"최소보유시간 미충족 ({hold_sec:.0f}/{cfg.min_hold_sec:.0f}초)")

    closes = [c.close for c in candles]

    # ── 1. 고정 손절 ─────────────────────────────
    if net_pnl <= cfg.stop_loss_pct:
        return SellSignal(
            ok=True,
            reason=f"손절 net_pnl={net_pnl:.2%} <= {cfg.stop_loss_pct:.2%}",
            exit_reason="stop_loss",
            aggressive=True,
        )

    # ── 2. ATR 스탑 ──────────────────────────────
    if cfg.use_atr_stop:
        atr = calc_atr(candles, cfg.atr_period)
        if atr > 0:
            atr_stop = avg_buy_price - atr * cfg.atr_stop_multiplier
            if current_price <= atr_stop:
                return SellSignal(
                    ok=True,
                    reason=f"ATR스탑 price={current_price} <= stop={atr_stop:.2f}",
                    exit_reason="stop_loss",
                    aggressive=True,
                )

    # ── 3. 브레이크이븐 ──────────────────────────
    if cfg.use_breakeven_stop and breakeven_activated:
        breakeven_floor = avg_buy_price * (1.0 + cfg.breakeven_buffer_pct)
        if current_price < breakeven_floor:
            return SellSignal(
                ok=True,
                reason=f"브레이크이븐 이탈 price={current_price} < floor={breakeven_floor:.2f}",
                exit_reason="breakeven",
                aggressive=True,
            )

    # ── 4. 트레일링 스탑 ─────────────────────────
    if cfg.use_trailing_stop:
        trailing_activate_price = avg_buy_price * (1.0 + cfg.trailing_activate_pct)
        if max_price_since_entry >= trailing_activate_price and max_price_since_entry > 0:
            trail_floor = max_price_since_entry * (1.0 - cfg.trailing_stop_pct)
            if current_price <= trail_floor:
                return SellSignal(
                    ok=True,
                    reason=f"트레일링스탑 price={current_price} <= trail={trail_floor:.2f}",
                    exit_reason="trailing_stop",
                    aggressive=True,
                )

    # ── 5. 샹들리에 청산 ─────────────────────────
    if cfg.use_chandelier_exit:
        atr = calc_atr(candles, cfg.atr_period)
        if atr > 0:
            chandelier_stop = max_price_since_entry - atr * cfg.chandelier_multiplier
            if current_price <= chandelier_stop:
                return SellSignal(
                    ok=True,
                    reason=f"샹들리에청산 price={current_price} <= stop={chandelier_stop:.2f}",
                    exit_reason="trailing_stop",
                    aggressive=False,
                )

    # ── 6. 고정 익절 ─────────────────────────────
    if net_pnl >= cfg.take_profit_pct:
        return SellSignal(
            ok=True,
            reason=f"익절 net_pnl={net_pnl:.2%} >= {cfg.take_profit_pct:.2%}",
            exit_reason="take_profit",
            aggressive=False,
        )

    # ── 7. ATR 익절 ──────────────────────────────
    if cfg.use_atr_stop:
        atr = calc_atr(candles, cfg.atr_period)
        if atr > 0:
            atr_take = avg_buy_price + atr * cfg.atr_take_multiplier
            if current_price >= atr_take:
                return SellSignal(
                    ok=True,
                    reason=f"ATR익절 price={current_price} >= take={atr_take:.2f}",
                    exit_reason="take_profit",
                    aggressive=False,
                )

    # ── 8. 현재 추세 이탈 ────────────────────────
    if len(closes) >= required_candle_count(cfg.ma_short_period, cfg.ma_long_period):
        short_ma = ma(closes, cfg.ma_short_period, cfg.use_ema)
        long_ma = ma(closes, cfg.ma_long_period, cfg.use_ema)
        if short_ma < long_ma:
            return SellSignal(
                ok=True,
                reason=f"현재추세이탈 short_ma={short_ma:.2f} < long_ma={long_ma:.2f}",
                exit_reason="trend_exit",
                aggressive=False,
            )

    # ── 9. HTF 추세 이탈 ─────────────────────────
    htf_closes = [c.close for c in htf_candles]
    if len(htf_closes) >= required_candle_count(cfg.htf_ma_short_period, cfg.htf_ma_long_period):
        htf_short = ma(htf_closes, cfg.htf_ma_short_period, cfg.use_ema)
        htf_long = ma(htf_closes, cfg.htf_ma_long_period, cfg.use_ema)
        if htf_short < htf_long:
            return SellSignal(
                ok=True,
                reason=f"HTF추세이탈 htf_short={htf_short:.2f} < htf_long={htf_long:.2f}",
                exit_reason="htf_trend_exit",
                aggressive=False,
            )

    # ── 10. 타임 스탑 ────────────────────────────
    if cfg.use_time_stop and candles_since_entry >= cfg.time_stop_candles:
        if net_pnl < cfg.time_stop_min_profit_pct:
            return SellSignal(
                ok=True,
                reason=f"타임스탑 {candles_since_entry}봉 경과 net_pnl={net_pnl:.2%}",
                exit_reason="time_stop",
                aggressive=False,
            )

    return SellSignal(ok=False, reason=f"매도조건미충족 net_pnl={net_pnl:.2%}")


def check_partial_exit(
    *,
    net_pnl: float,
    cfg: Config,
    partial_exited: bool,
) -> bool:
    """부분 익절 조건 확인."""
    if not cfg.use_partial_exit:
        return False
    if partial_exited:
        return False
    return net_pnl >= cfg.partial_exit_pct


def should_activate_breakeven(
    *,
    gross_pnl: float,
    breakeven_activated: bool,
    cfg: Config,
) -> bool:
    """브레이크이븐 활성화 조건 확인."""
    if not cfg.use_breakeven_stop:
        return False
    if breakeven_activated:
        return False
    return gross_pnl >= cfg.breakeven_activate_pct


def classify_exit_reason(reason_str: str) -> ExitReason:
    """매도 사유 문자열 → ExitReason 분류."""
    lower = reason_str.lower()
    if "손절" in lower or "stop_loss" in lower or "atr스탑" in lower:
        return "stop_loss"
    if "부분익절" in lower or "partial" in lower:
        return "partial_exit"
    if "익절" in lower or "take_profit" in lower:
        return "take_profit"
    if "브레이크이븐" in lower or "breakeven" in lower:
        return "breakeven"
    if "트레일링" in lower or "샹들리에" in lower or "trailing" in lower:
        return "trailing_stop"
    if "htf추세" in lower or "htf_trend" in lower:
        return "htf_trend_exit"
    if "현재추세" in lower or "trend_exit" in lower:
        return "trend_exit"
    if "타임스탑" in lower or "time_stop" in lower:
        return "time_stop"
    return "unknown_exit"
