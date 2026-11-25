from sqlalchemy import inspect, text

from core import db


def test_schema_has_all_tables():
    names = set(inspect(db.engine()).get_table_names())
    assert {"users", "cameras", "zones", "settings", "recognitions", "parking_sessions", "deliveries"} <= names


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
