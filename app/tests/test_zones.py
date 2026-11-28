"""Редактор зон (ARCHITECTURE 6.2): создание, изменение, мягкое удаление, роли; зоны в worker."""

import json
import threading
import time

import numpy as np
import pytest

from conftest import login
from core import db
from core.models import Camera, ZoneVisit, Zone, utcnow
from web.routes.zones import parse_capacity, parse_polygon
from worker.live_frame import ZONE_COLORS, draw_detections, draw_zones, zone_pixels
from worker.main import ZONES_RELOAD_SEC, Pipeline, ZoneConfig, load_zones

SQUARE = [[0.1, 0.1], [0.6, 0.1], [0.6, 0.6], [0.1, 0.6]]


def _camera(name="Демо", enabled=True) -> int:
    with db.session() as s:
        cam = Camera(name=name, source_url="/data/videos/none.avi", loop=True, enabled=enabled)
        s.add(cam)
        s.commit()
        return cam.id


def _zones(include_disabled=False):
    with db.session() as s:
        q = s.query(Zone).order_by(Zone.id)
        if not include_disabled:
            q = q.filter(Zone.enabled)
        return list(q)


def _create(client, camera_id, name="Зона A", capacity="5", polygon=SQUARE):
    data = {"camera_id": str(camera_id), "name": name, "capacity": capacity, "polygon": json.dumps(polygon)}
    return client.post("/admin/zones", data=data, follow_redirects=False)


# --- разбор формы ---

def test_parse_polygon_valid_and_clamped():
    assert parse_polygon(json.dumps(SQUARE)) == SQUARE
    assert parse_polygon("[[-0.2, 0.5], [1.7, 0.5], [0.123456, 2]]") == [[0.0, 0.5], [1.0, 0.5], [0.1235, 1.0]]


@pytest.mark.parametrize("raw", [
    "", "[]", "[[0,0],[1,1]]", "not json", "{}", "[[0,0],[1,1],[1]]", '[[0,0],[1,1],["a",1]]',
    "[[0,0],[1,1],[NaN,1]]", json.dumps([[0.5, 0.5]] * 101), "[[0,0],[1,1],null]",
])
def test_parse_polygon_rejects(raw):
    assert parse_polygon(raw) is None


def test_parse_capacity():
    assert parse_capacity("1") == 1 and parse_capacity(" 1000 ") == 1000
    for raw in ("0", "1001", "", "abc", "2.5", "-3"):
        assert parse_capacity(raw) is None


# --- страница и формы ---

def test_create_zone(client):
    cid = _camera()
    login(client)
    r = _create(client, cid)
    assert r.status_code == 303
    zones = _zones()
    assert len(zones) == 1
    z = zones[0]
    assert (z.camera_id, z.name, z.capacity, z.polygon, z.enabled) == (cid, "Зона A", 5, SQUARE, True)
    assert r.headers["location"] == f"/admin/zones?camera={cid}&zone={z.id}&saved=1"
    page = client.get(r.headers["location"])
    assert page.status_code == 200
    assert "Зона A" in page.text and "Сохранено" in page.text
    assert f'action="/admin/zones/{z.id}"' in page.text


def test_create_zone_needs_three_points(client):
    cid = _camera()
    login(client)
    r = _create(client, cid, polygon=SQUARE[:2])
    assert r.status_code == 400
    assert "Зона должна содержать минимум 3 точки" in r.text
    assert 'value="Зона A"' in r.text  # введённое название не теряется
    assert _zones() == []


def test_create_zone_validates_name_and_capacity(client):
    cid = _camera()
    login(client)
    r = _create(client, cid, name="  ", capacity="0")
    assert r.status_code == 400
    assert "Заполните это поле" in r.text and "Введите число от 1 до 1000" in r.text
    assert _zones() == []


def test_create_zone_unknown_camera(client):
    login(client)
    assert _create(client, 99).status_code == 404


