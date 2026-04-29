"""지표 계산 — SMA/EMA/RSI/ATR/OBI + 주식 특화 유틸."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Optional

from .types import Candle


# ─────────────────────────────────────────────
# 캔들 정규화
# ─────────────────────────────────────────────

def normalize_domestic_minute_candle(raw: dict) -> Candle:
    """KIS 국내주식 분봉 응답 → Candle."""
    return Candle(
        open=float(raw.get("stck_oprc", 0) or 0),
        high=float(raw.get("stck_hgpr", 0) or 0),
        low=float(raw.get("stck_lwpr", 0) or 0),
        close=float(raw.get("stck_prpr", 0) or raw.get("stck_clpr", 0) or 0),
        volume=float(raw.get("cntg_vol", 0) or raw.get("stck_vol", 0) or 0),
        trade_value=float(raw.get("acml_tr_pbmn", 0) or 0),
        timestamp=raw.get("stck_bsop_date", "") + raw.get("stck_cntg_hour", ""),
    )


def normalize_domestic_daily_candle(raw: dict) -> Candle:
    """KIS 국내주식 일봉 응답 → Candle."""
    return Candle(
        open=float(raw.get("stck_oprc", 0) or 0),
        high=float(raw.get("stck_hgpr", 0) or 0),
        low=float(raw.get("stck_lwpr", 0) or 0),
        close=float(raw.get("stck_clpr", 0) or 0),
        volume=float(raw.get("acml_vol", 0) or 0),
        trade_value=float(raw.get("acml_tr_pbmn", 0) or 0),
        timestamp=raw.get("stck_bsop_date", ""),
    )


def normalize_overseas_minute_candle(raw: dict) -> Candle:
    """KIS 해외주식 분봉 응답 → Candle."""
    return Candle(
        open=float(raw.get("open", 0) or raw.get("oprc", 0) or 0),
        high=float(raw.get("high", 0) or raw.get("hgpr", 0) or 0),
        low=float(raw.get("low", 0) or raw.get("lwpr", 0) or 0),
        close=float(raw.get("clos", 0) or raw.get("last", 0) or 0),
        volume=float(raw.get("tvol", 0) or 0),
        trade_value=float(raw.get("tamt", 0) or 0),
        timestamp=raw.get("xymd", "") + raw.get("xhms", ""),
    )


def normalize_overseas_daily_candle(raw: dict) -> Candle:
    """KIS 해외주식 일봉 응답 → Candle."""
    return Candle(
        open=float(raw.get("open", 0) or 0),
        high=float(raw.get("high", 0) or 0),
        low=float(raw.get("low", 0) or 0),
        close=float(raw.get("clos", 0) or 0),
        volume=float(raw.get("tvol", 0) or 0),
        trade_value=float(raw.get("tamt", 0) or 0),
        timestamp=raw.get("xymd", ""),
    )


def candles_to_closes(candles: list[Candle]) -> list[float]:
    return [c.close for c in candles]


def candles_to_volumes(candles: list[Candle]) -> list[float]:
    return [c.volume for c in candles]


# ─────────────────────────────────────────────
# 이동평균
# ─────────────────────────────────────────────

def sma(values: list[float], period: int) -> float:
    if len(values) < period:
        raise ValueError(f"SMA 계산 데이터 부족: need={period}, got={len(values)}")
    return sum(values[-period:]) / period


def sma_prev(values: list[float], period: int) -> float:
    if len(values) < period + 1:
        raise ValueError(f"SMA 이전값 데이터 부족: need={period + 1}, got={len(values)}")
    return sum(values[-period - 1:-1]) / period


def ema(values: list[float], period: int) -> float:
    if len(values) < period:
        raise ValueError(f"EMA 데이터 부족: need={period}, got={len(values)}")
    k = 2.0 / (period + 1)
    result = sum(values[:period]) / period
    for v in values[period:]:
        result = v * k + result * (1.0 - k)
    return result


def ema_prev(values: list[float], period: int) -> float:
    if len(values) < period + 1:
        raise ValueError(f"EMA 이전값 데이터 부족: need={period + 1}, got={len(values)}")
    return ema(values[:-1], period)


def ma(values: list[float], period: int, use_ema: bool = True) -> float:
    return ema(values, period) if use_ema else sma(values, period)


def ma_prev(values: list[float], period: int, use_ema: bool = True) -> float:
    return ema_prev(values, period) if use_ema else sma_prev(values, period)


# ─────────────────────────────────────────────
# RSI
# ─────────────────────────────────────────────

def calc_rsi_wilder(closes: list[float], period: int) -> float:
    if len(closes) < period + 1:
        raise ValueError(f"RSI 데이터 부족: need={period + 1}, got={len(closes)}")
    gains, losses = [], []
    for i in range(1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


# ─────────────────────────────────────────────
# ATR
# ─────────────────────────────────────────────

def calc_atr(candles: list[Candle], period: int = 14) -> float:
    """Wilder 평활 ATR."""
    if len(candles) < period + 1:
        return 0.0
    true_ranges: list[float] = []
    for i in range(1, len(candles)):
        high = candles[i].high
        low = candles[i].low
        prev_close = candles[i - 1].close
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        true_ranges.append(tr)
    atr_val = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        atr_val = (atr_val * (period - 1) + tr) / period
    return atr_val


# ─────────────────────────────────────────────
# OBI (Orderbook Imbalance)
# ─────────────────────────────────────────────

def calc_obi_from_kis(output: dict, depth: int = 5) -> float:
    """
    KIS 국내주식 호가 응답 output에서 OBI 계산.
    output 예시 필드: bidp_rsqn1~10 (매수잔량), askp_rsqn1~10 (매도잔량)
    """
    bid_total = 0.0
    ask_total = 0.0
    for i in range(1, depth + 1):
        bid_price = float(output.get(f"bidp{i}", 0) or 0)
        bid_qty = float(output.get(f"bidp_rsqn{i}", 0) or 0)
        ask_price = float(output.get(f"askp{i}", 0) or 0)
        ask_qty = float(output.get(f"askp_rsqn{i}", 0) or 0)
        bid_total += bid_price * bid_qty
        ask_total += ask_price * ask_qty
    total = bid_total + ask_total
    return (bid_total - ask_total) / total if total > 0 else 0.0


def calc_obi(bids: list[tuple[float, float]], asks: list[tuple[float, float]], depth: int = 5) -> float:
    """정규화된 (price, size) 형식 호가에서 OBI 계산."""
    bid_total = sum(p * s for p, s in bids[:depth])
    ask_total = sum(p * s for p, s in asks[:depth])
    total = bid_total + ask_total
    return (bid_total - ask_total) / total if total > 0 else 0.0


# ─────────────────────────────────────────────
# 거래량 비율
# ─────────────────────────────────────────────

def calc_volume_ratio(candles: list[Candle], lookback: int = 20) -> float:
    """현재 봉 거래량 / 최근 N봉 평균 거래량."""
    if len(candles) < lookback + 1:
        return 0.0
    recent_vols = [c.volume for c in candles[-(lookback + 1):-1]]
    avg_vol = sum(recent_vols) / len(recent_vols) if recent_vols else 0.0
    current_vol = candles[-1].volume
    if avg_vol <= 0:
        return 0.0
    return current_vol / avg_vol


# ─────────────────────────────────────────────
# 스프레드
# ─────────────────────────────────────────────

def calc_spread_pct(bid: float, ask: float) -> float:
    if bid <= 0 or ask <= 0:
        return 1.0
    mid = (bid + ask) / 2
    return (ask - bid) / mid if mid > 0 else 1.0


# ─────────────────────────────────────────────
# 주식 특화 유틸
# ─────────────────────────────────────────────

def get_domestic_tick_size(price: float) -> int:
    """
    국내주식 호가 단위 반환.
    KRX 호가 단위 테이블 기준 (2023년 기준).
    TODO: ETF/ETN/선물 등은 별도 테이블 적용 필요
    """
    if price < 1_000:
        return 1
    elif price < 5_000:
        return 5
    elif price < 10_000:
        return 10
    elif price < 50_000:
        return 50
    elif price < 100_000:
        return 100
    elif price < 500_000:
        return 500
    else:
        return 1_000


def round_to_tick(price: float, market_type: str = "domestic") -> float:
    """주문 가격을 호가 단위로 내림."""
    if market_type == "domestic":
        tick = get_domestic_tick_size(price)
        return float(int(price // tick) * tick)
    else:
        # 해외주식: USD 소수점 2자리
        return float(Decimal(str(price)).quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def calc_buy_qty(amount: float, price: float, market_type: str = "domestic") -> int:
    """매수 가능 수량 계산 (소수점 버림)."""
    if price <= 0 or amount <= 0:
        return 0
    return int(amount // price)


def calc_domestic_net_pnl_pct(
    current_price: float,
    avg_buy_price: float,
    buy_fee_rate: float,
    sell_fee_rate: float,
    tax_rate: float,
    slippage: float = 0.0,
) -> float:
    """
    국내주식 순손익률 (수수료 + 세금 + 슬리피지 반영).
    세금은 매도금액 기준으로 부과됩니다.
    """
    if current_price <= 0 or avg_buy_price <= 0:
        return 0.0
    sell_net = current_price * (1.0 - sell_fee_rate - tax_rate - slippage)
    buy_total = avg_buy_price * (1.0 + buy_fee_rate)
    return (sell_net / buy_total) - 1.0


def calc_overseas_net_pnl_pct(
    current_price: float,
    avg_buy_price: float,
    buy_fee_rate: float,
    sell_fee_rate: float,
    additional_sell_cost: float = 0.0,
    slippage: float = 0.0,
) -> float:
    """
    해외주식 순손익률 (수수료 + 기타 비용 반영).
    환율 변동은 별도 계산.
    """
    if current_price <= 0 or avg_buy_price <= 0:
        return 0.0
    sell_net = current_price * (1.0 - sell_fee_rate - additional_sell_cost - slippage)
    buy_total = avg_buy_price * (1.0 + buy_fee_rate)
    return (sell_net / buy_total) - 1.0


def calc_position_value_krw(
    quantity: float,
    current_price: float,
    fx_rate: float = 1.0,
) -> float:
    """포지션 원화 평가금액."""
    return quantity * current_price * fx_rate


def age_seconds(created_at_str: str) -> float:
    """주문 생성 시각 문자열 → 경과 초."""
    if not created_at_str:
        return 0.0
    try:
        dt = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        return max(0.0, (now - dt.astimezone(timezone.utc)).total_seconds())
    except Exception:
        return 0.0


def has_young_order(orders: list[dict], min_age_sec: float) -> bool:
    """주문 목록 중 min_age_sec 미만인 주문이 있으면 True."""
    for o in orders:
        created = o.get("ord_dt", "") + o.get("ord_tmd", "")
        # KIS 주문 시각 형식: YYYYMMDD + HHMMSS → ISO 변환 필요
        # TODO: KIS 주문 생성 시각 필드명 확인 후 정확한 파싱 구현
        if age_seconds(o.get("created_at", "")) < min_age_sec:
            return True
    return False


def required_candle_count(
    ma_short: int, ma_long: int, rsi_period: Optional[int] = None
) -> int:
    required = max(ma_short, ma_long) + 1
    if rsi_period is not None:
        required = max(required, rsi_period + 1)
    return required


def gap_pct(open_price: float, prev_close: float) -> float:
    """장 시작 갭 비율."""
    if prev_close <= 0:
        return 0.0
    return (open_price - prev_close) / prev_close
