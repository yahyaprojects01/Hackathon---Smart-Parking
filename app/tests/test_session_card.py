"""Карточка стоянки (ARCHITECTURE 6.1): кадры, расчёт, исправление номера оператором, доступ."""

from datetime import timedelta

from core import db
from core.config import data_dir
from core.models import Delivery, ParkingSession, User
from conftest import login
from test_journal import T0, add_delivery, add_session, place  # noqa: F401 (фикстура)


def row(session_id: int) -> ParkingSession:
    with db.session() as s:
        return s.get(ParkingSession, session_id)


def write_frames(session_id: int) -> None:
    r = row(session_id)
    for rel in (r.entry_frame_path, r.exit_frame_path):
        path = data_dir() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8jpeg")


def test_card_shows_frames_and_calculation(client, place):
    sid = add_session(place, real_sec=4560)  # 1 ч 16 мин → платно 1 ч 01 мин → 2 часа × 100 = 200 ₸
    write_frames(sid)
    login(client)
    html = client.get(f"/sessions/{sid}").text
    assert f"Стоянка № {sid}" in html and "Завершена" in html
    assert f'src="/frames/frames/2026/12/05/s{sid:06d}_entry.jpg"' in html
    assert f'src="/frames/frames/2026/12/05/s{sid:06d}_exit.jpg"' in html
    assert "Кадр въезда" in html and "Кадр выезда" in html
    assert client.get(f"/frames/frames/2026/12/05/s{sid:06d}_exit.jpg").status_code == 200
    assert "191 AVO 02" in html and "Зона А" in html and "Въезд" in html
    assert "05.12.2026 14:00:00" in html and "05.12.2026 15:16:00" in html
    calc = html.split("Расчёт оплаты", 1)[1]
    for label, value in (("Время на парковке", "1 ч 16 мин 00 с"), ("Бесплатное время", "15 мин 00 с"),
                         ("Платное время", "1 ч 01 мин 00 с"), ("Оплачиваемых часов (с округлением вверх)", "2"),
                         ("Тариф", "100 ₸/ч"), ("К оплате", "200 ₸")):
        assert f'<th scope="row">{label}</th><td class="text-end' in calc and f">{value}</td>" in calc, label
    assert "Учтено ускорение" not in html
    client.get("/lang/kk")
    html = client.get(f"/sessions/{sid}").text
    assert f"№ {sid} тұрақ" in html and "Төлемді есептеу" in html and "100 ₸/сағ" in html


def test_card_scale_line_from_session_snapshot(client, place):
    sid = add_session(place, real_sec=80, scale=60, tariff=200, free=0)
    login(client)
    html = client.get(f"/sessions/{sid}").text
    assert "Учтено ускорение времени ×60" in html
    assert ">1 ч 20 мин 00 с</td>" in html and ">0 мин</td>" in html and ">400 ₸</td>" in html


def test_active_card_has_no_exit_frame_and_no_calculation(client, place):
    sid = add_session(place, status="active")
    login(client)
    html = client.get(f"/sessions/{sid}").text
    assert "На парковке" in html and f"s{sid:06d}_entry.jpg" in html
    assert f"s{sid:06d}_exit.jpg" not in html  # кандидат кадра выезда не показывается
    assert "Время на парковке" not in html and "Нет данных" in html


def test_missing_session_is_404(client):
    login(client)
    r = client.get("/sessions/999")
    assert r.status_code == 404 and "Страница не найдена" in r.text


def test_bad_ids_in_address_are_404_page(client):
    """Не число и число вне диапазона SQLite — страница «не найдена», а не JSON 422 и не ошибка 500."""
    huge = "99999999999999999999"
    assert client.get("/sessions/abc", follow_redirects=False).status_code == 303  # без входа — на вход
    login(client)
    for url in ("/sessions/abc", "/sessions/0", f"/sessions/{huge}", f"/api/cameras/{huge}/live.jpg",
                f"/api/cameras/{huge}/snapshot", f"/monitoring/cameras/{huge}/status", f"/admin/cameras/{huge}",
                f"/admin/zones?camera={huge}", "/admin/zones?camera=abc"):
        r = client.get(url)
        assert r.status_code == 404 and "Страница не найдена" in r.text, url
    for url, data in ((f"/sessions/{huge}/plate", {"plate": "056AF11"}), (f"/admin/zones/{huge}/delete", {}),
                      ("/admin/zones", {"camera_id": huge, "name": "Z", "capacity": "1", "polygon": "[]"})):
        r = client.post(url, data=data)
        assert r.status_code == 404 and "Страница не найдена" in r.text, url


