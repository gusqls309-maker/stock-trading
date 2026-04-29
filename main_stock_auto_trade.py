"""
KIS 주식 자동매매 봇 — 메인 루프 v2

[수정 이력]
  #2  매수 접수 ≠ 체결 분리: pending_buy → confirm_buy_fill 2단계 처리
  #3  매도 체결 감지: 일별체결 API 기반 체결가/실손익 확인
  #4  리스크 상태 영속화: persist_risk_state() 매 이벤트마다 호출
  #5  active_count 루프 내 즉시 갱신 (mutable list ref)
  #6  부분익절 check_partial_exit 실제 구현
  #7  partial→전량 전환: pending_exit_reason 비교 후 취소+재매도
  #8  주문 취소 후 캐시 즉시 무효화
  #13-3 buy_ok에 하드필터 boolean 명시적 적용

실행:
    python main_stock_auto_trade.py

live 모드: ENV=live ORDER_MODE=live CONFIRM_LIVE=true
"""
from __future__ import annotations

import logging
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except ImportError:
    pass

from modules.caches import (
    AccountCache,
    CandleCache,
    DomesticSymbolCache,
    FxRateCache,
    OpenOrderCache,
    OverseasWatchlistCache,
    QuoteCache,
)
from modules.config import Config
from modules.display import CsvJournal, ScreenPrinter, now_str, setup_logging
from modules.kis_auth import KISAuth
from modules.kis_client import KISClient
from modules.market_calendar import MarketCalendar as MarketGuard
from modules.orders import (
    cancel_all_open_orders,
    cancel_domestic_order,
    cancel_overseas_order,
    place_domestic_limit_buy,
    place_domestic_limit_sell,
    place_overseas_limit_buy,
    place_overseas_limit_sell,
    precheck_domestic_buy,
    precheck_domestic_sell,
    precheck_overseas_buy,
    precheck_overseas_sell,
    requote_order,
)
from modules.risk_manager import RiskManager, RiskState
from modules.state_store import PositionState, StateStore
from modules.stock_selector import (
    build_domestic_position_snapshots,
    build_overseas_position_snapshots,
    merge_held_symbols,
    parse_domestic_open_orders,
    parse_overseas_open_orders,
    select_domestic_symbols,
    select_overseas_symbols,
)
from modules.strategy import (
    check_partial_exit,
    check_sell_signal,
    compute_score,
    should_activate_breakeven,
)
from modules.types import (
    OrderResult,
    OrderSnapshot,
    PositionSnapshot,
    ScoreResult,
    Symbol,
)
from modules.wfa_scheduler import WFAScheduler

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# 글로벌 종료 플래그
# ─────────────────────────────────────────────
_shutdown = threading.Event()


def _handle_signal(signum, frame):
    logger.info("종료 신호 수신 (signal=%s) — 안전 종료 중...", signum)
    _shutdown.set()


signal.signal(signal.SIGINT,  _handle_signal)
signal.signal(signal.SIGTERM, _handle_signal)


# ─────────────────────────────────────────────
# live 모드 안전 확인
# ─────────────────────────────────────────────

def _confirm_live_mode(cfg: Config) -> None:
    if cfg.env != "live" or cfg.order_mode != "live":
        return
    if not cfg.confirm_live:
        logger.critical(
            "\n" + "=" * 60 +
            "\n⚠️  실전(LIVE) 모드입니다! 실제 자금이 사용됩니다." +
            "\n   .env 에 CONFIRM_LIVE=true 를 추가하세요." +
            "\n" + "=" * 60
        )
        sys.exit(1)
    logger.warning(
        "\n🚨  실전 주문 확인 — 5초 후 시작 | ENV=%s | ORDER=%s | ACNT=%s****",
        cfg.env, cfg.order_mode, cfg.kis_account_no[:4],
    )
    for i in range(5, 0, -1):
        sys.stdout.write(f"\r   {i}초 ... (Ctrl+C 취소)")
        sys.stdout.flush()
        time.sleep(1)
    print()


# ─────────────────────────────────────────────
# (#4) 리스크 상태 영속화 헬퍼
# ─────────────────────────────────────────────

def persist_risk_state(state_store: StateStore, risk_mgr: RiskManager) -> None:
    """
    RiskManager 상태를 StateStore에 동기화하고 파일에 저장합니다.
    진입체결 / 청산체결 / 서킷브레이커 / 차단 발동 시 반드시 호출.
    """
    state_store.set_global(risk_mgr.to_dict())
    state_store.save()


# ─────────────────────────────────────────────
# 캔들 / 시세 조회 헬퍼
# ─────────────────────────────────────────────

def _fetch_candles(client, candle_cache, symbol, unit, count, cfg):
    try:
        return candle_cache.get(
            client=client,
            symbol=symbol,
            unit=unit,
            count=count,
            refresh_only_on_new_bucket=cfg.refresh_candles_only_on_new_bucket,
        )
    except Exception as e:
        logger.warning("캔들 조회 실패 | %s | unit=%d | %s", symbol.key, unit, e)
        return []


def _fetch_quote(client, quote_cache, symbol):
    """(price, bid_price, ask_price, quote_obj) 반환."""
    cached_price = quote_cache.get_price(symbol.key)
    cached_ob    = quote_cache.get_orderbook(symbol.key)
    if cached_price is not None and cached_ob is not None:
        bid = cached_ob.get("bids", cached_price * 0.999) if isinstance(cached_ob, dict) else cached_price * 0.999
        ask = cached_ob.get("asks", cached_price * 1.001) if isinstance(cached_ob, dict) else cached_price * 1.001
        return cached_price, float(bid), float(ask), None

    try:
        if symbol.market_type == "domestic":
            q = client.get_domestic_current_price(symbol.code)
        else:
            q = client.get_overseas_current_price(symbol.exchange, symbol.code)
        quote_cache.set_price(symbol.key, q.price)
        quote_cache.set_orderbook(symbol.key, {"bids": q.bid_price, "asks": q.ask_price})
        return q.price, q.bid_price, q.ask_price, q
    except Exception as e:
        logger.warning("시세 조회 실패 | %s | %s", symbol.key, e)
        return 0.0, 0.0, 0.0, None


def _calc_hold_sec(entry_time: float) -> float:
    if entry_time <= 0:
        return 0.0
    return time.time() - entry_time


# ─────────────────────────────────────────────
# (#2) 매수 주문 접수 — pending 기록, PositionState 미생성
# ─────────────────────────────────────────────

