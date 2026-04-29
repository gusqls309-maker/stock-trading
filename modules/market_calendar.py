"""장 운영 시간 체크 — 국내(KRX) / 해외(NYSE/NASD/AMEX)."""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# 서머타임(DST) 판별
# ─────────────────────────────────────────────

def _us_dst_active(dt_utc: datetime) -> bool:
    """
    미국 서머타임(DST) 활성 여부.
    DST: 3월 두 번째 일요일 ~ 11월 첫 번째 일요일 (ET 기준)
    """
    year = dt_utc.year

    # 3월 두 번째 일요일 (UTC 06:00 = ET 02:00)
    march1 = datetime(year, 3, 1, tzinfo=timezone.utc)
    days_to_sun = (6 - march1.weekday()) % 7
    dst_start = march1 + timedelta(days=days_to_sun + 7, hours=6)

    # 11월 첫 번째 일요일 (UTC 06:00 = EST 02:00, DST 종료 시)
    nov1 = datetime(year, 11, 1, tzinfo=timezone.utc)
    days_to_sun = (6 - nov1.weekday()) % 7
    dst_end = nov1 + timedelta(days=days_to_sun, hours=6)

    return dst_start <= dt_utc < dst_end


def _et_offset_hours(dt_utc: datetime) -> int:
    """UTC → ET 오프셋 (서머타임 적용). EDT=-4, EST=-5."""
    return -4 if _us_dst_active(dt_utc) else -5


def utc_to_et(dt_utc: datetime) -> datetime:
    offset = timedelta(hours=_et_offset_hours(dt_utc))
    return (dt_utc + offset).replace(tzinfo=None)


def utc_to_kst(dt_utc: datetime) -> datetime:
    return (dt_utc + timedelta(hours=9)).replace(tzinfo=None)


# ─────────────────────────────────────────────
# 국내 장시간
# ─────────────────────────────────────────────

_DOMESTIC_REGULAR_START = time(9, 0)
_DOMESTIC_REGULAR_END = time(15, 30)

# 알려진 국내 휴장일 (예시) — 실제로는 KIS API 또는 외부 파일 사용 권장
# TODO: KIS /uapi/domestic-stock/v1/quotations/chk-holiday API 활용
_KRX_HOLIDAYS_2025: set[str] = {
    "20250101", "20250127", "20250128", "20250129",  # 설날
    "20250301",  # 삼일절
    "20250505",  # 어린이날
    "20250506",  # 대체공휴일
    "20250606",  # 현충일
    "20250815",  # 광복절
    "20251003",  # 개천절
    "20251009",  # 한글날
    "20251225",  # 성탄절
}

_KRX_HOLIDAYS_2026: set[str] = {
    "20260101",  # 신정
    "20260128", "20260129", "20260130",  # 설날 (추정)
    "20260301",  # 삼일절
    "20260505",  # 어린이날
    "20260606",  # 현충일
    "20260815",  # 광복절
    "20261001", "20261002", "20261005",  # 추석 연휴 (추정)
    "20261003",  # 개천절
    "20261009",  # 한글날
    "20261225",  # 성탄절
    # ⚠️ KRX 공식 발표 후 반드시 업데이트 필요
}

# 연도별 휴장일 통합 맵 — 새 연도 추가 시 여기에만 추가
_KRX_HOLIDAYS_BY_YEAR: dict[int, set[str]] = {
    2025: _KRX_HOLIDAYS_2025,
    2026: _KRX_HOLIDAYS_2026,
}


def _get_krx_holidays(year: int) -> set[str]:
    """연도별 KRX 휴장일 반환. 데이터 없으면 빈 set + 경고."""
    holidays = _KRX_HOLIDAYS_BY_YEAR.get(year)
    if holidays is None:
        import logging
        logging.getLogger(__name__).warning(
            "KRX 휴장일 데이터 없음 | year=%d — market_calendar.py에 추가 필요", year
        )
        return set()
    return holidays


def is_domestic_market_open(
    dt_utc: Optional[datetime] = None,
    buffer_minutes: int = 0,
) -> bool:
    """
    국내 정규장 운영 중인지 확인.
    buffer_minutes: 마감 N분 전에도 False 반환 (신규 진입 차단용)
    """
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    kst = utc_to_kst(dt_utc)

    # 주말 체크
    if kst.weekday() >= 5:  # 토=5, 일=6
        return False

    # 휴장일 체크
    date_str = kst.strftime("%Y%m%d")
    if date_str in _get_krx_holidays(kst.year):
        return False

    now_time = kst.time()
    end_time = _DOMESTIC_REGULAR_END
    if buffer_minutes > 0:
        end_dt = datetime.combine(kst.date(), end_time) - timedelta(minutes=buffer_minutes)
        end_time = end_dt.time()

    return _DOMESTIC_REGULAR_START <= now_time < end_time


