# 업비트 → 한국투자증권 기능 매핑표

## 1. 기능 매핑표 (Upbit → KIS)

| 기능 카테고리 | 업비트 모듈 | KIS 모듈 | 주요 변경 사항 |
|---|---|---|---|
| **설정 관리** | `config.py` | `config.py` | 국내/해외 구분, ENV/ORDER_MODE 분리, 장시간 설정 추가 |
| **API 인증** | JWT (HS512) in client.py | `kis_auth.py` | OAuth2 토큰, HashKey, WebSocket Approval Key |
| **API 클라이언트** | `client.py` | `kis_client.py` | tr_id/custtype 헤더, rt_cd 응답 처리, 연속조회 |
| **시장 캘린더** | ❌ (24시간) | `market_calendar.py` | KRX/NYSE 장시간, 휴장일, 서머타임 |
| **종목 선정** | `market_selector.py` | `stock_selector.py` | 국내(KOSPI/KOSDAQ)/해외(NASD/NYSE) 분리 |
| **지표 계산** | `indicators.py` | `indicators.py` | 분봉/일봉 캔들 정규화, 호가단위 추가 |
| **전략** | `strategy.py` | `strategy.py` | 갭 필터, 장시간 필터, 세금 반영 손익 |
| **주문** | `orders.py` | `orders.py` | 국내/해외 tr_id 분리, 주문번호/원주문번호 관리 |
| **상태 저장** | `state_store.py` | `state_store.py` | market_type/exchange/currency 필드 추가 |
| **캐시** | `caches.py` | `caches.py` | 국내/해외 TTL 분리, 토큰 캐시 추가 |
| **화면 출력** | `display.py` | `display.py` | 국내/해외 구분 표시, 환율/세금 컬럼 추가 |
| **WFA 스케줄러** | `wfa_scheduler.py` | `wfa_scheduler.py` | market_type 파라미터 추가 |
| **백테스트** | `backtest.py` | `backtest_stock.py` | 세금/수수료/환율/갭 반영 |
| **메인 루프** | `upbit_auto_trade.py` | `main_stock_auto_trade.py` | 장시간 체크, 국내/해외 어댑터 패턴 |
| **리스크 관리** | strategy.py 내부 | `risk_manager.py` | 일일손실한도, 일일거래횟수, 달러손실한도 |
| **타입 정의** | ❌ | `types.py` | dataclass/TypedDict 공통 정의 |

---

## 2. 국내 / 해외 API 차이표

| 항목 | 국내주식 (KRX) | 해외주식 (NASD/NYSE/AMEX) |
|---|---|---|
| **도메인 (실전)** | https://openapi.koreainvestment.com:9443 | 동일 |
| **도메인 (모의)** | https://openapivts.koreainvestment.com:9443 | 동일 |
| **종목코드** | 6자리 숫자 (005930) | 영문+숫자 (AAPL) |
| **통화** | KRW | USD (거래소별 상이) |
| **현재가 tr_id** | FHKST01010100 | HHDFS00000300 |
| **호가 tr_id** | FHKST01010200 | HHDFS76200100 |
| **분봉 tr_id** | FHKST03010200 | HHDFS76950200 |
| **일봉 tr_id** | FHKST03010100 | HHDFS76240000 |
| **잔고조회 tr_id (실전)** | TTTC8434R | TTTS3012R (미국) |
| **잔고조회 tr_id (모의)** | VTTC8434R | VTTS3012R (미국) |
| **매수주문 tr_id (실전)** | TTTC0802U | TTTT1002U (미국 주간) |
| **매수주문 tr_id (모의)** | VTTC0802U | VTTT1002U (미국 주간) |
| **매도주문 tr_id (실전)** | TTTC0801U | TTTT1006U (미국 주간) |
| **매도주문 tr_id (모의)** | VTTC0801U | VTTT1006U (미국 주간) |
| **취소주문 tr_id (실전)** | TTTC0803U | TTTT1004U |
| **취소주문 tr_id (모의)** | VTTC0803U | VTTT1004U |
| **미체결조회 tr_id (실전)** | TTTC8036R | TTTS3018R |
| **미체결조회 tr_id (모의)** | VTTC8036R | VTTS3018R |
| **가격 단위** | 호가단위 테이블 적용 | USD 소수점 2자리 |
| **주문수량** | 정수 (주) | 정수 (주), 소수점 일부 지원 |
| **수수료** | 매수+매도 각 0.015%~0.25% | 매수+매도 각 0.25%~ |
| **세금** | 증권거래세 0.20% (KOSPI) / 0.20% (KOSDAQ) | SEC fee 등 (설정화) |
| **장시간** | 09:00~15:30 (KST) | 23:30~06:00 (KST, 서머타임 시 22:30~05:00) |
| **시간외** | 07:30~08:30 / 15:40~18:00 | 프리마켓 17:00~23:30 / 애프터 06:00~10:00 (KST) |
| **거래소코드** | ❌ 불필요 | NASD / NYSE / AMEX / SEHK 등 |
| **환율** | ❌ 불필요 | USD→KRW 환율 반영 |
| **연속조회** | tr_cont / CTX_AREA_FK100 | tr_cont / ctx_area_fk200 |
| **hashkey 필요** | POST 주문 시 필요 | POST 주문 시 필요 |