def _submit_buy_order(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    price: float,
    qty: float,
    score: float,
    state_store: StateStore,
    journal: CsvJournal,
    fx_rate: float,
) -> Optional[OrderResult]:
    """
    매수 주문 접수 후 pending_buy 상태만 기록합니다.
    PositionState의 수량·단가는 체결 확인(confirm_buy_fill) 후에만 설정됩니다.
    """
    # (#3) signal 모드: 주문 API 호출 없이 로그만 남기고 상태 저장 금지
    if cfg.order_mode == "signal":
        journal.write_trade({
            "timestamp": now_str(),
            "event_type": "BUY_SIGNAL",
            "mode": cfg.order_mode,
            "env": cfg.env,
            "market_type": symbol.market_type,
            "exchange": symbol.exchange,
            "symbol": symbol.code,
            "name": symbol.name,
            "side": "buy",
            "price": price,
            "quantity": qty,
            "score": score,
            "state": "signal",
        })
        logger.info("[SIGNAL] 매수 신호 | %s | price=%s | qty=%s | score=%.1f",
                    symbol.key, price, qty, score)
        return None

    if symbol.market_type == "domestic":
        result = place_domestic_limit_buy(cfg, client, symbol, price, qty)
    else:
        result = place_overseas_limit_buy(cfg, client, symbol, price, qty)

    if not result.success:
        logger.warning("매수 주문 접수 실패 | %s | %s", symbol.key, result.error_msg)
        return None

    # pending_buy 기록 (수량/단가 체결 전 — 아직 PositionState quantity=0)
    state_store.set_pending_buy(
        symbol_key=symbol.key,
        order_no=result.order_no,
        order_date=result.order_date,
        qty=result.quantity,
        price=result.price,
        symbol_meta={
            "market_type": symbol.market_type,
            "exchange": symbol.exchange,
            "currency": symbol.currency,
        },
    )
    state_store.save()

    journal.write_trade({
        "timestamp": now_str(),
        "event_type": "BUY_ORDER_SUBMITTED",
        "mode": cfg.order_mode,
        "env": cfg.env,
        "market_type": symbol.market_type,
        "exchange": symbol.exchange,
        "symbol": symbol.code,
        "name": symbol.name,
        "side": "buy",
        "price": result.price,
        "quantity": result.quantity,
        "order_amount": result.price * result.quantity,
        "currency": symbol.currency,
        "fx_rate": fx_rate,
        "order_id": result.order_no,
        "original_order_id": result.original_order_no,
        "state": "pending",
        "score": score,
        "response_json": str(result.raw_response)[:500],
    })
    logger.info(
        "매수 주문 접수 | %s | price=%s | qty=%s | order_no=%s",
        symbol.key, result.price, result.quantity, result.order_no,
    )
    return result


# ─────────────────────────────────────────────
# (#3) 체결 감지 — 일별체결조회 API 기반
# ─────────────────────────────────────────────

def _detect_fills_via_daily_api(
    client: KISClient,
    state_store: StateStore,
    risk_mgr: RiskManager,
    journal: CsvJournal,
    cfg: Config,
    fx_rate: float,
) -> bool:
    """
    일별체결 API로 매수/매도 체결을 정확히 감지합니다.
    반환: 체결 변경이 있었으면 True (#5-1 캐시 무효화 판단용)
    """
    changed = False

    if cfg.domestic_enabled:
        try:
            fills = client.get_domestic_daily_fills()
            if _process_domestic_fills(fills, state_store, risk_mgr, journal, cfg, fx_rate):
                changed = True
        except Exception as e:
            logger.warning("국내 일별체결 조회 실패: %s", e)

    if cfg.overseas_enabled:
        try:
            fills = client.get_overseas_daily_fills()
            if _process_overseas_fills(fills, state_store, risk_mgr, journal, cfg, fx_rate):
                changed = True
        except Exception as e:
            logger.warning("해외 일별체결 조회 실패: %s", e)

    return changed


def _process_domestic_fills(
    fills: list[dict],
    state_store: StateStore,
    risk_mgr: RiskManager,
    journal: CsvJournal,
    cfg: Config,
    fx_rate: float,
) -> bool:
    """국내 체결 목록 처리. 변경 발생 시 True 반환."""
    changed = False
    for item in fills:
        order_no     = str(item.get("odno", "") or item.get("ODNO", "") or "")  # #1 order_no 누락 수정
        org_no       = str(item.get("orgn_odno", "") or "")
        code         = str(item.get("pdno", "")    or "").strip()
        side_cd      = str(item.get("sll_buy_dvsn_cd", "") or "")
        side         = "buy" if side_cd == "02" else "sell"
        filled_qty   = float(item.get("tot_ccld_qty", 0)   or 0)
        ordered_qty  = float(item.get("ord_qty", 0)         or 0)   # #2-4 주문 수량
        filled_price = float(item.get("avg_prvs", 0)
                             or item.get("ccld_avg_unpr3", 0) or 0)
        if filled_qty <= 0 or filled_price <= 0:
            continue

        sym_key = f"KRX:{code}"
        state   = state_store.get(sym_key)
        if state is None:
            continue

        if side == "buy" and state.has_pending_buy:
            matched = (
                order_no == state.pending_buy_order_no
                or (org_no and org_no == state.pending_buy_order_no)
            )
            if matched:
                _on_buy_filled(
                    state_store, risk_mgr, journal, cfg,
                    sym_key=sym_key,
                    filled_price=filled_price,
                    filled_qty=filled_qty,
                    order_no=order_no,
                    fx_rate=1.0,
                    name=str(item.get("prdt_name", "") or ""),
                )
                changed = True  # #3 매수 체결 후 캐시 무효화

        elif side == "sell" and state.pending_exit_reason:
            matched = (
                order_no == state.last_sell_order_no
                or (state.quantity <= 0)
            )
            if matched:
                fee = abs(float(item.get("fee", 0) or 0))
                tax = abs(float(item.get("tax", 0) or 0))
                _on_sell_filled(
                    state_store, risk_mgr, journal, cfg,
                    sym_key=sym_key,
                    filled_price=filled_price,
                    filled_qty=filled_qty,
                    ordered_qty=ordered_qty,               # #2-4
                    exit_reason=state.pending_exit_reason,
                    entry_price=state.avg_buy_price,
                    entry_time=state.entry_time,
                    order_no=order_no,
                    fee=fee,
                    tax=tax,
                    fx_rate=1.0,
                    currency="KRW",
                    name=str(item.get("prdt_name", "") or ""),
                )
                changed = True
    return changed


