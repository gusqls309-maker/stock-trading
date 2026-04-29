"""캐시 클래스 — 계좌, 캔들, 호가, 주문, 시세."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Optional

from .indicators import normalize_domestic_minute_candle, normalize_overseas_minute_candle

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 계좌 캐시
# ─────────────────────────────────────────────

class AccountCache:
    """계좌/잔고 스마트 캐시 — 변화 감지 기반 갱신."""

    def __init__(self, ttl_sec: float = 3.0):
        self.ttl = ttl_sec
        self.last_update = 0.0
        self.data_domestic: dict = {}
        self.data_overseas: dict = {}
        self._force_refresh = False

    def invalidate(self) -> None:
        """주문 체결/취소 직후 호출 → 다음 루프에서 즉시 재조회."""
        self._force_refresh = True

    def get_domestic(self, client) -> dict:
        if self._should_refresh():
            self._refresh_domestic(client)
        return self.data_domestic

    def get_overseas(self, client) -> dict:
        if self._should_refresh():
            self._refresh_overseas(client)
        return self.data_overseas

    def _should_refresh(self) -> bool:
        if self._force_refresh:
            return True
        return (time.time() - self.last_update) > self.ttl

    def _refresh_domestic(self, client) -> None:
        try:
            self.data_domestic = client.get_domestic_balance()
            self.last_update = time.time()
            self._force_refresh = False
        except Exception as e:
            logger.warning("국내 계좌 캐시 갱신 실패: %s", e)

    def _refresh_overseas(self, client) -> None:
        try:
            self.data_overseas = client.get_overseas_balance()
            self.last_update = time.time()
            self._force_refresh = False
        except Exception as e:
            logger.warning("해외 계좌 캐시 갱신 실패: %s", e)


# ─────────────────────────────────────────────
# 미체결 주문 캐시
# ─────────────────────────────────────────────

class OpenOrderCache:
    """미체결 주문 캐시."""

    def __init__(self, ttl_sec: float = 3.0):
        self.ttl = ttl_sec
        self.last_update = 0.0
        self.data_domestic: list[dict] = []
        self.data_overseas: dict[str, list[dict]] = {}  # exchange → list
        self._force_refresh = False

    def invalidate(self) -> None:
        self._force_refresh = True

    def get_domestic(self, client) -> list[dict]:
        if self._should_refresh():
            try:
                self.data_domestic = client.get_domestic_open_orders()
                self.last_update = time.time()
                self._force_refresh = False
            except Exception as e:
                logger.warning("국내 미체결 주문 캐시 갱신 실패: %s", e)
        return self.data_domestic

    def get_overseas(self, client, exchange: str = "NASD") -> list[dict]:
        if self._should_refresh():
            try:
                self.data_overseas[exchange] = client.get_overseas_open_orders(exchange)
                self.last_update = time.time()
                self._force_refresh = False
            except Exception as e:
                logger.warning("해외 미체결 주문 캐시 갱신 실패: %s", e)
        return self.data_overseas.get(exchange, [])

    def _should_refresh(self) -> bool:
        if self._force_refresh:
            return True
        return (time.time() - self.last_update) > self.ttl


# ─────────────────────────────────────────────
# 캔들 캐시
# ─────────────────────────────────────────────

class CandleCache:
    """
    분봉 캔들 캐시 — 새 봉이 시작될 때만 API 재조회.
    국내/해외 모두 지원.
    """

    def __init__(self, min_interval_sec: float = 0.5):
        self.min_interval_sec = min_interval_sec
        self.cache: dict[tuple, dict] = {}  # (symbol_key, unit) → {bucket, data}
        self.last_fetch_time = 0.0
        self.rate_limit_until = 0.0

    @staticmethod
    def _current_bucket(unit: int) -> datetime:
        """현재 분봉 버킷 시작 시각 (분 단위)."""
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        minute = (now.minute // unit) * unit
        return now.replace(minute=minute)

    def _pace(self) -> None:
        now = time.time()
        if now < self.rate_limit_until:
            wait = self.rate_limit_until - now
            logger.warning("캔들 레이트리밋 쿨다운 | %.1f초 대기", wait)
            time.sleep(wait)
        gap = time.time() - self.last_fetch_time
        if gap < self.min_interval_sec:
            time.sleep(self.min_interval_sec - gap)
        self.last_fetch_time = time.time()

    def set_rate_limit_cooldown(self, seconds: float = 5.0) -> None:
        self.rate_limit_until = time.time() + seconds

    def get(
        self,
        *,
        client,
        symbol,
        unit: int,
        count: int,
        refresh_only_on_new_bucket: bool = True,
    ) -> list:
        """
        캔들 조회 (캐시 우선, 새 봉 시작 시 재조회).
        symbol: modules.types.Symbol 객체
        """
        symbol_key  = symbol.key
        symbol_code = symbol.code
        exchange    = symbol.exchange
        market_type = symbol.market_type

        bucket = self._current_bucket(unit)
        key = (symbol_key, unit)
        cached = self.cache.get(key)

        if refresh_only_on_new_bucket and cached:
            if cached.get("bucket") == bucket and len(cached.get("data", [])) >= count:
                return cached["data"][:count]

        try:
            self._pace()
            if market_type == "domestic":
                raw = client.get_domestic_minute_candles(symbol_code, unit, count)
                data = [normalize_domestic_minute_candle(c) if isinstance(c, dict) else c for c in raw]
            else:
                raw = client.get_overseas_minute_candles(exchange, symbol_code, unit, count)
                data = [normalize_overseas_minute_candle(c) if isinstance(c, dict) else c for c in raw]

            self.cache[key] = {"bucket": bucket, "data": data}
            return data[:count]

        except ValueError as e:
            if "429" in str(e):
                self.set_rate_limit_cooldown(5.0)
            raise


# ─────────────────────────────────────────────
# 시세 캐시 (현재가 + 호가)
# ─────────────────────────────────────────────

class QuoteCache:
    """현재가/호가 TTL 캐시."""

    def __init__(self, ttl_sec: float = 2.0):
        self.ttl = ttl_sec
        self.prices: dict[str, tuple[float, float]] = {}   # symbol_key → (price, ts)
        self.orderbooks: dict[str, tuple[dict, float]] = {}  # symbol_key → (ob, ts)

    def get_price(self, symbol_key: str) -> Optional[float]:
        item = self.prices.get(symbol_key)
        if not item:
            return None
        price, ts = item
        return price if (time.time() - ts) < self.ttl else None

    def set_price(self, symbol_key: str, price: float) -> None:
        self.prices[symbol_key] = (price, time.time())

    def get_orderbook(self, symbol_key: str) -> Optional[dict]:
        item = self.orderbooks.get(symbol_key)
        if not item:
            return None
        ob, ts = item
        return ob if (time.time() - ts) < self.ttl else None

    def set_orderbook(self, symbol_key: str, ob: dict) -> None:
        self.orderbooks[symbol_key] = (ob, time.time())


# ─────────────────────────────────────────────
# 동적 종목 캐시
# ─────────────────────────────────────────────

class DynamicSymbolCache:
    """동적 종목 선정 결과 캐시."""

    def __init__(self, refresh_sec: int = 600):
        self.refresh_sec = refresh_sec
        self.last_refresh_epoch = 0.0
        self.symbols: list[str] = []

    def expired(self) -> bool:
        return (time.time() - self.last_refresh_epoch) >= self.refresh_sec

    def update(self, symbols: list[str]) -> None:
        self.symbols = symbols[:]
        self.last_refresh_epoch = time.time()


# ─────────────────────────────────────────────
# 환율 캐시
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# 국내 종목 캐시
# ─────────────────────────────────────────────

class DomesticSymbolCache:
    """국내 동적 종목 캐시 — Symbol 객체 목록."""

    def __init__(self, refresh_sec: int = 600):
        self.refresh_sec = refresh_sec
        self.last_refresh_epoch = 0.0
        self.symbols: list = []  # list[Symbol]

    def expired(self) -> bool:
        return (time.time() - self.last_refresh_epoch) >= self.refresh_sec

    def update(self, symbols: list) -> None:
        self.symbols = symbols[:]
        self.last_refresh_epoch = time.time()


# ─────────────────────────────────────────────
# 해외 watchlist 캐시
# ─────────────────────────────────────────────

class OverseasWatchlistCache:
    """해외 watchlist 캐시 — Symbol 객체 목록."""

    def __init__(self, refresh_sec: int = 3600):
        self.refresh_sec = refresh_sec
        self.last_refresh_epoch = 0.0
        self.symbols: list = []  # list[Symbol]

    def expired(self) -> bool:
        return (time.time() - self.last_refresh_epoch) >= self.refresh_sec

    def update(self, symbols: list) -> None:
        self.symbols = symbols[:]
        self.last_refresh_epoch = time.time()


class FxRateCache:
    """환율 캐시 (TTL 60초)."""

    def __init__(self, ttl_sec: float = 60.0):
        self.ttl = ttl_sec
        self._rate: float = 1300.0
        self._last_update = 0.0

    def get(self, client=None) -> float:
        if (time.time() - self._last_update) > self.ttl and client:
            try:
                rate = client.get_fx_rate()
                if rate > 0:
                    self._rate = rate
                    self._last_update = time.time()
            except Exception as e:
                logger.warning("환율 조회 실패 | 기존값 사용 (%.0f): %s", self._rate, e)
        return self._rate
