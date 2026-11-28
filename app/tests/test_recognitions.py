"""Страница «Распознавания» (ARCHITECTURE 6.1) и выдача кадров /frames/… по ролям."""

from datetime import datetime, timedelta

from core import db
from core.config import data_dir
from core.models import Camera, Recognition
from conftest import login
from test_journal import add_visit, place  # noqa: F401 (фикстура)

T0 = datetime(2026, 12, 5, 9, 0, 0)  # 14:00:00 в Asia/Almaty


def add_records(n: int, **fields) -> int:
    with db.session() as s:
        cam = Camera(name="Въезд", source_url="/data/videos/a.avi")
        s.add(cam)
        s.flush()
        for k in range(n):
            values = dict(camera_id=cam.id, track_uid=f"run-{k}", plate="191AVO02", plate_status="recognized",
                          plate_confidence=0.973, reads_count=12,
                          vehicle_frame_path=f"frames/2026/12/05/r{k + 1:06d}_vehicle.jpg",
                          plate_crop_path=f"frames/2026/12/05/r{k + 1:06d}_plate.jpg",
                          captured_at=T0 + timedelta(seconds=k))
            values.update(fields)
            s.add(Recognition(**values))
        s.commit()
        return cam.id


def write_frame(rel: str) -> None:
    path = data_dir() / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8jpeg")


def test_recognitions_page_shows_plate_time_camera_frame(client):
    cid = add_records(1)
    login(client)
    html = client.get("/recognitions").text
    assert "191 AVO 02" in html and "Распознан" in html
    assert "05.12.2026 14:00:00" in html and "97%" in html
    assert f">{cid}</span>" in html and "Въезд" in html
    assert 'src="/frames/frames/2026/12/05/r000001_vehicle.jpg"' in html
    assert 'src="/frames/frames/2026/12/05/r000001_plate.jpg"' in html


def test_unrecognized_record_shown(client):
    add_records(1, plate=None, plate_status="unrecognized", plate_confidence=None, reads_count=0,
                vehicle_frame_path="frames/2026/12/05/s000001_entry.jpg", plate_crop_path=None)
    login(client)
    html = client.get("/recognitions").text
    assert "Номер не распознан" in html and "s000001_entry.jpg" in html
    client.get("/lang/kk")
    assert "Нөмір танылмады" in client.get("/recognitions").text


def test_unrecognized_record_hides_leader_confidence(client):
    add_records(1, plate=None, plate_status="unrecognized", plate_confidence=1.0, reads_count=2)
    login(client)
    html = client.get("/recognitions").text
    assert "Номер не распознан" in html and "100%" not in html


def test_recognitions_paginated_by_50(client):
    add_records(51)
    login(client)
    first = client.get("/recognitions").text
    assert first.count("uv-rec-frame") == 50 and "Страница 1 из 2" in first and "page=2" in first
    second = client.get("/recognitions?page=2").text
    assert second.count("uv-rec-frame") == 1 and "Страница 2 из 2" in second
    assert "r000001_vehicle" in second  # новые по времени кадра — первыми
    assert client.get("/recognitions?page=9").text.count("uv-rec-frame") == 1  # за пределами — последняя


def test_recognitions_forbidden_for_recipient(client, make_user):
    make_user("rec1", "pass-rec-1", "recipient")
    login(client, "rec1", "pass-rec-1")
    r = client.get("/recognitions")
    assert r.status_code == 403


def test_frames_require_login(client):
    write_frame("frames/2026/12/05/s000001_entry.jpg")
    r = client.get("/frames/frames/2026/12/05/s000001_entry.jpg", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_frames_served_to_staff(client):
    write_frame("frames/2026/12/05/r000001_vehicle.jpg")
    login(client)
    r = client.get("/frames/frames/2026/12/05/r000001_vehicle.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content == b"\xff\xd8jpeg"
    assert client.get("/frames/frames/2026/12/05/r000002_vehicle.jpg").status_code == 404


def test_frames_reject_other_paths(client):
    (data_dir() / "app_copy.db").write_bytes(b"x")
    login(client)
    for path in ("app_copy.db", "frames/../app_copy.db", "frames/2026/12/05/../../../../app_copy.db",
                 "live/cam1.jpg", "frames/2026/12/05/x.jpg"):
        assert client.get(f"/frames/{path}").status_code == 404, path


def test_recipient_sees_only_entry_and_exit_frames(client, make_user, place):
    add_visit(place)  # стоянка № 1 платной зоны: её кадры въезда и выезда получателю доступны
    for rel in ("frames/2026/12/05/s000001_entry.jpg", "frames/2026/12/05/s000001_exit.jpg",
                "frames/2026/12/05/r000001_vehicle.jpg"):
        write_frame(rel)
    make_user("rec1", "pass-rec-1", "recipient")
    login(client, "rec1", "pass-rec-1")
    assert client.get("/frames/frames/2026/12/05/s000001_entry.jpg").status_code == 200
    assert client.get("/frames/frames/2026/12/05/s000001_exit.jpg").status_code == 200
    assert client.get("/frames/frames/2026/12/05/r000001_vehicle.jpg").status_code == 403


def test_bad_page_number_shows_first_page(client):
    add_records(1)
    login(client)
    r = client.get("/recognitions?page=abc")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert r.text.count("uv-rec-frame") == 1


def test_frames_with_seven_digit_ids(client):
    write_frame("frames/2026/12/05/r1000000_vehicle.jpg")
    write_frame("frames/2026/12/05/s1234567_exit.jpg")
    login(client)
    assert client.get("/frames/frames/2026/12/05/r1000000_vehicle.jpg").status_code == 200
    assert client.get("/frames/frames/2026/12/05/s1234567_exit.jpg").status_code == 200