def _process_overseas_fills(
    fills: list[dict],
    state_store: StateStore,
    risk_mgr: RiskManager,
    journal: CsvJournal,
    cfg: Config,
    fx_rate: float,
) -> bool:
    """해외 체결 목록 처리. 변경 발생 시 True 반환."""
    changed = False
    for item in fills:
        order_no     = str(item.get("odno", "") or "")
        code         = str(item.get("pdno", "") or "").strip().upper()
        exchange     = str(item.get("ovrs_excg_cd", "NASD") or "NASD").strip().upper()
        side_cd      = str(item.get("sll_buy_dvsn_cd", "") or "")
        side         = "buy" if side_cd == "02" else "sell"
        filled_qty   = float(item.get("ft_ccld_qty",   0) or 0)
        ordered_qty  = float(item.get("ft_ord_qty",    0) or 0)    # #2-4 주문 수량
        filled_price = float(item.get("ft_ccld_unpr3", 0) or 0)
        if filled_qty <= 0 or filled_price <= 0:
            continue

        sym_key = f"{exchange}:{code}"
        state   = state_store.get(sym_key)
        if state is None:
            continue

        if side == "buy" and state.has_pending_buy:
            if order_no == state.pending_buy_order_no:
                _on_buy_filled(
                    state_store, risk_mgr, journal, cfg,
                    sym_key=sym_key,
                    filled_price=filled_price,
                    filled_qty=filled_qty,
                    order_no=order_no,
                    fx_rate=fx_rate,
                    name=str(item.get("prdt_name", "") or ""),
                )
                changed = True  # #3 매수 체결 후 캐시 무효화

        elif side == "sell" and state.pending_exit_reason:
            if order_no == state.last_sell_order_no or state.quantity <= 0:
                _on_sell_filled(
                    state_store, risk_mgr, journal, cfg,
                    sym_key=sym_key,
                    filled_price=filled_price,
                    filled_qty=filled_qty,
                    ordered_qty=ordered_qty,               # #2-4
                    exit_reason=state.pending_exit_reason,
                    entry_price=state.avg_buy_price,
                    entry_time=state.entry_time,
                    order_no=order_no,
                    fee=0.0,
                    tax=0.0,
                    fx_rate=fx_rate,
                    currency="USD",
                    name=str(item.get("prdt_name", "") or ""),
                )
                changed = True
    return changed


def _on_buy_filled(
    state_store: StateStore,
    risk_mgr: RiskManager,
    journal: CsvJournal,
    cfg: Config,
    *,
    sym_key: str,
    filled_price: float,
    filled_qty: float,
    order_no: str,
    fx_rate: float,
    name: str,
) -> None:
    """매수 체결 확인 — 비로소 PositionState 수량/단가 반영 (#2)."""
    state_store.confirm_buy_fill(sym_key, filled_price, filled_qty)
    risk_mgr.on_entry(sym_key)
    persist_risk_state(state_store, risk_mgr)   # (#4)

    parts    = sym_key.split(":", 1)
    exchange = parts[0] if len(parts) > 1 else "KRX"
    code     = parts[1] if len(parts) > 1 else sym_key
    mtype    = "domestic" if exchange == "KRX" else "overseas"

    journal.write_trade({
        "timestamp":    now_str(),
        "event_type":   "BUY_FILLED",
        "mode":         cfg.order_mode,
        "env":          cfg.env,
        "market_type":  mtype,
        "exchange":     exchange,
        "symbol":       code,
        "name":         name,
        "side":         "buy",
        "price":        filled_price,
        "quantity":     filled_qty,
        "order_amount": filled_price * filled_qty * fx_rate,
        "order_id":     order_no,
        "state":        "filled",
    })
    logger.info(
        "매수 체결 확인 | %s | price=%s | qty=%s", sym_key, filled_price, filled_qty
    )


