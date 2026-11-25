"""Страница «Тариф и параметры» (ARCHITECTURE 4, 6.1)."""

from core import db
from core.db import get_settings
from conftest import login

VALID = {"tariff_per_hour": "200", "free_minutes": "30", "time_scale": "60", "enter_confirm_sec": "5",
         "exit_confirm_sec": "15", "process_fps": "3", "timezone": "Asia/Aqtobe"}


def settings() -> dict:
    with db.session() as s:
        return get_settings(s)


def test_page_shows_current_values(client):
    login(client)
    html = client.get("/admin/settings").text
    assert "Тариф за каждый начатый час, ₸" in html and 'name="tariff_per_hour"' in html and 'value="100"' in html
    assert '<option value="Asia/Almaty" selected>' in html
    assert "Уже рассчитанные суммы не меняются" in html
    client.get("/lang/kk")
    assert "Әр басталған сағат үшін тариф, ₸" in client.get("/admin/settings").text


def test_save_all_seven(client):
    login(client)
    r = client.post("/admin/settings", data=VALID, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/settings?saved=1"
    got = settings()
    assert {k: str(got[k]) for k in VALID} == VALID
    assert got["telegram_enabled"] is False  # настройки Telegram страница не трогает
    assert "Сохранено" in client.get("/admin/settings?saved=1").text


def test_out_of_range_saves_nothing(client):
    login(client)
    for key, bad in (("tariff_per_hour", "-1"), ("free_minutes", "1441"), ("time_scale", "0"),
                     ("enter_confirm_sec", "0"), ("exit_confirm_sec", "301"), ("process_fps", "5"),
                     ("tariff_per_hour", "abc"), ("free_minutes", "")):
        r = client.post("/admin/settings", data={**VALID, key: bad})
        assert r.status_code == 400 and "is-invalid" in r.text, (key, bad)
        assert "Введите число от" in r.text
        assert settings()["tariff_per_hour"] == 100, (key, bad)


def test_bad_timezone_saves_nothing(client):
    login(client)
    r = client.post("/admin/settings", data={**VALID, "timezone": "Mars/Base"})
    assert r.status_code == 400 and "Заполните это поле" in r.text
    assert settings()["timezone"] == "Asia/Almaty"


def test_demo_banner_follows_time_scale(client):
    login(client)
    assert "Демо-режим" not in client.get("/admin/settings").text
    client.post("/admin/settings", data=VALID)
    assert "Демо-режим: ускоренное время ×60" in client.get("/").text
    client.post("/admin/settings", data={**VALID, "time_scale": "1"})
    assert "Демо-режим" not in client.get("/").text


def test_only_admin(client, make_user):
    make_user("op1", "pass-op-1", "operator")
    login(client, "op1", "pass-op-1")
    assert client.get("/admin/settings").status_code == 403
    assert client.post("/admin/settings", data=VALID).status_code == 403
    assert settings()["tariff_per_hour"] == 100
