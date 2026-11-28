"""Отправка в Telegram (ARCHITECTURE 5): текст записи, альбом, повторы, «Отправить повторно», история в карточке."""

import email
import json
import logging
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest

from core import db
from core.config import MaskRtspFilter, data_dir
from core.models import Delivery, ParkingSession, Setting
from conftest import login
from test_journal import HX, T0, add_delivery, add_session, place  # noqa: F401 (фикстура)
from web import telegram_sender as tg

TOKEN = "123456:TESTtoken_abcdefghijklmnopqrstuvwxyz"
NOW = T0 + timedelta(hours=2)


def set_settings(**values) -> None:
    with db.session() as s:
        for key, value in values.items():
            s.merge(Setting(key=key, value=str(value)))
        s.commit()


@pytest.fixture
def enabled():
    set_settings(telegram_enabled="true", telegram_bot_token=TOKEN, telegram_chat_id="42", telegram_language="ru")


class FakeTelegram:
    """Bot API в памяти: запоминает запросы, отвечает ok или ошибкой."""

    def __init__(self, status=200, body=None, on_request=None):
        self.requests: list[httpx.Request] = []
        self.status, self.body, self.on_request = status, body or {"ok": True, "result": []}, on_request

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.on_request:
            self.on_request(request)
        return httpx.Response(self.status, json=self.body)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def fields(request: httpx.Request) -> dict:
    """Поля запроса: multipart (альбом, фото) или форма (текст)."""
    ctype = request.headers["content-type"]
    if ctype.startswith("application/x-www-form-urlencoded"):
        return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    msg = email.message_from_bytes(f"Content-Type: {ctype}\r\n\r\n".encode() + request.content)
    out = {}
    for part in msg.walk():
        name = part.get_param("name", header="content-disposition")
        if name:
            payload = part.get_payload(decode=True)
            out[name] = payload if part.get_filename() else payload.decode()
    return out


def write_frames(session_id: int, which=("entry", "exit")) -> None:
    with db.session() as s:
        row = s.get(ParkingSession, session_id)
    for kind in which:
        path = data_dir() / getattr(row, f"{kind}_frame_path")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8" + kind.encode())


def delivery(session_id: int) -> Delivery:
    with db.session() as s:
        return s.query(Delivery).filter_by(session_id=session_id).one()


def queue(session_id: int, at=NOW, status="pending", attempts=0) -> None:
    with db.session() as s:
        s.add(Delivery(session_id=session_id, channel="telegram", status=status, attempts=attempts,
                       next_attempt_at=at, created_at=at))
        s.commit()


def row(session_id: int) -> ParkingSession:
    with db.session() as s:
        return s.get(ParkingSession, session_id)


# --- текст записи (п. 4.2 ТЗ: 8 элементов вместе с кадрами) ---

def test_record_text_all_elements(place):
    sid = add_session(place, real_sec=4715)  # 1 ч 18 мин 35 с, платно 1 ч 03 мин 35 с → 2 ч × 100
    assert tg.record_text(row(sid), "Зона А", "ru", "Asia/Almaty") == (
        "🅿️ Стоянка завершена\nНомер: 191 AVO 02\nЗона: Зона А\nВъезд: 05.12.2026 14:00:00\n"
        "Выезд: 05.12.2026 15:18:35\nДлительность: 1 ч 18 мин 35 с\nПлатное время: 1 ч 03 мин 35 с\nК оплате: 200 ₸")


def test_record_text_demo_line_kazakh_and_unrecognized(place):
    sid = add_session(place, real_sec=80, scale=60, plate=None, plate_status="unrecognized")
    text = tg.record_text(row(sid), "Зона А", "kk", "Asia/Almaty")
    assert text.startswith("🅿️ Тұрақ аяқталды\nНөмір: танылмады\nАймақ: Зона А\nКіру: 05.12.2026 14:00:00")
    assert "Ұзақтығы: 1 сағ 20 мин 00 с" in text and "Ақылы уақыт: 1 сағ 05 мин 00 с" in text and "Төлеуге: 200 ₸" in text
    assert text.endswith("⚠️ Демо-режим: жеделдетілген уақыт ×60")


def test_record_text_unrecognized_russian_has_no_repeated_word(place):
    sid = add_session(place, real_sec=80, scale=60, plate=None, plate_status="unrecognized")
    text = tg.record_text(row(sid), "Зона А", "ru", "Asia/Almaty")
    assert "\nНомер: не распознан\nЗона: Зона А\n" in text and text.count("Номер") == 1


# --- отправка ---

