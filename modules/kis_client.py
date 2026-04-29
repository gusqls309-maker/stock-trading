"""KISClient — 한국투자증권 REST API 래퍼."""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

import requests

from .config import Config
from .types import Quote, Symbol
from .kis_auth import KISAuth
from .types import Candle, Orderbook, PositionSnapshot, Quote, Symbol

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# tr_id 테이블
# ⚠️ 실전/모의 구분 필수 — KIS 공식문서 최신 버전 재확인 권장
# ─────────────────────────────────────────────
_TR_ID: dict[str, dict[str, str]] = {
    # 국내주식 주문
    "domestic_buy_limit":      {"live": "TTTC0802U", "paper": "VTTC0802U"},
    "domestic_sell_limit":     {"live": "TTTC0801U", "paper": "VTTC0801U"},
    "domestic_cancel_order":   {"live": "TTTC0803U", "paper": "VTTC0803U"},
    "domestic_modify_order":   {"live": "TTTC0803U", "paper": "VTTC0803U"},  # 취소/정정 같은 tr_id, RVSE_CNCL_DVSN_CD로 구분
    # 국내주식 조회
    "domestic_balance":        {"live": "TTTC8434R", "paper": "VTTC8434R"},
    "domestic_buyable_cash":   {"live": "TTTC8908R", "paper": "VTTC8908R"},
    "domestic_open_orders":    {"live": "TTTC8036R", "paper": "VTTC8036R"},
    "domestic_daily_fills":    {"live": "TTTC8001R", "paper": "VTTC8001R"},
    # 국내주식 시세 (공개 API — 실전/모의 동일)
    "domestic_current_price":  {"live": "FHKST01010100", "paper": "FHKST01010100"},
    "domestic_orderbook":      {"live": "FHKST01010200", "paper": "FHKST01010200"},
    "domestic_minute_candle":  {"live": "FHKST03010200", "paper": "FHKST03010200"},
    "domestic_daily_candle":   {"live": "FHKST03010100", "paper": "FHKST03010100"},

    # ── 해외주식 주문 ─────────────────────────────────────────────────────────
    # 미국 주간거래 (NASD/NYSE/AMEX)
    "overseas_buy_limit_us":   {"live": "TTTT1002U", "paper": "VTTT1002U"},
    "overseas_sell_limit_us":  {"live": "TTTT1006U", "paper": "VTTT1006U"},
    "overseas_cancel_us":      {"live": "TTTT1004U", "paper": "VTTT1004U"},
    "overseas_modify_us":      {"live": "TTTT1004U", "paper": "VTTT1004U"},
    # 홍콩 (SEHK)
    "overseas_buy_limit_hk":   {"live": "TTTS1002U", "paper": "VTTS1002U"},
    "overseas_sell_limit_hk":  {"live": "TTTS1001U", "paper": "VTTS1001U"},
    "overseas_cancel_hk":      {"live": "TTTS1003U", "paper": "VTTS1003U"},
    "overseas_modify_hk":      {"live": "TTTS1003U", "paper": "VTTS1003U"},
    # 일본 (TKSE)  ※ KIS 공식 문서 확인 필요
    "overseas_buy_limit_jp":   {"live": "TTTS0308U", "paper": "VTTS0308U"},
    "overseas_sell_limit_jp":  {"live": "TTTS0307U", "paper": "VTTS0307U"},
    "overseas_cancel_jp":      {"live": "TTTS0309U", "paper": "VTTS0309U"},
    "overseas_modify_jp":      {"live": "TTTS0309U", "paper": "VTTS0309U"},
    # fallback (미구현 거래소)
    "overseas_buy_limit":      {"live": "TTTT1002U", "paper": "VTTT1002U"},
    "overseas_sell_limit":     {"live": "TTTT1006U", "paper": "VTTT1006U"},
    "overseas_cancel_order":   {"live": "TTTT1004U", "paper": "VTTT1004U"},
    "overseas_modify_order":   {"live": "TTTT1004U", "paper": "VTTT1004U"},

    # ── 해외주식 조회 ─────────────────────────────────────────────────────────
    "overseas_balance":        {"live": "TTTS3012R",     "paper": "VTTS3012R"},
    "overseas_balance_hk":     {"live": "TTTS3012R",     "paper": "VTTS3012R"},   # 홍콩도 동일 tr_id (통화 파라미터로 구분)
    "overseas_open_orders":    {"live": "TTTS3018R",     "paper": "VTTS3018R"},
    "overseas_daily_fills":    {"live": "TTTS3035R",     "paper": "VTTS3035R"},
    "overseas_buyable_cash":   {"live": "TTTS3007R",     "paper": "VTTS3007R"},   # 해외주식 매수가능금액
    # 해외주식 시세
    "overseas_current_price":  {"live": "HHDFS00000300", "paper": "HHDFS00000300"},
    "overseas_orderbook":      {"live": "HHDFS76200100", "paper": "HHDFS76200100"},
    "overseas_minute_candle":  {"live": "HHDFS76950200", "paper": "HHDFS76950200"},
    "overseas_daily_candle":   {"live": "HHDFS76240000", "paper": "HHDFS76240000"},
    # 환율
    "fx_rate":                 {"live": "FHKIF03030100", "paper": "FHKIF03030100"},
}

