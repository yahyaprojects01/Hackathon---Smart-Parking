"""Матрица доступа ARCHITECTURE 6.1: каждый маршрут приложения × каждая роль и вход без учётной записи.

Разрешено — ответ не 403 и не перенаправление на вход (200, 303 после формы, 400 при неверных данных,
404 у живого видео несуществующей камеры: проверка роли идёт раньше). Запрещено — 403.
Отдельный тест сверяет, что в матрице есть каждый маршрут приложения: новый маршрут без строки в таблице — ошибка.
"""

from datetime import datetime

import pytest
from fastapi.routing import APIRoute

from core import db
from core.config import data_dir
from core.models import Camera, ParkingSession, Recognition, Zone
from conftest import login

ALL = {"admin", "operator", "recipient"}
STAFF = {"admin", "operator"}
ADMIN = {"admin"}
CAB = {"admin", "recipient"}
HX = {"HX-Request": "true"}

S_ENTRY = "frames/2026/12/05/s000001_entry.jpg"
S_EXIT = "frames/2026/12/05/s000001_exit.jpg"
R_VEHICLE = "frames/2026/12/05/r000001_vehicle.jpg"
R_PLATE = "frames/2026/12/05/r000001_plate.jpg"

# (метод, шаблон маршрута, адрес, данные формы, заголовки, роли с доступом)
MATRIX = [
    ("GET", "/", "/", None, None, STAFF),
    ("GET", "/monitoring/cameras/{camera_id}/status", "/monitoring/cameras/1/status", None, HX, STAFF),
    ("GET", "/monitoring/summary", "/monitoring/summary", None, HX, STAFF),
    ("GET", "/journal", "/journal", None, None, STAFF),
    ("GET", "/journal", "/journal?plate=191", None, HX, STAFF),
    ("GET", "/journal/export.xlsx", "/journal/export.xlsx", None, None, STAFF),
    ("GET", "/sessions/{session_id}", "/sessions/1", None, None, ALL),
    ("POST", "/sessions/{session_id}/plate", "/sessions/1/plate", {"plate": "777AAA02"}, None, STAFF),
    ("POST", "/sessions/{session_id}/resend", "/sessions/1/resend", {}, HX, STAFF),
    ("POST", "/sessions/{session_id}/resend", "/sessions/1/resend", {}, None, STAFF),
    ("GET", "/recognitions", "/recognitions", None, None, STAFF),
    ("GET", "/cabinet", "/cabinet", None, None, CAB),
    ("GET", "/cabinet", "/cabinet?from=2026-12-05", None, HX, CAB),
    ("GET", "/analytics", "/analytics", None, None, ALL),
    ("GET", "/admin/cameras", "/admin/cameras", None, None, ADMIN),
    ("POST", "/admin/cameras", "/admin/cameras", {"name": "", "source": ""}, None, ADMIN),
    ("GET", "/admin/cameras/{camera_id}", "/admin/cameras/1", None, None, ADMIN),
    ("POST", "/admin/cameras/{camera_id}", "/admin/cameras/1", {"name": "Въезд", "enabled": "1"}, None, ADMIN),
    ("POST", "/admin/cameras/{camera_id}/enabled", "/admin/cameras/1/enabled", {"enabled": "1"}, None, ADMIN),
    ("GET", "/admin/zones", "/admin/zones?camera=1", None, None, ADMIN),
    ("POST", "/admin/zones", "/admin/zones", {"camera_id": "1", "name": "", "capacity": "", "polygon": ""}, None, ADMIN),
    ("POST", "/admin/zones/{zone_id}", "/admin/zones/1", {"name": "Зона А", "capacity": "5",
                                                          "polygon": "[[0,0],[1,0],[1,1]]"}, None, ADMIN),
    ("POST", "/admin/zones/{zone_id}/delete", "/admin/zones/1/delete", {}, None, ADMIN),
    ("GET", "/admin/settings", "/admin/settings", None, None, ADMIN),
    ("POST", "/admin/settings", "/admin/settings", {"tariff_per_hour": "x"}, None, ADMIN),
    ("GET", "/admin/channels", "/admin/channels", None, None, ADMIN),
    ("POST", "/admin/channels", "/admin/channels", {"bot_token": "", "chat_id": "", "language": "ru"}, None, ADMIN),
    ("POST", "/admin/channels/test", "/admin/channels/test", {}, None, ADMIN),
    ("GET", "/admin/users", "/admin/users", None, None, ADMIN),
    ("POST", "/admin/users", "/admin/users", {"username": "", "role": "operator", "password": ""}, None, ADMIN),
    ("GET", "/admin/users/{user_id}", "/admin/users/2", None, None, ADMIN),
    ("POST", "/admin/users/{user_id}", "/admin/users/2", {"full_name": "", "role": "operator", "password": ""},
     None, ADMIN),
    ("POST", "/admin/users/{user_id}/active", "/admin/users/2/active", {"active": "1"}, None, ADMIN),
    ("GET", "/api/cameras/{camera_id}/live.jpg", "/api/cameras/1/live.jpg", None, None, STAFF),
    ("GET", "/api/cameras/{camera_id}/snapshot", "/api/cameras/1/snapshot", None, None, STAFF),
    # поток бесконечный: несуществующая камера даёт 404 только после проверки роли
    ("GET", "/api/cameras/{camera_id}/live.mjpeg", "/api/cameras/999/live.mjpeg", None, None, STAFF),
    ("GET", "/frames/{path:path}", f"/frames/{S_ENTRY}", None, None, ALL),
    ("GET", "/frames/{path:path}", f"/frames/{S_EXIT}", None, None, ALL),
    ("GET", "/frames/{path:path}", f"/frames/{R_VEHICLE}", None, None, STAFF),
    ("GET", "/frames/{path:path}", f"/frames/{R_PLATE}", None, None, STAFF),
]
# доступны и без входа
PUBLIC = [("GET", "/login"), ("POST", "/login"), ("GET", "/logout"), ("GET", "/lang/{code}")]