def test_album_sent_and_marked(place, enabled):
    sid = add_session(place)
    write_frames(sid)
    queue(sid)
    fake = FakeTelegram()
    assert tg.run_once(fake.client(), clock=lambda: NOW) == 1
    (req,) = fake.requests
    assert str(req.url) == f"https://api.telegram.org/bot{TOKEN}/sendMediaGroup"
    f = fields(req)
    media = json.loads(f["media"])
    assert f["chat_id"] == "42" and [m["media"] for m in media] == ["attach://entry", "attach://exit"]
    assert media[0]["caption"].startswith("🅿️ Стоянка завершена\nНомер: 191 AVO 02")
    assert "caption" not in media[1]  # подпись одна — иначе Telegram не покажет её под альбомом
    assert (f["entry"], f["exit"]) == (b"\xff\xd8entry", b"\xff\xd8exit")
    d = delivery(sid)
    assert (d.status, d.attempts, d.sent_at, d.next_attempt_at) == ("sent", 0, NOW, None)
    assert tg.run_once(fake.client(), clock=lambda: NOW) == 0  # отправленная запись не уходит ещё раз


def test_message_language_from_setting(place, enabled):
    set_settings(telegram_language="kk")
    sid = add_session(place)
    write_frames(sid)
    queue(sid)
    fake = FakeTelegram()
    tg.run_once(fake.client(), clock=lambda: NOW)
    media = json.loads(fields(fake.requests[0])["media"])
    assert media[0]["caption"].startswith("🅿️ Тұрақ аяқталды") and "caption" not in media[1]


def test_missing_frame_files(place, enabled):
    one, none = add_session(place), add_session(place, entry=T0 + timedelta(minutes=1))
    write_frames(one, which=("entry",))
    queue(one)
    queue(none)
    fake = FakeTelegram()
    assert tg.run_once(fake.client(), clock=lambda: NOW) == 2
    photo, text = fake.requests
    assert str(photo.url).endswith("/sendPhoto") and fields(photo)["caption"].startswith("🅿️ Стоянка завершена")
    assert fields(photo)["photo"] == b"\xff\xd8entry"
    assert str(text.url).endswith("/sendMessage") and fields(text)["text"].startswith("🅿️ Стоянка завершена")
    assert delivery(one).status == delivery(none).status == "sent"


def test_not_due_and_disabled_not_sent(place, enabled):
    sid = add_session(place)
    queue(sid, at=NOW + timedelta(seconds=1))
    fake = FakeTelegram()
    assert tg.run_once(fake.client(), clock=lambda: NOW) == 0
    set_settings(telegram_enabled="false")
    assert tg.run_once(fake.client(), clock=lambda: NOW + timedelta(hours=1)) == 0
    assert not fake.requests and delivery(sid).status == "pending"
    set_settings(telegram_enabled="true")  # после включения запись уходит сама
    assert tg.run_once(fake.client(), clock=lambda: NOW + timedelta(hours=1)) == 1
    assert delivery(sid).status == "sent"


