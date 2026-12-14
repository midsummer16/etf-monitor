"""Asia/Shanghai trading calendar, holiday handling, and payday helpers."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import yaml

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

try:  # Optional fallback package for uncovered future years
    import chinese_calendar as _cn_cal  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    _cn_cal = None


def now_shanghai() -> datetime:
    """Return current timezone-aware datetime in Asia/Shanghai."""
    return datetime.now(SHANGHAI_TZ)


def today_shanghai() -> date:
    """Return current date in Asia/Shanghai."""
    return now_shanghai().date()


def load_holidays(holidays_path: str | Path | None = None) -> set[date]:
    """Load non-trading statutory holiday dates from holidays.yaml."""
    if holidays_path is None:
        return set()
    path = Path(holidays_path)
    if not path.exists():
        return set()

    with path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    dates: set[date] = set()
    if isinstance(raw, dict):
        years_map = raw.get("years", {})
        if isinstance(years_map, dict):
            for entries in years_map.values():
                if isinstance(entries, list):
                    for d_str in entries:
                        dates.add(date.fromisoformat(str(d_str).strip()))
        flat_list = raw.get("holidays", [])
        if isinstance(flat_list, list):
            for d_str in flat_list:
                dates.add(date.fromisoformat(str(d_str).strip()))
    elif isinstance(raw, list):
        for d_str in raw:
            dates.add(date.fromisoformat(str(d_str).strip()))
    return dates


def is_trading_day(d: date, holidays: Optional[set[date]] = None) -> bool:
    """Return True if date d is an A-share trading day.

    Weekends (Saturday/Sunday) are ALWAYS closed, including statutory makeup workdays.
    """
    if d.weekday() >= 5:
        return False

    holiday_set = holidays or set()
    if d in holiday_set:
        return False

    # Only fall back to optional chinese_calendar for years absent from holidays.yaml
    covered_years = {h.year for h in holiday_set}
    if _cn_cal is not None and d.year not in covered_years:
        try:
            if _cn_cal.is_holiday(d):
                return False
        except (NotImplementedError, KeyError):
            pass

    return True


def is_last_trading_day_of_week(
    d: date, holidays: Optional[set[date]] = None
) -> bool:
    """Return True if date d is the final trading day in its Mon-Fri week."""
    if not is_trading_day(d, holidays):
        return False
    days_until_friday = 4 - d.weekday()
    for offset in range(1, days_until_friday + 1):
        if is_trading_day(d + timedelta(days=offset), holidays):
            return False
    return True


def get_effective_payday(
    year: int,
    month: int,
    payday_day: int,
    holidays: Optional[set[date]] = None,
) -> date:
    """Return effective payday in (year, month), deferring forward on non-trading days."""
    max_day = monthrange(year, month)[1]
    clamped_day = min(max(1, payday_day), max_day)
    candidate = date(year, month, clamped_day)
    while not is_trading_day(candidate, holidays):
        candidate += timedelta(days=1)
    return candidate


def check_payday_reminder(
    today: date,
    payday_day: int,
    holidays: Optional[set[date]] = None,
    last_notified_ym: Optional[str] = None,
) -> tuple[bool, Optional[str], Optional[date]]:
    """Determine if today should trigger the monthly payday reminder.

    Checks both the current month and previous month (in case a late-month payday
    deferred across a month boundary).
    Returns (should_remind, ym_key, scheduled_raw_date).
    """
    if not is_trading_day(today, holidays):
        return False, None, None

    months_to_check = [(today.year, today.month)]
    if today.month == 1:
        months_to_check.append((today.year - 1, 12))
    else:
        months_to_check.append((today.year, today.month - 1))

    for y, m in months_to_check:
        ym = f"{y:04d}-{m:02d}"
        if last_notified_ym == ym:
            continue
        effective = get_effective_payday(y, m, payday_day, holidays)
        if today == effective:
            max_day = monthrange(y, m)[1]
            raw_date = date(y, m, min(max(1, payday_day), max_day))
            return True, ym, raw_date

    return False, None, None
