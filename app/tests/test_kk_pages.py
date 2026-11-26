"""Казахский интерфейс (этап 12): на каждой странице и каждом фрагменте в режиме KZ нет ни одной русской строки.

Русская строка — значение каталога ru, которое отличается от казахского (кусок между подстановками `{…}`,
от 4 символов, целым словом). Ищется в видимом тексте и в атрибутах (title, placeholder, alt, aria-label, value):
HTML без <script> и комментариев. Данные в базе — латиницей, чтобы не совпасть со строками каталога.
"""

import re
from datetime import datetime, timedelta

import pytest

from core import db
from core.config import data_dir
from core.i18n import catalog
from core.models import Camera, Delivery, ParkingSession, Recognition, Setting, Zone
from conftest import login

T0 = datetime(2026, 12, 5, 9, 0, 0)
HX = {"HX-Request": "true"}
PLACEHOLDER = re.compile(r"\{[^}]*\}")


def russian_phrases() -> list[re.Pattern]:
    ru, kk = catalog("ru"), catalog("kk")
    out = set()
    for key, value in ru.items():
        if value == kk.get(key):
            continue
        for part in PLACEHOLDER.split(value):
            part = part.strip(" :·,.—–-«»()")
            if len(part) >= 4 and re.search(r"[А-Яа-яЁё]", part):
                out.add(part)
    return [re.compile(r"(?<!\w)" + re.escape(p) + r"(?!\w)") for p in sorted(out, key=len, reverse=True)]


PHRASES = russian_phrases()


def visible(html: str) -> str:
    html = re.sub(r"<script\b.*?</script>", " ", html, flags=re.S | re.I)
    return re.sub(r"<!--.*?-->", " ", html, flags=re.S)


def russian_in(html: str) -> list[str]:
    text = visible(html)
    return [p.pattern for p in PHRASES if p.search(text)]


@pytest.fixture
def kk_data(make_user):
    """Все состояния, которые выводят разные строки: активная и завершённая стоянки, ускорение ×60,
    номер не распознан и исправлен, статусы отправки, распознавания, камера в сети и не в сети."""
    with db.session() as s:
        cam = Camera(name="Demo cam", source_url="rtsp://u:p@host/x", enabled=True, status="online",
                     frame_width=1280, frame_height=720, last_frame_at=T0)
        off = Camera(name="Spare cam", source_url="/data/videos/a.avi", enabled=False, status="offline")
        s.add_all([cam, off])
        s.flush()
        zone = Zone(camera_id=cam.id, name="Gate", polygon=[[0, 0], [1, 0], [1, 1]], capacity=6)
        s.add(zone)
        s.flush()
        rows = [
            ParkingSession(zone_id=zone.id, camera_id=cam.id, plate="191AVO02", plate_status="recognized",
                           status="closed", entry_at=T0, last_seen_at=T0, exit_at=T0 + timedelta(seconds=80),
                           duration_sec=4800, paid_sec=3900, amount=200, tariff_per_hour=100, free_minutes=15,
                           time_scale=60),
            ParkingSession(zone_id=zone.id, camera_id=cam.id, plate=None, plate_status="unrecognized",
                           status="closed", entry_at=T0, last_seen_at=T0, exit_at=T0 + timedelta(minutes=5),
                           duration_sec=300, paid_sec=0, amount=0, tariff_per_hour=100, free_minutes=15,
                           time_scale=1),
            ParkingSession(zone_id=zone.id, camera_id=cam.id, plate="777AAA02", plate_status="corrected",
                           status="closed", entry_at=T0, last_seen_at=T0, exit_at=T0 + timedelta(minutes=5),
                           duration_sec=300, paid_sec=0, amount=0, tariff_per_hour=100, free_minutes=15,
                           time_scale=1),
            ParkingSession(zone_id=zone.id, camera_id=cam.id, plate="KR642LU", plate_status="recognized",
                           status="active", entry_at=T0 + timedelta(hours=1), last_seen_at=T0 + timedelta(hours=1)),
        ]
        s.add_all(rows)
        s.flush()
        for i, row in enumerate(rows[:3]):
            row.entry_frame_path = f"frames/2026/12/05/s{row.id:06d}_entry.jpg"
            row.exit_frame_path = f"frames/2026/12/05/s{row.id:06d}_exit.jpg"
            status = ("sent", "failed", "pending")[i]
            s.add(Delivery(session_id=row.id, status=status, attempts=5 if status == "failed" else 1,
                           last_error="HTTP 400" if status == "failed" else None,
                           sent_at=T0 if status == "sent" else None, next_attempt_at=T0))
        s.add(Recognition(camera_id=cam.id, track_uid="run-1", plate="191AVO02", plate_status="recognized",
                          plate_confidence=0.97, reads_count=5, vehicle_frame_path="frames/r1_vehicle.jpg",
                          plate_crop_path="frames/r1_plate.jpg", captured_at=T0))
        s.add(Recognition(camera_id=cam.id, track_uid="run-2", plate=None, plate_status="unrecognized",
                          plate_confidence=None, reads_count=0, vehicle_frame_path="frames/r2_vehicle.jpg",
                          plate_crop_path=None, captured_at=T0))
        for key, value in (("time_scale", "60"), ("telegram_bot_token", "123456:ABCDEFGHIJKLMNOP"),
                           ("telegram_chat_id", "42"), ("telegram_enabled", "true")):
            setting = s.get(Setting, key)
            if setting is None:
                s.add(Setting(key=key, value=value))
            else:
                setting.value = value
        s.commit()
    live = data_dir() / "live"
    live.mkdir(parents=True, exist_ok=True)
    (live / "cam1_raw.jpg").write_bytes(b"\xff\xd8jpeg")
    make_user("target", "pass-target-1", "operator", language="kk")
    make_user("reader", "pass-reader-1", "recipient", language="kk")