def domestic_minutes_to_open(dt_utc: Optional[datetime] = None) -> int:
    """국내 장 시작까지 남은 분 (장 열려있으면 0)."""
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    if is_domestic_market_open(dt_utc):
        return 0
    kst = utc_to_kst(dt_utc)
    # 당일 09:00 KST
    open_dt = datetime.combine(kst.date(), _DOMESTIC_REGULAR_START)
    diff = (open_dt - kst).total_seconds() / 60
    if diff < 0:
        # 이미 장 마감 → 다음 영업일 09:00까지
        next_day = kst.date() + timedelta(days=1)
        while next_day.weekday() >= 5 or next_day.strftime("%Y%m%d") in _get_krx_holidays(next_day.year):
            next_day += timedelta(days=1)
        open_dt = datetime.combine(next_day, _DOMESTIC_REGULAR_START)
        diff = (open_dt - kst).total_seconds() / 60
    return max(0, int(diff))


def domestic_minutes_since_open(dt_utc: Optional[datetime] = None) -> int:
    """장 시작 후 경과 분 (장 열리기 전이면 -1)."""
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    kst = utc_to_kst(dt_utc)
    if kst.weekday() >= 5:
        return -1
    open_dt = datetime.combine(kst.date(), _DOMESTIC_REGULAR_START)
    diff = (kst - open_dt).total_seconds() / 60
    return int(diff) if diff >= 0 else -1


def domestic_minutes_to_close(dt_utc: Optional[datetime] = None) -> int:
    """국내 장 마감까지 남은 분 (이미 마감 시 0)."""
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    kst = utc_to_kst(dt_utc)
    close_dt = datetime.combine(kst.date(), _DOMESTIC_REGULAR_END)
    diff = (close_dt - kst).total_seconds() / 60
    return max(0, int(diff))


# ─────────────────────────────────────────────
# 해외 장시간 (미국 ET 기준)
# ─────────────────────────────────────────────

_US_REGULAR_START = time(9, 30)
_US_REGULAR_END = time(16, 0)
_US_PREMARKET_START = time(4, 0)
_US_AFTERMARKET_END = time(20, 0)

# 미국 공휴일 — NYSE/NASD 기준 (연도별 관리)
# ⚠️ NYSE 공식 공지 후 반드시 업데이트 필요
_US_HOLIDAYS_2025: set[str] = {
    "20250101",  # New Year's Day
    "20250120",  # MLK Day
    "20250217",  # Presidents Day
    "20250418",  # Good Friday
    "20250526",  # Memorial Day
    "20250619",  # Juneteenth
    "20250704",  # Independence Day
    "20250901",  # Labor Day
    "20251127",  # Thanksgiving
    "20251225",  # Christmas
}

_US_HOLIDAYS_2026: set[str] = {
    "20260101",  # New Year's Day
    "20260119",  # MLK Day (1월 셋째 월요일)
    "20260216",  # Presidents Day (2월 셋째 월요일)
    "20260403",  # Good Friday (추정)
    "20260525",  # Memorial Day (5월 마지막 월요일)
    "20260619",  # Juneteenth
    "20260703",  # Independence Day (금요일 대체)
    "20260907",  # Labor Day (9월 첫째 월요일)
    "20261126",  # Thanksgiving (11월 넷째 목요일)
    "20261225",  # Christmas
    # ⚠️ NYSE 공식 발표 후 반드시 업데이트 필요
}

_US_HOLIDAYS_BY_YEAR: dict[int, set[str]] = {
    2025: _US_HOLIDAYS_2025,
    2026: _US_HOLIDAYS_2026,
}


def _get_us_holidays(year: int) -> set[str]:
    """연도별 NYSE 휴장일 반환."""
    holidays = _US_HOLIDAYS_BY_YEAR.get(year)
    if holidays is None:
        import logging
        logging.getLogger(__name__).warning(
            "NYSE 휴장일 데이터 없음 | year=%d — market_calendar.py에 추가 필요", year
        )
        return set()
    return holidays