# 거래소 → 주문 TR ID 키 매핑
_EXCHANGE_TR_KEY: dict[str, str] = {
    "NASD": "us", "NYSE": "us", "AMEX": "us",
    "SEHK": "hk",
    "TKSE": "jp", "TOSN": "jp",
}


def _overseas_tr_key(exchange: str, action: str) -> str:
    """거래소 코드와 action(buy_limit/sell_limit/cancel/modify)으로 TR ID 키 반환."""
    region = _EXCHANGE_TR_KEY.get(exchange.upper(), "")
    key = f"overseas_{action}_{region}" if region else f"overseas_{action}"
    return key if key in _TR_ID else f"overseas_{action}"


class KISClient:
    """
    한국투자증권 REST API 통합 클라이언트.
    국내주식 / 해외주식 메서드를 모두 제공하며,
    실전(live) / 모의(paper) 도메인과 tr_id를 자동 분기합니다.
    """

    def __init__(self, cfg: Config, auth: KISAuth):
        self.cfg = cfg
        self.auth = auth
        self._session = requests.Session()
        self._last_request_time = 0.0
        self._rate_limit_interval = 0.10   # 최소 요청 간격 (초) — KIS 초당 20회 기준

    # ─────────────────────────────────────────────
    # 공통 요청 처리
    # ─────────────────────────────────────────────

    def _tr_id(self, key: str) -> str:
        table = _TR_ID.get(key)
        if not table:
            raise ValueError(f"알 수 없는 tr_id 키: {key}")
        env_key = "live" if self.cfg.env == "live" else "paper"
        return table[env_key]

    def _rate_limit(self) -> None:
        gap = time.time() - self._last_request_time
        if gap < self._rate_limit_interval:
            time.sleep(self._rate_limit_interval - gap)
        self._last_request_time = time.time()

    def _request(
        self,
        method: str,
        path: str,
        *,
        tr_id: str,
        params: dict | None = None,
        body: dict | None = None,
        use_hashkey: bool = False,
        cont_fk: str = "",
        cont_key: str = "",
    ) -> dict:
        """
        공통 요청 함수.
        - 인증 헤더 자동 포함
        - hashkey 필요 시 발급 후 헤더에 추가
        - KIS 응답 rt_cd 처리
        - 429/5xx 백오프 재시도
        """
        url = f"{self.cfg.base_url}{path}"
        headers = self.auth.get_headers(tr_id)

        # 연속조회 헤더
        if cont_fk:
            headers["tr_cont"] = "N" if not cont_fk else "N"
        if cont_key:
            headers["CTX_AREA_FK100"] = cont_fk
            headers["CTX_AREA_NK100"] = cont_key

        # HashKey (POST 주문 시)
        if use_hashkey and body:
            hashkey = self.auth.issue_hashkey(body)
            if hashkey:
                headers["hashkey"] = hashkey

        max_retries = 3
        delay = 1.0

        for attempt in range(max_retries):
            self._rate_limit()
            try:
                if method.upper() == "GET":
                    resp = self._session.get(url, params=params, headers=headers, timeout=15)
                elif method.upper() == "POST":
                    resp = self._session.post(url, json=body or {}, params=params, headers=headers, timeout=15)
                else:
                    raise ValueError(f"지원하지 않는 HTTP 메서드: {method}")

                # 429 처리
                if resp.status_code == 429:
                    wait = delay * (2 ** attempt)
                    logger.warning("429 Rate Limit | %d/%d | %.1f초 대기", attempt + 1, max_retries, wait)
                    time.sleep(wait)
                    continue

                # 5xx 처리
                if resp.status_code >= 500:
                    wait = delay * (2 ** attempt)
                    logger.warning("%d 서버 오류 | %d/%d | %.1f초 대기", resp.status_code, attempt + 1, max_retries, wait)
                    time.sleep(wait)
                    continue

                # 401 처리 — 토큰 갱신 후 재시도
                if resp.status_code == 401:
                    logger.warning("401 인증 오류 — 토큰 갱신 후 재시도")
                    self.auth._issue_new_token()
                    headers = self.auth.get_headers(tr_id)
                    if use_hashkey and body:
                        hashkey = self.auth.issue_hashkey(body)
                        if hashkey:
                            headers["hashkey"] = hashkey
                    continue

                resp.raise_for_status()
                data: dict = resp.json()
                self._handle_kis_response(data, tr_id)
                return data

            except requests.exceptions.Timeout:
                logger.warning("요청 타임아웃 | tr_id=%s | %d/%d", tr_id, attempt + 1, max_retries)
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    continue
                raise
            except requests.exceptions.ConnectionError as e:
                logger.warning("연결 오류 | tr_id=%s | %d/%d | %s", tr_id, attempt + 1, max_retries, e)
                if attempt < max_retries - 1:
                    time.sleep(delay * (attempt + 1))
                    continue
                raise ValueError(f"연결 오류 {max_retries}회 실패: {e}") from e

        raise RuntimeError(f"요청 실패 | tr_id={tr_id} | {max_retries}회 재시도 소진")

    def _handle_kis_response(self, data: dict, tr_id: str) -> None:
        """KIS 응답 rt_cd/msg_cd/msg1 처리."""
        rt_cd = data.get("rt_cd", "0")
        msg_cd = data.get("msg_cd", "")
        msg1 = data.get("msg1", "").strip()

        if rt_cd != "0":
            logger.error(
                "KIS API 오류 | tr_id=%s | rt_cd=%s | msg_cd=%s | msg1=%s",
                tr_id, rt_cd, msg_cd, msg1
            )
            raise ValueError(f"KIS API 오류 [{msg_cd}]: {msg1}")

    def _paginate(
        self,
        method: str,
        path: str,
        *,
        tr_id: str,
        params: dict,
        output_key: str = "output",
        max_pages: int = 10,
    ) -> list[dict]:
        """연속조회(페이지네이션) 처리."""
        results: list[dict] = []
        fk = ""
        nk = ""
        cont = "N"

        for page in range(max_pages):
            req_params = dict(params)
            if fk:
                req_params["CTX_AREA_FK100"] = fk
                req_params["CTX_AREA_NK100"] = nk
            if page > 0:
                req_params["tr_cont"] = "N"

            data = self._request(method, path, tr_id=tr_id, params=req_params)
            output = data.get(output_key, [])
            if isinstance(output, list):
                results.extend(output)
            elif isinstance(output, dict):
                results.append(output)

            # 연속조회 여부 확인
            cont = data.get("tr_cont", "").strip().upper()
            fk = data.get("ctx_area_fk100", "") or data.get("CTX_AREA_FK100", "")
            nk = data.get("ctx_area_nk100", "") or data.get("CTX_AREA_NK100", "")

            if cont not in ("F", "M") or not fk:
                break

        return results

    # ─────────────────────────────────────────────
    # 국내주식 시세
    # ─────────────────────────────────────────────

    def get_domestic_current_price(self, symbol: str) -> Quote:
        """
        국내주식 현재가 조회.
        tr_id: FHKST01010100
        반환: Quote 객체 (price, bid_price, ask_price, prev_close 등)
        """
        raw = self._request(
            "GET",
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            tr_id=self._tr_id("domestic_current_price"),
            params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
        )
        out = raw.get("output", raw) or {}
        sym = Symbol(market_type="domestic", exchange="KRX", code=symbol, currency="KRW")
        price     = float(out.get("stck_prpr", 0) or 0)
        # KIS 필드: bidp1=매수(bid)호가, askp1=매도(ask)호가
        bid_price = float(out.get("bidp1", out.get("매수호가1", 0)) or 0)
        ask_price = float(out.get("askp1", out.get("매도호가1", 0)) or 0)
        # bid/ask 가 없을 때 ±0.05% 추정
        if bid_price <= 0:
            bid_price = price * 0.9995
        if ask_price <= 0:
            ask_price = price * 1.0005
        spread_pct = (ask_price - bid_price) / price if price > 0 else 0.0
        return Quote(
            symbol=sym,
            price=price,
            bid_price=bid_price,
            ask_price=ask_price,
            spread_pct=spread_pct,
            volume=float(out.get("acml_vol", 0) or 0),
            trade_value=float(out.get("acml_tr_pbmn", 0) or 0),
            change_pct=float(out.get("prdy_ctrt", 0) or 0) / 100,
            prev_close=float(out.get("stck_sdpr", 0) or 0),
            high_price=float(out.get("stck_hgpr", 0) or 0),
            low_price=float(out.get("stck_lwpr", 0) or 0),
            open_price=float(out.get("stck_oprc", 0) or 0),
            timestamp=str(out.get("stck_bsop_date", "") or ""),
        )

    def get_domestic_current_prices(self, symbols: list[str]) -> dict[str, Quote]:
        """
        국내 복수 종목 현재가 일괄 조회.
        내부적으로 단건 조회를 반복합니다 (KIS는 복수 조회 API 별도 없음).
        """
        result: dict[str, Quote] = {}
        for sym in symbols:
            try:
                result[sym] = self.get_domestic_current_price(sym)
            except Exception as e:
                logger.warning("국내 현재가 조회 실패 | %s | %s", sym, e)
        return result

    def get_domestic_orderbook(self, symbol: str) -> dict:
        """
        국내주식 호가 조회.
        tr_id: FHKST01010200
        """
        return self._request(
            "GET",
            "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
            tr_id=self._tr_id("domestic_orderbook"),
            params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
        )

    def get_domestic_minute_candles(
        self, symbol: str, unit: int = 1, count: int = 200
    ) -> list[dict]:
        """
        국내주식 분봉 조회.
        tr_id: FHKST03010200
        KIS API는 1회 최대 30봉 반환 → count 충족 시까지 FID_INPUT_HOUR_1으로 반복 조회.
        """
        all_candles: list[dict] = []
        next_hour   = ""          # 연속조회 시작 시각 (빈 문자열 = 현재 시각부터)
        seen_ts: set[str] = set()
        max_iterations = (count // 30) + 3  # 최대 반복 횟수 (여유 포함)

        for _ in range(max_iterations):
            if len(all_candles) >= count:
                break

            data = self._request(
                "GET",
                "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                tr_id=self._tr_id("domestic_minute_candle"),
                params={
                    "FID_ETC_CLS_CODE":     "",
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD":       symbol,
                    "FID_INPUT_HOUR_1":     next_hour,
                    "FID_PW_DATA_INCU_YN":  "Y",
                },
            )
            batch = data.get("output2", []) or []
            if not batch:
                break

            new_added = 0
            for candle in batch:
                ts = str(candle.get("stck_bsop_date", "") or "") + str(candle.get("stck_cntg_hour", "") or "")
                if ts in seen_ts:
                    continue
                seen_ts.add(ts)
                all_candles.append(candle)
                new_added += 1

            if new_added == 0:
                break  # 중복만 들어오면 종료

            # 다음 조회 시작 시각: 이번 배치 마지막 봉의 시각
            last = batch[-1]
            next_hour = str(last.get("stck_cntg_hour", "") or "")
            if not next_hour:
                break

        return all_candles[:count]

    def get_domestic_daily_candles(
        self,
        symbol: str,
        start: str = "",
        end: str = "",
        period: str = "D",
    ) -> list[dict]:
        """
        국내주식 일봉/주봉/월봉 조회.
        tr_id: FHKST03010100
        period: D(일), W(주), M(월), Y(년)
        start/end: YYYYMMDD
        """
        from datetime import date
        if not end:
            end = date.today().strftime("%Y%m%d")
        if not start:
            start = "19800101"
        data = self._request(
            "GET",
            "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
            tr_id=self._tr_id("domestic_daily_candle"),
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": symbol,
                "FID_INPUT_DATE_1": start,
                "FID_INPUT_DATE_2": end,
                "FID_PERIOD_DIV_CODE": period,
                "FID_ORG_ADJ_PLS": "0",   # 0=수정주가, 1=원주가
            },
        )
        return data.get("output2", [])

    # ─────────────────────────────────────────────
    # 국내주식 계좌
    # ─────────────────────────────────────────────

    def get_domestic_balance(self) -> list[dict]:
        """
        국내주식 잔고 조회.
        tr_id: TTTC8434R (실전) / VTTC8434R (모의)
        반환: 보유종목 list (output1)
        """
        raw = self._request(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-balance",
            tr_id=self._tr_id("domestic_balance"),
            params={
                "CANO": self.cfg.kis_account_no,
                "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
                "AFHR_FLPR_YN": "N",
                "OFL_YN": "N",
                "INQR_DVSN": "02",
                "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N",
                "FNCG_AMT_AUTO_RDPT_YN": "N",
                "PRCS_DVSN": "02",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )
        return raw.get("output1", []) or []

    def get_domestic_buyable_cash(self, symbol: str, price: float) -> dict:
        """
        국내주식 매수 가능 금액/수량 조회.
        tr_id: TTTC8908R (실전) / VTTC8908R (모의)
        """
        return self._request(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
            tr_id=self._tr_id("domestic_buyable_cash"),
            params={
                "CANO": self.cfg.kis_account_no,
                "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
                "PDNO": symbol,
                "ORD_UNPR": str(int(price)),
                "ORD_DVSN": "01",     # 01=시장가 기준
                "CMA_EVLU_AMT_ICLD_YN": "N",
                "OVRS_ICLD_YN": "N",
            },
        )

    def get_domestic_open_orders(self) -> list[dict]:
        """
        국내주식 미체결 주문 조회.
        tr_id: TTTC8036R (실전) / VTTC8036R (모의)
        """
        return self._paginate(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl",
            tr_id=self._tr_id("domestic_open_orders"),
            params={
                "CANO": self.cfg.kis_account_no,
                "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
                "INQR_DVSN_1": "0",
                "INQR_DVSN_2": "0",
            },
            output_key="output",
        )

    def get_domestic_daily_fills(self, start_date: str = "", end_date: str = "") -> list[dict]:
        """
        국내주식 일별 주문체결 내역.
        tr_id: TTTC8001R (실전) / VTTC8001R (모의)
        """
        from datetime import date
        today = date.today().strftime("%Y%m%d")
        return self._paginate(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
            tr_id=self._tr_id("domestic_daily_fills"),
            params={
                "CANO": self.cfg.kis_account_no,
                "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
                "INQR_STRT_DT": start_date or today,
                "INQR_END_DT": end_date or today,
                "SLL_BUY_DVSN_CD": "00",  # 00=전체
                "INQR_DVSN": "00",
                "PDNO": "",
                "CCLD_DVSN": "01",   # 01=체결
                "ORD_GNO_BRNO": "",
                "ODNO": "",
                "INQR_DVSN_3": "00",
                "INQR_DVSN_1": "",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
            output_key="output1",
        )

    # ─────────────────────────────────────────────
    # 국내주식 주문
    # ─────────────────────────────────────────────

    def place_domestic_limit_buy(
        self, symbol: str, price: float, qty: int
    ) -> dict:
        """
        국내주식 지정가 매수.
        tr_id: TTTC0802U (실전) / VTTC0802U (모의)
        """
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "PDNO": symbol,
            "ORD_DVSN": "00",           # 00=지정가
            "ORD_QTY": str(int(qty)),
            "ORD_UNPR": str(int(price)),
        }
        return self._request(
            "POST",
            "/uapi/domestic-stock/v1/trading/order-cash",
            tr_id=self._tr_id("domestic_buy_limit"),
            body=body,
            use_hashkey=True,
        )

    def place_domestic_limit_sell(
        self, symbol: str, price: float, qty: int
    ) -> dict:
        """
        국내주식 지정가 매도.
        tr_id: TTTC0801U (실전) / VTTC0801U (모의)
        """
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "PDNO": symbol,
            "ORD_DVSN": "00",           # 00=지정가
            "ORD_QTY": str(int(qty)),
            "ORD_UNPR": str(int(price)),
        }
        return self._request(
            "POST",
            "/uapi/domestic-stock/v1/trading/order-cash",
            tr_id=self._tr_id("domestic_sell_limit"),
            body=body,
            use_hashkey=True,
        )

    def cancel_domestic_order(
        self,
        order_no: str,
        original_order_no: str,
        symbol: str,
        qty: int,
        krx_fwdg_ord_orgno: str = "",   # (#4) 주문 응답에서 받은 KRX 조직번호
        price: float = 0.0,
    ) -> dict:
        """
        국내주식 주문 취소.
        tr_id: TTTC0803U (실전) / VTTC0803U (모의)
        krx_fwdg_ord_orgno: 주문 응답의 KRX_FWDG_ORD_ORGNO 값 그대로 전달
        """
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "KRX_FWDG_ORD_ORGNO": krx_fwdg_ord_orgno,   # (#4) 빈 문자열 하드코딩 제거
            "ORGN_ODNO": original_order_no,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": str(int(qty)),
            "ORD_UNPR": str(int(price)) if price > 0 else "0",
            "QTY_ALL_ORD_YN": "Y" if qty == 0 else "N",
        }
        return self._request(
            "POST",
            "/uapi/domestic-stock/v1/trading/order-rvsecncl",
            tr_id=self._tr_id("domestic_cancel_order"),
            body=body,
            use_hashkey=True,
        )

    def modify_domestic_order(
        self,
        order_no: str,
        original_order_no: str,
        symbol: str,
        new_price: float,
        qty: int,
        krx_fwdg_ord_orgno: str = "",   # (#4)
    ) -> dict:
        """
        국내주식 주문 정정.
        tr_id: TTTC0803U (실전) / VTTC0803U (모의)
        """
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "KRX_FWDG_ORD_ORGNO": krx_fwdg_ord_orgno,   # (#4)
            "ORGN_ODNO": original_order_no,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "01",
            "ORD_QTY": str(int(qty)),
            "ORD_UNPR": str(int(new_price)),
            "QTY_ALL_ORD_YN": "N",
        }
        return self._request(
            "POST",
            "/uapi/domestic-stock/v1/trading/order-rvsecncl",
            tr_id=self._tr_id("domestic_modify_order"),
            body=body,
            use_hashkey=True,
        )

    # ─────────────────────────────────────────────
    # 해외주식 시세
    # ─────────────────────────────────────────────

    def get_overseas_current_price(self, exchange: str, symbol: str) -> Quote:
        """
        해외주식 현재가 조회.
        tr_id: HHDFS00000300
        exchange: NASD / NYSE / AMEX / SEHK 등
        반환: Quote 객체
        """
        raw = self._request(
            "GET",
            "/uapi/overseas-price/v1/quotations/price",
            tr_id=self._tr_id("overseas_current_price"),
            params={"AUTH": "", "EXCD": exchange, "SYMB": symbol},
        )
        out = raw.get("output", raw) or {}
        sym = Symbol(market_type="overseas", exchange=exchange, code=symbol, currency="USD")
        price     = float(out.get("last", 0) or 0)
        bid_price = float(out.get("bidp", price * 0.9995) or price * 0.9995)
        ask_price = float(out.get("askp", price * 1.0005) or price * 1.0005)
        spread_pct = (ask_price - bid_price) / price if price > 0 else 0.0
        return Quote(
            symbol=sym,
            price=price,
            bid_price=bid_price,
            ask_price=ask_price,
            spread_pct=spread_pct,
            volume=float(out.get("tvol", 0) or 0),
            trade_value=float(out.get("tamt", 0) or 0),
            change_pct=float(out.get("rate", 0) or 0) / 100,
            prev_close=float(out.get("base", 0) or 0),
            high_price=float(out.get("high", 0) or 0),
            low_price=float(out.get("low", 0) or 0),
            open_price=float(out.get("open", 0) or 0),
            timestamp=str(out.get("xymd", "") or ""),
        )

    def get_overseas_orderbook(self, exchange: str, symbol: str) -> dict:
        """
        해외주식 호가 조회.
        tr_id: HHDFS76200100 (TODO: 거래소별 tr_id 확인)
        """
        return self._request(
            "GET",
            "/uapi/overseas-price/v1/quotations/inquire-asking-price",
            tr_id=self._tr_id("overseas_orderbook"),
            params={
                "AUTH": "",
                "EXCD": exchange,
                "SYMB": symbol,
            },
        )

    def get_overseas_minute_candles(
        self, exchange: str, symbol: str, unit: int = 1, count: int = 200
    ) -> list[dict]:
        """
        해외주식 분봉 조회.
        tr_id: HHDFS76950200 (TODO: 확인)
        """
        data = self._request(
            "GET",
            "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
            tr_id=self._tr_id("overseas_minute_candle"),
            params={
                "AUTH": "",
                "EXCD": exchange,
                "SYMB": symbol,
                "NMIN": str(unit),
                "PINC": "1",
                "NEXT": "",
                "NREC": str(min(count, 120)),
                "FILL": "",
                "KEYB": "",
            },
        )
        return data.get("output2", [])[:count]

    def get_overseas_daily_candles(
        self,
        exchange: str,
        symbol: str,
        start: str = "",
        end: str = "",
        period: str = "0",
    ) -> list[dict]:
        """
        해외주식 기간별 시세.
        tr_id: HHDFS76240000 (TODO: 확인)
        period: 0=일, 1=주, 2=월
        """
        from datetime import date
        today = date.today().strftime("%Y%m%d")
        data = self._request(
            "GET",
            "/uapi/overseas-price/v1/quotations/inquire-daily-chartprice",
            tr_id=self._tr_id("overseas_daily_candle"),
            params={
                "AUTH": "",
                "EXCD": exchange,
                "SYMB": symbol,
                "GUBN": period,
                "BYMD": end or today,
                "MODP": "1",   # 1=수정주가
                "KEYB": "",
            },
        )
        return data.get("output2", [])

    # ─────────────────────────────────────────────
    # 해외주식 계좌
    # ─────────────────────────────────────────────

    def get_overseas_balance(self, exchange: str = "") -> list[dict]:
        """
        해외주식 잔고 조회.
        tr_id: TTTS3012R (실전) / VTTS3012R (모의)
        exchange가 지정되면 해당 거래소만, 빈 문자열이면 cfg.overseas_exchanges 전체 조회.
        반환: 보유종목 list (output1)
        """
        exchanges_to_query: list[str]
        if exchange:
            exchanges_to_query = [exchange]
        else:
            exchanges_to_query = list(getattr(self.cfg, "overseas_exchanges", ["NASD", "NYSE", "AMEX"]))

        _EXCHANGE_CURRENCY: dict[str, str] = {
            "NASD": "USD", "NYSE": "USD", "AMEX": "USD",
            "SEHK": "HKD",
            "TKSE": "JPY", "TOSN": "JPY",
        }

        all_items: list[dict] = []
        for exch in exchanges_to_query:
            currency = _EXCHANGE_CURRENCY.get(exch.upper(), "USD")
            try:
                raw = self._request(
                    "GET",
                    "/uapi/overseas-stock/v1/trading/inquire-balance",
                    tr_id=self._tr_id("overseas_balance"),
                    params={
                        "CANO":           self.cfg.kis_account_no,
                        "ACNT_PRDT_CD":   self.cfg.kis_account_product_code,
                        "OVRS_EXCG_CD":   exch,
                        "TR_CRCY_CD":     currency,
                        "CTX_AREA_FK200": "",
                        "CTX_AREA_NK200": "",
                    },
                )
                items = raw.get("output1", []) or []
                all_items.extend(items)
            except Exception as e:
                logger.warning("해외 잔고 조회 실패 | exchange=%s | %s", exch, e)

        return all_items

    def get_overseas_open_orders(self, exchange: str = "") -> list[dict]:
        """
        해외주식 미체결 주문 조회.
        tr_id: TTTS3018R (실전) / VTTS3018R (모의)
        exchange가 지정되면 해당 거래소만, 빈 문자열이면 cfg.overseas_exchanges 전체 조회.
        """
        exchanges_to_query: list[str]
        if exchange:
            exchanges_to_query = [exchange]
        else:
            exchanges_to_query = list(getattr(self.cfg, "overseas_exchanges", ["NASD", "NYSE", "AMEX"]))

        all_orders: list[dict] = []
        for exch in exchanges_to_query:
            try:
                orders = self._paginate(
                    "GET",
                    "/uapi/overseas-stock/v1/trading/inquire-nccs",
                    tr_id=self._tr_id("overseas_open_orders"),
                    params={
                        "CANO":           self.cfg.kis_account_no,
                        "ACNT_PRDT_CD":   self.cfg.kis_account_product_code,
                        "OVRS_EXCG_CD":   exch,
                        "SORT_SQN":       "DS",
                        "CTX_AREA_FK200": "",
                        "CTX_AREA_NK200": "",
                    },
                    output_key="output",
                )
                all_orders.extend(orders)
            except Exception as e:
                logger.warning("해외 미체결 조회 실패 | exchange=%s | %s", exch, e)

        return all_orders

    def get_overseas_buyable_cash(
        self, exchange: str, symbol: str, price: float
    ) -> dict:
        """
        해외주식 매수 가능 금액/수량 조회.
        tr_id: TTTS3007R (실전) / VTTS3007R (모의)
        반환 키: ord_psbl_frcr_amt(주문가능외화금액), ord_psbl_qty(주문가능수량)
        """
        return self._request(
            "GET",
            "/uapi/overseas-stock/v1/trading/inquire-psamount",
            tr_id=self._tr_id("overseas_buyable_cash"),
            params={
                "CANO":           self.cfg.kis_account_no,
                "ACNT_PRDT_CD":   self.cfg.kis_account_product_code,
                "OVRS_EXCG_CD":   exchange,
                "OVRS_ORD_UNPR":  f"{price:.2f}",
                "ITEM_CD":        symbol,
            },
        )

    def get_overseas_open_orders(self, exchange: str = "NASD") -> list[dict]:
        """
        해외주식 미체결 주문 조회.
        tr_id: TTTS3018R (TODO: 확인)
        """
        return self._paginate(
            "GET",
            "/uapi/overseas-stock/v1/trading/inquire-nccs",
            tr_id=self._tr_id("overseas_open_orders"),
            params={
                "CANO": self.cfg.kis_account_no,
                "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
                "OVRS_EXCG_CD": exchange,
                "SORT_SQN": "DS",
                "CTX_AREA_FK200": "",
                "CTX_AREA_NK200": "",
            },
            output_key="output",
        )

    def get_overseas_daily_fills(
        self, exchange: str = "NASD", start_date: str = "", end_date: str = ""
    ) -> list[dict]:
        """
        해외주식 일별 체결 내역.
        tr_id: TTTS3035R (TODO: 확인)
        """
        from datetime import date
        today = date.today().strftime("%Y%m%d")
        return self._paginate(
            "GET",
            "/uapi/overseas-stock/v1/trading/inquire-ccnl",
            tr_id=self._tr_id("overseas_daily_fills"),
            params={
                "CANO": self.cfg.kis_account_no,
                "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
                "PDNO": "",
                "ORD_STRT_DT": start_date or today,
                "ORD_END_DT": end_date or today,
                "SLL_BUY_DVSN": "00",
                "OVRS_EXCG_CD": exchange,
                "CTX_AREA_FK200": "",
                "CTX_AREA_NK200": "",
            },
            output_key="output",
        )

    # ─────────────────────────────────────────────
    # 해외주식 주문
    # ─────────────────────────────────────────────

    def place_overseas_limit_buy(
        self, exchange: str, symbol: str, price: float, qty: int
    ) -> dict:
        """
        해외주식 지정가 매수.
        거래소(NASD/NYSE/AMEX/SEHK/TKSE)에 따라 TR ID를 자동 선택합니다.
        """
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "OVRS_EXCG_CD": exchange,
            "PDNO": symbol,
            "ORD_DVSN": "00",
            "ORD_QTY": str(int(qty)),
            "OVRS_ORD_UNPR": f"{price:.2f}",
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN_CD": "",
        }
        return self._request(
            "POST",
            "/uapi/overseas-stock/v1/trading/order",
            tr_id=self._tr_id(_overseas_tr_key(exchange, "buy_limit")),
            body=body,
            use_hashkey=True,
        )

    def place_overseas_limit_sell(
        self, exchange: str, symbol: str, price: float, qty: int
    ) -> dict:
        """해외주식 지정가 매도. 거래소별 TR ID 자동 선택."""
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "OVRS_EXCG_CD": exchange,
            "PDNO": symbol,
            "ORD_DVSN": "00",
            "ORD_QTY": str(int(qty)),
            "OVRS_ORD_UNPR": f"{price:.2f}",
            "ORD_SVR_DVSN_CD": "0",
        }
        return self._request(
            "POST",
            "/uapi/overseas-stock/v1/trading/order",
            tr_id=self._tr_id(_overseas_tr_key(exchange, "sell_limit")),
            body=body,
            use_hashkey=True,
        )

    def cancel_overseas_order(
        self,
        exchange: str,
        order_no: str,
        original_order_no: str,
        symbol: str,
        qty: int,
    ) -> dict:
        """해외주식 주문 취소. 거래소별 TR ID 자동 선택."""
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "OVRS_EXCG_CD": exchange,
            "PDNO": symbol,
            "ORGN_ODNO": original_order_no,
            "ORD_SVR_DVSN_CD": "0",
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": str(int(qty)),
            "OVRS_ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y" if qty == 0 else "N",
        }
        return self._request(
            "POST",
            "/uapi/overseas-stock/v1/trading/order-rvsecncl",
            tr_id=self._tr_id(_overseas_tr_key(exchange, "cancel")),
            body=body,
            use_hashkey=True,
        )

    def modify_overseas_order(
        self,
        exchange: str,
        order_no: str,
        original_order_no: str,
        symbol: str,
        new_price: float,
        qty: int,
    ) -> dict:
        """해외주식 주문 정정. 거래소별 TR ID 자동 선택."""
        body = {
            "CANO": self.cfg.kis_account_no,
            "ACNT_PRDT_CD": self.cfg.kis_account_product_code,
            "OVRS_EXCG_CD": exchange,
            "PDNO": symbol,
            "ORGN_ODNO": original_order_no,
            "ORD_SVR_DVSN_CD": "0",
            "RVSE_CNCL_DVSN_CD": "01",
            "ORD_QTY": str(int(qty)),
            "OVRS_ORD_UNPR": f"{new_price:.2f}",
            "QTY_ALL_ORD_YN": "N",
        }
        return self._request(
            "POST",
            "/uapi/overseas-stock/v1/trading/order-rvsecncl",
            tr_id=self._tr_id(_overseas_tr_key(exchange, "modify")),
            body=body,
            use_hashkey=True,
        )

    # ─────────────────────────────────────────────
    # 환율
    # ─────────────────────────────────────────────

    def get_fx_rate(self, base: str = "USD", quote: str = "KRW") -> float:
        """
        환율 조회 (기본: USD/KRW).
        tr_id: FHKIF03030100
        통화코드: USD, EUR, JPY, CNY, HKD 등
        """
        _CURRENCY_CODE_MAP = {
            "USD": "FX@USD",
            "EUR": "FX@EUR",
            "JPY": "FX@JPY",
            "CNY": "FX@CNY",
            "HKD": "FX@HKD",
        }
        fid_input = _CURRENCY_CODE_MAP.get(base.upper(), f"FX@{base.upper()}")
        try:
            data = self._request(
                "GET",
                "/uapi/overseas-price/v1/quotations/inquire-daily-forex",
                tr_id=self._tr_id("fx_rate"),
                params={
                    "FID_COND_MRKT_DIV_CODE": "X",
                    "FID_INPUT_ISCD": fid_input,
                    "FID_INPUT_DATE_1": "",
                    "FID_INPUT_DATE_2": "",
                    "FID_PERIOD_DIV_CODE": "D",
                },
            )
            output = data.get("output", [])
            if output:
                latest = output[0] if isinstance(output, list) else output
                rate_str = str(latest.get("ovrs_nmix_prpr") or latest.get("bksl_bas_rt") or 0)
                rate = float(rate_str) if rate_str else 0.0
                if rate > 0:
                    logger.debug("환율 조회 성공 | %s/%s = %.2f", base, quote, rate)
                    return rate
        except Exception as e:
            logger.warning("환율 API 조회 실패 | %s/%s | %s — 기본값 사용", base, quote, e)

        # fallback: 최근 시세 기반 추정
        _FALLBACK_RATES = {"USD": 1380.0, "EUR": 1500.0, "JPY": 9.2, "HKD": 177.0}
        fallback = _FALLBACK_RATES.get(base.upper(), 1380.0)
        logger.warning("환율 API fallback | %s → %.1f (하드코딩값)", base, fallback)
        return fallback

    # ─────────────────────────────────────────────
    # 종목 정보 / 스크리닝
    # ─────────────────────────────────────────────

    def get_domestic_stock_list(self, market_div: str = "J") -> list[dict]:
        """
        국내주식 종목 목록 조회.
        KIS는 종목 마스터를 파일 다운로드(FTP/HTTP) 방식으로 제공합니다.
        이 메서드는 KIS Open API의 '국내주식 기본조회' 를 이용해
        단건 조회 없이 상장 종목 목록을 구성합니다.

        방식:
          1) KIS 종목조회 API (CTPF1002R) — 상장 종목 리스트 페이지네이션
          2) 실패 시 다운로드 URL fallback (업무 시간 외 제공되는 CSV 파일)

        market_div: J=KOSPI, Q=KOSDAQ
        반환 키: pdno(종목코드), prdt_name(종목명), lstg_stqt(상장주수) 등
        """
        # 1차 시도: CTPF1002R 상장 종목 목록 API
        try:
            items = self._paginate(
                "GET",
                "/uapi/domestic-stock/v1/quotations/inquire-index-stockinfo",
                tr_id="CTPF1002R",
                params={
                    "FID_COND_MRKT_DIV_CODE": market_div,
                    "FID_COND_SCR_DIV_CODE": "20171",
                    "FID_INPUT_ISCD": "0000",         # 전체
                    "FID_DIV_CLS_CODE": "0",
                    "FID_BLNG_CLS_CODE": "0",
                    "FID_TRGT_CLS_CODE": "111111111",
                    "FID_TRGT_EXLS_CLS_CODE": "000000",
                    "FID_INPUT_PRICE_1": "",
                    "FID_INPUT_PRICE_2": "",
                    "FID_VOL_CNT": "",
                    "FID_INPUT_DATE_1": "",
                },
                output_key="output",
            )
            if items:
                logger.info("KRX 종목 목록 API 조회 완료 | market=%s | count=%d", market_div, len(items))
                return items
        except Exception as e:
            logger.warning("KRX 종목 목록 API 실패 | %s — CSV fallback 시도", e)

        # 2차 fallback: KRX 정규 거래 시간 외에 제공되는 종목 마스터 CSV 다운로드
        return self._download_krx_master(market_div)

    def _download_krx_master(self, market_div: str = "J") -> list[dict]:
        """
        KRX 상장 종목 마스터 CSV 다운로드 (정기 업데이트 파일).
        market_div: J=KOSPI(0001), Q=KOSDAQ(1001)
        """
        import io
        import csv

        _MARKET_CODE = {"J": "0001", "Q": "1001"}
        mkt = _MARKET_CODE.get(market_div, "0001")
        url = (
            "https://data.krx.co.kr/comm/fileDn/GenerateOTP/generate.cmd"
        )
        otp_params = {
            "locale": "ko_KR",
            "mktId": mkt,
            "trdDd": "",
            "money": "1",
            "csvxls_isNo": "false",
            "name": "fileDown",
            "url": "dbms/MDC/STAT/standard/MDCSTAT01501",
        }
        try:
            sess = self._session if hasattr(self, "_session") else __import__("requests").Session()
            otp_resp = sess.post(url, data=otp_params, timeout=10)
            otp = otp_resp.text.strip()
            if not otp:
                raise ValueError("OTP 발급 실패")

            csv_resp = sess.post(
                "https://data.krx.co.kr/comm/fileDn/download_csv/download.cmd",
                data={"code": otp},
                timeout=30,
            )
            csv_resp.encoding = "euc-kr"
            reader = csv.DictReader(io.StringIO(csv_resp.text))
            items = []
            for row in reader:
                code = str(row.get("단축코드", row.get("종목코드", "")) or "").strip().zfill(6)
                name = str(row.get("한글종목명", row.get("종목명", "")) or "").strip()
                if not code:
                    continue
                items.append({"pdno": code, "prdt_name": name, "market_div": market_div})
            logger.info("KRX 마스터 CSV 다운로드 완료 | market=%s | count=%d", market_div, len(items))
            return items
        except Exception as e:
            logger.error("KRX 마스터 CSV 다운로드 실패: %s", e)
            return []

    def get_domestic_ticker(self, symbol: str) -> Quote:
        """현재가 조회 편의 메서드 — get_domestic_current_price의 별칭."""
        return self.get_domestic_current_price(symbol)

    def get_domestic_tickers(self, symbols: list[str]) -> dict[str, Quote]:
        """복수 종목 현재가 조회 — get_domestic_current_prices의 별칭."""
        return self.get_domestic_current_prices(symbols)