def kk_login(client, username="admin", password="test-admin-pass"):
    client.get("/lang/kk")
    assert login(client, username, password).status_code == 303


ADMIN_GET = [
    ("/", None), ("/monitoring/summary", HX), ("/monitoring/cameras/1/status", HX), ("/monitoring/cameras/2/status", HX),
    ("/journal", None), ("/journal?plate=191", HX), ("/journal?plate=zzz", None), ("/journal?page=5", None),
    ("/sessions/1", None), ("/sessions/2", None), ("/sessions/3", None), ("/sessions/4", None), ("/sessions/999", None),
    ("/recognitions", None), ("/cabinet", None), ("/cabinet?from=2026-12-05", HX), ("/cabinet?from=2027-01-01", None),
    ("/analytics", None), ("/analytics?day=2026-12-05&from=2026-12-01&to=2026-12-07", None),
    ("/admin/cameras", None), ("/admin/cameras/1", None), ("/admin/cameras/2", None),
    ("/admin/zones", None), ("/admin/zones?camera=1", None), ("/admin/zones?camera=2", None),
    ("/admin/settings", None), ("/admin/channels", None), ("/admin/users", None), ("/admin/users/2", None),
    ("/no/such/page", None),
]
# формы с ошибками проверки: выводятся подсказки
ADMIN_POST = [
    ("/admin/cameras", {"name": "", "source": ""}),
    ("/admin/cameras/1", {"name": "", "enabled": "1"}),
    ("/admin/zones", {"camera_id": "1", "name": "", "capacity": "0", "polygon": "[[0,0]]"}),
    ("/admin/settings", {"tariff_per_hour": "x", "free_minutes": "-1", "time_scale": "0", "enter_confirm_sec": "",
                         "exit_confirm_sec": "", "timezone": "Mars/Base"}),
    ("/admin/channels", {"bot_token": "", "chat_id": "abc", "language": "zz"}),
    ("/admin/users", {"username": "", "role": "operator", "password": "short"}),
    ("/admin/users", {"username": "target", "role": "operator", "password": "x" * 80}),
    ("/admin/users/1/active", {"active": "0"}),
    ("/admin/users/2", {"full_name": "", "role": "operator", "password": "short"}),
    ("/sessions/1/plate", {"plate": ""}),
    ("/sessions/1/plate", {"plate": "!!!"}),
]


def test_kk_admin_pages_have_no_russian(client, kk_data):
    kk_login(client)
    bad = {}
    for url, headers in ADMIN_GET:
        r = client.get(url, headers=headers)
        assert r.status_code in (200, 404), (url, r.status_code)
        if not headers:
            assert '<html lang="kk"' in r.text, url
        if found := russian_in(r.text):
            bad[url] = found
    for url, form in ADMIN_POST:
        r = client.post(url, data=form)
        if found := russian_in(r.text):
            bad[f"POST {url}"] = found
    assert not bad, bad