def test_retries_failed_after_five_then_every_five_minutes(place, enabled):
    sid = add_session(place)
    queue(sid)
    bad = FakeTelegram(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
    clock = NOW
    for attempt in range(1, 8):
        assert tg.run_once(bad.client(), clock=lambda: clock) == 1
        d = delivery(sid)
        expected = ("pending", timedelta(seconds=30)) if attempt < 5 else ("failed", timedelta(minutes=5))
        assert (d.status, d.attempts, d.last_error) == (expected[0], attempt, "Unauthorized"), attempt
        assert d.next_attempt_at == clock + expected[1], attempt
        assert tg.run_once(bad.client(), clock=lambda: clock + expected[1] - timedelta(seconds=1)) == 0
        clock = d.next_attempt_at
    # токен исправили — запись уходит сама при следующей попытке, без кнопки
    set_settings(telegram_bot_token="999:FIXEDtoken")
    good = FakeTelegram()
    assert tg.run_once(good.client(), clock=lambda: clock) == 1
    assert str(good.requests[0].url).startswith("https://api.telegram.org/bot999:FIXEDtoken/")
    d = delivery(sid)
    assert (d.status, d.attempts, d.sent_at, d.next_attempt_at) == ("sent", 7, clock, None)


def test_network_error_text_has_no_token(place, enabled):
    sid = add_session(place)
    queue(sid)

    def boom(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    tg.run_once(httpx.Client(transport=httpx.MockTransport(boom)), clock=lambda: NOW)
    d = delivery(sid)
    assert d.attempts == 1 and d.last_error.startswith("ConnectError: cannot reach https://api.telegram.org/bot***/")
    assert TOKEN not in d.last_error and "TESTtoken" not in d.last_error


def test_long_error_cut_to_300(place, enabled):
    sid = add_session(place)
    queue(sid)
    tg.run_once(FakeTelegram(400, {"ok": False, "description": "x" * 1000}).client(), clock=lambda: NOW)
    assert len(delivery(sid).last_error) == 300


def test_enabled_without_token_is_a_failed_attempt(place):
    set_settings(telegram_enabled="true", telegram_chat_id="42")
    sid = add_session(place)
    queue(sid)
    fake = FakeTelegram()
    tg.run_once(fake.client(), clock=lambda: NOW)
    assert not fake.requests and delivery(sid).last_error == "bot token or chat ID is not set"


def test_requeue_during_attempt_keeps_queue(place, enabled):
    """Нажали «Отправить повторно», пока шла попытка: результат попытки не затирает очередь (ARCHITECTURE 5)."""
    sid = add_session(place)
    queue(sid, attempts=3)

    def requeue(_request):
        with db.session() as s:
            d = s.query(Delivery).filter_by(session_id=sid).one()
            d.status, d.attempts, d.next_attempt_at = "pending", 0, NOW + timedelta(seconds=1)
            s.commit()

    tg.run_once(FakeTelegram(500, {"ok": False, "description": "Internal"}, on_request=requeue).client(),
                clock=lambda: NOW)
    d = delivery(sid)
    assert (d.status, d.attempts, d.next_attempt_at) == ("pending", 0, NOW + timedelta(seconds=1))


def test_token_masks():
    assert tg.mask_token(TOKEN) == "••••••••wxyz" and tg.mask_token("") == "" and tg.mask_token("short") == "••••••••"
    rec = logging.LogRecord("httpx", logging.WARNING, "", 0, "POST https://api.telegram.org/bot%s/sendMessage", (TOKEN,), None)
    MaskRtspFilter().filter(rec)
    assert rec.getMessage() == "POST https://api.telegram.org/bot***/sendMessage"


# --- «Отправить повторно» и история отправки ---

def test_card_delivery_history(client, place):
    pending = add_session(place)
    with db.session() as s:
        s.add(Delivery(session_id=pending, channel="telegram", status="failed", attempts=6,
                       last_error="Unauthorized", next_attempt_at=T0 + timedelta(hours=3), created_at=T0))
        s.commit()
    sent = add_session(place)
    with db.session() as s:
        s.add(Delivery(session_id=sent, channel="telegram", status="sent", attempts=0, last_error="Unauthorized",
                       sent_at=T0 + timedelta(hours=2), created_at=T0))
        s.commit()
    none = add_session(place)
    active = add_session(place, status="active")
    login(client)
    html = client.get(f"/sessions/{pending}").text.split("История отправки", 1)[1]
    for text in ("Ошибка отправки", "Попыток: 6", "Последняя ошибка: Unauthorized", "Следующая попытка: 05.12.2026 17:00:00"):
        assert text in html, text
    html = client.get(f"/sessions/{sent}").text.split("История отправки", 1)[1]
    assert "Отправлено" in html and "Отправлено: 05.12.2026 16:00:00" in html and "Последняя ошибка" not in html
    assert "Не отправлялось" in client.get(f"/sessions/{none}").text.split("История отправки", 1)[1]
    assert "История отправки" not in client.get(f"/sessions/{active}").text


def test_resend_from_card_any_status(client, place):
    sid = add_session(place)
    add_delivery(sid, "sent")
    login(client)
    assert 'action="/sessions/%d/resend"' % sid in client.get(f"/sessions/{sid}").text
    r = client.post(f"/sessions/{sid}/resend", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/sessions/{sid}?queued=1"
    d = delivery(sid)
    assert (d.status, d.attempts) == ("pending", 0) and d.next_attempt_at is not None
    assert "Запись поставлена в очередь на отправку" in client.get(r.headers["location"]).text


def test_resend_from_journal_htmx(client, place, enabled):
    sid = add_session(place)
    add_delivery(sid, "failed")
    active = add_session(place, status="active", entry=T0 + timedelta(hours=1))
    login(client)
    html = client.get("/journal").text
    assert f'hx-post="/sessions/{sid}/resend"' in html and f'hx-post="/sessions/{active}/resend"' not in html
    r = client.post(f"/sessions/{sid}/resend", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    assert "Ожидает отправки" in r.text and "Запись поставлена в очередь на отправку" in r.text
    assert f'hx-post="/sessions/{sid}/resend"' in r.text  # кнопка остаётся в ячейке
    write_frames(sid)
    fake = FakeTelegram()
    assert tg.run_once(fake.client()) == 1 and delivery(sid).status == "sent"  # уходит на ближайшем обходе


def test_resend_creates_record_when_none(client, place):
    sid = add_session(place)
    login(client)
    client.post(f"/sessions/{sid}/resend")
    d = delivery(sid)
    assert (d.channel, d.status, d.attempts) == ("telegram", "pending", 0)


def test_resend_rules(client, place, make_user):
    sid, active = add_session(place), add_session(place, status="active")
    login(client)
    assert client.post(f"/sessions/{active}/resend").status_code == 409
    assert client.post("/sessions/999/resend").status_code == 404
    make_user("rcp1", "pass-rcp-1", "recipient")
    login(client, "rcp1", "pass-rcp-1")
    assert client.post(f"/sessions/{sid}/resend").status_code == 403
    assert "Отправить повторно" not in client.get(f"/sessions/{sid}").text
    with db.session() as s:
        assert s.query(Delivery).count() == 0