def _on_sell_filled(
    state_store: StateStore,
    risk_mgr: RiskManager,
    journal: CsvJournal,
    cfg: Config,
    *,
    sym_key: str,
    filled_price: float,
    filled_qty: float,
    ordered_qty: float,          # 주문 수량 (#2-4 부분체결 판단용)
    exit_reason: str,
    entry_price: float,
    entry_time: float,
    order_no: str,
    fee: float,
    tax: float,
    fx_rate: float,
    currency: str,
    name: str,
) -> None:
    """
    매도 체결 확인 — 체결가 기반 실손익 계산 후 상태 정리.
    처리 우선순위:
      1. 누적 중복 체결 감지 (newly_filled <= 0 → 무시)  (#4)
      2. 부분체결 판단 (filled_qty < ordered_qty)  — partial/full 공통  (#4, #6)
      3. partial_exit 판단  (#2-3, #6)
      4. 전량 청산
    """
    # ── (#4) 누적 체결 중복 방지 ──────────────────
    state = state_store.get(sym_key)
    if state is not None:
        newly_filled = max(0.0, filled_qty - state.pending_sell_processed_qty)
        if newly_filled <= 0:
            logger.debug("_on_sell_filled: 중복 체결 무시 | %s | filled=%s", sym_key, filled_qty)
            return
        # 누적 처리 수량 갱신
        state.pending_sell_processed_qty = filled_qty
        state_store.set(state)

    is_partial_fill = ordered_qty > 0 and filled_qty < ordered_qty * 0.99

    gross_pnl = (filled_price / entry_price - 1.0) if entry_price > 0 else 0.0
    hold_sec  = _calc_hold_sec(entry_time)

    if currency == "KRW":
        from modules.indicators import calc_domestic_net_pnl_pct
        net_pnl = calc_domestic_net_pnl_pct(
            filled_price, entry_price,
            cfg.domestic_buy_fee_rate,
            cfg.domestic_sell_fee_rate,
            cfg.domestic_sell_tax_rate,
        )
        realized_krw = filled_price * newly_filled * net_pnl  # (#5) newly_filled 기준
        realized_usd = 0.0
    else:
        from modules.indicators import calc_overseas_net_pnl_pct
        net_pnl = calc_overseas_net_pnl_pct(
            filled_price, entry_price,
            cfg.overseas_buy_fee_rate,
            cfg.overseas_sell_fee_rate,
        )
        realized_usd = filled_price * newly_filled * net_pnl  # (#5)
        realized_krw = realized_usd * fx_rate

    parts    = sym_key.split(":", 1)
    exchange = parts[0] if len(parts) > 1 else "KRX"
    code     = parts[1] if len(parts) > 1 else sym_key
    mtype    = "domestic" if exchange == "KRX" else "overseas"

    # ── (#6) 부분익절 주문 자체가 부분체결된 경우 → 수량만 차감하고 pending 유지 ──
    if exit_reason == "partial_exit" and is_partial_fill:
        state = state_store.get(sym_key)
        if state:
            # (#5) newly_filled 기준으로 차감 (중복 방지)
            _nf = max(0.0, filled_qty - (state.pending_sell_processed_qty or 0))
            state.quantity           = max(0.0, state.quantity - _nf)
            state.available_quantity = max(0.0, state.available_quantity - _nf)
            # pending_exit_reason 유지 (잔량 미체결 주문 추적 계속)
            state_store.set(state)
            state_store.save()
        journal.write_trade({
            "timestamp": now_str(), "event_type": "PARTIAL_EXIT_PARTIAL_FILL",
            "mode": cfg.order_mode, "env": cfg.env,
            "market_type": mtype, "exchange": exchange, "symbol": code, "name": name,
            "side": "sell", "price": filled_price, "quantity": filled_qty,
            "exit_reason": exit_reason, "entry_price": entry_price,
            "ordered_qty": ordered_qty, "filled_qty": filled_qty,
            "state": "partial_fill",
        })
        logger.info("부분익절 부분체결 | %s | filled=%s / ordered=%s", sym_key, filled_qty, ordered_qty)
        return

    # ── (#2-3) 부분익절 체결 전량 — 수량 차감만, 포지션 유지 ──
    if exit_reason == "partial_exit":
        state = state_store.get(sym_key)
        if state:
            # (#5) newly_filled 기준 차감 — 위에서 계산된 newly_filled 사용
            state.quantity           = max(0.0, state.quantity - newly_filled)
            state.available_quantity = max(0.0, state.available_quantity - newly_filled)
            state.partial_exited      = True
            state.pending_exit_reason = ""
            state.last_sell_order_no  = ""
            state.pending_sell_processed_qty = 0.0  # 리셋
            state_store.set(state)
            state_store.save()

        # (#7) 부분익절은 포지션 종료가 아님 — on_partial_exit으로 손익만 반영
        risk_mgr.on_partial_exit(
            symbol_key=sym_key,
            realized_pnl_krw=realized_krw,
            realized_pnl_usd=realized_usd,
        )
        persist_risk_state(state_store, risk_mgr)

        journal.write_trade({
            "timestamp":    now_str(),
            "event_type":   "PARTIAL_SELL_FILLED",
            "mode":         cfg.order_mode,
            "env":          cfg.env,
            "market_type":  mtype,
            "exchange":     exchange,
            "symbol":       code,
            "name":         name,
            "side":         "sell",
            "price":        filled_price,
            "quantity":     filled_qty,
            "exit_reason":  "partial_exit",
            "entry_price":  entry_price,
            "gross_pnl_pct": round(gross_pnl, 6),
            "net_pnl_pct":   round(net_pnl,  6),
            "realized_pnl":  round(realized_krw, 2),
            "fee":           fee,
            "tax":           tax,
            "order_id":      order_no,
            "state":         "filled",
        })
        logger.info(
            "부분익절 체결 | %s | price=%s | qty=%s | 잔여=%s",
            sym_key, filled_price, filled_qty,
            state_store.get(sym_key).quantity if state_store.get(sym_key) else 0,
        )
        return

    # ── (#2-4) 부분체결 — 수량 차감만, 전량체결 아님 ──────
    if is_partial_fill:
        state = state_store.get(sym_key)
        if state:
            # (#5) newly_filled 기준 차감
            state.quantity           = max(0.0, state.quantity - newly_filled)
            state.available_quantity = max(0.0, state.available_quantity - newly_filled)
            # pending_exit_reason 유지 (아직 잔량 있음)
            state_store.set(state)
            state_store.save()

        journal.write_trade({
            "timestamp":    now_str(),
            "event_type":   "PARTIAL_FILL",
            "mode":         cfg.order_mode,
            "env":          cfg.env,
            "market_type":  mtype,
            "exchange":     exchange,
            "symbol":       code,
            "name":         name,
            "side":         "sell",
            "price":        filled_price,
            "quantity":     filled_qty,
            "exit_reason":  exit_reason,
            "entry_price":  entry_price,
            "gross_pnl_pct": round(gross_pnl, 6),
            "net_pnl_pct":   round(net_pnl,  6),
            "realized_pnl":  round(realized_krw, 2),
            "fee":           fee,
            "order_id":      order_no,
            "state":         "partial_fill",
            "ordered_qty":   ordered_qty,
            "filled_qty":    filled_qty,
        })
        logger.info(
            "부분체결 감지 | %s | filled=%s / ordered=%s | 잔량=%s",
            sym_key, filled_qty, ordered_qty,
            state_store.get(sym_key).quantity if state_store.get(sym_key) else 0,
        )
        return

    # ── 전량 청산 체결 ──────────────────────────────
    is_stop = exit_reason in ("stop_loss", "trend_exit", "htf_trend_exit", "time_stop")
    risk_mgr.on_exit(
        symbol_key=sym_key,
        is_stop_loss=is_stop,
        realized_pnl_krw=realized_krw,
        realized_pnl_usd=realized_usd,
        hold_sec=hold_sec,
    )
    persist_risk_state(state_store, risk_mgr)

    state_store.remove(sym_key)
    state_store.save()

    journal.write_trade({
        "timestamp":    now_str(),
        "event_type":   "SELL_FILLED",
        "mode":         cfg.order_mode,
        "env":          cfg.env,
        "market_type":  mtype,
        "exchange":     exchange,
        "symbol":       code,
        "name":         name,
        "side":         "sell",
        "price":        filled_price,
        "quantity":     filled_qty,
        "exit_reason":  exit_reason,
        "entry_price":  entry_price,
        "exit_price":   filled_price,
        "gross_pnl_pct": round(gross_pnl, 6),
        "net_pnl_pct":   round(net_pnl,  6),
        "realized_pnl":  round(realized_krw, 2),
        "fee":           fee,
        "tax":           tax,
        "hold_sec":      round(hold_sec, 1),
        "order_id":      order_no,
        "state":         "filled",
    })
    logger.info(
        "매도 전량체결 | %s | price=%s | qty=%s | reason=%s | net_pnl=%.2f%%",
        sym_key, filled_price, filled_qty, exit_reason, net_pnl * 100,
    )


# ─────────────────────────────────────────────
# 매도 주문 접수 헬퍼
# ─────────────────────────────────────────────

def _submit_sell_order(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    price: float,
    qty: float,
    exit_reason: str,
    state: PositionState,
    state_store: StateStore,
    journal: CsvJournal,
    fx_rate: float,
    open_order_cache: OpenOrderCache,
    account_cache: AccountCache,
) -> Optional[OrderResult]:
    """매도 주문 접수 — 성공 시에만 pending_exit_reason 저장 (#2)."""
    # (#3) signal 모드: 주문 없이 로그만, 상태 저장 금지
    if cfg.order_mode == "signal":
        journal.write_trade({
            "timestamp": now_str(),
            "event_type": "SELL_SIGNAL",
            "mode": cfg.order_mode,
            "env": cfg.env,
            "market_type": symbol.market_type,
            "exchange": symbol.exchange,
            "symbol": symbol.code,
            "name": symbol.name,
            "side": "sell",
            "price": price,
            "quantity": qty,
            "exit_reason": exit_reason,
            "entry_price": state.avg_buy_price if state else 0.0,
            "hold_sec": _calc_hold_sec(state.entry_time if state else 0.0),
            "state": "signal",
        })
        logger.info("[SIGNAL] 매도 신호 | %s | price=%s | qty=%s | reason=%s",
                    symbol.key, price, qty, exit_reason)
        return None

    if symbol.market_type == "domestic":
        result = place_domestic_limit_sell(cfg, client, symbol, price, qty)
    else:
        result = place_overseas_limit_sell(cfg, client, symbol, price, qty)

    if not result.success:
        logger.warning("매도 주문 접수 실패 | %s | %s", symbol.key, result.error_msg)
        return None

    # (#6) 새 매도 주문 기준으로 pending_sell 초기화 — 이전 주문 누적치 리셋
    state.last_sell_order_no         = result.order_no
    state.pending_sell_order_no      = result.order_no
    state.pending_sell_order_qty     = result.quantity
    state.pending_sell_processed_qty = 0.0   # 새 주문이므로 0으로 초기화
    state_store.set_pending_exit_reason(symbol.key, exit_reason)
    state_store.set(state)
    state_store.save()

    # 캐시 무효화
    open_order_cache.invalidate()
    account_cache.invalidate()

    journal.write_trade({
        "timestamp":    now_str(),
        "event_type":   "SELL_ORDER_SUBMITTED",
        "mode":         cfg.order_mode,
        "env":          cfg.env,
        "market_type":  symbol.market_type,
        "exchange":     symbol.exchange,
        "symbol":       symbol.code,
        "name":         symbol.name,
        "side":         "sell",
        "price":        result.price,
        "quantity":     result.quantity,
        "order_amount": result.price * result.quantity,
        "currency":     symbol.currency,
        "fx_rate":      fx_rate,
        "order_id":     result.order_no,
        "state":        "pending",
        "exit_reason":  exit_reason,
        "entry_price":  state.avg_buy_price,
        "hold_sec":     _calc_hold_sec(state.entry_time),
        "response_json": str(result.raw_response)[:500],
    })
    logger.info(
        "매도 주문 접수 | %s | price=%s | qty=%s | reason=%s | order_no=%s",
        symbol.key, result.price, result.quantity, exit_reason, result.order_no,
    )
    return result


