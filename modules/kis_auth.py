"""KIS 인증 — OAuth2 토큰, HashKey, WebSocket Approval Key."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests

from .config import Config

TOKEN_FILE        = Path(__file__).resolve().parent.parent / "logs" / "kis_token.json"
WEBSOCKET_KEY_FILE= Path(__file__).resolve().parent.parent / "logs" / "kis_ws_key.json"

logger = logging.getLogger(__name__)


class KISAuth:
    """
    한국투자증권 OAuth2 인증 관리.
    - 액세스 토큰 발급/갱신/파일 저장
    - HashKey 발급 (POST 주문 시 필요)
    - WebSocket 접속키 발급
    - 실전/모의 도메인 분리
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._access_token: str = ""
        self._token_expires_at: float = 0.0  # epoch
        self._ws_approval_key: str = ""
        self._ws_key_expires_at: float = 0.0
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json; charset=utf-8"})

    # ─────────────────────────────────────────────
    # 공개 메서드
    # ─────────────────────────────────────────────

    def ensure_token(self) -> None:
        """토큰 유효성 확인 — 만료 임박 시 자동 갱신. 메인 루프 매 iteration 호출용."""
        self.get_access_token()

    def get_access_token(self) -> str:
        """유효한 액세스 토큰 반환 (만료 전 자동 갱신)."""
        if self._is_token_valid():
            return self._access_token
        self._load_token_from_file()
        if self._is_token_valid():
            return self._access_token
        self._issue_new_token()
        return self._access_token

    def refresh_if_needed(self) -> bool:
        """토큰이 만료 임박(5분 이내)이면 갱신. True 반환 시 갱신 완료."""
        remaining = self._token_expires_at - time.time()
        if remaining < 300:  # 5분 이내
            logger.info("토큰 만료 임박 (남은 시간: %.0f초) — 갱신 시작", max(remaining, 0))
            self._issue_new_token()
            return True
        return False

    def get_headers(self, tr_id: str, params: dict | None = None) -> dict[str, str]:
        """
        KIS API 공통 요청 헤더 구성.
        hashkey는 POST 주문 시에만 별도로 issue_hashkey()로 발급하여 추가해야 합니다.
        """
        token = self.get_access_token()
        return {
            "Content-Type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": self.cfg.kis_app_key,
            "appsecret": self.cfg.kis_app_secret,
            "tr_id": tr_id,
            "custtype": "P",   # 개인 (법인은 B)
        }

    def issue_hashkey(self, body: dict) -> str:
        """
        POST 주문 시 필요한 HashKey 발급.
        응답의 HASH 값을 주문 헤더에 포함시켜야 합니다.
        """
        url = f"{self.cfg.base_url}/uapi/hashkey"
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "appkey": self.cfg.kis_app_key,
            "appsecret": self.cfg.kis_app_secret,
        }
        try:
            resp = self._session.post(url, json=body, headers=headers, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            hash_value = data.get("HASH", "")
            if not hash_value:
                logger.warning("HashKey 발급 응답에 HASH 값 없음 | resp=%s", data)
            return hash_value
        except Exception as e:
            logger.error("HashKey 발급 실패: %s", e)
            return ""

    def get_websocket_approval_key(self) -> str:
        """WebSocket 접속키 발급/캐시."""
        now = time.time()
        if self._ws_approval_key and now < self._ws_key_expires_at:
            return self._ws_approval_key
        self._load_ws_key_from_file()
        if self._ws_approval_key and now < self._ws_key_expires_at:
            return self._ws_approval_key
        self._issue_new_ws_key()
        return self._ws_approval_key

    # ─────────────────────────────────────────────
    # 내부 메서드 — 토큰
    # ─────────────────────────────────────────────

    def _is_token_valid(self) -> bool:
        """토큰이 있고 만료 5분 이상 남아있으면 True."""
        if not self._access_token:
            return False
        return (self._token_expires_at - time.time()) > 300

    def _issue_new_token(self) -> None:
        """KIS OAuth2 토큰 신규 발급."""
        url = f"{self.cfg.base_url}/oauth2/tokenP"
        body = {
            "grant_type": "client_credentials",
            "appkey": self.cfg.kis_app_key,
            "appsecret": self.cfg.kis_app_secret,
        }
        try:
            resp = self._session.post(url, json=body, timeout=15)
            resp.raise_for_status()
            data = resp.json()

            token = data.get("access_token", "")
            if not token:
                raise ValueError(f"토큰 발급 응답에 access_token 없음: {data}")

            # 만료 시각 파싱 (응답 형식: "2024-01-01 00:00:00")
            expires_str: str = data.get("access_token_token_expired", "")
            expires_epoch = self._parse_expires(expires_str)

            self._access_token = token
            self._token_expires_at = expires_epoch
            logger.info(
                "토큰 발급 성공 | 만료: %s | ENV=%s",
                expires_str, self.cfg.env
            )
            self._save_token_to_file(token, expires_epoch, expires_str)

        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else "N/A"
            raise RuntimeError(f"토큰 발급 HTTP 오류 {status}: {e}") from e
        except Exception as e:
            raise RuntimeError(f"토큰 발급 실패: {e}") from e

    def _parse_expires(self, expires_str: str) -> float:
        """만료 문자열(KST) → UTC epoch 변환."""
        if not expires_str:
            return time.time() + 86400
        try:
            # KIS 응답 형식: "2024-01-01 00:00:00" (KST, UTC+9)
            from datetime import timezone as tz
            dt_naive = datetime.strptime(expires_str, "%Y-%m-%d %H:%M:%S")
            # KST(UTC+9) → UTC: 9시간을 빼야 함
            from datetime import timedelta
            dt_kst = dt_naive.replace(tzinfo=timezone(timedelta(hours=9)))
            return dt_kst.timestamp()  # utcoffset 자동 반영
        except Exception:
            return time.time() + 86400

    def _save_token_to_file(self, token: str, expires_epoch: float, expires_str: str) -> None:
        """토큰을 파일에 atomic write."""
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "env": self.cfg.env,
            "access_token": token,
            "expires_epoch": expires_epoch,
            "expires_str": expires_str,
            "saved_at": time.time(),
        }
        _atomic_write(TOKEN_FILE, data)

    def _load_token_from_file(self) -> None:
        """파일에서 토큰 복원."""
        if not TOKEN_FILE.exists():
            return
        try:
            data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            # 같은 환경(paper/live)의 토큰만 사용
            if data.get("env") != self.cfg.env:
                return
            token = data.get("access_token", "")
            expires_epoch = float(data.get("expires_epoch", 0))
            if token and (expires_epoch - time.time()) > 300:
                self._access_token = token
                self._token_expires_at = expires_epoch
                logger.info("파일에서 토큰 복원 | 남은 시간: %.0f초", expires_epoch - time.time())
        except Exception as e:
            logger.warning("토큰 파일 읽기 실패: %s", e)

    # ─────────────────────────────────────────────
    # 내부 메서드 — WebSocket 키
    # ─────────────────────────────────────────────

    def _issue_new_ws_key(self) -> None:
        """WebSocket 접속키 신규 발급."""
        url = f"{self.cfg.base_url}/oauth2/Approval"
        body = {
            "grant_type": "client_credentials",
            "appkey": self.cfg.kis_app_key,
            "secretkey": self.cfg.kis_app_secret,
        }
        try:
            resp = self._session.post(url, json=body, timeout=15)
            resp.raise_for_status()
            data = resp.json()

            key = data.get("approval_key", "")
            if not key:
                raise ValueError(f"WebSocket 키 발급 응답에 approval_key 없음: {data}")

            # WebSocket 키 만료 — 공식 문서상 24시간 (보수적으로 12시간으로 설정)
            self._ws_approval_key = key
            self._ws_key_expires_at = time.time() + 43200  # 12시간
            logger.info("WebSocket 접속키 발급 성공")
            self._save_ws_key_to_file(key)

        except Exception as e:
            logger.error("WebSocket 접속키 발급 실패: %s", e)
            self._ws_approval_key = ""

    def _save_ws_key_to_file(self, key: str) -> None:
        WEBSOCKET_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "env": self.cfg.env,
            "approval_key": key,
            "expires_epoch": self._ws_key_expires_at,
            "saved_at": time.time(),
        }
        _atomic_write(WEBSOCKET_KEY_FILE, data)

    def _load_ws_key_from_file(self) -> None:
        if not WEBSOCKET_KEY_FILE.exists():
            return
        try:
            data = json.loads(WEBSOCKET_KEY_FILE.read_text(encoding="utf-8"))
            if data.get("env") != self.cfg.env:
                return
            key = data.get("approval_key", "")
            expires_epoch = float(data.get("expires_epoch", 0))
            if key and (expires_epoch - time.time()) > 300:
                self._ws_approval_key = key
                self._ws_key_expires_at = expires_epoch
        except Exception as e:
            logger.warning("WebSocket 키 파일 읽기 실패: %s", e)


# ─────────────────────────────────────────────
# 파일 유틸
# ─────────────────────────────────────────────

def _atomic_write(path: Path, data: dict) -> None:
    """JSON 파일 atomic write — 부분 쓰기로 인한 손상 방지."""
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=str(path.parent), suffix=".tmp"
        )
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
        logger.error("파일 atomic write 실패 | path=%s | %s", path, e)
