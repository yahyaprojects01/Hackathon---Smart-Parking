"""Журнал стоянок (ARCHITECTURE 6.1): колонки, фильтры по номеру и периоду, HTMX, пагинация, доступ."""

from datetime import datetime, timedelta
from functools import partial

import pytest

from core import db
from core.i18n import translate
from core.models import Camera, Delivery, ParkingSession, Setting, Zone
from core.plates import normalize_input
from core.tariff import calculate_seconds
from core.timeutil import fmt_duration
from conftest import login

T0 = datetime(2026, 12, 5, 9, 0, 0)  # UTC; в Asia/Almaty — 05.12.2026 14:00:00
HX = {"HX-Request": "true"}


@pytest.fixture
def place():
    with db.session() as s:
        cam = Camera(name="Въезд", source_url="/data/videos/a.avi")
        s.add(cam)
        s.flush()
        z = Zone(camera_id=cam.id, name="Зона А", polygon=[[0, 0], [1, 0], [1, 1]], capacity=5)
        s.add(z)
        s.commit()
        return cam.id, z.id


def add_session(place, entry: datetime = T0, real_sec: int = 4500, plate: str | None = "191AVO02",
                plate_status: str = "recognized", status: str = "closed", tariff: int = 100, free: int = 15,
                scale: int = 1) -> int:
    """Стоянка как после закрытия worker: расчёт по формуле, снимок тарифа, пути кадров."""
    cid, zid = place
    with db.session() as s:
        row = ParkingSession(zone_id=zid, camera_id=cid, plate=plate, plate_status=plate_status,
                             status=status, entry_at=entry, last_seen_at=entry)
        s.add(row)
        s.flush()
        row.entry_frame_path = f"frames/{entry:%Y/%m/%d}/s{row.id:06d}_entry.jpg"
        row.exit_frame_path = f"frames/{entry:%Y/%m/%d}/s{row.id:06d}_exit.jpg"
        if status == "closed":
            charge = calculate_seconds(real_sec, tariff, free, scale)
            row.exit_at = entry + timedelta(seconds=real_sec)
            row.duration_sec, row.paid_sec, row.amount = charge.duration_sec, charge.paid_sec, charge.amount
            row.tariff_per_hour, row.free_minutes, row.time_scale = tariff, free, scale
        s.commit()
        return row.id


def add_delivery(session_id: int, status: str) -> None:
    with db.session() as s:
        s.add(Delivery(session_id=session_id, channel="telegram", status=status, attempts=1, next_attempt_at=T0))
        s.commit()


def rows_html(html: str) -> str:
    return html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]


# --- форматы ---

def test_duration_formats():
    ru = partial(fmt_duration, t=partial(translate, "ru"))
    assert [ru(v) for v in (0, 45, 960, 3785, 4500, None)] == [
        "0 мин", "45 с", "16 мин 00 с", "1 ч 03 мин 05 с", "1 ч 15 мин 00 с", ""]
    assert fmt_duration(3785, partial(translate, "kk")) == "1 сағ 03 мин 05 с"


def test_plate_input_normalized():
    assert normalize_input(" 191 avo-02 ") == "191AVO02"
    assert normalize_input("А 553 ВСЕ") == "A553BCE"  # кириллица, похожая на латиницу
    assert normalize_input(None) == "" and normalize_input("1.2_3") == "123"


# --- колонки ---

def test_journal_columns(client, place):
    closed = add_session(place)
    add_session(place, entry=T0 + timedelta(hours=2), status="active", plate="056AF11")
    login(client)
    html = client.get("/journal").text
    for head in ("Госномер", "Зона", "Въезд", "Выезд", "Длительность", "Платное время", "Сумма, ₸", "Статус", "Отправка"):
        assert f">{head}</th>" in html, head
    body = rows_html(html)
    assert f'href="/sessions/{closed}"' in body and "191 AVO 02" in body and "Зона А" in body
    assert "05.12.2026 14:00:00" in body and "05.12.2026 15:15:00" in body
    assert "1 ч 15 мин 00 с" in body and "1 ч 00 мин 00 с" in body and ">100<" in body
    assert "Завершена" in body and "Не отправлялось" in body
    assert "056 AF 11" in body and "На парковке" in body
    assert body.count("Не отправлялось") == 1  # у активной стоянки статус отправки пустой
    assert "Найдено записей: 2" in html


def test_newest_entry_first(client, place):
    add_session(place, plate="111AAA01")
    add_session(place, entry=T0 + timedelta(days=1), plate="222BBB02")
    login(client)
    body = rows_html(client.get("/journal").text)
    assert body.index("222 BBB 02") < body.index("111 AAA 01")


def test_plate_status_badges(client, place):
    add_session(place, plate=None, plate_status="unrecognized")
    add_session(place, plate="777KZZ02", plate_status="corrected")
    login(client)
    body = rows_html(client.get("/journal").text)
    assert "Номер не распознан" in body and "777 KZZ 02" in body and "Исправлен оператором" in body
    client.get("/lang/kk")
    body = rows_html(client.get("/journal").text)
    assert "Нөмір танылмады" in body and "Оператор түзеткен" in body