# ─────────────────────────────────────────────
# 핵심 루프 — 단일 종목 처리
# ─────────────────────────────────────────────

def _process_symbol(
    symbol: Symbol,
    cfg: Config,
    client: KISClient,
    state_store: StateStore,
    risk_mgr: RiskManager,
    candle_cache: CandleCache,
    quote_cache: QuoteCache,
    open_order_cache: OpenOrderCache,
    account_cache: AccountCache,
    journal: CsvJournal,
    positions: list[PositionSnapshot],
    open_orders: list[OrderSnapshot],
    fx_rate: float,
    market_guard: MarketGuard,
    active_count_ref: list,  # [int] mutable ref (#5)
) -> Optional[dict]:
    key = symbol.key

    # ── 시세 ────────────────────────────────────────
    price, bid_price, ask_price, quote = _fetch_quote(client, quote_cache, symbol)
    if price <= 0:
        return None

    # ── 캔들 ────────────────────────────────────────
    candles     = _fetch_candles(client, candle_cache, symbol, cfg.candle_unit,     cfg.candle_count,     cfg)
    htf_candles = _fetch_candles(client, candle_cache, symbol, cfg.htf_candle_unit, cfg.htf_candle_count, cfg)
    if not candles or not htf_candles:
        return None

    # ── 진입 점수 ───────────────────────────────────
    score_result = compute_score(
        symbol=symbol,
        candles=candles,
        htf_candles=htf_candles,
        bids=[(bid_price, 0)],
        asks=[(ask_price, 0)],
        cfg=cfg,
        prev_close=quote.prev_close if quote else 0.0,
    )

    # ── 포지션 / 상태 ────────────────────────────────
    pos_snap = next((p for p in positions if p.symbol.key == key), None)
    state    = state_store.get(key)

    # (#7) 기존 보유 종목 자동 채택 — 잔고에 있지만 bot_state에 없는 경우
    if (pos_snap is not None and pos_snap.has_position
            and state is None
            and cfg.adopt_existing_positions):
        import time as _time
        state = PositionState(
            symbol_key=key,
            market_type=symbol.market_type,
            exchange=symbol.exchange,
            currency=symbol.currency,
            entry_time=_time.time(),            # 재시작 시점부터 타임스탑 시작
            avg_buy_price=pos_snap.avg_buy_price,
            quantity=pos_snap.quantity_total,
            available_quantity=pos_snap.quantity_available,
            max_price_since_entry=pos_snap.current_price,
        )
        state_store.set(state)
        state_store.save()
        logger.info(
            "[ADOPT] 기존 보유 종목 채택 | %s | qty=%s | avg=%.2f",
            key, pos_snap.quantity_total, pos_snap.avg_buy_price,
        )

    # 체결 확인된 실제 포지션 여부 (#2 핵심)
    has_real_position = (
        pos_snap is not None and pos_snap.has_position
        and state is not None and state.quantity > 0
    )

    # pending_buy 존재 여부 (접수 후 미체결)
    has_pending_buy = state is not None and state.has_pending_buy

    # 미체결 주문 (해당 종목)
    sym_buy_orders  = [o for o in open_orders if o.symbol.key == key and o.side == "buy"]
    sym_sell_orders = [o for o in open_orders if o.symbol.key == key and o.side == "sell"]

    # ── 최고가 갱신 / 브레이크이븐 ─────────────────────
    if has_real_position and state:
        if price > (state.max_price_since_entry or 0):
            state.max_price_since_entry = price
            state_store.set(state)

        gross_pnl = (price / state.avg_buy_price - 1.0) if state.avg_buy_price > 0 else 0.0
        if not state.breakeven_activated:
            if should_activate_breakeven(
                gross_pnl=gross_pnl,
                breakeven_activated=state.breakeven_activated,
                cfg=cfg,
            ):
                state.breakeven_activated = True
                state_store.set(state)
                logger.info(
                    "브레이크이븐 활성화 | %s | avg=%.4f | cur=%.4f",
                    key, state.avg_buy_price, price,
                )
    else:
        gross_pnl = 0.0

    # ── 매도 / 부분익절 신호 ───────────────────────────
    sell_signal       = None
    partial_signal_ok = False

    if has_real_position and state:
        hold_sec = _calc_hold_sec(state.entry_time)

        sell_signal = check_sell_signal(
            symbol=symbol,
            candles=candles,
            htf_candles=htf_candles,
            state=state,
            current_price=price,
            cfg=cfg,
            hold_sec=hold_sec,
            fx_rate=fx_rate,
        )

        # (#8) 부분익절 판단은 net_pnl(수수료 포함) 기준으로 계산
        if symbol.market_type == "domestic":
            from modules.indicators import calc_domestic_net_pnl_pct
            _partial_net_pnl = calc_domestic_net_pnl_pct(
                price, state.avg_buy_price,
                cfg.domestic_buy_fee_rate, cfg.domestic_sell_fee_rate, cfg.domestic_sell_tax_rate,
            )
        else:
            from modules.indicators import calc_overseas_net_pnl_pct
            _partial_net_pnl = calc_overseas_net_pnl_pct(
                price, state.avg_buy_price,
                cfg.overseas_buy_fee_rate, cfg.overseas_sell_fee_rate,
            )
        partial_signal_ok = check_partial_exit(
            net_pnl=_partial_net_pnl,  # (#8) gross → net 수정
            cfg=cfg,
            partial_exited=state.partial_exited,
        )

    qty_available = pos_snap.quantity_available if pos_snap else (state.available_quantity if state else 0.0)

    # ── [매도] 기존 매도 주문 없을 때 ─────────────────
    if has_real_position and state and not sym_sell_orders:

        # (A) 전량 매도
        if sell_signal and sell_signal.ok and qty_available > 0:
            if symbol.market_type == "domestic":
                chk = precheck_domestic_sell(symbol, qty_available, qty_available, price, bid_price)
            else:
                chk = precheck_overseas_sell(symbol, qty_available, qty_available, bid_price)

            if chk.ok:
                _submit_sell_order(
                    cfg, client, symbol, chk.price, chk.qty,
                    sell_signal.exit_reason, state, state_store, journal,
                    fx_rate, open_order_cache, account_cache,
                )

        # (B) 부분익절 (#6) — 전량 신호 없을 때만
        elif partial_signal_ok and qty_available > 0:
            partial_qty = max(1.0, qty_available * cfg.partial_exit_ratio)
            if symbol.market_type == "domestic":
                chk = precheck_domestic_sell(symbol, qty_available, partial_qty, price, bid_price)
            else:
                chk = precheck_overseas_sell(symbol, qty_available, partial_qty, bid_price)

            if chk.ok:
                result = _submit_sell_order(
                    cfg, client, symbol, chk.price, chk.qty,
                    "partial_exit", state, state_store, journal,
                    fx_rate, open_order_cache, account_cache,
                )
                if result:
                    state_store.set_partial_exited(key, True)
                    state_store.save()

    # ── [매도] 기존 매도 주문 있을 때 (#7) ─────────────
    elif has_real_position and state and sym_sell_orders:
        existing_order       = sym_sell_orders[0]
        existing_exit_reason = state.pending_exit_reason or ""

        # (#7) partial_exit 대기 중 → 전량청산 신호 발생 시 전환
        is_partial_pending  = (existing_exit_reason == "partial_exit")
        is_full_exit_signal = (
            sell_signal is not None and sell_signal.ok
            and sell_signal.exit_reason not in ("partial_exit", "unknown_exit")
        )

        if is_partial_pending and is_full_exit_signal:
            logger.info(
                "부분익절→전량청산 전환 | %s | new_reason=%s",
                key, sell_signal.exit_reason,
            )
            if symbol.market_type == "domestic":
                cancel_result = cancel_domestic_order(cfg, client, existing_order)
            else:
                cancel_result = cancel_overseas_order(cfg, client, existing_order)

            if cancel_result.success:
                open_order_cache.invalidate()   # (#8)
                account_cache.invalidate()
                state_store.clear_pending_exit_reason(key)
                state_store.set_partial_exited(key, False)
                state_store.save()

                # 전량 재매도
                if qty_available > 0:
                    if symbol.market_type == "domestic":
                        chk = precheck_domestic_sell(symbol, qty_available, qty_available, price, bid_price)
                    else:
                        chk = precheck_overseas_sell(symbol, qty_available, qty_available, bid_price)
                    if chk.ok:
                        _submit_sell_order(
                            cfg, client, symbol, chk.price, chk.qty,
                            sell_signal.exit_reason, state, state_store, journal,
                            fx_rate, open_order_cache, account_cache,
                        )
            else:
                logger.warning("부분익절 취소 실패 → 전량전환 미완료 | %s", key)

        # (#8) 부분익절 조건 소멸 시 기존 부분익절 주문 취소
        # 전량청산 신호도 없고 부분익절 조건도 사라진 경우 → 추격 매도 방지
        elif is_partial_pending and not partial_signal_ok and not (sell_signal and sell_signal.ok):
            logger.info(
                "부분익절 조건 소멸 → 주문 취소 | %s | reason=%s",
                key, existing_exit_reason,
            )
            if symbol.market_type == "domestic":
                cancel_result = cancel_domestic_order(cfg, client, existing_order)
            else:
                cancel_result = cancel_overseas_order(cfg, client, existing_order)
            if cancel_result.success:
                open_order_cache.invalidate()
                account_cache.invalidate()
                state_store.clear_pending_exit_reason(key)
                state_store.set_partial_exited(key, False)
                state_store.save()
                logger.info("부분익절 주문 취소 완료 | %s", key)
            else:
                logger.warning("부분익절 주문 취소 실패 | %s", key)

        # aggressive 재호가
        elif sell_signal and sell_signal.aggressive:
            cancel_r, new_r = requote_order(cfg, client, existing_order, bid_price)
            if cancel_r.success:
                open_order_cache.invalidate()   # (#8)
                account_cache.invalidate()
                if new_r.success and sell_signal:
                    state_store.set_pending_exit_reason(key, sell_signal.exit_reason)
                    state_store.save()
                    logger.info("공격적 재호가 완료 | %s", key)

    # ── [매수 주문] 점수 하락 시 취소 ─────────────────
    for buy_ord in sym_buy_orders:
        cancel_threshold = cfg.min_entry_score * cfg.buy_cancel_score_ratio
        # 주문 접수 시각 추정 (pending_buy_submitted_at 활용)
        submitted_at = 0.0
        if state and state.has_pending_buy:
            submitted_at = state.pending_buy_submitted_at
        age = time.time() - submitted_at if submitted_at > 0 else cfg.buy_min_order_age_sec + 1

        if score_result.total < cancel_threshold and age >= cfg.buy_min_order_age_sec:
            logger.info("매수 점수 하락 → 취소 | %s | score=%.1f", key, score_result.total)
            if symbol.market_type == "domestic":
                cancel_result = cancel_domestic_order(cfg, client, buy_ord)
            else:
                cancel_result = cancel_overseas_order(cfg, client, buy_ord)
            if cancel_result.success:
                state_store.cancel_pending_buy(key)
                open_order_cache.invalidate()   # (#8)
                account_cache.invalidate()
                state_store.save()

    # ── [매수 판단] (#5 active_count / #13-3 하드필터) ──
    can_buy, buy_block_reason = risk_mgr.can_enter(key)
    market_ok, market_reason  = (
        market_guard.can_new_entry_domestic()
        if symbol.market_type == "domestic"
        else market_guard.can_new_entry_overseas()
    )

    # (#13-3) 하드필터 boolean 명시적 검사
    hard_filter_ok = (
        score_result.htf_trend_ok
        and score_result.cur_trend_ok
        and score_result.pullback_ok
        and score_result.rsi_ok
        and score_result.volume_ok
        and score_result.spread_ok
    )

    # (#5) active_count_ref[0] — 루프 내 즉시 갱신된 값 사용
    buy_ok = (
        can_buy
        and market_ok
        and not has_real_position
        and not has_pending_buy          # 이미 접수 대기 중이면 중복 금지
        and not sym_buy_orders
        and not sym_sell_orders
        and score_result.total >= cfg.min_entry_score
        and hard_filter_ok
        and active_count_ref[0] < cfg.max_active_positions
    )

    buy_reason = (
        buy_block_reason or market_reason
        or ("하드필터 미충족" if not hard_filter_ok else
            f"score={score_result.total:.1f}" if score_result.total >= cfg.min_entry_score else
            f"score 부족({score_result.total:.1f}<{cfg.min_entry_score})")
    )

    if buy_ok:
        if symbol.market_type == "domestic":
            chk = precheck_domestic_buy(cfg, client, symbol, price, ask_price)
        else:
            chk = precheck_overseas_buy(cfg, client, symbol, price, ask_price, fx_rate)

        if chk.ok:
            result = _submit_buy_order(
                cfg, client, symbol, chk.price, chk.qty,
                score_result.total, state_store, journal, fx_rate,
            )
            if result:
                active_count_ref[0] += 1   # (#5) 즉시 갱신
        else:
            logger.info("매수 사전체크 실패 | %s | %s", key, chk.reason)

    # ── status_log ────────────────────────────────
    journal.write_status({
        "timestamp":       now_str(),
        "market_type":     symbol.market_type,
        "exchange":        symbol.exchange,
        "symbol":          symbol.code,
        "name":            symbol.name,
        "score":           round(score_result.total, 2),
        "current_price":   price,
        "bid_price":       bid_price,
        "ask_price":       ask_price,
        "spread_pct":      round((ask_price - bid_price) / price, 6) if price > 0 else 0,
        "htf_trend_ok":    score_result.htf_trend_ok,
        "cur_trend_ok":    score_result.cur_trend_ok,
        "pullback_ok":     score_result.pullback_ok,
        "rsi_ok":          score_result.rsi_ok,
        "volume_ok":       score_result.volume_ok,
        "spread_ok":       score_result.spread_ok,
        "quantity_total":  pos_snap.quantity_total     if pos_snap else 0,
        "quantity_available": pos_snap.quantity_available if pos_snap else 0,
        "avg_buy_price":   pos_snap.avg_buy_price      if pos_snap else 0,
        "position_value":  pos_snap.position_value     if pos_snap else 0,
        "gross_pnl_pct":   pos_snap.gross_pnl_pct      if pos_snap else 0,
        "net_pnl_pct":     pos_snap.net_pnl_pct        if pos_snap else 0,
        "open_order_count": len(sym_buy_orders) + len(sym_sell_orders),
        "buy_ok":          buy_ok,
        "buy_reason":      buy_reason,
        "sell_ok":         bool(sell_signal and sell_signal.ok),
        "sell_reason":     sell_signal.reason if sell_signal else "",
        "partial_ok":      partial_signal_ok,
        "circuit_breaker_active": not can_buy,
        "pending_buy":     has_pending_buy,
    })

    return {
        "symbol":         key,
        "symbol_obj":     symbol,
        "score_result":   score_result,
        "price":          price,
        "buy_ok":         buy_ok,
        "sell_ok":        bool(sell_signal and sell_signal.ok),
        "has_position":   has_real_position,
        "pending_buy":    has_pending_buy,
        "net_pnl_pct":    pos_snap.net_pnl_pct   if pos_snap else 0.0,
        "quantity_total": pos_snap.quantity_total if pos_snap else 0,
        "avg_buy_price":  pos_snap.avg_buy_price  if pos_snap else 0,
        "position_value": pos_snap.position_value if pos_snap else 0,
        "currency":       symbol.currency,
    }


