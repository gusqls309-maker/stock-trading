"""주문 실행 — 국내/해외 지정가 매수/매도, 취소/정정, 사전체크.

설계 원칙:
  - 주문 성공 후에만 상태를 변경합니다.
  - OrderResult.success=False 시 pending_exit_reason 등 상태를 오염시키지 않습니다.
  - live 모드 주문은 반드시 사전 로그를 남깁니다.
  - signal 모드는 API 호출 없이 즉시 성공 더미를 반환합니다.
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from .config import Config
from .kis_client import KISClient
from .types import (
    BuyableInfo,
    ExitReason,
    OrderResult,
    OrderSide,
    OrderSnapshot,
    Symbol,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 자체 주문 ID 생성
# ─────────────────────────────────────────────

def make_bot_order_id(side: OrderSide, symbol_key: str) -> str:
    ts = int(time.time() * 1000)
    uid = uuid.uuid4().hex[:6]
    return f"BOT-{side.upper()}-{symbol_key.replace(':', '_')}-{ts}-{uid}"


# ─────────────────────────────────────────────
# 사전 체크 결과
# ─────────────────────────────────────────────

@dataclass
class PreCheckResult:
    ok: bool
    reason: str
    qty: float = 0.0
    price: float = 0.0


# ─────────────────────────────────────────────
# 국내주식 주문 사전체크
# ─────────────────────────────────────────────

def precheck_domestic_buy(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    current_price: float,
    ask_price: float,
) -> PreCheckResult:
    """국내주식 매수 사전체크 — 가능 금액 / 수량 / 가격 단위 검증."""
    if current_price <= 0 or ask_price <= 0:
        return PreCheckResult(ok=False, reason="현재가 또는 매도호가 0 이하")

    buy_amount = cfg.domestic_buy_krw_amount
    if buy_amount <= 0:
        return PreCheckResult(ok=False, reason="매수 금액 설정 오류 (≤0)")

    # 주문 가격 = ask_price 기준 지정가
    order_price = _snap_to_domestic_tick(ask_price)
    if order_price <= 0:
        return PreCheckResult(ok=False, reason=f"호가 단위 변환 실패: {ask_price}")

    # 매수 가능 금액 조회 (signal 모드는 설정값으로 추정)
    if cfg.order_mode == "signal":
        qty = int(buy_amount / order_price)
        if qty < 1:
            return PreCheckResult(ok=False, reason=f"매수 수량 0 (금액={buy_amount:,.0f}, 가격={order_price:,.0f})")
        return PreCheckResult(ok=True, reason="signal 모드 사전체크 통과", qty=float(qty), price=order_price)

    try:
        info = client.get_domestic_buyable_cash(symbol.code, order_price)
        buyable_qty = int(info.get("max_buy_qty", 0) or 0)
        if buyable_qty < 1:
            return PreCheckResult(ok=False, reason=f"매수 가능 수량 0 (잔고 부족)")
        # 설정 금액 기준 수량과 비교해 작은 값으로
        target_qty = int(buy_amount / order_price)
        final_qty = min(target_qty, buyable_qty)
        if final_qty < 1:
            return PreCheckResult(ok=False, reason=f"유효 수량 0 (target={target_qty}, buyable={buyable_qty})")
        return PreCheckResult(ok=True, reason="사전체크 통과", qty=float(final_qty), price=order_price)
    except Exception as e:
        logger.warning("국내 매수 사전체크 API 오류: %s", e)
        # fallback: 설정 기준 추정
        qty = int(buy_amount / order_price)
        if qty < 1:
            return PreCheckResult(ok=False, reason=f"사전체크 API 실패 및 추정 수량 0")
        return PreCheckResult(ok=True, reason=f"사전체크 API 실패→추정 qty={qty}", qty=float(qty), price=order_price)


def precheck_domestic_sell(
    symbol: Symbol,
    qty_available: float,
    sell_qty: float,
    current_price: float,
    bid_price: float,
) -> PreCheckResult:
    """국내주식 매도 사전체크."""
    if qty_available <= 0:
        return PreCheckResult(ok=False, reason="매도 가능 수량 없음")
    if sell_qty <= 0:
        return PreCheckResult(ok=False, reason="매도 수량 0 이하")
    actual_qty = min(sell_qty, qty_available)
    order_price = _snap_to_domestic_tick(bid_price if bid_price > 0 else current_price)
    return PreCheckResult(ok=True, reason="매도 사전체크 통과", qty=actual_qty, price=order_price)


# ─────────────────────────────────────────────
# 해외주식 주문 사전체크
# ─────────────────────────────────────────────

def precheck_overseas_buy(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    current_price: float,
    ask_price: float,
    fx_rate: float,
) -> PreCheckResult:
    """해외주식 매수 사전체크."""
    if current_price <= 0 or ask_price <= 0:
        return PreCheckResult(ok=False, reason="현재가 또는 매도호가 0 이하")
    if fx_rate <= 0:
        return PreCheckResult(ok=False, reason=f"환율 오류: {fx_rate}")

    buy_usd = cfg.overseas_buy_usd_amount
    if buy_usd <= 0:
        return PreCheckResult(ok=False, reason="해외 매수 USD 금액 설정 오류")

    order_price = round(ask_price, 2)  # 해외주식은 소수점 2자리

    if cfg.order_mode == "signal":
        qty = int(buy_usd / order_price)
        if qty < 1:
            return PreCheckResult(ok=False, reason=f"매수 수량 0 (USD={buy_usd:.2f}, 가격={order_price:.2f})")
        return PreCheckResult(ok=True, reason="signal 모드 사전체크 통과", qty=float(qty), price=order_price)

    try:
        info = client.get_overseas_buyable_cash(symbol.exchange, symbol.code, order_price)
        buyable_qty = int(float(info.get("ord_psbl_qty", 0) or 0))
        target_qty = int(buy_usd / order_price)
        final_qty = min(target_qty, buyable_qty)
        if final_qty < 1:
            return PreCheckResult(ok=False, reason=f"유효 수량 0 (target={target_qty}, buyable={buyable_qty})")
        return PreCheckResult(ok=True, reason="사전체크 통과", qty=float(final_qty), price=order_price)
    except Exception as e:
        logger.warning("해외 매수 사전체크 API 오류: %s", e)
        qty = int(buy_usd / order_price)
        if qty < 1:
            return PreCheckResult(ok=False, reason="사전체크 API 실패 및 추정 수량 0")
        return PreCheckResult(ok=True, reason=f"사전체크 API 실패→추정 qty={qty}", qty=float(qty), price=order_price)


def precheck_overseas_sell(
    symbol: Symbol,
    qty_available: float,
    sell_qty: float,
    bid_price: float,
) -> PreCheckResult:
    """해외주식 매도 사전체크."""
    if qty_available <= 0:
        return PreCheckResult(ok=False, reason="매도 가능 수량 없음")
    actual_qty = min(sell_qty, qty_available) if sell_qty > 0 else qty_available
    order_price = round(bid_price, 2) if bid_price > 0 else 0.0
    if order_price <= 0:
        return PreCheckResult(ok=False, reason="매도 호가 0 이하")
    return PreCheckResult(ok=True, reason="매도 사전체크 통과", qty=actual_qty, price=order_price)


# ─────────────────────────────────────────────
# 국내주식 주문 실행
# ─────────────────────────────────────────────

def place_domestic_limit_buy(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    price: float,
    qty: float,
) -> OrderResult:
    """국내주식 지정가 매수."""
    bot_id = make_bot_order_id("buy", symbol.key)
    _log_order_intent("국내매수", cfg, symbol, price, qty, bot_id)

    if cfg.order_mode == "signal":
        return _signal_result(symbol, "buy", price, qty, bot_id)

    try:
        raw = client.place_domestic_limit_buy(symbol.code, price, int(qty))
        return _parse_domestic_order_result(raw, symbol, "buy", price, qty, bot_id)
    except Exception as e:
        logger.error("국내 매수 주문 실패 | %s | %s", symbol.key, e)
        return OrderResult(
            success=False, symbol=symbol, side="buy",
            bot_order_id=bot_id, error_msg=str(e),
        )


def place_domestic_limit_sell(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    price: float,
    qty: float,
) -> OrderResult:
    """국내주식 지정가 매도."""
    bot_id = make_bot_order_id("sell", symbol.key)
    _log_order_intent("국내매도", cfg, symbol, price, qty, bot_id)

    if cfg.order_mode == "signal":
        return _signal_result(symbol, "sell", price, qty, bot_id)

    try:
        raw = client.place_domestic_limit_sell(symbol.code, price, int(qty))
        return _parse_domestic_order_result(raw, symbol, "sell", price, qty, bot_id)
    except Exception as e:
        logger.error("국내 매도 주문 실패 | %s | %s", symbol.key, e)
        return OrderResult(
            success=False, symbol=symbol, side="sell",
            bot_order_id=bot_id, error_msg=str(e),
        )


def cancel_domestic_order(
    cfg: Config,
    client: KISClient,
    order: OrderSnapshot,
) -> OrderResult:
    """국내주식 주문 취소."""
    logger.info(
        "국내 취소 요청 | %s | order_no=%s | qty=%s",
        order.symbol.key, order.order_no, order.remaining_quantity,
    )
    if cfg.order_mode == "signal":
        return _signal_result(order.symbol, order.side, order.price, order.remaining_quantity, "")

    try:
        raw = client.cancel_domestic_order(
            order_no=order.order_no,
            original_order_no=order.original_order_no or order.order_no,
            krx_fwdg_ord_orgno=order.krx_fwdg_ord_orgno,  # (#4)
            symbol=order.symbol.code,
            qty=int(order.remaining_quantity),
        )
        return _parse_domestic_order_result(raw, order.symbol, order.side, order.price, order.remaining_quantity, "")
    except Exception as e:
        logger.error("국내 취소 실패 | %s | order_no=%s | %s", order.symbol.key, order.order_no, e)
        return OrderResult(success=False, symbol=order.symbol, side=order.side, error_msg=str(e))


def modify_domestic_order(
    cfg: Config,
    client: KISClient,
    order: OrderSnapshot,
    new_price: float,
    new_qty: float,
) -> OrderResult:
    """국내주식 주문 정정."""
    logger.info(
        "국내 정정 요청 | %s | order_no=%s | new_price=%.0f | new_qty=%s",
        order.symbol.key, order.order_no, new_price, new_qty,
    )
    if cfg.order_mode == "signal":
        return _signal_result(order.symbol, order.side, new_price, new_qty, "")

    try:
        raw = client.modify_domestic_order(
            order_no=order.order_no,
            original_order_no=order.original_order_no or order.order_no,
            krx_fwdg_ord_orgno=order.krx_fwdg_ord_orgno,  # (#4)
            symbol=order.symbol.code,
            new_price=new_price,
            qty=int(new_qty),
        )
        return _parse_domestic_order_result(raw, order.symbol, order.side, new_price, new_qty, "")
    except Exception as e:
        logger.error("국내 정정 실패 | %s | order_no=%s | %s", order.symbol.key, order.order_no, e)
        return OrderResult(success=False, symbol=order.symbol, side=order.side, error_msg=str(e))


# ─────────────────────────────────────────────
# 해외주식 주문 실행
# ─────────────────────────────────────────────

def place_overseas_limit_buy(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    price: float,
    qty: float,
) -> OrderResult:
    """해외주식 지정가 매수."""
    bot_id = make_bot_order_id("buy", symbol.key)
    _log_order_intent("해외매수", cfg, symbol, price, qty, bot_id)

    if cfg.order_mode == "signal":
        return _signal_result(symbol, "buy", price, qty, bot_id)

    try:
        raw = client.place_overseas_limit_buy(
            exchange=symbol.exchange,
            symbol_code=symbol.code,
            price=price,
            qty=int(qty),
        )
        return _parse_overseas_order_result(raw, symbol, "buy", price, qty, bot_id)
    except Exception as e:
        logger.error("해외 매수 주문 실패 | %s | %s", symbol.key, e)
        return OrderResult(
            success=False, symbol=symbol, side="buy",
            bot_order_id=bot_id, error_msg=str(e),
        )


def place_overseas_limit_sell(
    cfg: Config,
    client: KISClient,
    symbol: Symbol,
    price: float,
    qty: float,
) -> OrderResult:
    """해외주식 지정가 매도."""
    bot_id = make_bot_order_id("sell", symbol.key)
    _log_order_intent("해외매도", cfg, symbol, price, qty, bot_id)

    if cfg.order_mode == "signal":
        return _signal_result(symbol, "sell", price, qty, bot_id)

    try:
        raw = client.place_overseas_limit_sell(
            exchange=symbol.exchange,
            symbol_code=symbol.code,
            price=price,
            qty=int(qty),
        )
        return _parse_overseas_order_result(raw, symbol, "sell", price, qty, bot_id)
    except Exception as e:
        logger.error("해외 매도 주문 실패 | %s | %s", symbol.key, e)
        return OrderResult(
            success=False, symbol=symbol, side="sell",
            bot_order_id=bot_id, error_msg=str(e),
        )


def cancel_overseas_order(
    cfg: Config,
    client: KISClient,
    order: OrderSnapshot,
) -> OrderResult:
    """해외주식 주문 취소."""
    logger.info(
        "해외 취소 요청 | %s | order_no=%s | qty=%s",
        order.symbol.key, order.order_no, order.remaining_quantity,
    )
    if cfg.order_mode == "signal":
        return _signal_result(order.symbol, order.side, order.price, order.remaining_quantity, "")

    try:
        raw = client.cancel_overseas_order(
            exchange=order.symbol.exchange,
            order_no=order.order_no,
            original_order_no=order.original_order_no or order.order_no,
            symbol=order.symbol.code,          # #2-5 kis_client 파라미터명은 symbol
            qty=int(order.remaining_quantity),
        )
        return _parse_overseas_order_result(raw, order.symbol, order.side, order.price, order.remaining_quantity, "")
    except Exception as e:
        logger.error("해외 취소 실패 | %s | order_no=%s | %s", order.symbol.key, order.order_no, e)
        return OrderResult(success=False, symbol=order.symbol, side=order.side, error_msg=str(e))


def modify_overseas_order(
    cfg: Config,
    client: KISClient,
    order: OrderSnapshot,
    new_price: float,
    new_qty: float,
) -> OrderResult:
    """해외주식 주문 정정."""
    logger.info(
        "해외 정정 요청 | %s | order_no=%s | new_price=%.4f | new_qty=%s",
        order.symbol.key, order.order_no, new_price, new_qty,
    )
    if cfg.order_mode == "signal":
        return _signal_result(order.symbol, order.side, new_price, new_qty, "")

    try:
        raw = client.modify_overseas_order(
            exchange=order.symbol.exchange,
            order_no=order.order_no,
            original_order_no=order.original_order_no or order.order_no,
            symbol=order.symbol.code,          # #2-5 kis_client 파라미터명
            new_price=new_price,
            qty=int(new_qty),                  # kis_client 파라미터명은 qty
        )
        return _parse_overseas_order_result(raw, order.symbol, order.side, new_price, new_qty, "")
    except Exception as e:
        logger.error("해외 정정 실패 | %s | order_no=%s | %s", order.symbol.key, order.order_no, e)
        return OrderResult(success=False, symbol=order.symbol, side=order.side, error_msg=str(e))


# ─────────────────────────────────────────────
# 미체결 주문 재호가 (cancel-and-new 개념)
# ─────────────────────────────────────────────

def requote_order(
    cfg: Config,
    client: KISClient,
    order: OrderSnapshot,
    new_price: float,
) -> tuple[OrderResult, OrderResult]:
    """
    기존 주문 취소 후 새 가격으로 재주문.
    반환: (cancel_result, new_order_result)
    새 주문은 취소 성공 후에만 시도합니다.
    """
    cancel_result = (
        cancel_domestic_order(cfg, client, order)
        if order.symbol.market_type == "domestic"
        else cancel_overseas_order(cfg, client, order)
    )

    if not cancel_result.success:
        logger.warning(
            "재호가 실패 (취소 불가) | %s | order_no=%s",
            order.symbol.key, order.order_no,
        )
        dummy = OrderResult(
            success=False, symbol=order.symbol, side=order.side,
            error_msg="취소 실패로 재주문 미실행",
        )
        return cancel_result, dummy

    # 취소 성공 → 재주문
    remaining = order.remaining_quantity
    if remaining <= 0:
        remaining = order.quantity

    if order.symbol.market_type == "domestic":
        new_result = place_domestic_limit_buy(cfg, client, order.symbol, new_price, remaining) \
            if order.side == "buy" else \
            place_domestic_limit_sell(cfg, client, order.symbol, new_price, remaining)
    else:
        new_result = place_overseas_limit_buy(cfg, client, order.symbol, new_price, remaining) \
            if order.side == "buy" else \
            place_overseas_limit_sell(cfg, client, order.symbol, new_price, remaining)

    return cancel_result, new_result


# ─────────────────────────────────────────────
# 장 마감 전 미체결 전량 취소
# ─────────────────────────────────────────────

def cancel_all_open_orders(
    cfg: Config,
    client: KISClient,
    open_orders: list[OrderSnapshot],
    market_type: str = "both",
) -> list[OrderResult]:
    """미체결 주문 전량 취소 (장 마감 전 호출)."""
    results: list[OrderResult] = []
    for order in open_orders:
        if market_type != "both" and order.symbol.market_type != market_type:
            continue
        if order.symbol.market_type == "domestic":
            result = cancel_domestic_order(cfg, client, order)
        else:
            result = cancel_overseas_order(cfg, client, order)
        results.append(result)
        if result.success:
            logger.info("마감 전 취소 완료 | %s | order_no=%s", order.symbol.key, order.order_no)
        else:
            logger.warning("마감 전 취소 실패 | %s | order_no=%s", order.symbol.key, order.order_no)
    return results


# ─────────────────────────────────────────────
# 국내주식 호가 단위 (KRX 규정)
# ─────────────────────────────────────────────

def _snap_to_domestic_tick(price: float) -> float:
    """KRX 호가 단위 기준으로 가격을 내림 조정합니다."""
    if price < 1_000:
        tick = 1
    elif price < 5_000:
        tick = 5
    elif price < 10_000:
        tick = 10
    elif price < 50_000:
        tick = 50
    elif price < 100_000:
        tick = 100
    elif price < 500_000:
        tick = 500
    else:
        tick = 1_000
    return (int(price) // tick) * tick


def tick_size_domestic(price: float) -> float:
    """국내주식 호가 단위 반환."""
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


# ─────────────────────────────────────────────
# 내부 헬퍼
# ─────────────────────────────────────────────

def _log_order_intent(
    label: str,
    cfg: Config,
    symbol: Symbol,
    price: float,
    qty: float,
    bot_id: str,
) -> None:
    mode_tag = f"[{cfg.env.upper()}/{cfg.order_mode.upper()}]"
    logger.info(
        "%s 주문 의도 %s | %s | price=%s | qty=%s | bot_id=%s",
        label, mode_tag, symbol.key, price, qty, bot_id,
    )


def _signal_result(symbol: Symbol, side: OrderSide, price: float, qty: float, bot_id: str) -> OrderResult:
    """signal 모드 더미 성공 결과."""
    return OrderResult(
        success=True,
        symbol=symbol,
        side=side,
        order_no="SIGNAL",
        price=price,
        quantity=qty,
        bot_order_id=bot_id or make_bot_order_id(side, symbol.key),
        error_code="",
        error_msg="signal 모드",
    )


def _parse_domestic_order_result(
    raw: dict,
    symbol: Symbol,
    side: OrderSide,
    price: float,
    qty: float,
    bot_id: str,
) -> OrderResult:
    """KIS 국내주식 주문 응답 파싱."""
    rt_cd = str(raw.get("rt_cd", "9") or "9")
    msg1  = str(raw.get("msg1", "") or "")
    output = raw.get("output", raw) or {}

    if rt_cd != "0":
        return OrderResult(
            success=False,
            symbol=symbol,
            side=side,
            bot_order_id=bot_id,
            error_code=str(raw.get("msg_cd", "") or ""),
            error_msg=msg1,
            raw_response=_mask_response(raw),
        )

    krx_orgno = str(output.get("KRX_FWDG_ORD_ORGNO", "") or "")
    odno       = str(output.get("ODNO", "") or "")
    ord_dt     = str(output.get("ORD_DT", "") or "")

    return OrderResult(
        success=True,
        symbol=symbol,
        side=side,
        order_no=odno,                   # ODNO만 저장
        original_order_no=odno,          # 정정/취소용 원주문번호
        krx_fwdg_ord_orgno=krx_orgno,    # (#4) 취소/정정 시 별도 전달
        order_date=ord_dt,
        price=float(output.get("ORD_UNPR", price) or price),
        quantity=float(output.get("ORD_QTY", qty) or qty),
        bot_order_id=bot_id,
        raw_response=_mask_response(raw),
    )


def _parse_overseas_order_result(
    raw: dict,
    symbol: Symbol,
    side: OrderSide,
    price: float,
    qty: float,
    bot_id: str,
) -> OrderResult:
    """KIS 해외주식 주문 응답 파싱."""
    rt_cd = str(raw.get("rt_cd", "9") or "9")
    msg1  = str(raw.get("msg1", "") or "")
    output = raw.get("output", raw) or {}

    if rt_cd != "0":
        return OrderResult(
            success=False,
            symbol=symbol,
            side=side,
            bot_order_id=bot_id,
            error_code=str(raw.get("msg_cd", "") or ""),
            error_msg=msg1,
            raw_response=_mask_response(raw),
        )

    order_no = str(output.get("ODNO", "") or "")
    org_no   = str(output.get("ORGN_ODNO", "") or "")
    ord_dt   = str(output.get("ORD_DT", "") or "")

    return OrderResult(
        success=True,
        symbol=symbol,
        side=side,
        order_no=order_no,
        original_order_no=org_no,
        order_date=ord_dt,
        price=price,
        quantity=qty,
        bot_order_id=bot_id,
        raw_response=_mask_response(raw),
    )


def _mask_response(raw: dict) -> dict:
    """응답 dict에서 계좌번호 등 민감정보를 마스킹합니다."""
    masked = dict(raw)
    for key in ("ACNT_NO", "acnt_no", "account", "CANO", "cano"):
        if key in masked:
            val = str(masked[key])
            masked[key] = val[:4] + "****" + val[-2:] if len(val) > 6 else "****"
    return masked