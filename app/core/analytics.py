"""Свободные места, события мониторинга, загруженность по часам и начисления по дням
(ARCHITECTURE 6.1 «Мониторинг», 6.5): стоянки — визиты платных зон. Все даты в БД — UTC без часового пояса."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import func, or_, select

from core.models import Zone, ZoneVisit, in_paid_zone
from core.timeutil import local_day_start_utc, to_local, zone

RECENT_EVENTS = 10
MAX_PERIOD_DAYS = 366
DEFAULT_PERIOD_DAYS = 7


@dataclass(frozen=True)
class ZoneFree:
    id: int
    name: str
    free: int
    capacity: int


@dataclass(frozen=True)
class Event:
    kind: str  # entry | exit
    at: datetime
    row: ZoneVisit


def free_places(s) -> list[ZoneFree]:
    """Включённые платные зоны: свободно = capacity − активные стоянки зоны, не меньше 0 (как N/M на живом кадре)."""
    active = dict(s.execute(
        select(ZoneVisit.zone_id, func.count())
        .where(ZoneVisit.status == "active")
        .group_by(ZoneVisit.zone_id)
    ).all())
    return [ZoneFree(z.id, z.name, max(0, z.capacity - active.get(z.id, 0)), z.capacity)
            for z in s.scalars(select(Zone).where(Zone.enabled.is_(True), Zone.kind == "paid").order_by(Zone.id))]


def active_visits(s) -> list[ZoneVisit]:
    """«Сейчас на парковке»: активные стоянки платных зон."""
    return list(s.scalars(select(ZoneVisit).where(ZoneVisit.status == "active", in_paid_zone())
                          .order_by(ZoneVisit.entry_at.desc(), ZoneVisit.id.desc())))


def recent_events(s, limit: int = RECENT_EVENTS) -> list[Event]:
    """Последние въезды и выезды по времени события, новые первыми."""
    entries = s.scalars(select(ZoneVisit)
                        .order_by(ZoneVisit.entry_at.desc(), ZoneVisit.id.desc()).limit(limit))
    exits = s.scalars(select(ZoneVisit).where(ZoneVisit.exit_at.is_not(None))
                      .order_by(ZoneVisit.exit_at.desc(), ZoneVisit.id.desc()).limit(limit))
    events = [Event("entry", r.entry_at, r) for r in entries] + [Event("exit", r.exit_at, r) for r in exits]
    # при равном времени выезд позже въезда той же стоянки
    events.sort(key=lambda e: (e.at, e.kind == "exit", e.row.id), reverse=True)
    return events[:limit]


def today_local(tz: str, now: datetime) -> date:
    return to_local(now, tz).date()


def hour_starts_utc(day: date, tz: str) -> list[datetime]:
    """Начала 24 часов дня `day` и начало следующего дня — в UTC без часового пояса."""
    tzinfo = zone(tz)
    out = [datetime.combine(day, time(h), tzinfo=tzinfo).astimezone(timezone.utc).replace(tzinfo=None)
           for h in range(24)]
    return out + [local_day_start_utc(day + timedelta(days=1), tz)]


def max_overlap(intervals: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> int:
    """Максимум одновременно открытых полуинтервалов [a, b) внутри [start, end)."""
    events = []
    for a, b in intervals:
        a, b = max(a, start), min(b, end)
        if a < b:
            events += [(a, 1), (b, -1)]
    events.sort(key=lambda e: (e[0], e[1]))  # на одном моменте сначала выезд, потом въезд
    best = cur = 0
    for _, d in events:
        cur += d
        best = max(best, cur)
    return best


def hourly_occupancy(intervals: list[tuple[datetime, datetime]], bounds: list[datetime],
                     now: datetime) -> list[int | None]:
    """По часу между соседними границами: максимум машин; час, который ещё не начался, — None."""
    return [None if a > now else max_overlap(intervals, a, b) for a, b in zip(bounds, bounds[1:])]


def occupancy_for_day(s, day: date, tz: str, now: datetime) -> list[int | None]:
    bounds = hour_starts_utc(day, tz)
    rows = s.execute(select(ZoneVisit.entry_at, ZoneVisit.exit_at).where(
        in_paid_zone(),
        ZoneVisit.entry_at < bounds[-1],
        or_(ZoneVisit.exit_at.is_(None), ZoneVisit.exit_at > bounds[0]),
    )).all()
    return hourly_occupancy([(a, b or now) for a, b in rows], bounds, now)


def normalize_period(date_from: date | None, date_to: date | None, today: date) -> tuple[date, date]:
    """Период начислений: по умолчанию 7 дней по сегодня; «с» позже «по» — местами; не длиннее 366 дней."""
    if date_to is None:
        date_to = today if date_from is None or date_from <= today else date_from
    if date_from is None:
        date_from = date_to - timedelta(days=DEFAULT_PERIOD_DAYS - 1)
    if date_from > date_to:
        date_from, date_to = date_to, date_from
    if (date_to - date_from).days >= MAX_PERIOD_DAYS:
        date_from = date_to - timedelta(days=MAX_PERIOD_DAYS - 1)
    return date_from, date_to


@dataclass(frozen=True)
class Revenue:
    days: list[date]
    amounts: list[int]
    counts: list[int]
    total_amount: int
    total_count: int
    free_count: int


def revenue_by_day(s, date_from: date, date_to: date, tz: str) -> Revenue:
    """Завершённые стоянки по дню выезда в часовом поясе настроек, обе даты включительно."""
    start = local_day_start_utc(date_from, tz)
    end = local_day_start_utc(date_to + timedelta(days=1), tz)
    days = [date_from + timedelta(days=i) for i in range((date_to - date_from).days + 1)]
    amounts = dict.fromkeys(days, 0)
    counts = dict.fromkeys(days, 0)
    free = 0
    rows = s.execute(select(ZoneVisit.exit_at, ZoneVisit.amount).where(
        ZoneVisit.status == "closed", in_paid_zone(), ZoneVisit.exit_at >= start, ZoneVisit.exit_at < end,
    )).all()
    for exit_at, amount in rows:
        d = to_local(exit_at, tz).date()
        if d not in amounts:
            continue
        amounts[d] += amount or 0
        counts[d] += 1
        free += 1 if not amount else 0
    return Revenue(days, [amounts[d] for d in days], [counts[d] for d in days],
                   sum(amounts.values()), sum(counts.values()), free)
