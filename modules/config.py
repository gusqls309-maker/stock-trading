"""설정 관리 — 환경변수(.env) 기반."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except ImportError:
    pass  # python-dotenv 없어도 OS 환경변수로 동작


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _env_bool(key: str, default: bool = False) -> bool:
    val = _env(key).lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def _env_int(key: str, default: int = 0) -> int:
    try:
        return int(_env(key, str(default)))
    except ValueError:
        return default


def _env_float(key: str, default: float = 0.0) -> float:
    try:
        return float(_env(key, str(default)))
    except ValueError:
        return default


def _env_list(key: str, default: str = "") -> list[str]:
    raw = _env(key, default)
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class Config:
    # ── 실행 환경 ───────────────────────────────────────────
    env: str = "paper"           # paper / live
    order_mode: str = "signal"   # signal / test / live
    market_scope: str = "domestic"  # domestic / overseas / both
    confirm_live: bool = False   # live 실행 확인

    # ── KIS 인증 ────────────────────────────────────────────
    kis_app_key: str = ""
    kis_app_secret: str = ""
    kis_account_no: str = ""
    kis_account_product_code: str = "01"
    kis_base_url_paper: str = "https://openapivts.koreainvestment.com:9443"
    kis_base_url_live: str = "https://openapi.koreainvestment.com:9443"
    kis_websocket_url_paper: str = "ws://ops.koreainvestment.com:31000"
    kis_websocket_url_live: str = "ws://ops.koreainvestment.com:21000"

    # ── 국내주식 ────────────────────────────────────────────
    domestic_enabled: bool = True
    domestic_fixed_symbols: list[str] = field(default_factory=list)
    domestic_use_dynamic_symbols: bool = True
    domestic_top_n: int = 5
    domestic_include_etf: bool = False
    domestic_min_trade_value_krw: float = 50_000_000_000
    domestic_min_price: float = 1_000
    domestic_max_price: float = 500_000
    domestic_max_daily_range_pct: float = 0.20
    domestic_exclude_warning: bool = True
    domestic_exclude_halt: bool = True
    domestic_exclude_management: bool = True
    domestic_excluded_symbols: list[str] = field(default_factory=list)
    domestic_dynamic_scan_limit: int = 200   # (#10) 동적 종목 스캔 최대 후보 수 (API 부하 제한)

    # ── 해외주식 ────────────────────────────────────────────
    overseas_enabled: bool = False
    overseas_fixed_symbols: list[str] = field(default_factory=list)  # "NASD:AAPL" 형식
    overseas_use_dynamic_symbols: bool = False
    overseas_watchlist_file: str = "data/overseas_watchlist.csv"
    overseas_exchanges: list[str] = field(default_factory=lambda: ["NASD", "NYSE", "AMEX"])
    overseas_min_volume: float = 1_000_000
    overseas_min_price_usd: float = 5.0
    overseas_max_price_usd: float = 2_000.0
    overseas_max_daily_range_pct: float = 0.15
    overseas_use_premarket: bool = False
    overseas_use_aftermarket: bool = False
    overseas_use_daytime_trading: bool = False
    overseas_excluded_symbols: list[str] = field(default_factory=list)

    # ── 포지션 / 자금 ───────────────────────────────────────
    max_active_positions: int = 3
    domestic_max_active_positions: int = 3
    overseas_max_active_positions: int = 0
    # (#7) 재시작 시 기존 보유 종목 자동 채택
    # True: 잔고에 있지만 bot_state에 없는 종목을 상태 생성하여 관리 시작
    # 주의: 진입 시각 불명이므로 MIN_HOLD_SEC/타임스탑은 재시작 시점부터 적용
    adopt_existing_positions: bool = False
    domestic_buy_krw_amount: float = 100_000
    overseas_buy_usd_amount: float = 50.0
    use_atr_position_sizing: bool = False
    risk_per_trade_krw: float = 10_000
    risk_per_trade_usd: float = 5.0

    # ── 수수료 / 세금 ───────────────────────────────────────
    domestic_buy_fee_rate: float = 0.00015
    domestic_sell_fee_rate: float = 0.00015
    domestic_tax_rate: float = 0.0020        # 증권거래세 (매도 시 부과)
    domestic_etf_tax_rate: float = 0.0
    overseas_buy_fee_rate: float = 0.0025
    overseas_sell_fee_rate: float = 0.0025
    overseas_additional_sell_cost: float = 0.0000278
    slippage_buffer_pct: float = 0.0005

    @property
    def domestic_sell_tax_rate(self) -> float:
        """domestic_tax_rate의 별칭 — 코드 가독성을 위해 제공."""
        return self.domestic_tax_rate

    # ── 익절 / 손절 ─────────────────────────────────────────
    take_profit_pct: float = 0.020
    stop_loss_pct: float = -0.010
    min_net_profit_pct: float = 0.0010
    min_hold_sec: float = 300

    # ── 부분 익절 ───────────────────────────────────────────
    use_partial_exit: bool = True
    partial_exit_pct: float = 0.012
    partial_exit_ratio: float = 0.5

    # ── 브레이크이븐 ────────────────────────────────────────
    use_breakeven_stop: bool = True
    breakeven_activate_pct: float = 0.010
    breakeven_buffer_pct: float = 0.003

    # ── 트레일링 스탑 ───────────────────────────────────────
    use_trailing_stop: bool = True
    trailing_activate_pct: float = 0.015
    trailing_stop_pct: float = 0.008

    # ── ATR / 샹들리에 ──────────────────────────────────────
    use_atr_stop: bool = False
    atr_period: int = 14
    atr_stop_multiplier: float = 2.0
    atr_take_multiplier: float = 3.0
    use_chandelier_exit: bool = False
    chandelier_multiplier: float = 2.0

    # ── 타임 스탑 ───────────────────────────────────────────
    use_time_stop: bool = False
    time_stop_candles: int = 24
    time_stop_min_profit_pct: float = 0.003

    # ── 지표 / 전략 ─────────────────────────────────────────
    candle_unit: int = 5
    candle_count: int = 200
    htf_candle_unit: int = 60
    htf_candle_count: int = 200
    ma_short_period: int = 15
    ma_long_period: int = 50
    htf_ma_short_period: int = 15
    htf_ma_long_period: int = 50
    use_ema: bool = True
    rsi_period: int = 14
    rsi_buy_min: float = 28.0
    rsi_buy_max: float = 78.0
    pullback_max_below_ma_pct: float = 0.020
    pullback_max_above_ma_pct: float = 0.010
    volume_lookback: int = 20
    volume_min_ratio: float = 0.60
    max_spread_pct: float = 0.0020
    obi_depth: int = 5
    min_entry_score: float = 60.0
    buy_cancel_score_ratio: float = 0.85
    buy_min_order_age_sec: float = 15.0

    # 갭 / 장시간 필터
    block_new_entry_first_min: int = 10
    no_new_entry_before_close_min: int = 10
    max_gap_pct: float = 0.050

    # ── 리스크 관리 ─────────────────────────────────────────
    cooldown_after_exit_sec: float = 3600
    cooldown_after_stop_loss_sec: float = 10800
    circuit_breaker_enabled: bool = True
    circuit_breaker_max_stops: int = 2
    circuit_breaker_window_sec: float = 3600
    circuit_breaker_cooldown_sec: float = 10800
    per_symbol_loss_block_enabled: bool = True
    per_symbol_max_consecutive_loss: int = 2
    per_symbol_block_sec: float = 21600
    quick_loss_block_enabled: bool = True
    quick_loss_threshold_sec: float = 900
    quick_loss_max_count: int = 2
    quick_loss_window_sec: float = 3600
    daily_max_loss_krw: float = 50_000
    daily_max_loss_usd: float = 50.0
    daily_max_trades: int = 20

    # ── 장 운영 시간 ────────────────────────────────────────
    domestic_regular_start: str = "09:00"
    domestic_regular_end: str = "15:30"
    cancel_open_orders_before_close: bool = True
    cancel_min_before_close: int = 3
    us_regular_start: str = "09:30"
    us_regular_end: str = "16:00"
    us_timezone: str = "America/New_York"

    # ── 캐시 / 루프 ─────────────────────────────────────────
    poll_interval_sec: float = 3.0
    market_info_refresh_sec: int = 600
    balance_cache_sec: float = 3.0
    order_cache_sec: float = 3.0
    candle_min_interval_sec: float = 0.5
    refresh_candles_only_on_new_bucket: bool = True
    # (#3) 일별체결 조회 주기 — 너무 잦으면 API 부하
    fill_check_interval_sec: float = 10.0
    # (#5-2) pending_buy 자동 만료 시간 (초) — 장 마감 취소된 주문 정리
    pending_buy_expire_sec: float = 1800.0
    chance_cache_ttl_sec: int = 300

    # ── 로그 / 파일 ─────────────────────────────────────────
    status_csv_file: str = "logs/status_log.csv"
    trade_csv_file: str = "logs/trade_log.csv"
    bot_state_file: str = "logs/bot_state.json"
    log_file: str = "logs/stock_auto_trade.log"
    console_clear_each_loop: bool = True
    use_smooth_refresh: bool = True

    # ── WFA ─────────────────────────────────────────────────
    auto_wfa_enabled: bool = False
    auto_wfa_apply_params: bool = False
    auto_wfa_interval_hours: float = 168.0
    auto_wfa_symbol: str = "005930"
    auto_wfa_market_type: str = "domestic"
    auto_wfa_exchange: str = "KRX"

    # ────────────────────────────────────────────────────────

    @classmethod
    def from_env(cls) -> "Config":
        c = cls()

        c.env = _env("ENV", "paper").lower()
        c.order_mode = _env("ORDER_MODE", "signal").lower()
        c.market_scope = _env("MARKET_SCOPE", "domestic").lower()
        c.confirm_live = _env_bool("CONFIRM_LIVE", False)

        c.kis_app_key = _env("KIS_APP_KEY")
        c.kis_app_secret = _env("KIS_APP_SECRET")
        c.kis_account_no = _env("KIS_ACCOUNT_NO")
        c.kis_account_product_code = _env("KIS_ACCOUNT_PRODUCT_CODE", "01")
        c.kis_base_url_paper = _env("KIS_BASE_URL_PAPER", cls.kis_base_url_paper)
        c.kis_base_url_live = _env("KIS_BASE_URL_LIVE", cls.kis_base_url_live)
        c.kis_websocket_url_paper = _env("KIS_WEBSOCKET_URL_PAPER", cls.kis_websocket_url_paper)
        c.kis_websocket_url_live = _env("KIS_WEBSOCKET_URL_LIVE", cls.kis_websocket_url_live)

        c.domestic_enabled = _env_bool("DOMESTIC_ENABLED", True)
        c.domestic_fixed_symbols = _env_list("DOMESTIC_FIXED_SYMBOLS")
        c.domestic_use_dynamic_symbols = _env_bool("DOMESTIC_USE_DYNAMIC_SYMBOLS", True)
        c.domestic_top_n = _env_int("DOMESTIC_TOP_N", 5)
        c.domestic_include_etf = _env_bool("DOMESTIC_INCLUDE_ETF", False)
        c.domestic_min_trade_value_krw = _env_float("DOMESTIC_MIN_TRADE_VALUE_KRW", 50_000_000_000)
        c.domestic_min_price = _env_float("DOMESTIC_MIN_PRICE", 1_000)
        c.domestic_max_price = _env_float("DOMESTIC_MAX_PRICE", 500_000)
        c.domestic_max_daily_range_pct = _env_float("DOMESTIC_MAX_DAILY_RANGE_PCT", 0.20)
        c.domestic_exclude_warning = _env_bool("DOMESTIC_EXCLUDE_WARNING", True)
        c.domestic_exclude_halt = _env_bool("DOMESTIC_EXCLUDE_HALT", True)
        c.domestic_exclude_management = _env_bool("DOMESTIC_EXCLUDE_MANAGEMENT", True)
        c.domestic_excluded_symbols = _env_list("DOMESTIC_EXCLUDED_SYMBOLS")
        c.domestic_dynamic_scan_limit = _env_int("DOMESTIC_DYNAMIC_SCAN_LIMIT", 200)

        c.overseas_enabled = _env_bool("OVERSEAS_ENABLED", False)
        # "NASD:AAPL,NASD:MSFT" 형식으로 저장
        c.overseas_fixed_symbols = _env_list("OVERSEAS_FIXED_SYMBOLS")
        c.overseas_use_dynamic_symbols = _env_bool("OVERSEAS_USE_DYNAMIC_SYMBOLS", False)
        c.overseas_watchlist_file = _env("OVERSEAS_WATCHLIST_FILE", "data/overseas_watchlist.csv")
        c.overseas_exchanges = _env_list("OVERSEAS_EXCHANGES") or ["NASD", "NYSE", "AMEX"]
        c.overseas_min_volume = _env_float("OVERSEAS_MIN_VOLUME", 1_000_000)
        c.overseas_min_price_usd = _env_float("OVERSEAS_MIN_PRICE_USD", 5.0)
        c.overseas_max_price_usd = _env_float("OVERSEAS_MAX_PRICE_USD", 2_000.0)
        c.overseas_max_daily_range_pct = _env_float("OVERSEAS_MAX_DAILY_RANGE_PCT", 0.15)
        c.overseas_use_premarket = _env_bool("OVERSEAS_USE_PREMARKET", False)
        c.overseas_use_aftermarket = _env_bool("OVERSEAS_USE_AFTERMARKET", False)
        c.overseas_use_daytime_trading = _env_bool("OVERSEAS_USE_DAYTIME_TRADING", False)
        c.overseas_excluded_symbols = _env_list("OVERSEAS_EXCLUDED_SYMBOLS")

        c.max_active_positions = _env_int("MAX_ACTIVE_POSITIONS", 3)
        c.domestic_max_active_positions = _env_int("DOMESTIC_MAX_ACTIVE_POSITIONS", 3)
        c.adopt_existing_positions = _env_bool("ADOPT_EXISTING_POSITIONS", False)
        c.overseas_max_active_positions = _env_int("OVERSEAS_MAX_ACTIVE_POSITIONS", 0)
        c.domestic_buy_krw_amount = _env_float("DOMESTIC_BUY_KRW_AMOUNT", 100_000)
        c.overseas_buy_usd_amount = _env_float("OVERSEAS_BUY_USD_AMOUNT", 50.0)
        c.use_atr_position_sizing = _env_bool("USE_ATR_POSITION_SIZING", False)
        c.risk_per_trade_krw = _env_float("RISK_PER_TRADE_KRW", 10_000)
        c.risk_per_trade_usd = _env_float("RISK_PER_TRADE_USD", 5.0)

        c.domestic_buy_fee_rate = _env_float("DOMESTIC_BUY_FEE_RATE", 0.00015)
        c.domestic_sell_fee_rate = _env_float("DOMESTIC_SELL_FEE_RATE", 0.00015)
        c.domestic_tax_rate = _env_float("DOMESTIC_TAX_RATE", 0.0020)
        c.domestic_etf_tax_rate = _env_float("DOMESTIC_ETF_TAX_RATE", 0.0)
        c.overseas_buy_fee_rate = _env_float("OVERSEAS_BUY_FEE_RATE", 0.0025)
        c.overseas_sell_fee_rate = _env_float("OVERSEAS_SELL_FEE_RATE", 0.0025)
        c.overseas_additional_sell_cost = _env_float("OVERSEAS_ADDITIONAL_SELL_COST", 0.0000278)
        c.slippage_buffer_pct = _env_float("SLIPPAGE_BUFFER_PCT", 0.0005)

        c.take_profit_pct = _env_float("TAKE_PROFIT_PCT", 0.020)
        c.stop_loss_pct = _env_float("STOP_LOSS_PCT", -0.010)
        c.min_net_profit_pct = _env_float("MIN_NET_PROFIT_PCT", 0.0010)
        c.min_hold_sec = _env_float("MIN_HOLD_SEC", 300)

        c.use_partial_exit = _env_bool("USE_PARTIAL_EXIT", True)
        c.partial_exit_pct = _env_float("PARTIAL_EXIT_PCT", 0.012)
        c.partial_exit_ratio = _env_float("PARTIAL_EXIT_RATIO", 0.5)

        c.use_breakeven_stop = _env_bool("USE_BREAKEVEN_STOP", True)
        c.breakeven_activate_pct = _env_float("BREAKEVEN_ACTIVATE_PCT", 0.010)
        c.breakeven_buffer_pct = _env_float("BREAKEVEN_BUFFER_PCT", 0.003)

        c.use_trailing_stop = _env_bool("USE_TRAILING_STOP", True)
        c.trailing_activate_pct = _env_float("TRAILING_ACTIVATE_PCT", 0.015)
        c.trailing_stop_pct = _env_float("TRAILING_STOP_PCT", 0.008)

        c.use_atr_stop = _env_bool("USE_ATR_STOP", False)
        c.atr_period = _env_int("ATR_PERIOD", 14)
        c.atr_stop_multiplier = _env_float("ATR_STOP_MULTIPLIER", 2.0)
        c.atr_take_multiplier = _env_float("ATR_TAKE_MULTIPLIER", 3.0)
        c.use_chandelier_exit = _env_bool("USE_CHANDELIER_EXIT", False)
        c.chandelier_multiplier = _env_float("CHANDELIER_MULTIPLIER", 2.0)

        c.use_time_stop = _env_bool("USE_TIME_STOP", False)
        c.time_stop_candles = _env_int("TIME_STOP_CANDLES", 24)
        c.time_stop_min_profit_pct = _env_float("TIME_STOP_MIN_PROFIT_PCT", 0.003)

        c.candle_unit = _env_int("CANDLE_UNIT", 5)
        c.candle_count = _env_int("CANDLE_COUNT", 200)
        c.htf_candle_unit = _env_int("HTF_CANDLE_UNIT", 60)
        c.htf_candle_count = _env_int("HTF_CANDLE_COUNT", 200)
        c.ma_short_period = _env_int("MA_SHORT_PERIOD", 15)
        c.ma_long_period = _env_int("MA_LONG_PERIOD", 50)
        c.htf_ma_short_period = _env_int("HTF_MA_SHORT_PERIOD", 15)
        c.htf_ma_long_period = _env_int("HTF_MA_LONG_PERIOD", 50)
        c.use_ema = _env_bool("USE_EMA", True)
        c.rsi_period = _env_int("RSI_PERIOD", 14)
        c.rsi_buy_min = _env_float("RSI_BUY_MIN", 28.0)
        c.rsi_buy_max = _env_float("RSI_BUY_MAX", 78.0)
        c.pullback_max_below_ma_pct = _env_float("PULLBACK_MAX_BELOW_MA_PCT", 0.020)
        c.pullback_max_above_ma_pct = _env_float("PULLBACK_MAX_ABOVE_MA_PCT", 0.010)
        c.volume_lookback = _env_int("VOLUME_LOOKBACK", 20)
        c.volume_min_ratio = _env_float("VOLUME_MIN_RATIO", 0.60)
        c.max_spread_pct = _env_float("MAX_SPREAD_PCT", 0.0020)
        c.obi_depth = _env_int("OBI_DEPTH", 5)
        c.min_entry_score = _env_float("MIN_ENTRY_SCORE", 60.0)
        c.buy_cancel_score_ratio = _env_float("BUY_CANCEL_SCORE_RATIO", 0.85)
        c.buy_min_order_age_sec = _env_float("BUY_MIN_ORDER_AGE_SEC", 15.0)

        c.block_new_entry_first_min = _env_int("BLOCK_NEW_ENTRY_FIRST_MIN", 10)
        c.no_new_entry_before_close_min = _env_int("NO_NEW_ENTRY_BEFORE_CLOSE_MIN", 10)
        c.max_gap_pct = _env_float("MAX_GAP_PCT", 0.050)

        c.cooldown_after_exit_sec = _env_float("COOLDOWN_AFTER_EXIT_SEC", 3600)
        c.cooldown_after_stop_loss_sec = _env_float("COOLDOWN_AFTER_STOP_LOSS_SEC", 10800)
        c.circuit_breaker_enabled = _env_bool("CIRCUIT_BREAKER_ENABLED", True)
        c.circuit_breaker_max_stops = _env_int("CIRCUIT_BREAKER_MAX_STOPS", 2)
        c.circuit_breaker_window_sec = _env_float("CIRCUIT_BREAKER_WINDOW_SEC", 3600)
        c.circuit_breaker_cooldown_sec = _env_float("CIRCUIT_BREAKER_COOLDOWN_SEC", 10800)
        c.per_symbol_loss_block_enabled = _env_bool("PER_SYMBOL_LOSS_BLOCK_ENABLED", True)
        c.per_symbol_max_consecutive_loss = _env_int("PER_SYMBOL_MAX_CONSECUTIVE_LOSS", 2)
        c.per_symbol_block_sec = _env_float("PER_SYMBOL_BLOCK_SEC", 21600)
        c.quick_loss_block_enabled = _env_bool("QUICK_LOSS_BLOCK_ENABLED", True)
        c.quick_loss_threshold_sec = _env_float("QUICK_LOSS_THRESHOLD_SEC", 900)
        c.quick_loss_max_count = _env_int("QUICK_LOSS_MAX_COUNT", 2)
        c.quick_loss_window_sec = _env_float("QUICK_LOSS_WINDOW_SEC", 3600)
        c.daily_max_loss_krw = _env_float("DAILY_MAX_LOSS_KRW", 50_000)
        c.daily_max_loss_usd = _env_float("DAILY_MAX_LOSS_USD", 50.0)
        c.daily_max_trades = _env_int("DAILY_MAX_TRADES", 20)

        c.domestic_regular_start = _env("DOMESTIC_REGULAR_START", "09:00")
        c.domestic_regular_end = _env("DOMESTIC_REGULAR_END", "15:30")
        c.cancel_open_orders_before_close = _env_bool("CANCEL_OPEN_ORDERS_BEFORE_CLOSE", True)
        c.cancel_min_before_close = _env_int("CANCEL_MIN_BEFORE_CLOSE", 3)
        c.us_regular_start = _env("US_REGULAR_START", "09:30")
        c.us_regular_end = _env("US_REGULAR_END", "16:00")
        c.us_timezone = _env("US_TIMEZONE", "America/New_York")

        c.poll_interval_sec = _env_float("POLL_INTERVAL_SEC", 3.0)
        c.fill_check_interval_sec = _env_float("FILL_CHECK_INTERVAL_SEC", 10.0)
        c.pending_buy_expire_sec  = _env_float("PENDING_BUY_EXPIRE_SEC", 1800.0)
        c.market_info_refresh_sec = _env_int("MARKET_INFO_REFRESH_SEC", 600)
        c.balance_cache_sec = _env_float("BALANCE_CACHE_SEC", 3.0)
        c.order_cache_sec = _env_float("ORDER_CACHE_SEC", 3.0)
        c.candle_min_interval_sec = _env_float("CANDLE_MIN_INTERVAL_SEC", 0.5)
        c.refresh_candles_only_on_new_bucket = _env_bool("REFRESH_CANDLES_ONLY_ON_NEW_BUCKET", True)
        c.chance_cache_ttl_sec = _env_int("CHANCE_CACHE_TTL_SEC", 300)

        c.status_csv_file = _env("STATUS_CSV_FILE", "logs/status_log.csv")
        c.trade_csv_file = _env("TRADE_CSV_FILE", "logs/trade_log.csv")
        c.bot_state_file = _env("BOT_STATE_FILE", "logs/bot_state.json")
        c.log_file = _env("LOG_FILE", "logs/stock_auto_trade.log")
        c.console_clear_each_loop = _env_bool("CONSOLE_CLEAR_EACH_LOOP", True)
        c.use_smooth_refresh = _env_bool("USE_SMOOTH_REFRESH", True)

        c.auto_wfa_enabled = _env_bool("AUTO_WFA_ENABLED", False)
        c.auto_wfa_apply_params = _env_bool("AUTO_WFA_APPLY_PARAMS", False)
        c.auto_wfa_interval_hours = _env_float("AUTO_WFA_INTERVAL_HOURS", 168.0)
        c.auto_wfa_symbol = _env("AUTO_WFA_SYMBOL", "005930")
        c.auto_wfa_market_type = _env("AUTO_WFA_MARKET_TYPE", "domestic")
        c.auto_wfa_exchange = _env("AUTO_WFA_EXCHANGE", "KRX")

        return c

    @property
    def base_url(self) -> str:
        """현재 ENV 기준 API 기본 URL."""
        return self.kis_base_url_live if self.env == "live" else self.kis_base_url_paper

    @property
    def is_live_trading(self) -> bool:
        return self.env == "live" and self.order_mode == "live"

    def validate(self) -> None:
        """설정 유효성 검증."""
        errors: list[str] = []

        # API 키 확인
        if not self.kis_app_key:
            errors.append("KIS_APP_KEY가 설정되지 않았습니다.")
        if not self.kis_app_secret:
            errors.append("KIS_APP_SECRET이 설정되지 않았습니다.")
        if not self.kis_account_no:
            errors.append("KIS_ACCOUNT_NO가 설정되지 않았습니다.")

        # 환경 값 검증
        if self.env not in ("paper", "live"):
            errors.append(f"ENV는 'paper' 또는 'live'여야 합니다. 현재: {self.env}")
        if self.order_mode not in ("signal", "test", "live"):
            errors.append(f"ORDER_MODE는 'signal', 'test', 'live' 중 하나여야 합니다. 현재: {self.order_mode}")

        # live 환경에서 test 모드 금지 — 실전 도메인에 의도치 않은 주문 방지 (#2-1)
        if self.env == "live" and self.order_mode == "test":
            errors.append(
                "ENV=live에서 ORDER_MODE=test는 허용되지 않습니다.\n"
                "  실전 주문 → ENV=live, ORDER_MODE=live, CONFIRM_LIVE=true\n"
                "  모의 주문 → ENV=paper, ORDER_MODE=live\n"
                "  신호 확인 → ORDER_MODE=signal"
            )
        if self.market_scope not in ("domestic", "overseas", "both"):
            errors.append(f"MARKET_SCOPE는 'domestic', 'overseas', 'both' 중 하나여야 합니다.")

        # live 모드 안전장치
        if self.is_live_trading and not self.confirm_live:
            errors.append(
                "실전 주문 모드(ENV=live, ORDER_MODE=live)이지만 CONFIRM_LIVE=true가 설정되지 않았습니다.\n"
                "  → .env에 CONFIRM_LIVE=true를 추가하세요. (실수 방지용 안전장치)"
            )

        # 지표 검증
        if self.ma_short_period >= self.ma_long_period:
            errors.append(f"MA_SHORT_PERIOD({self.ma_short_period}) >= MA_LONG_PERIOD({self.ma_long_period})")
        if self.stop_loss_pct >= 0:
            errors.append(f"STOP_LOSS_PCT는 음수여야 합니다. 현재: {self.stop_loss_pct}")
        if self.candle_count < self.ma_long_period + 5:
            errors.append(f"CANDLE_COUNT({self.candle_count})가 너무 적습니다. 최소 {self.ma_long_period + 5} 필요.")

        # 로그 디렉토리 생성
        for f in (self.status_csv_file, self.trade_csv_file, self.bot_state_file, self.log_file):
            Path(f).parent.mkdir(parents=True, exist_ok=True)

        if errors:
            msg = "\n".join(f"  ❌ {e}" for e in errors)
            print(f"\n[설정 오류]\n{msg}\n", file=sys.stderr)
            sys.exit(1)

    def mask_sensitive(self) -> dict:
        """로그용: 민감정보 마스킹된 설정 딕셔너리."""
        d = self.__dict__.copy()
        for key in ("kis_app_key", "kis_app_secret", "kis_account_no"):
            val = d.get(key, "")
            if val and len(val) > 4:
                d[key] = val[:4] + "*" * (len(val) - 4)
            elif val:
                d[key] = "****"
        return d