# ─────────────────────────────────────────────
# 메인 진입점
# ─────────────────────────────────────────────

def main() -> None:
    cfg = Config.from_env()
    cfg.validate()

    Path(cfg.log_file).parent.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg.log_file)
    logger.info("=" * 60)
    logger.info("KIS 주식 자동매매 봇 v2 시작")
    logger.info("ENV=%s | ORDER_MODE=%s | SCOPE=%s", cfg.env, cfg.order_mode, cfg.market_scope)
    logger.info("=" * 60)

    _confirm_live_mode(cfg)

    auth        = KISAuth(cfg)
    auth.ensure_token()
    client      = KISClient(cfg, auth)

    journal     = CsvJournal(cfg.status_csv_file, cfg.trade_csv_file)
    state_store = StateStore(cfg.bot_state_file)
    state_store.load()

    # (#4) 전역 리스크 상태 — bot_state.json의 "risk_state" 키에서 복원
    risk_state  = RiskManager.state_from_dict(state_store._global)
    risk_mgr    = RiskManager(cfg, risk_state)
    market_guard= MarketGuard(cfg)

    account_cache    = AccountCache(ttl_sec=cfg.balance_cache_sec)
    open_order_cache = OpenOrderCache(ttl_sec=cfg.order_cache_sec)
    candle_cache     = CandleCache(min_interval_sec=cfg.candle_min_interval_sec)
    quote_cache      = QuoteCache(ttl_sec=2.0)
    fx_cache         = FxRateCache(ttl_sec=60.0)
    domestic_sym_cache = DomesticSymbolCache(refresh_sec=cfg.market_info_refresh_sec)
    overseas_wl_cache  = OverseasWatchlistCache(refresh_sec=3600)

    cfg_lock = threading.Lock()
    screen   = ScreenPrinter(
        use_smooth_refresh=cfg.use_smooth_refresh,
        console_clear=cfg.console_clear_each_loop,
    )

    if cfg.auto_wfa_enabled:
        wfa = WFAScheduler(cfg, cfg_lock)
        wfa.start()
        logger.info("WFA 스케줄러 시작")

    logger.info("초기화 완료 — 메인 루프 시작")

    FILL_CHECK_INTERVAL  = getattr(cfg, "fill_check_interval_sec", 10.0)
    PENDING_BUY_EXPIRE_SEC = getattr(cfg, "pending_buy_expire_sec", 1800.0)  # 30분
    last_fill_check      = 0.0
    loop_count          = 0

    while not _shutdown.is_set():
        loop_start  = time.time()
        loop_count += 1

        try:
            auth.ensure_token()
            fx_rate = fx_cache.get(client)

            # 종목 선정
            domestic_symbols: list[Symbol] = []
            overseas_symbols:  list[Symbol] = []

            if cfg.domestic_enabled and cfg.market_scope in ("domestic", "both"):
                domestic_symbols = select_domestic_symbols(cfg, client, domestic_sym_cache)
            if cfg.overseas_enabled and cfg.market_scope in ("overseas", "both"):
                overseas_symbols = select_overseas_symbols(cfg, client, overseas_wl_cache)

            # 미체결 주문 조회
            try:
                dom_open_orders = parse_domestic_open_orders(open_order_cache.get_domestic(client))
            except Exception as e:
                logger.warning("국내 미체결 조회 실패: %s", e)
                dom_open_orders = []
            try:
                ovs_open_orders = parse_overseas_open_orders(open_order_cache.get_overseas(client))
            except Exception as e:
                logger.warning("해외 미체결 조회 실패: %s", e)
                ovs_open_orders = []
            all_open_orders = dom_open_orders + ovs_open_orders

            # 포지션 조회
            dom_positions = build_domestic_position_snapshots(
                client, domestic_symbols, current_prices={},
                buy_fee_rate=cfg.domestic_buy_fee_rate,
                sell_fee_rate=cfg.domestic_sell_fee_rate,
                sell_tax_rate=cfg.domestic_sell_tax_rate,
            ) if cfg.domestic_enabled else []

            ovs_positions = build_overseas_position_snapshots(
                client, fx_rate,
                buy_fee_rate=cfg.overseas_buy_fee_rate,
                sell_fee_rate=cfg.overseas_sell_fee_rate,
            ) if cfg.overseas_enabled else []

            all_positions = dom_positions + ovs_positions

            # 보유 종목 강제 포함
            domestic_symbols = merge_held_symbols(domestic_symbols, dom_positions, dom_open_orders)
            overseas_symbols  = merge_held_symbols(overseas_symbols,  ovs_positions, ovs_open_orders)

            # (#5) active_count — mutable list ref (루프 내 즉시 갱신)
            active_count_ref = [
                sum(1 for p in all_positions if p.has_position) +
                sum(1 for o in all_open_orders if o.side == "buy") +
                sum(1 for s in state_store.all() if s.has_pending_buy)
            ]

            # 장 마감 전 주문 취소
            if cfg.cancel_open_orders_before_close:
                if market_guard.should_cancel_open_orders_domestic():
                    res_list = cancel_all_open_orders(cfg, client, dom_open_orders, "domestic")
                    if any(r.success for r in res_list):
                        open_order_cache.invalidate()
                if market_guard.should_cancel_open_orders_overseas():
                    res_list = cancel_all_open_orders(cfg, client, ovs_open_orders, "overseas")
                    if any(r.success for r in res_list):
                        open_order_cache.invalidate()

            # (#3) 체결 감지 — 주기적 실행
            now = time.time()
            if now - last_fill_check >= FILL_CHECK_INTERVAL:
                fill_changed = _detect_fills_via_daily_api(
                    client, state_store, risk_mgr, journal, cfg, fx_rate
                )
                last_fill_check = now

                # (#5-1) 체결 발생 시 캐시 무효화 및 포지션/미체결 재조회
                if fill_changed:
                    open_order_cache.invalidate()
                    account_cache.invalidate()
                    try:
                        dom_open_orders = parse_domestic_open_orders(
                            open_order_cache.get_domestic(client)
                        )
                    except Exception:
                        pass
                    try:
                        ovs_open_orders = parse_overseas_open_orders(
                            open_order_cache.get_overseas(client)
                        )
                    except Exception:
                        pass
                    all_open_orders = dom_open_orders + ovs_open_orders
                    # active_count 재계산
                    active_count_ref[0] = (
                        sum(1 for p in all_positions if p.has_position) +
                        sum(1 for o in all_open_orders if o.side == "buy") +
                        sum(1 for s in state_store.all() if s.has_pending_buy)
                    )

            # (#5-2) stale pending_buy 자동 만료 — 장 마감 취소/거부된 주문 정리
            now_ts = time.time()
            for st in list(state_store.all()):
                if not st.has_pending_buy:
                    continue
                age = now_ts - st.pending_buy_submitted_at
                if age < PENDING_BUY_EXPIRE_SEC:
                    continue
                # 미체결 목록에도 없고 만료 → 클리어
                still_open = any(
                    o.order_no == st.pending_buy_order_no
                    for o in all_open_orders
                )
                if not still_open:
                    logger.warning(
                        "stale pending_buy 만료 클리어 | %s | order_no=%s | age=%.0f초",
                        st.symbol_key, st.pending_buy_order_no, age,
                    )
                    state_store.cancel_pending_buy(st.symbol_key)
                    state_store.save()

            # 종목별 처리
            results: list[dict] = []
            for symbol in domestic_symbols + overseas_symbols:
                if _shutdown.is_set():
                    break
                res = _process_symbol(
                    symbol, cfg, client, state_store, risk_mgr,
                    candle_cache, quote_cache, open_order_cache, account_cache,
                    journal, all_positions, all_open_orders,
                    fx_rate, market_guard, active_count_ref,
                )
                if res:
                    results.append(res)

            # 화면 출력
            position_rows = [
                {
                    "symbol":           r["symbol"],
                    "quantity_total":   r["quantity_total"],
                    "avg_buy_price":    r["avg_buy_price"],
                    "current_price":    r["price"],
                    "position_value":   r["position_value"],
                    "net_pnl_pct":      r["net_pnl_pct"],
                    "currency":         r["currency"],
                    "status": "보유중" if r["has_position"] else ("접수중" if r.get("pending_buy") else "-"),
                }
                for r in results if r["has_position"] or r.get("pending_buy")
            ]
            score_rows = [
                {
                    "symbol":    r["symbol"],
                    "total":     r["score_result"].total,
                    "htf_trend": r["score_result"].htf_trend,
                    "cur_trend": r["score_result"].cur_trend,
                    "pullback":  r["score_result"].pullback,
                    "rsi":       r["score_result"].rsi,
                    "volume":    r["score_result"].volume,
                    "spread":    r["score_result"].spread,
                    "buy_ok":    r["buy_ok"],
                }
                for r in results
            ]
            order_rows = [
                {
                    "symbol_key":         o.symbol.key,
                    "side":               o.side,
                    "price":              o.price,
                    "quantity":           o.quantity,
                    "filled_quantity":    o.filled_quantity,
                    "remaining_quantity": o.remaining_quantity,
                    "order_no":           o.order_no,
                }
                for o in all_open_orders
            ]

            circuit_until = ""
            if risk_state.circuit_breaker_until > time.time():
                circuit_until = datetime.fromtimestamp(
                    risk_state.circuit_breaker_until
                ).strftime("%H:%M:%S")

            screen.render(
                cfg_env=cfg.env,
                cfg_order_mode=cfg.order_mode,
                market_scope=cfg.market_scope,
                positions=position_rows,
                scores=score_rows,
                open_orders=order_rows,
                daily_pnl_krw=risk_state.daily_realized_pnl_krw,
                trade_count=risk_state.daily_trade_count,
                loss_limit_hit=risk_state.daily_loss_limit_hit,
                circuit_breaker_until=circuit_until,
                extra_msg=(
                    f"루프#{loop_count} | 종목={len(domestic_symbols)+len(overseas_symbols)} | "
                    f"활성={active_count_ref[0]} | "
                    f"체결확인={int(time.time()-last_fill_check):.0f}초전"
                ),
            )

        except KeyboardInterrupt:
            _shutdown.set()
            break
        except Exception as e:
            logger.exception("메인 루프 예외: %s", e)

        elapsed   = time.time() - loop_start
        sleep_sec = max(0.0, cfg.poll_interval_sec - elapsed)
        if sleep_sec > 0:
            _shutdown.wait(timeout=sleep_sec)

    logger.info("봇 종료 — 상태 저장 중...")
    try:
        persist_risk_state(state_store, risk_mgr)
    except Exception as e:
        logger.error("종료 시 상태 저장 실패: %s", e)
    logger.info("봇 정상 종료.")


if __name__ == "__main__":
    main()