def test_kk_recipient_operator_and_login_pages_have_no_russian(client, kk_data):
    bad = {}
    client.get("/lang/kk")
    for url in ("/login", "/login?required=1", "/journal"):  # без входа: страница входа
        r = client.get(url)
        if found := russian_in(r.text):
            bad[url] = found
    r = client.post("/login", data={"username": "admin", "password": "wrong-pass"})
    assert "kk" in r.text and not russian_in(r.text), russian_in(r.text)
    kk_login(client, "reader", "pass-reader-1")
    for url in ("/cabinet", "/sessions/1", "/analytics", "/", "/admin/users"):  # / и /admin — «недостаточно прав»
        r = client.get(url)
        if found := russian_in(r.text):
            bad[f"recipient {url}"] = found
    client.get("/logout")
    kk_login(client, "target", "pass-target-1")
    for url in ("/", "/journal", "/sessions/1", "/recognitions", "/analytics", "/cabinet"):
        r = client.get(url)
        if found := russian_in(r.text):
            bad[f"operator {url}"] = found
    assert not bad, bad


def test_detector_finds_russian():
    """Сам поиск работает: русская страница ловится, казахская — нет."""
    ru, kk = catalog("ru"), catalog("kk")
    assert russian_in(f"<p>{ru['mon.active_now']}</p>") and not russian_in(f"<p>{kk['mon.active_now']}</p>")
    assert russian_in(f'<input placeholder="{ru["journal.filter_plate"]}">')
    assert not russian_in(f"<script>// {ru['mon.active_now']}</script>")


def test_kk_success_messages_pages_and_fragments_have_no_russian(client, kk_data, monkeypatch):
    """Состояния, которых нет в обходе выше: «Сохранено» после успешных форм, результат тестового
    сообщения, страницы списков (больше 50 записей), фрагмент после «Отправить повторно»."""
    from web import telegram_sender

    with db.session() as s:
        for k in range(60):
            s.add(ParkingSession(zone_id=1, camera_id=1, plate=f"{k:03d}AAA02", plate_status="recognized",
                                 status="closed", entry_at=T0 - timedelta(minutes=k), last_seen_at=T0,
                                 exit_at=T0, duration_sec=60, paid_sec=0, amount=0, tariff_per_hour=100,
                                 free_minutes=15, time_scale=1))
            s.add(Recognition(camera_id=1, track_uid=f"run-x{k}", plate=f"{k:03d}AAA02", plate_status="recognized",
                              plate_confidence=0.9, reads_count=3, vehicle_frame_path="frames/x.jpg",
                              captured_at=T0 - timedelta(minutes=k)))
        s.commit()
    kk_login(client)
    bad = {}

    def check(label, r):
        if found := russian_in(r.text):
            bad[label] = found

    posts = [
        ("/admin/settings", {"tariff_per_hour": "100", "free_minutes": "15", "time_scale": "60",
                             "enter_confirm_sec": "3", "exit_confirm_sec": "2", "process_fps": "2",
                             "timezone": "Asia/Almaty"}),
        ("/admin/channels", {"bot_token": "", "chat_id": "42", "language": "kk", "enabled": "1"}),
        ("/admin/users", {"username": "newop", "full_name": "", "role": "operator", "password": "pass-newop-1"}),
        ("/admin/users/2", {"full_name": "Op", "role": "operator", "password": ""}),
        ("/admin/zones/1", {"name": "Gate", "capacity": "6", "polygon": "[[0,0],[1,0],[1,1]]"}),
        ("/admin/cameras/1", {"name": "Demo cam", "enabled": "1", "source": ""}),
        ("/sessions/1/plate", {"plate": "191AVO02"}),
    ]
    for url, form in posts:
        r = client.post(url, data=form, follow_redirects=False)
        assert r.status_code == 303, (url, r.status_code, russian_in(r.text))
        page = client.get(r.headers["location"])
        if "saved=1" in r.headers["location"]:
            assert catalog("kk")["common.saved"] in page.text, url
        check(f"{url} → {r.headers['location']}", page)

    monkeypatch.setattr(telegram_sender, "send_text", lambda *a, **k: None)
    page = client.post("/admin/channels/test")  # переход на страницу каналов с результатом
    assert catalog("kk")["ch.test_ok"] in page.text
    check("channels test ok", page)

    for url in ("/journal", "/journal?page=2", "/recognitions", "/recognitions?page=2", "/cabinet", "/cabinet?page=2"):
        r = client.get(url)
        assert catalog("kk")["common.page"].split("{")[0] in r.text, url
        check(url, r)
    check("resend fragment", client.post("/sessions/2/resend", headers=HX))
    check("resend page", client.post("/sessions/2/resend"))
    assert not bad, bad