def test_update_zone(client):
    cid = _camera()
    login(client)
    _create(client, cid)
    zid = _zones()[0].id
    moved = [[0.2, 0.2], [0.9, 0.2], [0.9, 0.9]]
    r = client.post(f"/admin/zones/{zid}", data={"name": "Зона B", "capacity": "8", "polygon": json.dumps(moved)},
                    follow_redirects=False)
    assert r.status_code == 303
    z = _zones()[0]
    assert (z.name, z.capacity, z.polygon) == ("Зона B", 8, moved)
    r = client.post(f"/admin/zones/{zid}", data={"name": "Зона B", "capacity": "8", "polygon": "[]"})
    assert r.status_code == 400
    assert _zones()[0].polygon == moved


def test_delete_zone_is_soft(client):
    cid = _camera()
    login(client)
    _create(client, cid)
    zid = _zones()[0].id
    r = client.post(f"/admin/zones/{zid}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/admin/zones?camera={cid}"
    assert _zones() == []
    assert _zones(include_disabled=True)[0].enabled is False  # запись осталась для старых визитов
    assert "Зона A" not in client.get(f"/admin/zones?camera={cid}").text
    # удалённую зону нельзя изменить и удалить повторно
    assert client.post(f"/admin/zones/{zid}", data={"name": "X", "capacity": "1",
                                                     "polygon": json.dumps(SQUARE)}).status_code == 404
    assert client.post(f"/admin/zones/{zid}/delete").status_code == 404


def test_page_selects_camera_and_zone(client):
    c1, c2 = _camera("Первая"), _camera("Вторая")
    login(client)
    _create(client, c1, name="Z-first")
    _create(client, c2, name="Z-second")
    page = client.get("/admin/zones").text
    assert "Z-first" in page and "Z-second" not in page
    page = client.get(f"/admin/zones?camera={c2}").text
    assert "Z-second" in page and "Z-first" not in page
    new = client.get(f"/admin/zones?camera={c2}&zone=new").text
    assert 'action="/admin/zones"' in new and f'name="camera_id" value="{c2}"' in new
    assert f'data-snapshot="/api/cameras/{c2}/snapshot"' in new
    assert "Нет кадра с камеры" in new  # подсказка zone.no_frame на странице (показывает скрипт)


def test_page_without_cameras(client):
    login(client)
    r = client.get("/admin/zones")
    assert r.status_code == 200 and "Нет данных" in r.text
    assert "zone_editor.js" not in r.text


def test_zone_data_is_escaped(client):
    cid = _camera()
    login(client)
    _create(client, cid, name='<script>alert("x")</script>')
    _create(client, cid, name="Вторая")
    first = _zones()[0].id
    page = client.get(f"/admin/zones?camera={cid}&zone={first}").text
    assert '<script>alert("x")</script>' not in page
    # JSON в атрибуте: кавычки экранированы, атрибут не обрывается
    assert 'data-others="[{&#34;kind&#34;: &#34;paid&#34;, &#34;polygon&#34;: [[0.1, 0.1]' in page


def test_zones_admin_only(client, make_user):
    cid = _camera()
    make_user("op", "op-pass-1", "operator")
    login(client, "op", "op-pass-1")
    assert client.get("/admin/zones").status_code == 403
    assert _create(client, cid).status_code == 403
    assert _zones() == []


def test_zones_require_login(client):
    r = client.get("/admin/zones", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_editor_script_served(client):
    r = client.get("/static/zone_editor.js")
    assert r.status_code == 200 and "contextmenu" in r.text and "dblclick" in r.text


def test_own_static_files_linked_with_content_fingerprint(client):
    import hashlib
    import re

    from core.config import APP_DIR

    login(client)
    cid = _camera()
    html = client.get(f"/admin/zones?camera_id={cid}").text
    for path in ("css/app.css", "zone_editor.js"):
        digest = hashlib.sha256((APP_DIR / "static" / path).read_bytes()).hexdigest()[:10]
        assert f"/static/{path}?v={digest}" in html
        assert client.get(f"/static/{path}?v={digest}").status_code == 200
    assert not re.search(r'/static/(css/app\.css|zone_editor\.js)"', html)


# --- worker ---

def _db_zone(cid, capacity=4, enabled=True, polygon=SQUARE) -> int:
    with db.session() as s:
        z = Zone(camera_id=cid, name="Z", polygon=polygon, capacity=capacity, enabled=enabled)
        s.add(z)
        s.commit()
        return z.id


def test_load_zones_counts_free_places():
    cid = _camera()
    zid = _db_zone(cid, capacity=4)
    _db_zone(cid, enabled=False)
    with db.session() as s:
        for status in ("active", "active", "closed"):
            s.add(ZoneVisit(zone_id=zid, camera_id=cid, status=status, entry_at=utcnow()))
        s.commit()
    with db.session() as s:
        zones = load_zones(s)
    assert list(zones) == [cid]
    (z,) = zones[cid]
    assert (z.id, z.capacity, z.free) == (zid, 4, 2)
    assert z.polygon == tuple(tuple(p) for p in SQUARE)


def test_load_zones_free_never_negative():
    cid = _camera()
    zid = _db_zone(cid, capacity=1)
    with db.session() as s:
        s.add_all([ZoneVisit(zone_id=zid, camera_id=cid, status="active", entry_at=utcnow()) for _ in range(3)])
        s.commit()
    with db.session() as s:
        assert load_zones(s)[cid][0].free == 0


def test_pipeline_reload_picks_up_zone_changes():
    cid = _camera(enabled=False)
    p = Pipeline(lambda frame: [])
    p.reload_zones()
    assert p.zones == {}
    zid = _db_zone(cid)
    p.reload_zones()
    assert [z.id for z in p.zones[cid]] == [zid]
    with db.session() as s:
        s.get(Zone, zid).polygon = [[0, 0], [0.5, 0], [0.5, 0.5]]
        s.commit()
    p.reload_zones()
    assert p.zones[cid][0].polygon == ((0, 0), (0.5, 0), (0.5, 0.5))
    with db.session() as s:
        s.get(Zone, zid).enabled = False
        s.commit()
    p.reload_zones()
    assert p.zones == {}


def test_run_loop_rereads_zones_every_second():
    """Изменение зоны попадает в worker быстрее перечитывания настроек (3 с)."""
    cid = _camera(enabled=False)
    p = Pipeline(lambda frame: [])
    stop = threading.Event()
    t = threading.Thread(target=p.run, args=(stop,), daemon=True)
    t.start()
    try:
        time.sleep(0.3)  # первое чтение настроек и зон прошло
        zid = _db_zone(cid)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 2.5 and not p.zones.get(cid):
            time.sleep(0.05)
        assert [z.id for z in p.zones.get(cid, [])] == [zid]
        assert time.monotonic() - t0 <= ZONES_RELOAD_SEC + 0.6
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive()


def test_zone_pixels():
    pts = zone_pixels(SQUARE, 200, 100)
    assert pts.dtype == np.int32 and pts.tolist() == [[20, 10], [120, 10], [120, 60], [20, 60]]


def test_draw_zones_marks_only_inside():
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    zone = ZoneConfig(1, 1, tuple(tuple(p) for p in SQUARE), capacity=10, free=3)
    draw_zones(image, [zone])
    inside, outside = image[40, 70], image[90, 180]
    assert inside.any() and not outside.any()
    # заливка — в цвете зоны (зелёный канал преобладает)
    assert inside[1] > inside[0] and inside[1] > inside[2]
    assert ZONE_COLORS["paid"][1] == max(ZONE_COLORS["paid"])


def test_draw_detections_keeps_source_frame():
    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    zone = ZoneConfig(1, 1, tuple(tuple(p) for p in SQUARE), capacity=2, free=2)
    out = draw_detections(frame, [], [zone])
    assert out[40, 70].any() and not frame.any()
