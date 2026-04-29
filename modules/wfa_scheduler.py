"""WFAScheduler — 백그라운드 주기적 백테스트 + 최적 파라미터 적용."""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import Config
from .display import now_str

logger = logging.getLogger(__name__)

# 자동 적용 허용 파라미터 화이트리스트
_SAFE_PARAM_WHITELIST = {
    "take_profit_pct",
    "stop_loss_pct",
    "trailing_stop_pct",
    "trailing_activate_pct",
    "breakeven_activate_pct",
    "breakeven_buffer_pct",
    "partial_exit_pct",
    "min_entry_score",
    "rsi_buy_min",
    "rsi_buy_max",
    "ma_short_period",
    "ma_long_period",
}

# 안전하지 않은 파라미터 — 자동 적용 금지
_UNSAFE_PARAMS = {
    "order_mode", "env", "confirm_live",
    "max_active_positions", "domestic_buy_krw_amount", "overseas_buy_usd_amount",
}


class WFAScheduler(threading.Thread):
    """
    백그라운드 데몬 스레드.
    주기적으로 backtest_stock.py grid를 실행하고
    최적 파라미터를 wfa_best_params.json에 저장합니다.
    auto_wfa_apply_params=True 이고 파라미터가 화이트리스트에 있을 때만 cfg에 적용합니다.
    """

    # (#14) 절대경로 기반 — 실행 디렉토리에 무관하게 동작
    _ROOT_DIR   = Path(__file__).resolve().parent.parent
    PARAMS_FILE = _ROOT_DIR / "wfa_best_params.json"

    def __init__(self, cfg: Config, cfg_lock: threading.Lock):
        super().__init__(daemon=True, name="WFAScheduler")
        self.cfg = cfg
        self.cfg_lock = cfg_lock
        self.last_run_epoch: float = 0.0
        self._load_last_run()

    def _load_last_run(self) -> None:
        if self.PARAMS_FILE.exists():
            try:
                data = json.loads(self.PARAMS_FILE.read_text(encoding="utf-8"))
                self.last_run_epoch = float(data.get("run_epoch", 0.0))
            except Exception:
                pass

    def run(self) -> None:
        while True:
            try:
                interval_sec = self.cfg.auto_wfa_interval_hours * 3600
                if time.time() - self.last_run_epoch >= interval_sec:
                    self._run_optimization()
                    self.last_run_epoch = time.time()
            except Exception as e:
                logger.error("WFAScheduler 오류: %s", e)
            time.sleep(600)

    def _run_optimization(self) -> None:
        root_dir = Path(__file__).resolve().parent.parent
        backtest_script = root_dir / "backtest_stock.py"
        if not backtest_script.exists():
            logger.warning("WFA: backtest_stock.py 없음 — 건너뜀")
            return

        market_type = self.cfg.auto_wfa_market_type
        symbol = self.cfg.auto_wfa_symbol
        unit = self.cfg.candle_unit
        htf_unit = self.cfg.htf_candle_unit

        candle_file = root_dir / f"data/{market_type}_{symbol.replace(':', '_')}_{unit}m.csv"
        if not candle_file.exists():
            logger.warning("WFA: 캔들 파일 없음 | %s", candle_file)
            return

        logger.info("WFA 최적화 시작 | market_type=%s | symbol=%s", market_type, symbol)
        cmd = [
            sys.executable, str(backtest_script), "grid",
            "--market-type", market_type,
            "--symbol", symbol,
            "--candle", str(candle_file),
            "--unit", str(unit),
            "--htf-unit", str(htf_unit),
            "--max-combos", "50",
            "--out-dir", str(root_dir / "wfa_results"),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if result.returncode == 0:
                self._save_best_params()
                if self.cfg.auto_wfa_apply_params:
                    self._apply_best_params()
                logger.info("WFA 최적화 완료")
            else:
                logger.warning("WFA 최적화 실패 | stderr=%s", result.stderr[:300])
        except subprocess.TimeoutExpired:
            logger.warning("WFA 최적화 타임아웃 (5분 초과)")
        except Exception as e:
            logger.error("WFA 최적화 실행 오류: %s", e)

    def _save_best_params(self) -> None:
        root_dir = Path(__file__).resolve().parent.parent
        results_dir = root_dir / "wfa_results"
        json_files = sorted(
            results_dir.glob("result_*.json"),
            key=lambda f: f.stat().st_mtime, reverse=True,
        )
        if not json_files:
            return

        latest_mtime = json_files[0].stat().st_mtime
        recent = [f for f in json_files if abs(f.stat().st_mtime - latest_mtime) <= 600]

        best = None
        best_score = -float("inf")
        for f in recent:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("n_trades", 0) < 5:
                    continue
                mdd     = data.get("max_drawdown_pct", 100.0)
                sharpe  = data.get("sharpe_ratio", 0.0)
                score   = sharpe / (1 + mdd / 100)
                if score > best_score:
                    best_score = score
                    best = data
            except Exception:
                continue

        if best is None:
            return

        output = {
            "run_epoch": time.time(),
            "run_time": now_str(),
            "market_type": self.cfg.auto_wfa_market_type,
            "symbol": self.cfg.auto_wfa_symbol,
            "best_params": best.get("params", {}),
            "composite_score": best_score,
            "n_trades": best.get("n_trades", 0),
            "win_rate": best.get("win_rate", 0.0),
            "sharpe": best.get("sharpe_ratio", 0.0),
            "mdd": best.get("max_drawdown_pct", 0.0),
        }
        self.PARAMS_FILE.write_text(
            json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        logger.info(
            "WFA 최적 파라미터 저장 | score=%.3f | trades=%d | params=%s",
            best_score, output["n_trades"], output["best_params"],
        )

    def _apply_best_params(self) -> None:
        """화이트리스트 파라미터만 cfg에 적용합니다."""
        params = self.get_best_params()
        if not params:
            return

        applied = []
        with self.cfg_lock:
            for key, value in params.items():
                if key in _UNSAFE_PARAMS:
                    logger.warning("WFA 자동 적용 거부 (unsafe) | %s=%s", key, value)
                    continue
                if key not in _SAFE_PARAM_WHITELIST:
                    logger.debug("WFA 자동 적용 스킵 (whitelist 외) | %s", key)
                    continue
                if hasattr(self.cfg, key):
                    old = getattr(self.cfg, key)
                    setattr(self.cfg, key, type(old)(value))
                    applied.append(f"{key}: {old}→{value}")

        if applied:
            logger.info("WFA 파라미터 자동 적용 | %s", " | ".join(applied))
        else:
            logger.info("WFA: 적용 가능한 파라미터 없음")

    def get_best_params(self) -> dict:
        if not self.PARAMS_FILE.exists():
            return {}
        try:
            data = json.loads(self.PARAMS_FILE.read_text(encoding="utf-8"))
            return data.get("best_params", {})
        except Exception:
            return {}
