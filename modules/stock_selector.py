"""종목 선정 — 국내/해외 동적 선정, 포지션 스냅샷, 계좌 유틸."""
from __future__ import annotations

import logging
from typing import Optional

from .caches import AccountCache, DomesticSymbolCache, OverseasWatchlistCache
from .config import Config
from .kis_client import KISClient
from .types import (
    BuyableInfo,
    Currency,
    OrderSnapshot,
    PositionSnapshot,
    Symbol,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 종목 선정 — 국내주식
# ─────────────────────────────────────────────

def select_domestic_symbols(
    cfg: Config,
    client: KISClient,
    symbol_cache: DomesticSymbolCache,
) -> list[Symbol]:
    """
    국내주식 감시 종목 선정.
    고정 종목 + 동적 상위 종목 (거래대금 기준).
    """
    symbols: list[Symbol] = []
    seen: set[str] = set()

    # 1) 고정 종목 우선 포함
    for code in cfg.domestic_fixed_symbols:
        code = code.strip().upper()
        if not code or code in seen:
            continue
        sym = Symbol(market_type="domestic", exchange="KRX", code=code, currency="KRW")
        symbols.append(sym)
        seen.add(code)

    # 2) 동적 선정
    if cfg.domestic_use_dynamic_symbols:
        if symbol_cache.expired():
            try:
                candidates = _fetch_domestic_dynamic_symbols(cfg, client)
                symbol_cache.update(candidates)
            except Exception as e:
                logger.warning("국내 동적 종목 갱신 실패: %s", e)

        reserve = cfg.domestic_top_n + 5
        for sym in symbol_cache.symbols[:reserve]:
            if sym.code not in seen:
                symbols.append(sym)
                seen.add(sym.code)

    return symbols


def _fetch_domestic_dynamic_symbols(cfg: Config, client: KISClient) -> list[Symbol]:
    """
    국내 거래대금 상위 종목 동적 선정.
    1단계: KRX 전체 상장 종목 목록 조회 (client.get_domestic_stock_list)
    2단계: 현재가 / 거래대금 필터 적용
    3단계: 거래대금 내림차순 정렬 후 상위 N개 반환
    실패 시 고정 대형주 fallback 사용.
    """
    # ── 고정 fallback 목록 (조회 실패 시 사용) ──────────────
    FALLBACK_CODES = [
        "005930",  # 삼성전자
        "000660",  # SK하이닉스
        "035420",  # NAVER
        "005380",  # 현대차
        "051910",  # LG화학
        "035720",  # 카카오
        "207940",  # 삼성바이오로직스
        "068270",  # 셀트리온
        "000270",  # 기아
        "105560",  # KB금융
        "055550",  # 신한지주
        "086790",  # 하나금융지주
        "003550",  # LG
        "032830",  # 삼성생명
        "316140",  # 우리금융지주
        "373220",  # LG에너지솔루션
        "247540",  # 에코프로비엠
        "006400",  # 삼성SDI
        "012330",  # 현대모비스
        "028260",  # 삼성물산
    ]
    reserve = cfg.domestic_top_n + 5

    # ── 1단계: 전체 종목 목록 조회 ───────────────────────────
    candidate_codes: list[str] = []
    try:
        stock_list = client.get_domestic_stock_list("J")
        if not stock_list:
            stock_list = client.get_domestic_stock_list("Q")

        for item in stock_list:
            code = str(item.get("pdno") or item.get("stck_shrn_iscd") or "").strip().zfill(6)
            if code and len(code) == 6 and code.isdigit():
                candidate_codes.append(code)

        logger.info("KRX 종목 목록 로드 완료 | %d개", len(candidate_codes))
    except Exception as e:
        logger.warning("KRX 종목 목록 조회 실패: %s — fallback 사용", e)
        candidate_codes = list(FALLBACK_CODES)

    if not candidate_codes:
        candidate_codes = list(FALLBACK_CODES)

    # ── 2단계: 제외 종목 필터 ──────────────────────────────
    excluded = set(getattr(cfg, "domestic_excluded_symbols", []))
    candidate_codes = [c for c in candidate_codes if c not in excluded]

    # ── 3단계: 시세 일괄 조회로 거래대금/가격 필터 ─────────
    # (#10) scan_limit로 API 부하 제한 (기본 200개)
    scan_limit = getattr(cfg, "domestic_dynamic_scan_limit", 200)
    BATCH_SIZE = 50  # 배치당 50개로 줄여 rate limit 회피
    all_quotes: dict = {}
    for i in range(0, min(len(candidate_codes), scan_limit), BATCH_SIZE):
        batch = candidate_codes[i:i + BATCH_SIZE]
        try:
            quotes = client.get_domestic_current_prices(batch)
            all_quotes.update(quotes)
        except Exception as e:
            logger.warning("시세 일괄조회 실패 | batch=%d~%d | %s", i, i + BATCH_SIZE, e)

    if not all_quotes:
        logger.warning("시세 조회 전체 실패 — fallback 종목 반환")
        return [
            Symbol(market_type="domestic", exchange="KRX", code=c, currency="KRW")
            for c in FALLBACK_CODES[:reserve]
        ]

    # ── 4단계: 필터 + 정렬 ──────────────────────────────────
    candidates: list[tuple[Symbol, float]] = []
    for code, q in all_quotes.items():
        if q.price < cfg.domestic_min_price or q.price > cfg.domestic_max_price:
            continue
        if q.trade_value < cfg.domestic_min_trade_value_krw:
            continue
        if q.high_price > 0 and q.low_price > 0 and q.price > 0:
            range_pct = (q.high_price - q.low_price) / q.price
            if range_pct > cfg.domestic_max_daily_range_pct:
                continue
        sym = Symbol(
            market_type="domestic", exchange="KRX", code=code,
            name=str(q.symbol.name if q.symbol else ""), currency="KRW",
        )
        candidates.append((sym, q.trade_value))

    candidates.sort(key=lambda x: x[1], reverse=True)
    result = [sym for sym, _ in candidates[:reserve]]

    if result:
        logger.info("동적 종목 선정 완료 | 후보=%d | 선정=%d | 상위: %s",
                    len(candidates), len(result),
                    [s.code for s in result[:5]])
    else:
        logger.warning("동적 선정 결과 없음 — fallback 사용")
        result = [
            Symbol(market_type="domestic", exchange="KRX", code=c, currency="KRW")
            for c in FALLBACK_CODES[:reserve]
        ]

    return result


# ─────────────────────────────────────────────
# 종목 선정 — 해외주식
# ─────────────────────────────────────────────

def select_overseas_symbols(
    cfg: Config,
    client: KISClient,
    watchlist_cache: OverseasWatchlistCache,
) -> list[Symbol]:
    """
    해외주식 감시 종목 선정.
    고정 watchlist 또는 CSV 파일 기반.
    """
    symbols: list[Symbol] = []
    seen: set[str] = set()

    # 1) 환경변수 고정 종목 (OVERSEAS_MARKETS)
    for spec in cfg.overseas_fixed_symbols:
        spec = spec.strip().upper()
        if ":" not in spec:
            continue
        exchange, code = spec.split(":", 1)
        if not code or exchange not in ("NASD", "NYSE", "AMEX", "SEHK"):
            continue
        key = f"{exchange}:{code}"
        if key in seen:
            continue
        sym = Symbol(
            market_type="overseas",
            exchange=exchange,  # type: ignore[arg-type]
            code=code,
            currency="USD",
        )
        symbols.append(sym)
        seen.add(key)

    # 2) watchlist 캐시 (CSV 파일 또는 외부 목록)
    if watchlist_cache.expired():
        try:
            loaded = _load_overseas_watchlist(cfg)
            watchlist_cache.update(loaded)
        except Exception as e:
            logger.warning("해외 watchlist 갱신 실패: %s", e)

    for sym in watchlist_cache.symbols:
        if sym.key not in seen:
            symbols.append(sym)
            seen.add(sym.key)

    return symbols


def _load_overseas_watchlist(cfg: Config) -> list[Symbol]:
    """
    overseas_watchlist.csv 파일에서 종목 로드.
    형식: exchange,symbol,name
    예:   NASD,AAPL,Apple Inc
    """
    from pathlib import Path

    path = Path(cfg.overseas_watchlist_file)
    if not path.exists():
        logger.debug("해외 watchlist 파일 없음: %s", path)
        return []

    import csv
    symbols: list[Symbol] = []
    try:
        with path.open("r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                exchange = str(row.get("exchange", "") or "").strip().upper()
                code = str(row.get("symbol", "") or "").strip().upper()
                name = str(row.get("name", "") or "").strip()
                if not exchange or not code:
                    continue
                if exchange not in ("NASD", "NYSE", "AMEX", "SEHK"):
                    continue
                sym = Symbol(
                    market_type="overseas",
                    exchange=exchange,  # type: ignore[arg-type]
                    code=code,
                    name=name,
                    currency="USD",
                )
                symbols.append(sym)
    except Exception as e:
        logger.error("watchlist CSV 로드 오류: %s", e)
    return symbols


# ─────────────────────────────────────────────
# 보유 종목 강제 포함
# ─────────────────────────────────────────────

def merge_held_symbols(
    selected: list[Symbol],
    positions: list[PositionSnapshot],
    open_orders: list[OrderSnapshot],
) -> list[Symbol]:
    """
    보유 포지션 + 미체결 주문 종목을 선정 목록에 강제 포함.
    동적 선정에서 빠져도 감시가 중단되지 않습니다.
    """
    seen = {s.key for s in selected}
    result = list(selected)

    for pos in positions:
        if pos.has_position and pos.symbol.key not in seen:
            result.append(pos.symbol)
            seen.add(pos.symbol.key)
            logger.debug("보유 종목 강제 포함: %s", pos.symbol.key)

    for order in open_orders:
        if order.symbol.key not in seen:
            result.append(order.symbol)
            seen.add(order.symbol.key)
            logger.debug("미체결 주문 종목 강제 포함: %s", order.symbol.key)

    return result


# ─────────────────────────────────────────────
# 포지션 스냅샷 빌더
# ─────────────────────────────────────────────

def build_position_snapshot(
    symbol: Symbol,
    balance_item: dict,
    current_price: float,
    fx_rate: float,
    buy_fee_rate: float,
    sell_fee_rate: float,
    sell_tax_rate: float,
) -> PositionSnapshot:
    """
    KIS 잔고 항목 → 공통 PositionSnapshot 변환.
    국내/해외 모두 처리 (해외는 fx_rate 반영).
    """
    qty_total     = float(balance_item.get("hldg_qty", 0) or 0)
    qty_available = float(balance_item.get("ord_psbl_qty", 0) or 0)
    qty_locked    = max(0.0, qty_total - qty_available)
    avg_price     = float(balance_item.get("pchs_avg_pric", 0) or balance_item.get("avg_buy_price", 0) or 0)

    position_value_foreign = qty_total * current_price
    position_value_krw = position_value_foreign * fx_rate

    gross_pnl_pct = 0.0
    net_pnl_pct = 0.0
    estimated_fee = 0.0
    estimated_tax = 0.0

    if avg_price > 0 and current_price > 0:
        gross_pnl_pct = (current_price / avg_price) - 1.0
        # 매수 수수료는 이미 매입가에 반영되었다고 가정
        sell_cost = sell_fee_rate + sell_tax_rate
        net_pnl_pct = (current_price * (1 - sell_cost) / (avg_price * (1 + buy_fee_rate))) - 1.0
        estimated_fee = position_value_foreign * (buy_fee_rate + sell_fee_rate)
        estimated_tax = position_value_foreign * sell_tax_rate

    return PositionSnapshot(
        symbol=symbol,
        quantity_total=qty_total,
        quantity_available=qty_available,
        quantity_locked=qty_locked,
        avg_buy_price=avg_price,
        current_price=current_price,
        position_value=position_value_krw,
        position_value_foreign=position_value_foreign,
        gross_pnl_pct=gross_pnl_pct,
        net_pnl_pct=net_pnl_pct,
        estimated_fee=estimated_fee * fx_rate,
        estimated_tax=estimated_tax * fx_rate,
        fx_rate=fx_rate,
    )


def build_domestic_position_snapshots(
    client: KISClient,
    symbols: list[Symbol],
    current_prices: dict[str, float],
    buy_fee_rate: float = 0.00015,
    sell_fee_rate: float = 0.00015,
    sell_tax_rate: float = 0.0018,  # 증권거래세 0.18%
) -> list[PositionSnapshot]:
    """국내 계좌 잔고 → PositionSnapshot 목록."""
    try:
        balance_list = client.get_domestic_balance()
    except Exception as e:
        logger.error("국내 잔고 조회 실패: %s", e)
        return []

    snapshots: list[PositionSnapshot] = []
    for item in balance_list:
        code = str(item.get("pdno", "") or "").strip()
        if not code:
            continue
        sym = Symbol(market_type="domestic", exchange="KRX", code=code,
                     name=str(item.get("prdt_name", "") or ""), currency="KRW")
        cur_price = current_prices.get(code, 0.0)
        if cur_price <= 0:
            try:
                q = client.get_domestic_current_price(code)
                cur_price = q.price
            except Exception:
                cur_price = float(item.get("prpr", 0) or 0)
        snap = build_position_snapshot(
            symbol=sym,
            balance_item=item,
            current_price=cur_price,
            fx_rate=1.0,
            buy_fee_rate=buy_fee_rate,
            sell_fee_rate=sell_fee_rate,
            sell_tax_rate=sell_tax_rate,
        )
        snapshots.append(snap)
    return snapshots


def build_overseas_position_snapshots(
    client: KISClient,
    fx_rate: float,
    buy_fee_rate: float = 0.00025,
    sell_fee_rate: float = 0.00025,
    sell_tax_rate: float = 0.0,
) -> list[PositionSnapshot]:
    """해외 계좌 잔고 → PositionSnapshot 목록."""
    try:
        balance_list = client.get_overseas_balance()
    except Exception as e:
        logger.error("해외 잔고 조회 실패: %s", e)
        return []

    snapshots: list[PositionSnapshot] = []
    for item in balance_list:
        code     = str(item.get("ovrs_pdno", "") or "").strip().upper()
        exchange = str(item.get("ovrs_excg_cd", "NASD") or "NASD").strip().upper()
        if not code:
            continue
        cur_price = float(item.get("now_pric2", 0) or item.get("ovrs_now_pric", 0) or 0)

        sym = Symbol(
            market_type="overseas",
            exchange=exchange,  # type: ignore[arg-type]
            code=code,
            name=str(item.get("ovrs_item_name", "") or ""),
            currency="USD",
        )
        snap = build_position_snapshot(
            symbol=sym,
            balance_item={
                "hldg_qty":       item.get("ovrs_cblc_qty", 0),
                "ord_psbl_qty":   item.get("ord_psbl_qty", 0),
                "pchs_avg_pric":  item.get("pchs_avg_pric", 0),
            },
            current_price=cur_price,
            fx_rate=fx_rate,
            buy_fee_rate=buy_fee_rate,
            sell_fee_rate=sell_fee_rate,
            sell_tax_rate=sell_tax_rate,
        )
        snapshots.append(snap)
    return snapshots


# ─────────────────────────────────────────────
# 미체결 주문 → OrderSnapshot 변환
# ─────────────────────────────────────────────

def parse_domestic_open_orders(raw_list: list[dict]) -> list[OrderSnapshot]:
    result: list[OrderSnapshot] = []
    for item in raw_list:
        code = str(item.get("pdno", "") or "").strip()
        if not code:
            continue
        sym = Symbol(market_type="domestic", exchange="KRX", code=code,
                     name=str(item.get("prdt_name", "") or ""), currency="KRW")
        side_raw = str(item.get("sll_buy_dvsn_cd", "") or "")
        side = "buy" if side_raw == "02" else "sell"

        qty          = float(item.get("ord_qty", 0) or 0)
        filled_qty   = float(item.get("tot_ccld_qty", 0) or 0)
        remaining    = float(item.get("rmn_qty", 0) or qty - filled_qty)
        price        = float(item.get("ord_unpr", 0) or 0)
        order_no     = str(item.get("odno", "") or "")
        org_no       = str(item.get("orgn_odno", "") or "")
        krx_orgno    = str(item.get("krx_fwdg_ord_orgno", "") or "")  # (#4)
        order_date   = str(item.get("ord_dt", "") or "")

        status = "open"
        if remaining <= 0 and filled_qty >= qty:
            status = "filled"
        elif filled_qty > 0:
            status = "partial"

        snap = OrderSnapshot(
            symbol=sym,
            side=side,  # type: ignore[arg-type]
            order_no=order_no,
            original_order_no=org_no,
            krx_fwdg_ord_orgno=krx_orgno,   # (#4)
            order_date=order_date,
            price=price,
            quantity=qty,
            filled_quantity=filled_qty,
            remaining_quantity=remaining,
            status=status,
        )
        result.append(snap)
    return result


def parse_overseas_open_orders(raw_list: list[dict]) -> list[OrderSnapshot]:
    result: list[OrderSnapshot] = []
    for item in raw_list:
        code     = str(item.get("pdno", "") or "").strip().upper()
        exchange = str(item.get("ovrs_excg_cd", "NASD") or "NASD").strip().upper()
        if not code:
            continue
        sym = Symbol(
            market_type="overseas",
            exchange=exchange,  # type: ignore[arg-type]
            code=code,
            name=str(item.get("prdt_name", "") or ""),
            currency="USD",
        )
        side_raw = str(item.get("sll_buy_dvsn_cd", "") or "")
        side = "buy" if side_raw == "02" else "sell"

        qty       = float(item.get("ft_ord_qty", 0) or 0)
        filled    = float(item.get("ft_ccld_qty", 0) or 0)
        remaining = float(item.get("nccs_qty", 0) or max(0.0, qty - filled))
        price     = float(item.get("ft_ord_unpr3", 0) or 0)
        order_no  = str(item.get("odno", "") or "")
        org_no    = str(item.get("orgn_odno", "") or "")
        order_date= str(item.get("ord_dt", "") or "")

        status = "open"
        if remaining <= 0 and filled >= qty:
            status = "filled"
        elif filled > 0:
            status = "partial"

        snap = OrderSnapshot(
            symbol=sym,
            side=side,  # type: ignore[arg-type]
            order_no=order_no,
            original_order_no=org_no,
            order_date=order_date,
            price=price,
            quantity=qty,
            filled_quantity=filled,
            remaining_quantity=remaining,
            status=status,
        )
        result.append(snap)
    return result


# ─────────────────────────────────────────────
# 계좌 요약 (현금 잔고)
# ─────────────────────────────────────────────

def get_domestic_cash_balance(client: KISClient) -> float:
    """국내 주문 가능 현금 조회."""
    try:
        result = client.get_domestic_buyable_cash("005930", 50000)
        return float(result.get("ord_psbl_cash", 0) or 0)
    except Exception as e:
        logger.warning("국내 현금 조회 실패: %s", e)
        return 0.0


def get_overseas_cash_balance(client: KISClient) -> float:
    """해외 주문 가능 USD 잔고 조회 (NotImplemented fallback)."""
    # TODO: 해외 매수 가능 금액 API 구현
    try:
        result = client.get_overseas_buyable_cash("NASD", "AAPL", 100.0)
        return float(result.get("ord_psbl_frcr_amt", 0) or 0)
    except NotImplementedError:
        logger.debug("해외 매수 가능 금액 API 미구현 — 0 반환")
        return 0.0
    except Exception as e:
        logger.warning("해외 현금 조회 실패: %s", e)
        return 0.0


# ─────────────────────────────────────────────
# 봇 주문 식별 (bot_order_id prefix)
# ─────────────────────────────────────────────

def is_bot_order(order: OrderSnapshot, prefix: str = "BOT") -> bool:
    return order.bot_order_id.startswith(prefix)


def filter_bot_orders(orders: list[OrderSnapshot], prefix: str = "BOT") -> list[OrderSnapshot]:
    return [o for o in orders if is_bot_order(o, prefix)]
