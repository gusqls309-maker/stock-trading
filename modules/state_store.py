"""봇 상태 영속화 — bot_state.json (atomic write)."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# 포지션 상태
# ─────────────────────────────────────────────

@dataclass
class PositionState:
    symbol_key: str             # "KRX:005930" 또는 "NASD:AAPL"
    market_type: str            # domestic / overseas
    exchange: str               # KRX / NASD / NYSE / AMEX
    currency: str               # KRW / USD

    entry_time: float = 0.0    # epoch
    avg_buy_price: float = 0.0
    quantity: float = 0.0
    available_quantity: float = 0.0
    locked_quantity: float = 0.0

    max_price_since_entry: float = 0.0
    candles_since_entry: int = 0

    # 청산 관련
    pending_exit_reason: str = ""   # 매도 주문 접수 후 저장 (성공 시에만!)
    partial_exited: bool = False
    breakeven_activated: bool = False

    # 리스크 (per-symbol)
    consecutive_losses: int = 0
    quick_loss_times: list[float] = field(default_factory=list)
    per_symbol_block_until: float = 0.0
    cooldown_until: float = 0.0

    # 주문 추적
    last_buy_order_no: str = ""
    last_sell_order_no: str = ""
    last_exit_time: float = 0.0

    # 매수 주문 접수 상태 (#2)
    pending_buy_order_no: str = ""
    pending_buy_order_date: str = ""
    pending_buy_qty: float = 0.0
    pending_buy_price: float = 0.0
    pending_buy_submitted_at: float = 0.0
    pending_buy_filled_qty: float = 0.0   # (#5) 누적 매수 체결 수량 (부분체결 추적)

    # 매도 주문 누적 체결 추적 (#4 중복 처리 방지)
    pending_sell_order_no: str = ""       # 현재 대기 중인 매도 주문번호
    pending_sell_order_qty: float = 0.0   # 매도 주문 수량
    pending_sell_processed_qty: float = 0.0  # 이미 처리한 누적 체결 수량

    @property
    def has_pending_buy(self) -> bool:
        return bool(self.pending_buy_order_no)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "PositionState":
        known = cls.__dataclass_fields__.keys()
        filtered = {k: v for k, v in d.items() if k in known}
        obj = cls(**filtered)
        # 구버전 호환: quick_loss_times 타입 보정
        if not isinstance(obj.quick_loss_times, list):
            obj.quick_loss_times = []
        return obj


# ─────────────────────────────────────────────
# StateStore
# ─────────────────────────────────────────────

class StateStore:
    """bot_state.json 저장/복원."""

    VERSION = 2

    def __init__(self, path: str):
        self.path = Path(path)
        self.positions: dict[str, PositionState] = {}
        # 전역 리스크 상태 — RiskManager.to_dict() 결과를 여기 저장 (#4)
        self._global: dict = {}

    # ─────────────────────────────────────────────
    # 로드
    # ─────────────────────────────────────────────

    def load(self) -> None:
        if not self.path.exists():
            logger.info("상태 파일 없음 — 초기화 | path=%s", self.path)
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._migrate(raw)
            positions_raw = raw.get("positions", {})
            for key, val in positions_raw.items():
                try:
                    self.positions[key] = PositionState.from_dict(val)
                except Exception as e:
                    logger.warning("포지션 상태 파싱 실패 | key=%s | %s", key, e)
            # 전역 리스크 상태 복원 (#4)
            self._global = raw.get("risk_state", {})
            logger.info("상태 파일 로드 완료 | positions=%d", len(self.positions))
        except json.JSONDecodeError as e:
            logger.error("상태 파일 JSON 파싱 오류: %s | 백업 후 초기화", e)
            self._backup_corrupted()
        except Exception as e:
            logger.error("상태 파일 로드 실패: %s", e)

    def _migrate(self, raw: dict) -> None:
        """구버전 상태 파일 필드 보완."""
        version = raw.get("version", 1)
        if version < 2:
            # v1 → v2: market_type/exchange/currency 필드 추가
            for key, val in raw.get("positions", {}).items():
                if "market_type" not in val:
                    val["market_type"] = "domestic"
                if "exchange" not in val:
                    val["exchange"] = "KRX"
                if "currency" not in val:
                    val["currency"] = "KRW"
                if "candles_since_entry" not in val:
                    val["candles_since_entry"] = 0

    def _backup_corrupted(self) -> None:
        backup = self.path.with_suffix(f".bak.{int(time.time())}")
        try:
            self.path.rename(backup)
            logger.info("손상된 상태 파일 백업 | %s", backup)
        except Exception:
            pass

    # ─────────────────────────────────────────────
    # 저장
    # ─────────────────────────────────────────────

    def save(self, risk_extra: dict | None = None) -> None:
        """상태 파일 atomic write."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": self.VERSION,
            "saved_at": time.time(),
            "positions": {k: v.to_dict() for k, v in self.positions.items()},
            # 전역 리스크 상태 — set_global()로 동기화된 값 (#4)
            "risk_state": risk_extra if risk_extra is not None else self._global,
        }
        _atomic_write(self.path, data)

    def set_global(self, risk_dict: dict) -> None:
        """RiskManager 상태를 StateStore에 동기화합니다 (#4).
        진입 체결 / 청산 체결 / 서킷브레이커 발동 등 매 변경 후 호출 필수."""
        self._global = risk_dict

    # ─────────────────────────────────────────────
    # 포지션 CRUD
    # ─────────────────────────────────────────────

    def get(self, symbol_key: str) -> Optional[PositionState]:
        return self.positions.get(symbol_key)

    def set(self, state: PositionState) -> None:
        self.positions[state.symbol_key] = state

    def remove(self, symbol_key: str) -> None:
        self.positions.pop(symbol_key, None)

    def has(self, symbol_key: str) -> bool:
        return symbol_key in self.positions

    def all(self) -> list[PositionState]:
        return list(self.positions.values())

    def active_symbols(self) -> set[str]:
        """보유 수량이 있는 종목 키 집합."""
        return {k for k, v in self.positions.items() if v.quantity > 0 or v.locked_quantity > 0}

    # ─────────────────────────────────────────────
    # 주문 성공 시에만 pending_exit_reason 저장
    # ─────────────────────────────────────────────

    def set_pending_exit_reason(self, symbol_key: str, reason: str) -> None:
        """
        매도 주문 API 성공 후에만 호출.
        주문 실패 시 절대 호출하지 말 것.
        """
        pos = self.positions.get(symbol_key)
        if pos:
            pos.pending_exit_reason = reason
            logger.info("pending_exit_reason 저장 | symbol=%s | reason=%s", symbol_key, reason)

    def clear_pending_exit_reason(self, symbol_key: str) -> None:
        pos = self.positions.get(symbol_key)
        if pos:
            pos.pending_exit_reason = ""

    def set_partial_exited(self, symbol_key: str, value: bool) -> None:
        """
        부분익절 주문 성공 후에만 True로 설정.
        주문 취소/실패 시 False로 복구해야 함.
        """
        pos = self.positions.get(symbol_key)
        if pos:
            pos.partial_exited = value

    # ─────────────────────────────────────────────
    # 매수 주문 접수 / 체결 상태 관리 (#2)
    # ─────────────────────────────────────────────

    def set_pending_buy(
        self,
        symbol_key: str,
        order_no: str,
        order_date: str,
        qty: float,
        price: float,
        symbol_meta: "dict | None" = None,
    ) -> None:
        """
        매수 주문 접수 성공 시 호출.
        아직 체결 미확인 상태로 마킹 — PositionState는 생성하지 않음.
        기존 PositionState가 없으면 껍데기를 생성해 pending 정보만 저장.
        """
        pos = self.positions.get(symbol_key)
        if pos is None:
            # 체결 확인 전 껍데기 상태 (quantity=0)
            meta = symbol_meta or {}
            pos = PositionState(
                symbol_key=symbol_key,
                market_type=meta.get("market_type", "domestic"),
                exchange=meta.get("exchange", "KRX"),
                currency=meta.get("currency", "KRW"),
            )
            self.positions[symbol_key] = pos
        pos.pending_buy_order_no = order_no
        pos.pending_buy_order_date = order_date
        pos.pending_buy_qty = qty
        pos.pending_buy_price = price
        pos.pending_buy_submitted_at = time.time()
        logger.info(
            "pending_buy 저장 | symbol=%s | order_no=%s | qty=%s | price=%s",
            symbol_key, order_no, qty, price,
        )

    def confirm_buy_fill(
        self,
        symbol_key: str,
        filled_price: float,
        filled_qty: float,
    ) -> None:
        """
        매수 체결 확인 후 호출.
        (#5) 부분체결 지원: filled_qty < pending_buy_qty 이면 pending 유지.
        (#4) 누적 중복 방지: pending_buy_filled_qty로 신규 체결분만 반영.
        """
        pos = self.positions.get(symbol_key)
        if pos is None:
            logger.warning("confirm_buy_fill: 상태 없음 | symbol=%s", symbol_key)
            return

        # (#4) 이미 처리한 수량 제외 — 새로 체결된 수량만 반영
        newly_filled = max(0.0, filled_qty - pos.pending_buy_filled_qty)
        if newly_filled <= 0:
            logger.debug("confirm_buy_fill: 중복 체결 무시 | symbol=%s | filled=%s", symbol_key, filled_qty)
            return
        pos.pending_buy_filled_qty = filled_qty  # 누적 체결 수량 갱신

        # 평균단가 갱신
        if pos.avg_buy_price > 0 and pos.quantity > 0:
            total_qty = pos.quantity + newly_filled
            pos.avg_buy_price = (
                (pos.avg_buy_price * pos.quantity + filled_price * newly_filled) / total_qty
                if total_qty > 0 else filled_price
            )
            pos.quantity = total_qty
            pos.available_quantity = total_qty
        else:
            pos.avg_buy_price = filled_price
            pos.quantity = newly_filled
            pos.available_quantity = newly_filled
            pos.entry_time = time.time()
            pos.max_price_since_entry = filled_price

        # (#5) 전량 체결 확인 후 pending 클리어
        is_full_fill = pos.pending_buy_qty > 0 and filled_qty >= pos.pending_buy_qty * 0.99
        if is_full_fill or pos.pending_buy_qty <= 0:
            pos.pending_buy_order_no     = ""
            pos.pending_buy_order_date   = ""
            pos.pending_buy_qty          = 0.0
            pos.pending_buy_price        = 0.0
            pos.pending_buy_submitted_at = 0.0
            pos.pending_buy_filled_qty   = 0.0
            logger.info(
                "매수 전량체결 확인 | symbol=%s | filled=%s | avg=%s | total=%s",
                symbol_key, filled_qty, pos.avg_buy_price, pos.quantity,
            )
        else:
            logger.info(
                "매수 부분체결 확인 | symbol=%s | newly=%s | total_filled=%s / ordered=%s",
                symbol_key, newly_filled, filled_qty, pos.pending_buy_qty,
            )

    def cancel_pending_buy(self, symbol_key: str) -> None:
        """매수 주문 취소 확인 시 pending 클리어."""
        pos = self.positions.get(symbol_key)
        if pos and pos.has_pending_buy:
            pos.pending_buy_order_no      = ""
            pos.pending_buy_order_date    = ""
            pos.pending_buy_qty           = 0.0
            pos.pending_buy_price         = 0.0
            pos.pending_buy_submitted_at  = 0.0
            pos.pending_buy_filled_qty    = 0.0  # (#5) 누적 체결 수량도 클리어
            # 수량이 0이면 껍데기 제거
            if pos.quantity <= 0:
                self.positions.pop(symbol_key, None)
            logger.info("pending_buy 취소 클리어 | symbol=%s", symbol_key)


# ─────────────────────────────────────────────
# 파일 유틸
# ─────────────────────────────────────────────

def _atomic_write(path: Path, data: dict) -> None:
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, str(path))
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.error("상태 파일 저장 실패 | path=%s | %s", path, e)