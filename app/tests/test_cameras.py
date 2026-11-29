"""Страница «Камеры», мониторинг и живое видео: роли, маска адреса, переключатель «Включена»."""

from core import db
from core.models import Camera
from conftest import login

SECRET_URL = "rtsp://viewer:S3cretPass@10.1.2.3:554/Streaming/Channels/101"


def _cams():
    with db.session() as s:
        return list(s.query(Camera).order_by(Camera.id))


def _add(client, **data):
    form = {"name": "Въезд", "source": SECRET_URL, "loop": "1", "enabled": "1"}
    form.update(data)
    return client.post("/admin/cameras", data=form, follow_redirects=False)


def test_add_camera_masks_source(client):
    login(client)
    r = _add(client)
    assert r.status_code == 303
    cam = _cams()[0]
    assert (cam.name, cam.source_url, cam.loop, cam.enabled, cam.status) == ("Въезд", SECRET_URL, True, True, "offline")
    page = client.get("/admin/cameras").text
    assert "rtsp://***" in page
    assert "S3cretPass" not in page and "viewer" not in page and "10.1.2.3" not in page
    edit = client.get(f"/admin/cameras/{cam.id}").text
    assert "S3cretPass" not in edit and "10.1.2.3" not in edit


def test_add_file_camera_shows_path_and_loop_off(client):
    login(client)
    _add(client, name="AGH", source="/data/videos/agh_src1_hrc0.avi", loop=None)
    cam = _cams()[0]
    assert cam.loop is False
    assert "/data/videos/agh_src1_hrc0.avi" in client.get("/admin/cameras").text


def _loop_cells(page: str) -> list[str]:
    """Текст ячейки «Повторять видеофайл по кругу» (7-я колонка) каждой строки списка камер."""
    import re

    rows = re.findall(r"<tbody>(.*?)</tbody>", page, re.S)[0].split("<tr")[1:]
    return [re.sub(r"<[^>]+>|\s+", "", re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)[6]) for row in rows]


def test_loop_column_dash_for_stream(client):
    """Повтор по кругу действует только для видеофайла: у RTSP-потока в колонке прочерк (ARCHITECTURE 4)."""
    login(client)
    _add(client, name="Поток")
    _add(client, name="Файл по кругу", source="/data/videos/agh_src1_hrc0.avi")
    _add(client, name="Файл один раз", source="/data/videos/agh_src4_hrc0.avi", loop=None)
    assert _loop_cells(client.get("/admin/cameras").text) == ["—", "Да", "Нет"]


def test_invalid_source_is_not_echoed(client):
    login(client)
    bad = "http://user:Leak123@evil/x"
    r = _add(client, source=bad)
    assert r.status_code == 400
    assert "Leak123" not in r.text and "evil" not in r.text
    assert "rtsp://… мекенжайы" not in r.text  # язык по умолчанию — русский
    assert "Нужен адрес rtsp://" in r.text
    assert _cams() == []
    assert _add(client, name="  ").status_code == 400
    assert _add(client, source="/data/videos/../app.db").status_code == 400
    assert _cams() == []


def test_edit_empty_source_keeps_address(client):
    login(client)
    _add(client)
    cam = _cams()[0]
    r = client.post(f"/admin/cameras/{cam.id}", data={"name": "Новая", "source": "", "enabled": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    cam = _cams()[0]
    assert (cam.name, cam.source_url, cam.loop) == ("Новая", SECRET_URL, False)
    client.post(f"/admin/cameras/{cam.id}", data={"name": "Новая", "source": "/data/videos/demo.mp4"})
    assert _cams()[0].source_url == "/data/videos/demo.mp4"


def test_toggle_enabled(client):
    login(client)
    _add(client)
    cid = _cams()[0].id
    client.post(f"/admin/cameras/{cid}/enabled", data={})
    assert _cams()[0].enabled is False
    assert "Въезд" not in client.get("/").text  # выключенная камера не показывается на мониторинге
    client.post(f"/admin/cameras/{cid}/enabled", data={"enabled": "1"})
    assert _cams()[0].enabled is True
    page = client.get("/").text
    assert f"/api/cameras/{cid}/live.mjpeg" in page and "Въезд" in page


def test_cameras_page_admin_only(client, make_user):
    make_user("op", "operator-pass", "operator")
    login(client, "op", "operator-pass")
    assert client.get("/admin/cameras").status_code == 403
    assert _add(client).status_code == 403
    assert client.get("/").status_code == 200


def test_live_endpoints(client, make_user, fresh_db):
    r = client.get("/api/cameras/1/live.jpg", follow_redirects=False)
    assert r.status_code == 303  # без входа — на страницу входа
    login(client)
    assert client.get("/api/cameras/1/live.jpg").status_code == 404  # камеры нет
    _add(client)
    cid = _cams()[0].id
    assert client.get(f"/api/cameras/{cid}/live.jpg").status_code == 404  # кадра ещё нет
    live = fresh_db / "live"
    live.mkdir()
    (live / f"cam{cid}.jpg").write_bytes(b"\xff\xd8live\xff\xd9")
    (live / f"cam{cid}_raw.jpg").write_bytes(b"\xff\xd8raw\xff\xd9")
    r = client.get(f"/api/cameras/{cid}/live.jpg")
    assert (r.status_code, r.headers["content-type"], r.content) == (200, "image/jpeg", b"\xff\xd8live\xff\xd9")
    assert "no-store" in r.headers["cache-control"]
    # чистый кадр — только у включённой камеры в сети (ARCHITECTURE 6.2)
    assert client.get(f"/api/cameras/{cid}/snapshot").status_code == 404
    with db.session() as s:
        s.get(Camera, cid).status = "online"
        s.commit()
    assert client.get(f"/api/cameras/{cid}/snapshot").content == b"\xff\xd8raw\xff\xd9"
    with db.session() as s:
        s.get(Camera, cid).enabled = False
        s.commit()
    assert client.get(f"/api/cameras/{cid}/snapshot").status_code == 404
    client.get("/logout")
    make_user("rcp", "recipient-pass", "recipient")
    login(client, "rcp", "recipient-pass")
    assert client.get(f"/api/cameras/{cid}/live.jpg").status_code == 403
    assert client.get(f"/api/cameras/{cid}/live.mjpeg").status_code == 403


def test_status_fragment(client):
    login(client)
    _add(client)
    cid = _cams()[0].id
    assert "Камера не в сети" in client.get(f"/monitoring/cameras/{cid}/status").text
    with db.session() as s:
        s.get(Camera, cid).status = "online"
        s.commit()
    assert "Камера в сети" in client.get(f"/monitoring/cameras/{cid}/status").text
