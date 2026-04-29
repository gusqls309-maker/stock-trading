"""
KIS 주식 자동매매 백테스트.

CLI 사용법:
  # 국내 캔들 수집
  python backtest_stock.py fetch --market-type domestic --symbol 005930 --unit 5 --count 2000

  # 해외 캔들 수집
  python backtest_stock.py fetch --market-type overseas --exchange NASD --symbol AAPL --unit 5 --count 2000

  # 단일 백테스트
  python backtest_stock.py run --market-type domestic --symbol 005930 --candle data/domestic_005930_5m.csv

  # Grid search
  python backtest_stock.py grid --market-type domestic --symbol 005930 --candle data/domestic_005930_5m.csv

  # WFA
  python backtest_stock.py wfa --market-type domestic --symbol 005930 --candle data/domestic_005930_5m.csv --windows 5 --is-ratio 0.7
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import logging
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# 프로젝트 루트를 경로에 추가
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except ImportError:
    pass

from modules.config import Config
from modules.indicators import (
    calc_atr,
    calc_domestic_net_pnl_pct,
    calc_overseas_net_pnl_pct,
    ma,
    required_candle_count,
)
from modules.strategy import (
    check_sell_signal,
    check_partial_exit,
    compute_score,
    classify_exit_reason,
    should_activate_breakeven,
)
from modules.state_store import PositionState
from modules.types import Candle, ExitReason, ScoreResult, SellSignal, Symbol

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# 백테스트 결과 dataclass
# ─────────────────────────────────────────────

@dataclass
class TradeRecord:
    entry_idx: int
    exit_idx: int
    entry_price: float
    exit_price: float
    quantity: float
    gross_pnl_pct: float
    net_pnl_pct: float
    hold_candles: int
    exit_reason: str
    partial: bool = False


@dataclass
class BacktestResult:
    symbol: str
    market_type: str
    unit: int
    n_trades: int
    win_rate: float
    total_pnl_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    avg_hold_candles: float
    params: dict = field(default_factory=dict)
    trades: list[TradeRecord] = field(default_factory=list)


# ─────────────────────────────────────────────
# CSV 캔들 로더
# ─────────────────────────────────────────────

def load_candles_csv(path: str) -> list[Candle]:
    """
    CSV 컬럼: timestamp,open,high,low,close,volume,trade_value
    또는 KIS API 원본 컬럼도 허용.
    """
    candles: list[Candle] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                def _f(key: str, alt: str = "") -> float:
                    v = row.get(key) or row.get(alt) or 0
                    try:
                        return float(v)
                    except Exception:
                        return 0.0

                ts = row.get("timestamp") or row.get("stck_bsop_date") or ""
                candles.append(Candle(
                    open=_f("open", "stck_oprc"),
                    high=_f("high", "stck_hgpr"),
                    low=_f("low", "stck_lwpr"),
                    close=_f("close", "stck_clpr"),
                    volume=_f("volume", "acml_vol"),
                    trade_value=_f("trade_value", "acml_tr_pbmn"),
                    timestamp=ts,
                ))
    except Exception as e:
        logger.error("캔들 CSV 로드 실패 | %s | %s", path, e)
    return candles


def candles_to_csv(candles: list[Candle], path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume", "trade_value"])
        for c in candles:
            w.writerow([c.timestamp, c.open, c.high, c.low, c.close, c.volume, c.trade_value])
    logger.info("캔들 저장 완료 | %d봉 | %s", len(candles), path)


# ─────────────────────────────────────────────
# 캔들 수집 (KIS API)
# ─────────────────────────────────────────────

def fetch_and_save_candles(
    cfg: Config,
    market_type: str,
    symbol_code: str,
    exchange: str,
    unit: int,
    count: int,
    out_path: str,
) -> None:
    from modules.kis_auth import KISAuth
    from modules.kis_client import KISClient

    auth = KISAuth(cfg)
    auth.ensure_token()
    client = KISClient(cfg, auth)

    sym = Symbol(
        market_type=market_type,  # type: ignore[arg-type]
        exchange=exchange,  # type: ignore[arg-type]
        code=symbol_code,
        currency="KRW" if market_type == "domestic" else "USD",
    )
    logger.info("캔들 수집 시작 | %s | unit=%dm | count=%d", sym.key, unit, count)

    try:
        if market_type == "domestic":
            raw_candles = client.get_domestic_minute_candles(symbol_code, unit, count)
        else:
            raw_candles = client.get_overseas_minute_candles(exchange, symbol_code, unit, count)
        candles_to_csv(raw_candles, out_path)
        logger.info("캔들 수집 완료 | %d봉", len(raw_candles))
    except Exception as e:
        logger.error("캔들 수집 실패: %s", e)
        sys.exit(1)


# ─────────────────────────────────────────────
# 단일 백테스트 실행
# ─────────────────────────────────────────────

def run_backtest(
    candles: list[Candle],
    htf_candles: list[Candle],
    cfg: Config,
    symbol: Symbol,
    signal_next_candle: bool = True,
    fx_rate: float = 1.0,
) -> BacktestResult:
    """
    룩어헤드 편향 없는 백테스트.
    signal_next_candle=True: 현재 봉 신호 → 다음 봉 시가 체결.
    """
    min_candles = required_candle_count(cfg.ma_short_period, cfg.ma_long_period, cfg.rsi_period)

    # (#13-1) HTF 필요 캔들 수 — htf_candle_unit이 아닌 HTF MA 기간으로 계산
    htf_min = required_candle_count(
        cfg.htf_ma_short_period,
        cfg.htf_ma_long_period,
    )

    trades: list[TradeRecord] = []
    equity        = 1.0
    peak_equity   = 1.0
    max_dd        = 0.0

    state: Optional[PositionState] = None
    entry_idx_actual: int  = 0
    partial_remaining: float = 0.0   # (#4-2) 부분익절 후 남은 수량 (1.0 기준)

    for i in range(min_candles, len(candles)):
        cur    = candles[i]
        window = candles[:i + 1]

        htf_i      = min(int(i * len(htf_candles) / len(candles)), len(htf_candles) - 1)
        htf_window = htf_candles[:htf_i + 1] if htf_i >= htf_min else []
        if not htf_window:
            continue

        price = cur.close

        # ── 포지션 없음 → 진입 판단 ──────────────────────
        if state is None:
            score = compute_score(
                symbol=symbol,
                candles=window,
                htf_candles=htf_window,
                bids=[(price * 0.999, 0)],
                asks=[(price * 1.001, 0)],
                cfg=cfg,
            )
            entry_ok = (
                score.total >= cfg.min_entry_score
                and score.htf_trend_ok
                and score.cur_trend_ok
                and score.pullback_ok
                and score.rsi_ok
                and score.volume_ok
                and score.spread_ok
            )
            if entry_ok:
                entry_candle_idx = i + 1 if (signal_next_candle and i + 1 < len(candles)) else i
                entry_price_raw  = candles[entry_candle_idx].open if entry_candle_idx < len(candles) else price

                if symbol.market_type == "domestic":
                    entry_price = entry_price_raw * (1 + cfg.domestic_buy_fee_rate)
                else:
                    entry_price = entry_price_raw * (1 + cfg.overseas_buy_fee_rate)

                state = PositionState(
                    symbol_key=symbol.key,
                    market_type=symbol.market_type,
                    exchange=symbol.exchange,
                    currency=symbol.currency,
                    entry_time=float(entry_candle_idx),
                    avg_buy_price=entry_price,
                    quantity=1.0,
                    available_quantity=1.0,
                    max_price_since_entry=entry_price,
                )
                entry_idx_actual  = entry_candle_idx
                partial_remaining = 1.0

        # ── 포지션 있음 → 청산 판단 ──────────────────────
        else:
            if price > (state.max_price_since_entry or 0):
                state.max_price_since_entry = price

            gross_pnl = (price / state.avg_buy_price - 1.0) if state.avg_buy_price > 0 else 0.0
            if not state.breakeven_activated:
                if should_activate_breakeven(
                    gross_pnl=gross_pnl,
                    breakeven_activated=state.breakeven_activated,
                    cfg=cfg,
                ):
                    state.breakeven_activated = True

            hold_candles = i - entry_idx_actual
            hold_sec_est = hold_candles * cfg.candle_unit * 60

            # ── (#4-2) 부분익절 판단 ───────────────────────
            if cfg.use_partial_exit and not state.partial_exited and partial_remaining > 0:
                # (#8) 부분익절 판단도 net_pnl 기준
                if symbol.market_type == "domestic":
                    _bt_net_pnl = calc_domestic_net_pnl_pct(
                        price, state.avg_buy_price,
                        cfg.domestic_buy_fee_rate, cfg.domestic_sell_fee_rate, cfg.domestic_sell_tax_rate,
                    )
                else:
                    _bt_net_pnl = calc_overseas_net_pnl_pct(
                        price, state.avg_buy_price,
                        cfg.overseas_buy_fee_rate, cfg.overseas_sell_fee_rate,
                    )
                if check_partial_exit(net_pnl=_bt_net_pnl, cfg=cfg, partial_exited=state.partial_exited):
                    partial_qty      = partial_remaining * cfg.partial_exit_ratio
                    exit_ci          = i + 1 if (signal_next_candle and i + 1 < len(candles)) else i
                    exit_p_raw       = candles[exit_ci].open if exit_ci < len(candles) else price

                    if symbol.market_type == "domestic":
                        pnl_p = calc_domestic_net_pnl_pct(
                            exit_p_raw, state.avg_buy_price,
                            cfg.domestic_buy_fee_rate, cfg.domestic_sell_fee_rate, cfg.domestic_sell_tax_rate,
                        )
                    else:
                        pnl_p = calc_overseas_net_pnl_pct(
                            exit_p_raw, state.avg_buy_price,
                            cfg.overseas_buy_fee_rate, cfg.overseas_sell_fee_rate,
                        )

                    trades.append(TradeRecord(
                        entry_idx=entry_idx_actual, exit_idx=exit_ci,
                        entry_price=state.avg_buy_price, exit_price=exit_p_raw,
                        quantity=partial_qty,
                        gross_pnl_pct=(exit_p_raw / state.avg_buy_price) - 1.0,
                        net_pnl_pct=pnl_p, hold_candles=hold_candles,
                        exit_reason="partial_exit", partial=True,
                    ))
                    equity            = equity * (1 + pnl_p * partial_qty)
                    peak_equity       = max(peak_equity, equity)
                    max_dd            = max(max_dd, (peak_equity - equity) / peak_equity * 100)
                    partial_remaining -= partial_qty
                    state.partial_exited = True
                    state.quantity       = partial_remaining
                    continue

            # ── 전량 청산 판단 ──────────────────────────────
            sell_signal = check_sell_signal(
                symbol=symbol, candles=window, htf_candles=htf_window,
                state=state, current_price=price, cfg=cfg,
                hold_sec=hold_sec_est, fx_rate=fx_rate,
            )

            if sell_signal.ok:
                exit_ci      = i + 1 if (signal_next_candle and i + 1 < len(candles)) else i
                exit_p_raw   = candles[exit_ci].open if exit_ci < len(candles) else price

                if symbol.market_type == "domestic":
                    net_pnl = calc_domestic_net_pnl_pct(
                        exit_p_raw, state.avg_buy_price,
                        cfg.domestic_buy_fee_rate, cfg.domestic_sell_fee_rate, cfg.domestic_sell_tax_rate,
                    )
                else:
                    net_pnl = calc_overseas_net_pnl_pct(
                        exit_p_raw, state.avg_buy_price,
                        cfg.overseas_buy_fee_rate, cfg.overseas_sell_fee_rate,
                    )

                trades.append(TradeRecord(
                    entry_idx=entry_idx_actual, exit_idx=exit_ci,
                    entry_price=state.avg_buy_price, exit_price=exit_p_raw,
                    quantity=partial_remaining,
                    gross_pnl_pct=(exit_p_raw / state.avg_buy_price) - 1.0,
                    net_pnl_pct=net_pnl, hold_candles=hold_candles,
                    exit_reason=sell_signal.exit_reason, partial=False,
                ))
                equity            = equity * (1 + net_pnl * partial_remaining)
                peak_equity       = max(peak_equity, equity)
                max_dd            = max(max_dd, (peak_equity - equity) / peak_equity * 100)
                state             = None
                entry_idx_actual  = 0
                partial_remaining = 0.0

    # ── 통계 계산 ──────────────────────────────────────
    if not trades:
        return BacktestResult(
            symbol=symbol.code, market_type=symbol.market_type,
            unit=cfg.candle_unit, n_trades=0,
            win_rate=0.0, total_pnl_pct=0.0,
            max_drawdown_pct=0.0, sharpe_ratio=0.0, avg_hold_candles=0.0,
            params=_cfg_to_params(cfg),
        )

    wins = sum(1 for t in trades if t.net_pnl_pct > 0)
    win_rate = wins / len(trades) * 100
    pnl_list = [t.net_pnl_pct for t in trades]
    total_pnl = sum(pnl_list) * 100

    # Sharpe ratio (일간 수익률 기준)
    avg_pnl = sum(pnl_list) / len(pnl_list)
    if len(pnl_list) > 1:
        import statistics
        std_pnl = statistics.stdev(pnl_list)
        sharpe = (avg_pnl / std_pnl * (252 ** 0.5)) if std_pnl > 0 else 0.0
    else:
        sharpe = 0.0

    avg_hold = sum(t.hold_candles for t in trades) / len(trades)

    return BacktestResult(
        symbol=symbol.code,
        market_type=symbol.market_type,
        unit=cfg.candle_unit,
        n_trades=len(trades),
        win_rate=round(win_rate, 2),
        total_pnl_pct=round(total_pnl, 4),
        max_drawdown_pct=round(max_dd, 4),
        sharpe_ratio=round(sharpe, 4),
        avg_hold_candles=round(avg_hold, 1),
        params=_cfg_to_params(cfg),
        trades=trades,
    )


def _cfg_to_params(cfg: Config) -> dict:
    return {
        "take_profit_pct": cfg.take_profit_pct,
        "stop_loss_pct": cfg.stop_loss_pct,
        "ma_short_period": cfg.ma_short_period,
        "ma_long_period": cfg.ma_long_period,
        "rsi_buy_min": cfg.rsi_buy_min,
        "rsi_buy_max": cfg.rsi_buy_max,
        "min_entry_score": cfg.min_entry_score,
        "trailing_activate_pct": cfg.trailing_activate_pct,
        "trailing_stop_pct": cfg.trailing_stop_pct,
        "breakeven_activate_pct": cfg.breakeven_activate_pct,
        "breakeven_buffer_pct": cfg.breakeven_buffer_pct,
    }


# ─────────────────────────────────────────────
# Grid search
# ─────────────────────────────────────────────

GRID_SPACE = {
    "take_profit_pct":      [0.015, 0.020, 0.025, 0.030],
    "stop_loss_pct":        [-0.008, -0.010, -0.012, -0.015],
    "ma_short_period":      [10, 15, 20],
    "ma_long_period":       [40, 50, 60],
    "rsi_buy_min":          [25, 30, 35],
    "rsi_buy_max":          [70, 75, 80],
    "min_entry_score":      [55, 60, 65],
}


def run_grid(
    candles: list[Candle],
    htf_candles: list[Candle],
    cfg: Config,
    symbol: Symbol,
    max_combos: int,
    out_dir: str,
) -> list[BacktestResult]:
    Path(out_dir).mkdir(parents=True, exist_ok=True)

    # 조합 생성
    keys = list(GRID_SPACE.keys())
    values = [GRID_SPACE[k] for k in keys]
    all_combos = list(itertools.product(*values))

    import random
    random.shuffle(all_combos)
    combos = all_combos[:max_combos]

    logger.info("Grid search 시작 | 조합=%d / %d", len(combos), len(all_combos))

    results: list[BacktestResult] = []
    ts = int(time.time())

    for idx, combo in enumerate(combos):
        # cfg 임시 수정
        for k, v in zip(keys, combo):
            setattr(cfg, k, v)

        result = run_backtest(candles, htf_candles, cfg, symbol)
        results.append(result)

        # JSON 저장
        out_path = Path(out_dir) / f"result_{ts}_{idx:04d}.json"
        out_data = {
            "n_trades": result.n_trades,
            "win_rate": result.win_rate,
            "total_pnl_pct": result.total_pnl_pct,
            "max_drawdown_pct": result.max_drawdown_pct,
            "sharpe_ratio": result.sharpe_ratio,
            "avg_hold_candles": result.avg_hold_candles,
            "params": result.params,
        }
        out_path.write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")

        if (idx + 1) % 10 == 0:
            logger.info("Grid 진행 | %d/%d", idx + 1, len(combos))

    # 상위 10개 요약
    valid = [r for r in results if r.n_trades >= 5]
    valid.sort(key=lambda r: r.sharpe_ratio / (1 + r.max_drawdown_pct / 100), reverse=True)

    summary_path = Path(out_dir) / f"grid_summary_{ts}.csv"
    with open(summary_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rank", "n_trades", "win_rate", "total_pnl_pct", "max_dd_pct", "sharpe"] + keys)
        for rank, r in enumerate(valid[:20], 1):
            w.writerow([
                rank, r.n_trades, r.win_rate, r.total_pnl_pct,
                r.max_drawdown_pct, r.sharpe_ratio,
            ] + [r.params.get(k) for k in keys])

    logger.info("Grid search 완료 | 유효 결과=%d | summary=%s", len(valid), summary_path)
    return valid


# ─────────────────────────────────────────────
# Walk-Forward Analysis
# ─────────────────────────────────────────────

def run_wfa(
    candles: list[Candle],
    htf_candles: list[Candle],
    cfg: Config,
    symbol: Symbol,
    n_windows: int,
    is_ratio: float,
    max_combos: int,
    out_dir: str,
) -> None:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    total = len(candles)
    window_size = total // n_windows

    logger.info("WFA 시작 | windows=%d | is_ratio=%.2f | window_size=%d봉", n_windows, is_ratio, window_size)

    all_oos: list[BacktestResult] = []
    ts = int(time.time())

    for w in range(n_windows):
        start = w * window_size
        end   = start + window_size
        is_end = start + int(window_size * is_ratio)

        is_candles  = candles[start:is_end]
        oos_candles = candles[is_end:end]

        if len(is_candles) < 100 or len(oos_candles) < 20:
            continue

        htf_is  = htf_candles[:int(len(htf_candles) * is_end / total)]
        htf_oos = htf_candles[int(len(htf_candles) * is_end / total):int(len(htf_candles) * end / total)]

        # IS 최적화
        is_window_dir = str(Path(out_dir) / f"wfa_w{w}_is")
        is_results = run_grid(is_candles, htf_is, cfg, symbol, max_combos, is_window_dir)

        if not is_results:
            logger.warning("WFA window=%d: IS 결과 없음", w)
            continue

        # 최적 파라미터 적용
        best = is_results[0]
        for k, v in best.params.items():
            if hasattr(cfg, k):
                setattr(cfg, k, v)

        # OOS 평가
        oos_result = run_backtest(oos_candles, htf_oos, cfg, symbol)
        all_oos.append(oos_result)

        # IS vs OOS 비교
        is_sharpe  = best.sharpe_ratio
        oos_sharpe = oos_result.sharpe_ratio
        if is_sharpe > 0 and oos_sharpe / is_sharpe < 0.3:
            logger.warning(
                "WFA window=%d: IS/OOS 과적합 가능성 | IS sharpe=%.3f → OOS sharpe=%.3f",
                w, is_sharpe, oos_sharpe,
            )

        logger.info(
            "WFA window=%d | IS trades=%d sharpe=%.3f | OOS trades=%d sharpe=%.3f",
            w, best.n_trades, best.sharpe_ratio,
            oos_result.n_trades, oos_result.sharpe_ratio,
        )

    # 전체 OOS 요약
    if all_oos:
        total_trades = sum(r.n_trades for r in all_oos)
        avg_sharpe   = sum(r.sharpe_ratio for r in all_oos) / len(all_oos)
        avg_mdd      = sum(r.max_drawdown_pct for r in all_oos) / len(all_oos)
        oos_summary = {
            "n_windows": len(all_oos),
            "total_trades": total_trades,
            "avg_sharpe": round(avg_sharpe, 4),
            "avg_mdd": round(avg_mdd, 4),
        }
        summary_path = Path(out_dir) / f"wfa_oos_summary_{ts}.json"
        summary_path.write_text(json.dumps(oos_summary, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("WFA OOS 요약 | %s", oos_summary)


# ─────────────────────────────────────────────
# CLI 진입점
# ─────────────────────────────────────────────

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s - %(message)s",
        datefmt="%H:%M:%S",
    )

    parser = argparse.ArgumentParser(description="KIS 주식 자동매매 백테스트")
    sub = parser.add_subparsers(dest="command")

    # fetch
    p_fetch = sub.add_parser("fetch", help="캔들 데이터 수집")
    p_fetch.add_argument("--market-type", required=True, choices=["domestic", "overseas"])
    p_fetch.add_argument("--symbol", required=True)
    p_fetch.add_argument("--exchange", default="KRX")
    p_fetch.add_argument("--unit", type=int, default=5)
    p_fetch.add_argument("--count", type=int, default=2000)
    p_fetch.add_argument("--out", default="")

    # run
    p_run = sub.add_parser("run", help="단일 백테스트")
    p_run.add_argument("--market-type", required=True, choices=["domestic", "overseas"])
    p_run.add_argument("--symbol", required=True)
    p_run.add_argument("--exchange", default="KRX")
    p_run.add_argument("--candle", required=True)
    p_run.add_argument("--htf-candle", default="")
    p_run.add_argument("--htf-unit", type=int, default=60)
    p_run.add_argument("--signal-next-candle", action="store_true", default=True)
    p_run.add_argument("--out-dir", default="results")

    # grid
    p_grid = sub.add_parser("grid", help="Grid search")
    p_grid.add_argument("--market-type", required=True, choices=["domestic", "overseas"])
    p_grid.add_argument("--symbol", required=True)
    p_grid.add_argument("--exchange", default="KRX")
    p_grid.add_argument("--candle", required=True)
    p_grid.add_argument("--htf-candle", default="")
    p_grid.add_argument("--htf-unit", type=int, default=60)
    p_grid.add_argument("--max-combos", type=int, default=100)
    p_grid.add_argument("--out-dir", default="wfa_results")
    p_grid.add_argument("--unit", type=int, default=5)

    # wfa
    p_wfa = sub.add_parser("wfa", help="Walk-Forward Analysis")
    p_wfa.add_argument("--market-type", required=True, choices=["domestic", "overseas"])
    p_wfa.add_argument("--symbol", required=True)
    p_wfa.add_argument("--exchange", default="KRX")
    p_wfa.add_argument("--candle", required=True)
    p_wfa.add_argument("--htf-candle", default="")
    p_wfa.add_argument("--htf-unit", type=int, default=60)
    p_wfa.add_argument("--windows", type=int, default=5)
    p_wfa.add_argument("--is-ratio", type=float, default=0.7)
    p_wfa.add_argument("--max-combos", type=int, default=50)
    p_wfa.add_argument("--out-dir", default="wfa_results")
    p_wfa.add_argument("--unit", type=int, default=5)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    cfg = Config.from_env()

    # ── fetch ────────────────────────────────────
    if args.command == "fetch":
        out_path = args.out or f"data/{args.market_type}_{args.symbol}_{args.unit}m.csv"
        fetch_and_save_candles(
            cfg, args.market_type, args.symbol,
            args.exchange, args.unit, args.count, out_path,
        )
        return

    # 공통: 심볼 / 캔들 로드
    exchange = args.exchange if args.market_type == "overseas" else "KRX"
    symbol = Symbol(
        market_type=args.market_type,  # type: ignore[arg-type]
        exchange=exchange,  # type: ignore[arg-type]
        code=args.symbol,
        currency="KRW" if args.market_type == "domestic" else "USD",
    )

    candles = load_candles_csv(args.candle)
    if len(candles) < 50:
        logger.error("캔들 수 부족 (%d봉) — 종료", len(candles))
        sys.exit(1)

    # HTF 캔들
    htf_candle_path = getattr(args, "htf_candle", "") or ""
    if htf_candle_path and Path(htf_candle_path).exists():
        htf_candles = load_candles_csv(htf_candle_path)
    else:
        # HTF 캔들 없으면 분봉 N개 → 1봉으로 리샘플
        htf_unit = getattr(args, "htf_unit", 60)
        unit = getattr(args, "unit", cfg.candle_unit)
        ratio = htf_unit // unit
        htf_candles = _resample_candles(candles, ratio) if ratio > 1 else candles

    cfg.candle_unit = getattr(args, "unit", cfg.candle_unit)

    # ── run ─────────────────────────────────────
    if args.command == "run":
        Path(args.out_dir).mkdir(parents=True, exist_ok=True)
        result = run_backtest(candles, htf_candles, cfg, symbol, args.signal_next_candle)
        print(_format_result(result))
        ts = int(time.time())
        out_path = Path(args.out_dir) / f"run_{ts}.json"
        out_path.write_text(json.dumps({
            "n_trades": result.n_trades, "win_rate": result.win_rate,
            "total_pnl_pct": result.total_pnl_pct, "max_drawdown_pct": result.max_drawdown_pct,
            "sharpe_ratio": result.sharpe_ratio, "avg_hold_candles": result.avg_hold_candles,
            "params": result.params,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("결과 저장: %s", out_path)

    # ── grid ────────────────────────────────────
    elif args.command == "grid":
        results = run_grid(candles, htf_candles, cfg, symbol, args.max_combos, args.out_dir)
        if results:
            print("\n[Grid Search 상위 5개]")
            for r in results[:5]:
                print(_format_result(r))

    # ── wfa ─────────────────────────────────────
    elif args.command == "wfa":
        run_wfa(
            candles, htf_candles, cfg, symbol,
            args.windows, args.is_ratio, args.max_combos, args.out_dir,
        )


# ─────────────────────────────────────────────
# 유틸
# ─────────────────────────────────────────────

def _resample_candles(candles: list[Candle], ratio: int) -> list[Candle]:
    """분봉 → 상위 타임프레임 리샘플."""
    result: list[Candle] = []
    for i in range(0, len(candles), ratio):
        chunk = candles[i:i + ratio]
        if not chunk:
            continue
        result.append(Candle(
            open=chunk[0].open,
            high=max(c.high for c in chunk),
            low=min(c.low for c in chunk),
            close=chunk[-1].close,
            volume=sum(c.volume for c in chunk),
            trade_value=sum(c.trade_value for c in chunk),
            timestamp=chunk[-1].timestamp,
        ))
    return result


def _format_result(r: BacktestResult) -> str:
    return (
        f"[{r.symbol} | {r.market_type}] "
        f"trades={r.n_trades} win={r.win_rate:.1f}% "
        f"pnl={r.total_pnl_pct:+.2f}% "
        f"mdd={r.max_drawdown_pct:.2f}% "
        f"sharpe={r.sharpe_ratio:.3f}"
    )


if __name__ == "__main__":
    main()
