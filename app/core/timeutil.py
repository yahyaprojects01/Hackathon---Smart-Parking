"""Показ времени: в БД — UTC без часового пояса, на экране — часовой пояс из настроек."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "Asia/Almaty"
DATETIME_FORMAT = "%d.%m.%Y %H:%M:%S"  # 05.12.2026 14:02:10


def zone(tz_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def to_local(value: datetime, tz_name: str | None) -> datetime:
    return value.replace(tzinfo=timezone.utc).astimezone(zone(tz_name))


def fmt_datetime(value: datetime | None, tz_name: str | None) -> str:
    return to_local(value, tz_name).strftime(DATETIME_FORMAT) if value else ""


def local_day_start_utc(day: date, tz_name: str | None) -> datetime:
    """Начало суток `day` в часовом поясе настроек — в UTC без часового пояса, как в БД."""
    start = datetime.combine(day, time.min, tzinfo=zone(tz_name))
    return start.astimezone(timezone.utc).replace(tzinfo=None)


def entry_period_utc(date_from: date | None, date_to: date | None, tz_name: str | None):
    """Фильтр периода по дате въезда, обе даты включительно (ARCHITECTURE 6.1): [начало, конец) в UTC."""
    start = local_day_start_utc(date_from, tz_name) if date_from else None
    end = local_day_start_utc(date_to + timedelta(days=1), tz_name) if date_to else None
    return start, end


def fmt_duration(seconds: int | None, t) -> str:
    """Длительность по I18N, раздел 17: `1 ч 03 мин 05 с`, `16 мин 00 с`, `45 с`, `0 мин`. t — перевод."""
    if seconds is None:
        return ""
    seconds = max(0, int(seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    if h:
        return t("dur.hms", h=h, m=f"{m:02d}", s=f"{s:02d}")
    if m:
        return t("dur.ms", m=m, s=f"{s:02d}")
    if s:
        return t("dur.s", s=s)
    return t("dur.zero")