def test_delivery_statuses(client, place):
    for status in ("pending", "sent", "failed"):
        add_delivery(add_session(place), status)
    login(client)
    body = rows_html(client.get("/journal").text)
    assert "Ожидает отправки" in body and "Отправлено" in body and "Ошибка отправки" in body
    assert "Не отправлялось" not in body


def test_scale_badge_stays_after_setting_back_to_1(client, place):
    add_session(place, real_sec=80, scale=60)  # 80 с × 60 = 80 мин учётных
    add_session(place, real_sec=80, plate="056AF11")
    with db.session() as s:
        s.get(Setting, "time_scale").value = "1"
        s.commit()
    login(client)
    html = client.get("/journal").text
    assert "Демо-режим" not in html  # плашка — по текущей настройке
    body = rows_html(html)
    assert body.count(">×60<") == 1 and 'title="Учтено ускорение времени ×60"' in body
    assert "1 ч 20 мин 00 с" in body and "1 ч 05 мин 00 с" in body and ">200<" in body


# --- фильтры ---

def test_filter_by_part_of_plate(client, place):
    add_session(place, plate="191AVO02")
    add_session(place, plate="056AF11")
    add_session(place, plate=None, plate_status="unrecognized")
    login(client)
    for query in ("avo", "AVO 02", "АVО", "91a"):  # регистр, пробелы, кириллические А и О
        body = rows_html(client.get("/journal", params={"plate": query}).text)
        assert "191 AVO 02" in body and "056 AF 11" not in body and "Номер не распознан" not in body, query
    html = client.get("/journal", params={"plate": "%"}).text  # спецсимвол LIKE не находит всё подряд
    assert "Найдено записей: 0" in html and "Нет данных" in html


def test_filter_by_entry_period_in_local_timezone(client, place):
    late = add_session(place, entry=datetime(2026, 12, 5, 18, 59, 59), plate="111AAA01")  # 05.12 23:59:59
    next_day = add_session(place, entry=datetime(2026, 12, 5, 19, 0, 0), plate="222BBB02")  # 06.12 00:00:00
    login(client)
    body = rows_html(client.get("/journal", params={"from": "2026-12-05", "to": "2026-12-05"}).text)
    assert f"/sessions/{late}" in body and f"/sessions/{next_day}" not in body
    body = rows_html(client.get("/journal", params={"from": "2026-12-06"}).text)
    assert f"/sessions/{late}" not in body and f"/sessions/{next_day}" in body
    body = rows_html(client.get("/journal", params={"to": "2026-12-05"}).text)
    assert f"/sessions/{late}" in body and f"/sessions/{next_day}" not in body
    html = client.get("/journal", params={"from": "2026-13-01", "to": "abc"}).text  # не дата — не применяется
    assert "Найдено записей: 2" in html


def test_htmx_returns_fragment_with_filters(client, place):
    add_session(place)
    login(client)
    r = client.get("/journal", params={"plate": "avo", "from": "2026-12-01", "to": "2026-12-31"}, headers=HX)
    assert r.status_code == 200 and "<html" not in r.text and 'id="journal-results"' not in r.text
    assert "Найдено записей: 1" in r.text and "191 AVO 02" in r.text
    assert 'href="/journal/export.xlsx?plate=AVO&amp;from=2026-12-01&amp;to=2026-12-31"' in r.text
    assert "HX-Request" in r.headers["vary"]
    assert r.headers["hx-push-url"] == "/journal?plate=AVO&from=2026-12-01&to=2026-12-31"
    empty = client.get("/journal", params={"plate": "", "from": "", "to": ""}, headers=HX)
    assert empty.headers["hx-push-url"] == "/journal"  # пустые поля формы в адрес не попадают
    full = client.get("/journal", params={"plate": "avo"})
    assert "<html" in full.text and 'id="journal-results"' in full.text and 'value="AVO"' in full.text
    restore = client.get("/journal", params={"plate": "avo"}, headers={**HX, "HX-History-Restore-Request": "true"})
    assert "<html" in restore.text  # возврат по истории браузера — целая страница


def test_paginated_by_50_with_filters_in_links(client, place):
    for k in range(51):
        add_session(place, entry=T0 + timedelta(minutes=k))
    login(client)
    first = client.get("/journal", params={"plate": "avo"}).text
    assert rows_html(first).count('href="/sessions/') == 50 and "Страница 1 из 2" in first
    assert 'href="/journal?plate=AVO&amp;page=2"' in first and "Найдено записей: 51" in first
    second = client.get("/journal", params={"plate": "avo", "page": "2"}).text
    assert rows_html(second).count('href="/sessions/') == 1
    assert "Страница 2 из 2" in client.get("/journal?page=99").text
    assert "Страница 1 из 2" in client.get("/journal?page=abc").text


def test_journal_staff_only(client, place, make_user):
    assert client.get("/journal", follow_redirects=False).status_code == 303
    make_user("rcp1", "pass-rcp-1", "recipient")
    login(client, "rcp1", "pass-rcp-1")
    assert client.get("/journal").status_code == 403
    assert client.get("/journal", headers=HX).status_code == 403
    assert client.get("/journal/export.xlsx").status_code == 403
    make_user("op1", "pass-op-1", "operator")
    client.get("/logout")
    login(client, "op1", "pass-op-1")
    assert client.get("/journal").status_code == 200
    assert client.get("/journal/export.xlsx").status_code == 200
