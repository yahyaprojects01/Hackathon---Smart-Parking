from sqlalchemy import inspect, text

from core import db


def test_schema_has_all_tables():
    names = set(inspect(db.engine()).get_table_names())
    assert {"users", "cameras", "zones", "settings", "recognitions", "zone_visits", "deliveries"} <= names


def test_default_settings():
    with db.session() as s:
        st = db.get_settings(s)
    assert st["tariff_per_hour"] == 100
    assert st["free_minutes"] == 15
    assert st["time_scale"] == 1
    assert st["enter_confirm_sec"] == 10
    assert st["exit_confirm_sec"] == 20
    assert st["process_fps"] == 2
    assert st["timezone"] == "Asia/Almaty"
    assert st["telegram_enabled"] is False
    assert st["telegram_language"] == "ru"


def test_init_db_is_idempotent_and_keeps_changed_values():
    with db.session() as s:
        s.execute(text("UPDATE settings SET value='250' WHERE key='tariff_per_hour'"))
        s.commit()
    db.init_db()
    with db.session() as s:
        assert db.get_settings(s)["tariff_per_hour"] == 250


def test_wal_mode():
    with db.engine().connect() as c:
        assert c.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert c.execute(text("PRAGMA foreign_keys")).scalar() == 1


def _to_old_schema() -> None:
    """БД первой версии: таблица визитов parking_sessions, в deliveries — session_id, индексы ix_sessions_*;
    у зон нет kind и capacity обязательное, у камер нет address."""
    with db.engine().connect() as c:
        c.execute(text("PRAGMA foreign_keys=OFF"))
        c.execute(text(
            "CREATE TABLE zones_old (id INTEGER NOT NULL PRIMARY KEY, camera_id INTEGER NOT NULL REFERENCES cameras (id), "
            "name VARCHAR NOT NULL, polygon JSON NOT NULL, capacity INTEGER NOT NULL, enabled BOOLEAN NOT NULL, "
            "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"))
        c.execute(text("INSERT INTO zones_old SELECT id, camera_id, name, polygon, capacity, enabled, created_at, updated_at "
                       "FROM zones"))
        c.execute(text("DROP TABLE zones"))
        c.execute(text("ALTER TABLE zones_old RENAME TO zones"))
        c.execute(text("ALTER TABLE cameras DROP COLUMN address"))
        c.commit()
        c.execute(text("PRAGMA foreign_keys=ON"))
    with db.engine().begin() as c:
        c.execute(text("ALTER TABLE zone_visits RENAME TO parking_sessions"))
        c.execute(text("ALTER TABLE deliveries RENAME COLUMN visit_id TO session_id"))
        c.execute(text("DROP INDEX ix_deliveries_visit_id"))
        c.execute(text("CREATE INDEX ix_deliveries_session_id ON deliveries (session_id)"))
        for old, new, columns in db._RENAMED_INDEXES:
            c.execute(text(f"DROP INDEX {new}"))
            c.execute(text(f"CREATE INDEX {old} ON parking_sessions ({columns})"))


def test_old_database_is_migrated_without_data_loss():
    from datetime import datetime

    from core.models import Camera, Delivery, Zone, ZoneVisit

    t = datetime(2026, 11, 28, 10, 0)
    with db.session() as s:
        cam = Camera(name="Cam", source_url="/data/demo.mp4")
        s.add(cam)
        s.flush()
        zone = Zone(camera_id=cam.id, name="A", polygon=[[0, 0], [1, 0], [1, 1]], capacity=3)
        s.add(zone)
        s.flush()
        for plate in ("777AAA02", "123BCD01"):
            v = ZoneVisit(zone_id=zone.id, camera_id=cam.id, plate=plate, plate_status="recognized",
                          status="closed", entry_at=t, exit_at=t, duration_sec=3600, amount=100)
            s.add(v)
            s.flush()
            s.add(Delivery(visit_id=v.id, channel="telegram", status="sent", attempts=1, created_at=t))
        s.commit()
    _to_old_schema()
    db.reset_engine()

    db.init_db()
    db.init_db()  # повторный запуск ничего не меняет

    insp = inspect(db.engine())
    assert "parking_sessions" not in insp.get_table_names()
    zone_columns = {c["name"]: c for c in insp.get_columns("zones")}
    assert zone_columns["kind"]["nullable"] is False and zone_columns["capacity"]["nullable"] is True
    assert "address" in {c["name"] for c in insp.get_columns("cameras")}
    assert [fk["referred_table"] for fk in insp.get_foreign_keys("zone_visits") if fk["constrained_columns"] == ["zone_id"]] == ["zones"]
    assert {c["name"] for c in insp.get_columns("deliveries")} >= {"visit_id"}
    assert "session_id" not in {c["name"] for c in insp.get_columns("deliveries")}
    assert [fk["referred_table"] for fk in insp.get_foreign_keys("deliveries")] == ["zone_visits"]
    assert {i["name"] for i in insp.get_indexes("deliveries")} >= {"ix_deliveries_visit_id"}
    visit_indexes = {i["name"]: i["column_names"] for i in insp.get_indexes("zone_visits")}
    for old, new, columns in db._RENAMED_INDEXES:
        assert old not in visit_indexes and visit_indexes[new] == columns.split(", ")
    with db.session() as s:
        visits = s.query(ZoneVisit).order_by(ZoneVisit.id).all()
        assert [(v.plate, v.amount) for v in visits] == [("777AAA02", 100), ("123BCD01", 100)]
        assert [d.visit_id for d in s.query(Delivery).order_by(Delivery.id)] == [v.id for v in visits]
        (z,) = s.query(Zone).all()
        assert (z.id, z.name, z.kind, z.capacity, z.polygon, z.enabled) == (zone.id, "A", "paid", 3, [[0, 0], [1, 0], [1, 1]], True)
        assert s.query(Camera).one().address == ""
        assert {v.zone_id for v in visits} == {z.id}
    with db.engine().connect() as c:
        assert c.execute(text("PRAGMA foreign_key_check")).fetchall() == []
        assert c.execute(text("PRAGMA foreign_keys")).scalar() == 1  # перенос вернул проверку ключей


def test_migrate_restores_connection_when_database_is_locked():
    """BEGIN не дождался блокировки (второй сервис переносит БД): подключение возвращается в пул
    с проверкой внешних ключей и прежним режимом транзакций."""
    import sqlite3

    import pytest

    from core.config import db_path

    raw = db.engine().raw_connection()
    con = raw.driver_connection
    con.execute("PRAGMA busy_timeout=0")  # не ждать 10 с
    level = con.isolation_level

    class OneConnection:  # _migrate получает именно это подключение
        def raw_connection(self):
            return raw

    holder = sqlite3.connect(db_path(), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            db._migrate(OneConnection())
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert con.isolation_level == level and not con.in_transaction
    con.execute("PRAGMA busy_timeout=10000")


def test_init_db_retries_when_migration_hits_locked_database(monkeypatch):
    import sqlite3

    calls = []
    real = db._migrate

    def flaky(eng):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        real(eng)

    monkeypatch.setattr(db, "_migrate", flaky)
    monkeypatch.setattr(db.time, "sleep", lambda _s: None)
    db.init_db()
    assert len(calls) == 2