def is_us_market_open(
    dt_utc: Optional[datetime] = None,
    buffer_minutes: int = 0,
    include_premarket: bool = False,
    include_aftermarket: bool = False,
) -> bool:
    """
    미국 정규장 운영 중인지 확인.
    include_premarket: 프리마켓(04:00~09:30 ET) 포함
    include_aftermarket: 애프터마켓(16:00~20:00 ET) 포함
    """
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    et = utc_to_et(dt_utc)

    if et.weekday() >= 5:
        return False

    date_str = et.strftime("%Y%m%d")
    if date_str in _get_us_holidays(et.year):
        return False

    now_t = et.time()
    end_t = _US_REGULAR_END
    if buffer_minutes > 0:
        end_dt = datetime.combine(et.date(), end_t) - timedelta(minutes=buffer_minutes)
        end_t = end_dt.time()

    if include_premarket and _US_PREMARKET_START <= now_t < _US_REGULAR_START:
        return True
    if _US_REGULAR_START <= now_t < end_t:
        return True
    if include_aftermarket and _US_REGULAR_END <= now_t < _US_AFTERMARKET_END:
        return True

    return False


def us_minutes_since_open(dt_utc: Optional[datetime] = None) -> int:
    """미국 장 시작 후 경과 분."""
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    et = utc_to_et(dt_utc)
    if et.weekday() >= 5:
        return -1
    open_dt = datetime.combine(et.date(), _US_REGULAR_START)
    diff = (et - open_dt).total_seconds() / 60
    return int(diff) if diff >= 0 else -1


def us_minutes_to_close(dt_utc: Optional[datetime] = None) -> int:
    """미국 장 마감까지 남은 분."""
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    et = utc_to_et(dt_utc)
    close_dt = datetime.combine(et.date(), _US_REGULAR_END)
    diff = (close_dt - et).total_seconds() / 60
    return max(0, int(diff))


# ─────────────────────────────────────────────
# 통합 판단
# ─────────────────────────────────────────────

class MarketCalendar:
    """장시간 판단 통합 인터페이스."""

    def __init__(self, cfg):
        self.cfg = cfg

    def can_new_entry_domestic(self, dt_utc: Optional[datetime] = None) -> tuple[bool, str]:
        """
        국내주식 신규 진입 가능 여부.
        Returns: (가능 여부, 불가 사유)
        """
        if not self.cfg.domestic_enabled:
            return False, "국내주식 비활성"
        if not is_domestic_market_open(dt_utc):
            return False, "국내 장 운영 시간 외"

        since_open = domestic_minutes_since_open(dt_utc)
        if 0 <= since_open < self.cfg.block_new_entry_first_min:
            return False, f"장 시작 후 {self.cfg.block_new_entry_first_min}분 미경과 ({since_open}분)"

        to_close = domestic_minutes_to_close(dt_utc)
        if to_close < self.cfg.no_new_entry_before_close_min:
            return False, f"장 마감 {self.cfg.no_new_entry_before_close_min}분 이내 ({to_close}분 남음)"

        return True, ""

    def can_new_entry_overseas(self, dt_utc: Optional[datetime] = None) -> tuple[bool, str]:
        """해외주식 신규 진입 가능 여부."""
        if not self.cfg.overseas_enabled:
            return False, "해외주식 비활성"
        if not is_us_market_open(
            dt_utc,
            include_premarket=self.cfg.overseas_use_premarket,
            include_aftermarket=self.cfg.overseas_use_aftermarket,
        ):
            return False, "미국 장 운영 시간 외"

        since_open = us_minutes_since_open(dt_utc)
        if 0 <= since_open < self.cfg.block_new_entry_first_min:
            return False, f"장 시작 후 {self.cfg.block_new_entry_first_min}분 미경과"

        to_close = us_minutes_to_close(dt_utc)
        if to_close < self.cfg.no_new_entry_before_close_min:
            return False, f"미국 장 마감 {self.cfg.no_new_entry_before_close_min}분 이내"

        return True, ""

    def should_cancel_open_orders_domestic(self, dt_utc: Optional[datetime] = None) -> bool:
        """국내 장 마감 N분 전 미체결 주문 취소 트리거."""
        if not self.cfg.cancel_open_orders_before_close:
            return False
        to_close = domestic_minutes_to_close(dt_utc)
        return 0 < to_close <= self.cfg.cancel_min_before_close

    def should_cancel_open_orders_overseas(self, dt_utc: Optional[datetime] = None) -> bool:
        """미국 장 마감 N분 전 미체결 주문 취소 트리거."""
        if not self.cfg.cancel_open_orders_before_close:
            return False
        to_close = us_minutes_to_close(dt_utc)
        return 0 < to_close <= self.cfg.cancel_min_before_close

    def is_domestic_open(self, dt_utc: Optional[datetime] = None) -> bool:
        return is_domestic_market_open(dt_utc)

    def is_overseas_open(self, dt_utc: Optional[datetime] = None) -> bool:
        return is_us_market_open(
            dt_utc,
            include_premarket=self.cfg.overseas_use_premarket,
            include_aftermarket=self.cfg.overseas_use_aftermarket,
        )
