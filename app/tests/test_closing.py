"""Закрытие стоянки: расчёт по настройкам из БД, снимок тарифа, запись deliveries (ARCHITECTURE 3.1, 4)."""

from datetime import timedelta

from sqlalchemy import select

from core import db
from core.models import Delivery, ParkingSession, Setting, Zone
from core.tariff import calculate
from worker.main import Pipeline
from test_sessions import BOX, at, machine, rows, run, zone_ids  # noqa: F401 (фикстуры)


def set_settings(**values) -> None:
    with db.session() as s:
        for key, value in values.items():
            s.get(Setting, key).value = str(value).lower() if isinstance(value, bool) else str(value)
        s.commit()


def deliveries() -> list[Delivery]:
    with db.session() as s:
        return list(s.scalars(select(Delivery).order_by(Delivery.id)))


def park(machine, start: float, stay: float, track: int = 1) -> ParkingSession:
    """Машина в зоне с start по start + stay, затем уехала на виду; стоянка закрывается."""
    run(machine, start, start + stay, {track: BOX})
    run(machine, start + stay, start + stay + 21, outside={track})
    return rows()[-1]


def test_closed_session_has_charge_from_formula(machine):
    r = park(machine, 0, 1200)  # 20 мин: въезд в 0 с, последний кадр в зоне — 1199,5 с
    assert r.status == "closed" and r.exit_at == at(1199.5)
    expected = calculate(r.entry_at, r.exit_at, 100, 15, 1)
    assert (r.duration_sec, r.paid_sec, r.amount) == (expected.duration_sec, expected.paid_sec, expected.amount)
    assert (r.duration_sec, r.paid_sec, r.amount) == (1199, 299, 100)
    assert (r.tariff_per_hour, r.free_minutes, r.time_scale) == (100, 15, 1)


def test_short_stay_is_free(machine):
    r = park(machine, 0, 600)  # 10 мин < 15 мин бесплатно
    assert (r.duration_sec, r.paid_sec, r.amount) == (599, 0, 0)


def test_new_tariff_applies_to_sessions_closed_after_save(machine):
    first = park(machine, 0, 1200)
    assert first.amount == 100
    run(machine, 1300, 1320, {2: BOX})  # вторая машина уже стоит, когда тариф меняют
    set_settings(tariff_per_hour=200, free_minutes=0)
    second = park(machine, 1320, 1200, track=2)
    assert (second.tariff_per_hour, second.free_minutes, second.amount) == (200, 0, 200)  # 1219 с платно → 1 ч
    old = rows()[0]
    assert (old.amount, old.tariff_per_hour, old.free_minutes) == (100, 100, 15)  # рассчитанная не меняется


def test_time_scale_snapshot(machine):
    set_settings(time_scale=60)
    r = park(machine, 0, 31)  # 30,5 с реального времени → 30 с × 60 = 30 мин учётных
    assert (r.duration_sec, r.paid_sec, r.amount, r.time_scale) == (1800, 900, 100, 60)
    set_settings(time_scale=1)
    assert rows()[0].time_scale == 60  # пометка ускорения остаётся у стоянки


def test_delivery_only_when_telegram_enabled(machine):
    park(machine, 0, 60)
    assert deliveries() == []
    set_settings(telegram_enabled=True)
    r = park(machine, 100, 60, track=2)
    (d,) = deliveries()
    assert (d.session_id, d.channel, d.status, d.attempts) == (r.id, "telegram", "pending", 0)
    assert d.next_attempt_at is not None and d.sent_at is None


def test_session_of_deleted_zone_is_charged(zone_ids):
    cid, zid = zone_ids
    set_settings(telegram_enabled=True)
    with db.session() as s:
        s.add(ParkingSession(zone_id=zid, camera_id=cid, status="active", entry_at=at(0), last_seen_at=at(3600)))
        s.get(Zone, zid).enabled = False
        s.commit()
    Pipeline(lambda frame: []).reload_zones()
    (r,) = rows()
    assert (r.status, r.duration_sec, r.paid_sec, r.amount, r.tariff_per_hour) == ("closed", 3600, 2700, 100, 100)
    assert [d.session_id for d in deliveries()] == [r.id]


def test_charge_uses_whole_seconds(machine):
    r = park(machine, 0, 900.5)  # въезд 0 с, выезд 900,0 с → ровно 15 мин бесплатно
    assert (r.exit_at - r.entry_at, r.duration_sec, r.amount) == (timedelta(seconds=900), 900, 0)
