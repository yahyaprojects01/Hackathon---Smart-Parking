"""Тип зоны и адрес камеры (этап 16; ARCHITECTURE 4, 6.1, 6.2, 6.5, 6.6): платная парковка и запрет остановки."""

import io
import json
from datetime import timedelta

import numpy as np
import pytest
from openpyxl import load_workbook

from conftest import login
from core import analytics, db
from core.models import Camera, Delivery, Zone, ZoneVisit
from test_closing import set_settings
from test_journal import HX, T0, add_visit, rows_html
from test_visits import BOX, at, rows, run
from test_zones import SQUARE, _camera, _create, _zones
from worker.live_frame import ZONE_COLORS, draw_zones
from worker.main import ZoneConfig, load_zones
from worker.visits import ZoneMachine


def _zone(cid: int, kind: str, name: str = "Z", capacity: int | None = 3) -> int:
    with db.session() as s:
        z = Zone(camera_id=cid, name=name, kind=kind, polygon=[[0.3, 0.3], [0.7, 0.3], [0.7, 0.9], [0.3, 0.9]],
                 capacity=capacity if kind == "paid" else None)
        s.add(z)
        s.commit()
        return z.id


@pytest.fixture
def both():
    """Камера с платной зоной и зоной запрета: (камера, платная, запрет)."""
    cid = _camera("Улица")
    with db.session() as s:
        s.get(Camera, cid).address = "ул. Абая, 10"
        s.commit()
    return cid, _zone(cid, "paid", "Парковка"), _zone(cid, "no_stopping", "Жёлтая линия")


# --- редактор зон ---

def test_create_no_stopping_zone_without_capacity(client):
    cid = _camera()
    login(client)
    # число мест у зоны запрета не проверяется и не сохраняется
    r = client.post("/admin/zones", data={"camera_id": str(cid), "name": "Жёлтая линия", "kind": "no_stopping",
                                          "capacity": "0", "polygon": json.dumps(SQUARE)}, follow_redirects=False)
    assert r.status_code == 303
    (z,) = _zones()
    assert (z.kind, z.capacity, z.name) == ("no_stopping", None, "Жёлтая линия")
    page = client.get(r.headers["location"]).text
    assert '<option value="no_stopping" selected>Запрет остановки</option>' in page
    assert 'id="zone-capacity-field" hidden' in page
    assert "bi-sign-no-parking" in page  # отметка типа в списке зон


def test_new_zone_is_paid_by_default_and_needs_capacity(client):
    cid = _camera()
    login(client)
    page = client.get(f"/admin/zones?camera={cid}&zone=new").text
    assert '<option value="paid" selected>Платная парковка</option>' in page
    assert 'id="zone-capacity-field" hidden' not in page
    assert _create(client, cid, capacity="").status_code == 400  # без поля kind — платная, места обязательны
    r = client.post("/admin/zones", data={"camera_id": str(cid), "name": "X", "kind": "bogus", "capacity": "4",
                                          "polygon": json.dumps(SQUARE)}, follow_redirects=False)
    assert r.status_code == 303 and (_zones()[0].kind, _zones()[0].capacity) == ("paid", 4)


def test_change_kind_both_ways(client):
    cid = _camera()
    login(client)
    _create(client, cid, capacity="5")
    zid = _zones()[0].id
    data = {"name": "A", "kind": "no_stopping", "capacity": "5", "polygon": json.dumps(SQUARE)}
    assert client.post(f"/admin/zones/{zid}", data=data, follow_redirects=False).status_code == 303
    assert (_zones()[0].kind, _zones()[0].capacity) == ("no_stopping", None)
    r = client.post(f"/admin/zones/{zid}", data={**data, "kind": "paid", "capacity": ""})
    assert r.status_code == 400 and "Введите число от 1 до 1000" in r.text
    assert '<option value="paid" selected>' in r.text  # выбранный тип не теряется
    assert client.post(f"/admin/zones/{zid}", data={**data, "kind": "paid", "capacity": "7"},
                       follow_redirects=False).status_code == 303
    assert (_zones()[0].kind, _zones()[0].capacity) == ("paid", 7)


