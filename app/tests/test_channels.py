"""Страница «Каналы отправки» (ARCHITECTURE 5, 6.1): маска токена, сохранение, тестовое сообщение, доступ."""

import logging

from core import db
from core.db import get_settings
from conftest import login
from test_telegram import TOKEN, FakeTelegram, fields, set_settings
from web import telegram_sender as tg


def settings() -> dict:
    with db.session() as s:
        return get_settings(s)


def save(client, **data):
    form = {"bot_token": "", "chat_id": "", "language": "ru"} | data
    return client.post("/admin/channels", data=form, follow_redirects=False)


def test_admin_only(client, make_user):
    assert client.get("/admin/channels", follow_redirects=False).status_code == 303
    make_user("op1", "pass-op-1", "operator")
    login(client, "op1", "pass-op-1")
    assert client.get("/admin/channels").status_code == 403
    assert save(client, enabled="1", bot_token=TOKEN, chat_id="42").status_code == 403
    assert client.post("/admin/channels/test").status_code == 403
    assert settings()["telegram_bot_token"] == ""


def test_save_and_token_shown_as_mask(client, caplog):
    login(client)
    caplog.set_level(logging.INFO)
    r = save(client, enabled="1", bot_token=f" {TOKEN} ", chat_id=" 42 ", language="kk")
    assert r.status_code == 303 and r.headers["location"] == "/admin/channels?saved=1"
    got = settings()
    assert (got["telegram_enabled"], got["telegram_bot_token"], got["telegram_chat_id"], got["telegram_language"]) == (
        True, TOKEN, "42", "kk")
    assert TOKEN not in caplog.text and "TESTtoken" not in caplog.text
    html = client.get("/admin/channels?saved=1").text
    assert "Сохранено" in html and 'placeholder="••••••••wxyz"' in html and TOKEN not in html
    assert 'value="42"' in html and '<option value="kk" selected>' in html and 'checked' in html


def test_empty_token_keeps_saved_one(client):
    set_settings(telegram_bot_token=TOKEN, telegram_chat_id="42")
    login(client)
    save(client, enabled="1", chat_id="777")
    assert (settings()["telegram_bot_token"], settings()["telegram_chat_id"]) == (TOKEN, "777")


def test_enable_requires_token_and_chat(client):
    login(client)
    r = save(client, enabled="1")
    assert r.status_code == 400 and r.text.count("is-invalid") == 2 and "Заполните это поле" in r.text
    assert settings()["telegram_enabled"] is False
    r = save(client, enabled="1", bot_token=TOKEN)
    assert r.status_code == 400 and 'id="ch-chat" name="chat_id"' in r.text
    assert settings()["telegram_bot_token"] == ""  # форма не сохраняется частично
    assert save(client, language="xx").status_code == 400
    assert save(client).status_code == 303 and settings()["telegram_enabled"] is False  # выключено — поля не нужны


def test_wrong_token_format_is_saved(client):
    """Неверный токен сохраняется: записи дойдут до «Ошибка отправки» (ARCHITECTURE 5)."""
    login(client)
    assert save(client, enabled="1", bot_token="wrong-token", chat_id="42").status_code == 303
    assert settings()["telegram_bot_token"] == "wrong-token"


def test_test_message(client, monkeypatch):
    fake = FakeTelegram()
    monkeypatch.setattr(tg, "make_client", fake.client)
    login(client)
    assert "disabled" in client.get("/admin/channels").text.split('action="/admin/channels/test"', 1)[1]
    r = client.post("/admin/channels/test")
    assert "Не удалось отправить: bot token or chat ID is not set" in r.text and not fake.requests
    set_settings(telegram_bot_token=TOKEN, telegram_chat_id="42", telegram_language="kk")  # отправка выключена
    r = client.post("/admin/channels/test")
    assert r.status_code == 200 and "Тестовое сообщение отправлено" in r.text
    assert r.url.path == "/admin/channels"  # после перехода: обновление страницы не отправляет ещё раз
    assert "Тестовое сообщение отправлено" not in client.get("/admin/channels").text
    (req,) = fake.requests
    assert str(req.url).endswith("/sendMessage")
    assert fields(req) == {"chat_id": "42", "text": "✅ Smart Parking: сынақ хабарлама. Арна жұмыс істеп тұр."}


def test_test_message_failure_shown(client, monkeypatch):
    fake = FakeTelegram(400, {"ok": False, "description": "Bad Request: chat not found"})
    monkeypatch.setattr(tg, "make_client", fake.client)
    set_settings(telegram_bot_token=TOKEN, telegram_chat_id="1")
    login(client)
    html = client.post("/admin/channels/test").text
    assert "Не удалось отправить: Bad Request: chat not found" in html and TOKEN not in html


def test_kazakh_page(client):
    login(client)
    client.get("/lang/kk")
    html = client.get("/admin/channels").text
    for text in ("Жіберу арналары", "Жазбаларды Telegram-ға жіберу", "Бот токені", "Чат ID", "Хабарлама тілі",
                 "Сынақ хабарлама жіберу"):
        assert text in html, text
