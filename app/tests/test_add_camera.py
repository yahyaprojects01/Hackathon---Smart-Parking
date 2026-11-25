import logging

from core import add_camera, db
from core.config import MaskRtspFilter
from core.models import Camera, mask_source_host, mask_source_ui

SECRET_URL = "rtsp://user:S3cretPass@10.1.2.3:554/Streaming/Channels/101"


def test_masks():
    assert mask_source_host(SECRET_URL) == "rtsp://***@10.1.2.3:554/…"
    assert mask_source_host("rtsp://camera:8554/demo") == "rtsp://camera:8554/…"
    assert mask_source_host("/data/videos/demo.mp4") == "/data/videos/demo.mp4"
    assert mask_source_ui(SECRET_URL) == "rtsp://***"
    assert mask_source_ui("/data/videos/a.avi") == "/data/videos/a.avi"


def test_validate_source():
    assert add_camera.validate_source(SECRET_URL)
    assert add_camera.validate_source("/data/videos/agh_src1_hrc0.avi")
    assert not add_camera.validate_source("http://x/y")
    assert not add_camera.validate_source("/etc/passwd")
    assert not add_camera.validate_source("/data/videos/../app.db")


def test_add_camera_never_shows_credentials(capsys, caplog):
    caplog.set_level(logging.INFO)
    rc = add_camera.main(input_fn=lambda _p: "Тестовая камера", secret_fn=lambda _p: SECRET_URL)
    assert rc == 0
    out = capsys.readouterr().out + caplog.text
    assert "S3cretPass" not in out and "user:" not in out
    assert "rtsp://***@10.1.2.3:554/…" in out
    with db.session() as s:
        cam = s.query(Camera).one()
    assert cam.source_url == SECRET_URL and cam.enabled and cam.loop


def test_rejected_address_is_not_echoed(capsys):
    rc = add_camera.main(input_fn=lambda _p: "X", secret_fn=lambda _p: "ftp://u:Pw123@h/x")
    assert rc == 1
    assert "Pw123" not in capsys.readouterr().out


def test_log_filter_masks_any_rtsp():
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "open %s failed", (SECRET_URL,), None)
    MaskRtspFilter().filter(rec)
    assert rec.getMessage() == "open rtsp://*** failed"