@pytest.fixture
def data(client, make_user):
    """Камера в сети с живым кадром, зона, завершённая стоянка, распознавание, все кадры на диске."""
    t0 = datetime(2026, 12, 5, 9, 0, 0)
    with db.session() as s:
        cam = Camera(name="Въезд", source_url="/data/videos/a.avi", enabled=True, status="online")
        s.add(cam)
        s.flush()
        zone = Zone(camera_id=cam.id, name="Зона А", polygon=[[0, 0], [1, 0], [1, 1]], capacity=5)
        s.add(zone)
        s.flush()
        s.add(ParkingSession(zone_id=zone.id, camera_id=cam.id, plate="191AVO02", plate_status="recognized",
                             status="closed", entry_at=t0, last_seen_at=t0, exit_at=t0, duration_sec=60,
                             paid_sec=0, amount=0, tariff_per_hour=100, free_minutes=15, time_scale=1,
                             entry_frame_path=S_ENTRY, exit_frame_path=S_EXIT))
        s.add(Recognition(camera_id=cam.id, track_uid="run-1", plate="191AVO02", plate_status="recognized",
                          plate_confidence=0.97, reads_count=3, vehicle_frame_path=R_VEHICLE,
                          plate_crop_path=R_PLATE, captured_at=t0))
        s.commit()
    for rel in (S_ENTRY, S_EXIT, R_VEHICLE, R_PLATE, "live/cam1.jpg", "live/cam1_raw.jpg"):
        path = data_dir() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8jpeg")
    make_user("target", "pass-target-1", "operator")  # id 2: страница пользователя и блокировка
    for role in ("operator", "recipient"):
        make_user(role, f"pass-{role}-1", role)


def call(client, method, url, form, headers):
    if method == "GET":
        return client.get(url, headers=headers, follow_redirects=False)
    return client.post(url, data=form, headers=headers, follow_redirects=False)


def is_login_redirect(r) -> bool:
    """Страница — 303 на вход; HTMX-запрос — 401 с HX-Redirect на вход (ARCHITECTURE 6.1)."""
    if r.request.headers.get("HX-Request"):
        return r.status_code == 401 and r.headers.get("HX-Redirect") == "/login?required=1"
    return r.status_code == 303 and r.headers["location"].startswith("/login")


@pytest.mark.parametrize("role", ["admin", "operator", "recipient"])
def test_matrix_for_role(client, data, role):
    login(client, *(("admin", "test-admin-pass") if role == "admin" else (role, f"pass-{role}-1")))
    wrong = []
    for method, _template, url, form, headers, allowed in MATRIX:
        r = call(client, method, url, form, headers)
        ok = r.status_code not in (401, 403) and not is_login_redirect(r) and r.status_code < 500
        if (role in allowed) != ok or (role not in allowed and r.status_code != 403):
            wrong.append((method, url, r.status_code))
    assert not wrong, wrong


def test_matrix_without_login(client, data):
    wrong = [(m, url, r.status_code) for m, _t, url, form, headers, _a in MATRIX
             if not is_login_redirect(r := call(client, m, url, form, headers))]
    assert not wrong, wrong
    assert client.get("/login").status_code == 200


def test_forbidden_page_text(client, data):
    login(client, "recipient", "pass-recipient-1")
    r = client.get("/journal")
    assert r.status_code == 403 and "Недостаточно прав для этой страницы" in r.text
    assert 'href="/cabinet"' in r.text  # «Назад» ведёт получателя в его кабинет


def test_every_route_in_matrix():
    from web.main import ROUTERS

    routes = {(m, r.path) for router in ROUTERS for r in router.routes if isinstance(r, APIRoute) for m in r.methods}
    assert len(routes) > 30
    covered = {(m, t) for m, t, *_ in MATRIX} | set(PUBLIC)
    assert routes - covered == set(), "маршрут без строки в матрице доступа"
    assert covered - routes == set(), "строка матрицы без маршрута"


@pytest.mark.parametrize("role,home", [("admin", "/"), ("operator", "/"), ("recipient", "/cabinet")])
def test_start_page_after_login(client, data, role, home):
    r = login(client, *(("admin", "test-admin-pass") if role == "admin" else (role, f"pass-{role}-1")))
    assert r.headers["location"] == home
    assert client.get("/login", follow_redirects=False).headers["location"] == home


def test_frame_link_without_login_goes_to_login(client, data):
    r = client.get(f"/frames/{S_ENTRY}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?required=1"