def test_other_zones_carry_kind_for_editor_colours(client, both):
    cid, paid, _ = both
    login(client)
    page = client.get(f"/admin/zones?camera={cid}&zone={paid}").text
    assert "&#34;kind&#34;: &#34;no_stopping&#34;" in page


# --- worker ---

def test_load_zones_free_places_only_for_paid(both):
    cid, paid, stop = both
    with db.session() as s:
        s.add(ZoneVisit(zone_id=stop, camera_id=cid, status="active", entry_at=T0))
        s.add(ZoneVisit(zone_id=paid, camera_id=cid, status="active", entry_at=T0))
        s.commit()
    with db.session() as s:
        zones = {z.id: z for z in load_zones(s)[cid]}
    assert (zones[paid].kind, zones[paid].capacity, zones[paid].free) == ("paid", 3, 2)
    assert (zones[stop].kind, zones[stop].capacity, zones[stop].free) == ("no_stopping", None, None)


def test_live_frame_colour_by_kind():
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    left = ((0.05, 0.1), (0.45, 0.1), (0.45, 0.9), (0.05, 0.9))
    right = ((0.55, 0.1), (0.95, 0.1), (0.95, 0.9), (0.55, 0.9))
    draw_zones(image, [ZoneConfig(1, 1, left, 3, 1), ZoneConfig(2, 1, right, None, None, "no_stopping")])
    paid_px, stop_px = image[60, 50], image[60, 150]
    assert paid_px[1] > paid_px[2] and stop_px[2] > stop_px[1]  # BGR: зелёная и красная
    assert ZONE_COLORS["no_stopping"][2] == max(ZONE_COLORS["no_stopping"])
    # счётчик N/M — только у платной зоны: над красным контуром подписи нет
    assert image[0:8, 10:90].any() and not image[0:8, 115:190].any()


def test_no_stopping_visit_closes_without_payment_and_delivery(both):
    cid, _, stop = both
    set_settings(telegram_enabled=True, time_scale=60)
    m = ZoneMachine(cid, stop)
    run(m, 0, 1200, {1: BOX})
    run(m, 1200, 1221, outside={1})
    (r,) = rows()
    assert r.status == "closed" and r.exit_at == at(1199.5)
    assert r.duration_sec == 1199  # реальная длительность, без ускорения времени
    assert (r.paid_sec, r.amount, r.tariff_per_hour, r.free_minutes, r.time_scale) == (None,) * 5
    with db.session() as s:
        assert s.query(Delivery).count() == 0


def test_paid_visit_still_charged_and_queued(both):
    cid, paid, _ = both
    set_settings(telegram_enabled=True)
    m = ZoneMachine(cid, paid)
    run(m, 0, 1200, {1: BOX})
    run(m, 1200, 1221, outside={1})
    (r,) = rows()
    assert (r.duration_sec, r.paid_sec, r.amount) == (1199, 299, 100)
    with db.session() as s:
        assert s.query(Delivery).count() == 1


# --- журнал, карточка, кабинет, аналитика, мониторинг ---

def test_journal_shows_no_stopping_visit_without_amount(client, both):
    cid, paid, stop = both
    v_paid = add_visit((cid, paid), plate="111AAA02")
    v_stop = add_visit((cid, stop), entry=T0 + timedelta(hours=2), plate="222BBB02")
    with db.session() as s:
        r = s.get(ZoneVisit, v_stop)
        r.paid_sec = r.amount = r.tariff_per_hour = r.free_minutes = r.time_scale = None
        s.commit()
    add_visit((cid, stop), entry=T0 + timedelta(hours=3), plate="333CCC02", status="active")
    login(client)
    body = rows_html(client.get("/journal").text)
    first, second, third = body.split("</tr>")[:3]
    assert "333 CCC 02" in first and "В зоне" in first and "Запрет остановки" in first
    assert "222 BBB 02" in second and "Не отправлялось" not in second and "/resend" not in second
    assert "111 AAA 02" in third and "Не отправлялось" in third and "Запрет остановки" not in third
    assert client.post(f"/sessions/{v_stop}/resend").status_code == 409
    assert client.post(f"/sessions/{v_paid}/resend", follow_redirects=False).status_code == 303
    # выгрузка — только стоянки платных зон (ARCHITECTURE 6.4)
    ws = load_workbook(io.BytesIO(client.get("/journal/export.xlsx").content)).active
    plates = {c.value for c in ws["B"] if c.value}
    assert "111 AAA 02" in plates and "222 BBB 02" not in plates