---

## 3. 주문 파라미터 차이표

| 파라미터 | 국내주식 | 해외주식 |
|---|---|---|
| PDNO | 종목코드 (005930) | 종목코드 (AAPL) |
| ORD_DVSN | 주문구분 (00=지정가, 01=시장가) | 주문구분 (00=지정가) |
| ORD_QTY | 주문수량 (정수) | 주문수량 (정수) |
| ORD_UNPR | 주문단가 (정수/원) | 주문단가 (소수점 2자리/USD) |
| OVRS_EXCG_CD | ❌ | 거래소코드 (NASD/NYSE/AMEX) |
| TR_CRCY_CD | ❌ | 통화코드 (USD) |
| CANO | 계좌번호 앞 8자리 | 동일 |
| ACNT_PRDT_CD | 계좌상품코드 2자리 | 동일 |

---

## 4. 포지션 스냅샷 필드 매핑

| 업비트 필드 | KIS 국내 필드 | KIS 해외 필드 |
|---|---|---|
| base_total | hldg_qty (보유수량) | ovrs_cblc_qty |
| base_balance | ord_psbl_qty (주문가능수량) | ord_psbl_qty |
| base_locked | hldg_qty - ord_psbl_qty | ovrs_cblc_qty - ord_psbl_qty |
| avg_buy_price | pchs_avg_pric (매입평균가격) | pchs_avg_pric |
| quote_balance | nass_amt (순자산금액/KRW) | frcr_evlu_amt2 (외화평가금액) |
| pnl_pct | evlu_pfls_rt (평가손익율) | evlu_pfls_rt |
| ❌ | ❌ | fr_cr (환율) |
| ❌ | ❌ | bass_exch_mket_nm (거래소명) |

---

## 5. tr_id 전체 참조표 (TODO: KIS 공식문서 재확인 필요)

> ⚠️ 아래 tr_id는 KIS Developers 공식 문서 및 GitHub 샘플 기준입니다.
> 실거래 전 반드시 최신 문서에서 확인하세요.

| 기능 | 실전 tr_id | 모의 tr_id | 비고 |
|---|---|---|---|
| 국내 현재가 | FHKST01010100 | 동일 | 공개API |
| 국내 호가 | FHKST01010200 | 동일 | 공개API |
| 국내 분봉 | FHKST03010200 | 동일 | 공개API |
| 국내 일봉 | FHKST03010100 | 동일 | 공개API |
| 국내 잔고 | TTTC8434R | VTTC8434R | |
| 국내 주문가능금액 | TTTC8908R | VTTC8908R | |
| 국내 지정가매수 | TTTC0802U | VTTC0802U | hashkey 필요 |
| 국내 지정가매도 | TTTC0801U | VTTC0801U | hashkey 필요 |
| 국내 취소/정정 | TTTC0803U | VTTC0803U | hashkey 필요 |
| 국내 미체결조회 | TTTC8036R | VTTC8036R | |
| 국내 일별체결 | TTTC8001R | VTTC8001R | |
| 해외 현재가(미국) | HHDFS00000300 | 동일 | 공개API |
| 해외 호가(미국) | HHDFS76200100 | 동일 | TODO: 확인 |
| 해외 분봉(미국) | HHDFS76950200 | 동일 | TODO: 확인 |
| 해외 일봉(미국) | HHDFS76240000 | 동일 | TODO: 확인 |
| 해외 잔고(미국) | TTTS3012R | VTTS3012R | |
| 해외 매수(미국주간) | TTTT1002U | VTTT1002U | |
| 해외 매도(미국주간) | TTTT1006U | VTTT1006U | |
| 해외 취소 | TTTT1004U | VTTT1004U | TODO: 확인 |
| 해외 미체결 | TTTS3018R | VTTS3018R | TODO: 확인 |
| 환율조회 | FHKIF03030100 | 동일 | TODO: 확인 |
| 토큰발급 | /oauth2/tokenP | 동일 | |
| HashKey | /uapi/hashkey | 동일 | |
| WebSocket Key | /oauth2/Approval | 동일 | |
