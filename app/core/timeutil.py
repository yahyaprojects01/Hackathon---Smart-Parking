"""Показ времени: в БД — UTC без часового пояса, на экране — часовой пояс из настроек."""

from datetime import datetime, timezone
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