def test_card_of_no_stopping_visit(client, both, make_user):
    cid, paid, stop = both
    vid = add_visit((cid, stop), plate="222BBB02")
    with db.session() as s:
        r = s.get(ZoneVisit, vid)
        r.paid_sec = r.amount = r.tariff_per_hour = r.free_minutes = r.time_scale = None
        s.commit()
    login(client)
    page = client.get(f"/sessions/{vid}").text
    assert f"Визит № {vid} в зону запрета остановки" in page
    assert "Запрет остановки" in page and "ул. Абая, 10" in page and "1 ч 15 мин 00 с" in page
    assert "Расчёт оплаты" not in page and "История отправки" not in page
    paid_page = client.get(f"/sessions/{add_visit((cid, paid))}").text
    assert "Расчёт оплаты" in paid_page and "Платная парковка" in paid_page

    make_user("rcp", "rcp-pass-1", "recipient")
    client.get("/logout")
    login(client, "rcp", "rcp-pass-1")
    assert client.get(f"/sessions/{vid}").status_code == 403
    assert client.get(f"/frames/frames/{T0:%Y/%m/%d}/s{vid:06d}_entry.jpg").status_code == 403


def test_cabinet_and_analytics_only_paid(client, both):
    cid, paid, stop = both
    add_visit((cid, paid), plate="111AAA02")
    vid = add_visit((cid, stop), plate="222BBB02")
    with db.session() as s:
        s.get(ZoneVisit, vid).amount = None
        s.add(ZoneVisit(zone_id=stop, camera_id=cid, status="active", entry_at=T0))
        s.commit()
    login(client)
    cabinet = client.get("/cabinet").text
    assert "111 AAA 02" in cabinet and "222 BBB 02" not in cabinet and "Стоянок: 1" in cabinet
    with db.session() as s:
        assert [z.id for z in analytics.free_places(s)] == [paid]
        assert all(v.zone_id == paid for v in analytics.active_visits(s))
        rev = analytics.revenue_by_day(s, T0.date(), T0.date(), "Asia/Almaty")
        assert rev.total_count == 1
        occ = analytics.occupancy_for_day(s, T0.date(), "Asia/Almaty", T0 + timedelta(days=1))
        assert max(o for o in occ if o is not None) == 1
    summary = client.get("/monitoring/summary", headers=HX).text
    assert "Свободно: 3 из 3" in summary and "Жёлтая линия" in summary  # зона запрета — в событиях


def test_only_no_stopping_zones_message(client):
    cid = _camera()
    _zone(cid, "no_stopping")
    login(client)
    assert "Платные зоны не заданы" in client.get("/monitoring/summary", headers=HX).text


# --- камеры ---

def test_camera_address_saved_and_shown(client):
    login(client)
    r = client.post("/admin/cameras", data={"name": "Улица", "address": "  ул. Абая, 10 ", "source": "/data/videos/a.avi",
                                            "enabled": "1"}, follow_redirects=False)
    assert r.status_code == 303
    with db.session() as s:
        cam = s.query(Camera).one()
    assert cam.address == "ул. Абая, 10"
    assert "ул. Абая, 10" in client.get("/admin/cameras").text
    edit = client.get(f"/admin/cameras/{cam.id}").text
    assert 'name="address" maxlength="200" value="ул. Абая, 10"' in edit
    client.post(f"/admin/cameras/{cam.id}", data={"name": "Улица", "address": "x" * 300, "enabled": "1"})
    with db.session() as s:
        assert s.get(Camera, cam.id).address == "x" * 200
