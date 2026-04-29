"""콘솔 출력, CSV 저널, 로깅 설정, 화면 갱신 유틸."""
from __future__ import annotations

import csv
import json
import logging
import os
import sys
import time
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any


# ─────────────────────────────────────────────
# 시간 / 문자열 유틸
# ─────────────────────────────────────────────

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def num_to_str(value: float | Decimal, places: int | None = None) -> str:
    d = Decimal(str(value))
    if places is not None:
        q = Decimal("1").scaleb(-places)
        d = d.quantize(q, rounding=ROUND_DOWN)
    return format(d.normalize(), "f")


def safe_json_dumps(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return str(value)


def pct_str(v: float, digits: int = 2) -> str:
    return f"{v * 100:+.{digits}f}%"


def price_str(v: float, currency: str = "KRW") -> str:
    if currency == "KRW":
        return f"{v:,.0f}원"
    return f"${v:,.4f}"


# ─────────────────────────────────────────────
# 로깅 설정
# ─────────────────────────────────────────────

def setup_logging(log_file: str, level: int = logging.INFO) -> None:
    formatter = logging.Formatter(
        "[%(asctime)s] %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger = logging.getLogger()
    logger.setLevel(level)
    logger.handlers.clear()

    sh = logging.StreamHandler()
    sh.setFormatter(formatter)
    logger.addHandler(sh)

    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(formatter)
    logger.addHandler(fh)


# ─────────────────────────────────────────────
# 콘솔 화면 제어
# ─────────────────────────────────────────────

def clear_console() -> None:
    try:
        if not sys.stdout.isatty():
            return
        os.system("cls" if os.name == "nt" else "clear")
    except Exception:
        pass


def hide_cursor() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()


def show_cursor() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def move_cursor_up(lines: int) -> None:
    if lines > 0 and sys.stdout.isatty():
        sys.stdout.write(f"\033[{lines}A")
        sys.stdout.flush()


def clear_from_cursor() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[J")
        sys.stdout.flush()


# ─────────────────────────────────────────────
# 텍스트 테이블 렌더
# ─────────────────────────────────────────────

def render_table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "(없음)"
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(str(cell)))

    def fmt(row: list[str]) -> str:
        return " | ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row) if i < len(widths))

    sep = "-+-".join("-" * w for w in widths)
    out = [fmt(headers), sep]
    for row in rows:
        out.append(fmt(row))
    return "\n".join(out)


# ─────────────────────────────────────────────
# 상태 출력
# ─────────────────────────────────────────────

def print_status_header(cfg_env: str, cfg_order_mode: str, market_scope: str) -> str:
    lines = [
        "=" * 70,
        f"  KIS 주식 자동매매 봇  |  ENV={cfg_env.upper()}  |  ORDER={cfg_order_mode.upper()}  |  SCOPE={market_scope.upper()}",
        f"  {now_str()}",
        "=" * 70,
    ]
    return "\n".join(lines)


def print_position_table(positions: list[dict]) -> str:
    """보유 포지션 테이블 출력."""
    if not positions:
        return "  [보유 포지션 없음]\n"

    headers = ["종목", "수량", "평균매입가", "현재가", "평가금액", "수익률(순)", "상태"]
    rows = []
    for p in positions:
        sym = p.get("symbol", "")
        qty = p.get("quantity_total", 0)
        avg = p.get("avg_buy_price", 0)
        cur = p.get("current_price", 0)
        currency = p.get("currency", "KRW")
        val = p.get("position_value", 0)
        net_pnl = p.get("net_pnl_pct", 0)
        status = p.get("status", "-")

        rows.append([
            str(sym),
            f"{qty:g}",
            price_str(avg, currency),
            price_str(cur, currency),
            price_str(val, "KRW"),
            pct_str(net_pnl),
            status,
        ])
    return render_table(headers, rows)


def print_score_table(scores: list[dict]) -> str:
    """진입 점수 테이블 출력."""
    if not scores:
        return "  [점수 없음]\n"

    headers = ["종목", "점수", "HTF", "추세", "눌림", "RSI", "거래대금", "스프레드", "buy_ok"]
    rows = []
    for s in scores:
        sym = s.get("symbol", "")
        rows.append([
            str(sym),
            f"{s.get('total', 0):.1f}",
            f"{s.get('htf_trend', 0):.1f}",
            f"{s.get('cur_trend', 0):.1f}",
            f"{s.get('pullback', 0):.1f}",
            f"{s.get('rsi', 0):.1f}",
            f"{s.get('volume', 0):.1f}",
            f"{s.get('spread', 0):.1f}",
            "✅" if s.get("buy_ok") else "❌",
        ])
    return render_table(headers, rows)


def print_open_orders_table(orders: list[dict]) -> str:
    """미체결 주문 테이블 출력."""
    if not orders:
        return "  [미체결 주문 없음]\n"

    headers = ["종목", "방향", "주문가", "수량", "체결", "잔량", "주문번호"]
    rows = []
    for o in orders:
        rows.append([
            str(o.get("symbol_key", "")),
            str(o.get("side", "")),
            f"{o.get('price', 0):g}",
            f"{o.get('quantity', 0):g}",
            f"{o.get('filled_quantity', 0):g}",
            f"{o.get('remaining_quantity', 0):g}",
            str(o.get("order_no", ""))[:16],
        ])
    return render_table(headers, rows)


def print_circuit_breaker_warning(until_str: str) -> str:
    return f"\n  ⚠️  서킷브레이커 활성 — 신규 진입 차단 | 해제: {until_str}\n"


def print_daily_summary(daily_pnl_krw: float, trade_count: int, loss_limit_hit: bool) -> str:
    tag = "  🚫 일일 손실 한도 초과" if loss_limit_hit else ""
    return (
        f"  오늘 실현손익: {price_str(daily_pnl_krw)} | "
        f"거래 횟수: {trade_count}{tag}\n"
    )


# ─────────────────────────────────────────────
# CSV 저널 (status_log / trade_log)
# ─────────────────────────────────────────────

STATUS_CSV_HEADERS = [
    "timestamp", "market_type", "exchange", "symbol", "name",
    "score", "current_price", "bid_price", "ask_price", "spread_pct",
    "ma_short", "ma_long", "rsi", "htf_ma_short", "htf_ma_long",
    "trend_up", "htf_trend_up", "pullback_ok", "volume_ratio", "volume_ok",
    "spread_ok", "cooldown_active", "symbol_blocked", "circuit_breaker_active",
    "cash_balance", "quantity_total", "quantity_available", "avg_buy_price",
    "position_value", "gross_pnl_pct", "net_pnl_pct",
    "open_order_count", "buy_ok", "buy_reason", "sell_ok", "sell_reason",
]

TRADE_CSV_HEADERS = [
    "timestamp", "event_type", "mode", "env", "market_type", "exchange",
    "symbol", "name", "side", "price", "quantity", "order_amount",
    "currency", "fx_rate", "order_id", "original_order_id", "state", "message",
    "exit_reason", "sell_reason", "entry_price", "exit_price",
    "gross_pnl_pct", "net_pnl_pct", "realized_pnl", "fee", "tax",
    "hold_sec", "score", "score_reason", "response_json",
    # (#9) 부분체결 디버깅용 컬럼
    "ordered_qty", "filled_qty", "remaining_qty",
]


class CsvJournal:
    """thread-safe CSV 저널 (status_log / trade_log)."""

    def __init__(self, status_csv: str, trade_csv: str):
        self.status_path = Path(status_csv)
        self.trade_path = Path(trade_csv)
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        self.trade_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_header(self.status_path, STATUS_CSV_HEADERS)
        self._ensure_header(self.trade_path, TRADE_CSV_HEADERS)

    @staticmethod
    def _ensure_header(path: Path, headers: list[str]) -> None:
        if path.exists():
            # 헤더 일치 여부 확인
            try:
                with path.open("r", encoding="utf-8") as f:
                    reader = csv.reader(f)
                    first_row = next(reader, None)
                if first_row and first_row == headers:
                    return
                # 헤더 불일치 → 백업 후 재생성
                backup = path.with_suffix(f".bak.{int(time.time())}.csv")
                path.rename(backup)
                logging.warning("CSV 헤더 불일치 → 백업: %s", backup)
            except Exception:
                pass
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(headers)

    def write_status(self, row: dict) -> None:
        self._append(self.status_path, STATUS_CSV_HEADERS, row)

    def write_trade(self, row: dict) -> None:
        self._append(self.trade_path, TRADE_CSV_HEADERS, row)

    @staticmethod
    def _append(path: Path, headers: list[str], row: dict) -> None:
        try:
            with path.open("a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
                writer.writerow(row)
        except Exception as e:
            logging.error("CSV 기록 실패 | %s | %s", path.name, e)


# ─────────────────────────────────────────────
# 전체 루프 화면 출력
# ─────────────────────────────────────────────

class ScreenPrinter:
    """
    매 루프마다 화면을 부드럽게 갱신합니다.
    use_smooth_refresh=True 이면 ANSI 커서 이동으로 깜빡임 없이 갱신.
    """

    def __init__(self, use_smooth_refresh: bool = True, console_clear: bool = False):
        self.use_smooth = use_smooth_refresh
        self.console_clear = console_clear
        self._prev_lines = 0

    def render(
        self,
        cfg_env: str,
        cfg_order_mode: str,
        market_scope: str,
        positions: list[dict],
        scores: list[dict],
        open_orders: list[dict],
        daily_pnl_krw: float,
        trade_count: int,
        loss_limit_hit: bool,
        circuit_breaker_until: str,
        extra_msg: str = "",
    ) -> None:
        parts = [
            print_status_header(cfg_env, cfg_order_mode, market_scope),
            "\n[보유 포지션]\n",
            print_position_table(positions),
            "\n[진입 점수]\n",
            print_score_table(scores),
            "\n[미체결 주문]\n",
            print_open_orders_table(open_orders),
            "\n",
            print_daily_summary(daily_pnl_krw, trade_count, loss_limit_hit),
        ]
        if circuit_breaker_until:
            parts.append(print_circuit_breaker_warning(circuit_breaker_until))
        if extra_msg:
            parts.append(f"\n  {extra_msg}\n")

        output = "".join(parts)
        line_count = output.count("\n") + 1

        if self.console_clear:
            clear_console()
        elif self.use_smooth and self._prev_lines > 0:
            move_cursor_up(self._prev_lines)
            clear_from_cursor()

        sys.stdout.write(output)
        sys.stdout.flush()
        self._prev_lines = line_count
