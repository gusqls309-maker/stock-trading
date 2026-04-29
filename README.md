# KIS 주식 자동매매 봇

한국투자증권(KIS) Open API 기반 국내/해외주식 자동매매 프로그램.

---

## 프로젝트 구조

```
stock_auto_trader/
  main_stock_auto_trade.py    ← 메인 루프
  backtest_stock.py           ← 백테스트 / Grid / WFA
  modules/
    __init__.py
    config.py                 ← 환경변수 설정
    kis_auth.py               ← OAuth 토큰 발급/갱신
    kis_client.py             ← REST API 래퍼
    market_calendar.py        ← 장 시간 체크 (국내/미국)
    stock_selector.py         ← 종목 선정 / 포지션 스냅샷
    indicators.py             ← SMA/EMA/RSI/ATR/OBI
    strategy.py               ← 진입 점수 / 매도 판단
    orders.py                 ← 주문 실행 / 사전체크
    state_store.py            ← bot_state.json 저장
    caches.py                 ← 계좌/캔들/시세 캐시
    display.py                ← 콘솔 출력 / CSV 저널
    risk_manager.py           ← 서킷브레이커 / 손실 차단
    wfa_scheduler.py          ← WFA 백그라운드 스케줄러
    types.py                  ← 공통 dataclass
  data/                       ← 캔들 CSV
  logs/                       ← 로그 / bot_state.json / CSV
  results/                    ← 백테스트 결과
  wfa_results/                ← WFA 결과
  .env.example
```

---

## 설치

```bash
pip install requests PyJWT python-dotenv
```

---

## 설정

```bash
cp .env.example .env
# .env 파일 편집 — KIS API 키, 계좌번호 입력
```

**최소 필수 설정:**

```env
KIS_APP_KEY=발급받은_앱키
KIS_APP_SECRET=발급받은_앱시크릿
KIS_ACCOUNT_NO=계좌번호_앞8자리
KIS_ACCOUNT_PRODUCT_CODE=01

ENV=paper          # 처음에는 반드시 paper
ORDER_MODE=signal  # 처음에는 반드시 signal
```

---

## 실행

### signal 모드 (주문 없이 신호 확인)
```bash
ENV=paper ORDER_MODE=signal python main_stock_auto_trade.py
```

### 모의투자 주문
```bash
ENV=paper ORDER_MODE=live python main_stock_auto_trade.py
```

### 실전 주문 (주의!)
```bash
ENV=live ORDER_MODE=live CONFIRM_LIVE=true python main_stock_auto_trade.py
```

---

## 백테스트

### 캔들 수집
```bash
# 국내
python backtest_stock.py fetch --market-type domestic --symbol 005930 --unit 5 --count 2000

# 해외
python backtest_stock.py fetch --market-type overseas --exchange NASD --symbol AAPL --unit 5 --count 2000
```

### 단일 백테스트
```bash
python backtest_stock.py run \
  --market-type domestic \
  --symbol 005930 \
  --candle data/domestic_005930_5m.csv \
  --htf-unit 60
```

### Grid Search
```bash
python backtest_stock.py grid \
  --market-type domestic \
  --symbol 005930 \
  --candle data/domestic_005930_5m.csv \
  --max-combos 200
```

### Walk-Forward Analysis
```bash
python backtest_stock.py wfa \
  --market-type domestic \
  --symbol 005930 \
  --candle data/domestic_005930_5m.csv \
  --windows 5 --is-ratio 0.7
```

---

## 주문 모드 설명

| ENV | ORDER_MODE | 동작 |
|-----|-----------|------|
| paper | signal | 시세 조회만, 주문 없음 |
| paper | test | 모의투자 서버 주문 |
| paper | live | 모의투자 서버 실주문 |
| live | signal | 실전 시세, 주문 없음 |
| live | live | ⚠️ 실전 주문 (CONFIRM_LIVE=true 필수) |

---

## 실거래 전 체크리스트

- [ ] KIS Developers 앱 등록 완료
- [ ] API 키 발급 완료 (조회/주문 권한)
- [ ] 모의투자 계좌 개설 완료
- [ ] `.env` 설정 완료
- [ ] `ENV=paper ORDER_MODE=signal` 로 1주일 이상 신호 검증
- [ ] `ENV=paper ORDER_MODE=live` 로 모의투자 주문 검증
- [ ] `CONFIRM_LIVE=true` 는 반드시 소액으로 시작

---

## ⚠️ 주요 TODO (KIS 공식 문서 확인 필요)

| 항목 | 상태 |
|------|------|
| 해외주식 호가 tr_id (`HHDFS76200100`) | 확인 필요 |
| 해외주식 분봉 tr_id (`HHDFS76950200`) | 확인 필요 |
| 해외주식 미체결 tr_id (`TTTS3018R`) | 확인 필요 |
| 해외주식 매수가능금액 API | 미구현 |
| 환율 API (`FHKIF03030100`) | 임시 하드코딩 |
| 국내 종목 마스터 파일 다운로드 | 미구현 (fallback 사용 중) |
| WebSocket 실시간 시세 | 미구현 |

> `kis_client.py`의 `_TR_ID` 테이블에서 `# TODO` 주석이 붙은 항목을 반드시 확인하세요.

---

## 안전 설계

- **주문 성공 후에만** `pending_exit_reason` / `partial_exited` 상태 저장
- **live 모드**: 반드시 `CONFIRM_LIVE=true` + 5초 확인 대기
- **서킷브레이커**: 연속 손절 시 신규 진입 전체 차단
- **종목별 손실 차단**: 같은 종목 연속 손실 시 해당 종목 차단
- **장 마감 전**: 미체결 주문 자동 취소 옵션
- **상태 파일**: atomic write + 손상 시 .bak 백업
