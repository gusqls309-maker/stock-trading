"""공통 타입 정의 — dataclass / TypedDict."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional


# ─────────────────────────────────────────────
# 열거형 상수
# ─────────────────────────────────────────────
MarketType = Literal["domestic", "overseas"]
Exchange = Literal["KRX", "NASD", "NYSE", "AMEX", "SEHK", "TKSE", "XHKG"]
Currency = Literal["KRW", "USD", "HKD", "JPY"]
OrderSide = Literal["buy", "sell"]
OrderMode = Literal["signal", "test", "live"]
EnvType = Literal["paper", "live"]
ExitReason = Literal[
    "take_profit",
    "stop_loss",
    "partial_exit",
    "trend_exit",
    "htf_trend_exit",
    "breakeven",
    "trailing_stop",
    "time_stop",
    "unknown_exit",
]


# ─────────────────────────────────────────────
# 종목 식별자
# ─────────────────────────────────────────────
@dataclass
class Symbol:
    """종목 식별자 — 국내/해외 공통."""
    market_type: MarketType
    exchange: Exchange
    code: str            # 005930 / AAPL
    name: str = ""
    currency: Currency = "KRW"

    @property
    def key(self) -> str:
        """고유 키: KRX:005930 / NASD:AAPL"""
        return f"{self.exchange}:{self.code}"

    def __hash__(self) -> int:
        return hash(self.key)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Symbol):
            return False
        return self.key == other.key


# ─────────────────────────────────────────────
# 시세 / 호가 / 캔들
# ─────────────────────────────────────────────
@dataclass
class Quote:
    symbol: Symbol
    price: float
    bid_price: float
    ask_price: float
    spread_pct: float
    volume: float
    trade_value: float       # 거래대금
    change_pct: float        # 전일 대비 등락률
    prev_close: float
    high_price: float
    low_price: float
    open_price: float
    timestamp: str = ""


@dataclass
class Candle:
    """정규화된 분봉/일봉."""
    open: float
    high: float
    low: float
    close: float
    volume: float
    trade_value: float
    timestamp: str           # ISO8601


@dataclass
class Orderbook:
    symbol: Symbol
    bids: list[tuple[float, float]]   # (price, size)
    asks: list[tuple[float, float]]
    timestamp: str = ""


# ─────────────────────────────────────────────
# 포지션 스냅샷
# ─────────────────────────────────────────────
@dataclass
class PositionSnapshot:
    symbol: Symbol
    quantity_total: float
    quantity_available: float
    quantity_locked: float
    avg_buy_price: float
    current_price: float
    position_value: float       # 평가금액 (원화 환산)
    position_value_foreign: float = 0.0   # 외화 평가금액
    gross_pnl_pct: float = 0.0
    net_pnl_pct: float = 0.0
    estimated_fee: float = 0.0
    estimated_tax: float = 0.0
    fx_rate: float = 1.0        # 환율 (KRW/외화)

    @property
    def has_position(self) -> bool:
        return self.quantity_total > 0


# ─────────────────────────────────────────────
# 주문 스냅샷 / 결과
# ─────────────────────────────────────────────
@dataclass
class OrderSnapshot:
    """미체결 주문 스냅샷."""
    symbol: Symbol
    side: OrderSide
    order_no: str            # ODNO
    original_order_no: str = ""      # 원주문번호 (ORGN_ODNO)
    krx_fwdg_ord_orgno: str = ""     # (#4) KRX_FWDG_ORD_ORGNO — 취소/정정 시 필요
    order_date: str = ""     # 주문일자 YYYYMMDD
    price: float = 0.0
    quantity: float = 0.0
    filled_quantity: float = 0.0
    remaining_quantity: float = 0.0
    status: str = "open"
    created_at: str = ""
    bot_order_id: str = ""

    @property
    def is_filled(self) -> bool:
        return self.status == "filled"

    @property
    def is_open(self) -> bool:
        return self.status in ("open", "partial")


@dataclass
class OrderResult:
    """주문 실행 결과."""
    success: bool
    symbol: Symbol
    side: OrderSide
    order_no: str = ""               # ODNO (주문번호)
    original_order_no: str = ""      # 원주문번호 (정정/취소용 ORGN_ODNO)
    krx_fwdg_ord_orgno: str = ""     # (#4) KRX 전송 원주문 조직번호 — 취소/정정 시 별도 필요
    order_date: str = ""
    price: float = 0.0
    quantity: float = 0.0
    bot_order_id: str = ""
    error_code: str = ""
    error_msg: str = ""
    raw_response: dict = field(default_factory=dict)


# ─────────────────────────────────────────────
# 매수 가능 정보
# ─────────────────────────────────────────────
@dataclass
class BuyableInfo:
    symbol: Symbol
    buyable_cash: float       # 매수 가능 금액 (원화 또는 외화)
    buyable_qty: int          # 매수 가능 수량
    fee_rate: float = 0.0
    currency: Currency = "KRW"


# ─────────────────────────────────────────────
# 진입 점수 / 전략 판단
# ─────────────────────────────────────────────
@dataclass
class ScoreResult:
    symbol: Symbol
    total: float
    htf_trend: float = 0.0
    cur_trend: float = 0.0
    pullback: float = 0.0
    rsi: float = 0.0
    volume: float = 0.0
    spread: float = 0.0
    obi: float = 0.0
    ma_proximity: float = 0.0
    detail: str = ""

    # 하드필터 boolean — buy_ok 최종 판단에 명시적으로 사용 (#13-3)
    htf_trend_ok: bool = False   # HTF 추세 양호 (htf_short > htf_long)
    cur_trend_ok: bool = False   # 현재 추세 양호 (short_ma > long_ma)
    pullback_ok: bool  = False   # 눌림목 조건 충족
    rsi_ok: bool       = False   # RSI 범위 이내
    volume_ok: bool    = False   # 거래량 비율 충족
    spread_ok: bool    = False   # 스프레드 기준 이내


@dataclass
class SellSignal:
    ok: bool
    reason: str
    exit_reason: ExitReason = "unknown_exit"
    aggressive: bool = False    # True이면 시장가/최우선 지정가 사용


# ─────────────────────────────────────────────
# 계좌 잔고 요약
# ─────────────────────────────────────────────
@dataclass
class AccountSummary:
    krw_balance: float = 0.0
    krw_locked: float = 0.0
    usd_balance: float = 0.0
    total_eval_krw: float = 0.0
    positions: list[PositionSnapshot] = field(default_factory=list)