def test_operator_corrects_plate(client, place, make_user):
    sid = add_session(place, plate=None, plate_status="unrecognized")
    add_delivery(sid, "sent")
    op = make_user("op1", "pass-op-1", "operator")
    login(client, "op1", "pass-op-1")
    assert "Исправить номер" in client.get(f"/sessions/{sid}").text
    r = client.post(f"/sessions/{sid}/plate", data={"plate": " 191 avo-02 "}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/sessions/{sid}?saved=1"
    got = row(sid)
    assert (got.plate, got.plate_status, got.corrected_by) == ("191AVO02", "corrected", op.id)
    assert (got.amount, got.duration_sec, got.paid_sec) == (100, 4500, 3600)  # сумма не пересчитывается
    with db.session() as s:
        (d,) = s.query(Delivery).all()
        assert (d.status, d.attempts) == ("sent", 1)  # запись не переотправляется
    html = client.get(f"/sessions/{sid}?saved=1").text
    assert "Сохранено" in html and "191 AVO 02" in html and "Исправлен оператором" in html
    assert "Номер не распознан" not in html


def test_corrected_plate_cyrillic_and_foreign(client, place):
    sid = add_session(place)
    login(client)
    client.post(f"/sessions/{sid}/plate", data={"plate": "А 553 ВСЕ"})  # кириллица → латиница
    assert row(sid).plate == "A553BCE"
    client.post(f"/sessions/{sid}/plate", data={"plate": "WE 1234K"})  # иностранный номер тоже принимается
    assert row(sid).plate == "WE1234K"


def test_invalid_plate_not_saved(client, place):
    sid = add_session(place)
    login(client)
    for value, message in (("", "Заполните это поле"), (" - ", "Заполните это поле"),
                           ("191AVO02!", "Например, 191AVO02"), ("12345678901", "Например, 191AVO02"),
                           ("Ә191", "Например, 191AVO02")):
        r = client.post(f"/sessions/{sid}/plate", data={"plate": value})
        assert r.status_code == 400 and "is-invalid" in r.text and message in r.text, value
        assert (row(sid).plate, row(sid).plate_status) == ("191AVO02", "recognized"), value


def test_recipient_views_card_without_correction(client, place, make_user):
    sid = add_session(place)
    make_user("rcp1", "pass-rcp-1", "recipient")
    login(client, "rcp1", "pass-rcp-1")
    html = client.get(f"/sessions/{sid}").text
    assert "Расчёт оплаты" in html and "Исправить номер" not in html and 'action="/sessions/' not in html
    assert 'href="/cabinet"' in html and 'href="/journal"' not in html
    assert client.post(f"/sessions/{sid}/plate", data={"plate": "056AF11"}).status_code == 403
    assert row(sid).plate == "191AVO02"
    client.get("/logout")
    assert client.get(f"/sessions/{sid}", follow_redirects=False).status_code == 303


def test_admin_back_link_to_journal(client, place):
    sid = add_session(place, entry=T0 + timedelta(days=1))
    login(client)
    html = client.get(f"/sessions/{sid}").text
    assert 'class="btn btn-outline-secondary btn-sm" href="/journal"' in html


def test_admin_user_id_stored_on_correction(client, place):
    sid = add_session(place)
    login(client)
    client.post(f"/sessions/{sid}/plate", data={"plate": "056AF11"})
    with db.session() as s:
        admin = s.query(User).filter_by(username="admin").one()
    assert row(sid).corrected_by == admin.id
