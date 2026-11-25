"""Конвейер этапа 3: чтение видеофайла, запуск и остановка камер, детектор, живой кадр."""

import time

import cv2
import numpy as np
import pytest

from core import db
from core.models import Camera
from worker import video_source
from worker.detector import VehicleDetector, session_options
from worker.live_frame import draw_detections, live_path, raw_path, write_jpeg_atomic
from worker.main import CameraConfig, Pipeline
from worker.video_source import VideoSource


def _make_video(path, frames=10, fps=25.0):
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), fps, (64, 48))
    for i in range(frames):
        writer.write(np.full((48, 64, 3), (i * 20) % 256, dtype=np.uint8))
    writer.release()
    return str(path)


def _wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_file_plays_once_without_loop(tmp_path):
    src = VideoSource(1, _make_video(tmp_path / "a.avi"), loop=False)
    src.start()
    assert _wait(lambda: src.finished)
    assert src.latest().seq == 10
    assert (src.width, src.height) == (64, 48)
    assert not src.online()
    src.join(1)
    assert not src.is_alive()


def test_file_loops(tmp_path):
    src = VideoSource(1, _make_video(tmp_path / "a.avi"), loop=True)
    src.start()
    try:
        assert _wait(lambda: src.latest() is not None and src.latest().seq > 15)
        assert not src.finished and src.online()
    finally:
        src.stop()
        src.join(10)


def test_file_real_tempo(tmp_path):
    src = VideoSource(1, _make_video(tmp_path / "a.avi", frames=10, fps=10.0), loop=False)
    t0 = time.monotonic()
    src.start()
    assert _wait(lambda: src.finished)
    assert time.monotonic() - t0 >= 0.8  # 10 кадров при 10 кадрах/с — около секунды, а не мгновенно


def test_missing_file_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(video_source, "RECONNECT_SEC", 0.05)
    src = VideoSource(1, str(tmp_path / "none.avi"), loop=True)
    src.start()
    try:
        time.sleep(0.2)
        assert src.is_alive() and not src.online() and src.latest() is None
    finally:
        src.stop()
        src.join(10)


class FakeDetector:
    def __call__(self, frame):
        return []


def test_pipeline_sync_and_status(tmp_path):
    path = _make_video(tmp_path / "a.avi", frames=50)
    with db.session() as s:
        s.add(Camera(name="A", source_url=path, loop=True, enabled=True))
        s.add(Camera(name="B", source_url=path, loop=True, enabled=False))
        s.commit()
    p = Pipeline(FakeDetector())
    p.reload()
    assert set(p.sources) == {1}
    assert _wait(lambda: p.sources[1].online())
    p.reload()
    with db.session() as s:
        a, b = s.get(Camera, 1), s.get(Camera, 2)
        assert (a.status, a.frame_width, a.frame_height) == ("online", 64, 48)
        assert a.last_frame_at is not None
        assert b.status == "offline"
    p.process_camera(1, p.sources[1])
    assert live_path(1).exists() and raw_path(1).exists()
    first = p.sources[1]
    # смена источника перезапускает поток, выключение останавливает
    p.sync_cameras([CameraConfig(1, path + "x", True, True)])
    second = p.sources[1]
    assert second is not first and first._stop_event.is_set()
    p.sync_cameras([CameraConfig(1, path, True, False)])
    assert p.sources == {}
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()


def test_pipeline_restarts_finished_file_when_loop_enabled(tmp_path):
    path = _make_video(tmp_path / "a.avi", frames=5)
    p = Pipeline(FakeDetector())
    p.sync_cameras([CameraConfig(1, path, False, True)])
    assert _wait(lambda: p.sources[1].finished)
    finished = p.sources[1]
    p.sync_cameras([CameraConfig(1, path, True, True)])
    assert p.sources[1] is not finished
    restarted = p.sources[1]
    restarted.stop()
    restarted.join(10)


def test_same_frame_not_processed_twice(tmp_path):
    calls = []

    class Counting:
        def __call__(self, frame):
            calls.append(1)
            return []

    p = Pipeline(Counting())
    p.sync_cameras([CameraConfig(1, _make_video(tmp_path / "a.avi", frames=3), False, True)])
    assert _wait(lambda: p.sources[1].finished)
    p.sources[1].finished = False  # считаем камеру в сети, чтобы проверить только повтор кадра
    p.process_camera(1, p.sources[1])
    p.process_camera(1, p.sources[1])
    assert len(calls) == 1


def test_detector_postprocess(monkeypatch):
    det = VehicleDetector.__new__(VehicleDetector)
    det.conf_threshold = 0.4
    det._class_ids = np.array([3, 4, 6, 8])

    class FakeSession:
        def run(self, _names, _feed):
            dets = np.zeros((1, 300, 4), dtype=np.float32)
            logits = np.full((1, 300, 91), -10.0, dtype=np.float32)
            dets[0, 0] = (0.5, 0.5, 0.2, 0.4)
            logits[0, 0, 3] = 3.0  # car, 0.95
            dets[0, 1] = (0.1, 0.1, 0.1, 0.1)
            logits[0, 1, 1] = 5.0  # person — не машина
            dets[0, 2] = (0.9, 0.9, 0.4, 0.4)
            logits[0, 2, 8] = -1.0  # truck, 0.27 — ниже порога
            dets[0, 3] = (0.98, 0.5, 0.1, 0.2)
            logits[0, 3, 6] = 1.0  # bus, 0.73, рамка выходит за край кадра
            return dets, logits

    det.session = FakeSession()
    out = det(np.zeros((720, 1280, 3), dtype=np.uint8))
    assert [d.label for d in out] == ["car", "bus"]
    car, bus = out
    assert car.bbox == pytest.approx((512, 216, 768, 504))
    assert car.score == pytest.approx(0.9526, abs=1e-3)
    assert bus.x2 == 1280.0


def test_detector_real_model_runs():
    det = VehicleDetector(session_options())
    out = det(np.zeros((720, 1280, 3), dtype=np.uint8))
    assert isinstance(out, list)


def test_live_frame_atomic_write(tmp_path):
    from worker.detector import Detection

    image = draw_detections(np.zeros((720, 1280, 3), dtype=np.uint8), [Detection(10, 20, 200, 150, 0.9, "car")])
    target = tmp_path / "cam1.jpg"
    write_jpeg_atomic(target, image)
    assert target.exists() and not (tmp_path / "cam1.jpg.tmp").exists()
    decoded = cv2.imread(str(target))
    assert decoded.shape == (720, 1280, 3)
    assert decoded[20, 100].sum() > 200  # рамка нарисована


def test_rtsp_credentials_never_logged(caplog, monkeypatch):
    import logging

    monkeypatch.setattr(video_source, "RECONNECT_SEC", 0.05)
    caplog.set_level(logging.INFO)
    src = VideoSource(7, "rtsp://viewer:S3cretPass@127.0.0.1:1/stream", loop=True)
    src.start()
    try:
        assert _wait(lambda: "no connection" in caplog.text, timeout=15)
    finally:
        src.stop()
        src.join(10)
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "camera 7: start, source rtsp://***" in messages
    assert "S3cretPass" not in messages and "viewer" not in messages and "127.0.0.1" not in messages


def test_run_stops_camera_threads(tmp_path):
    """При остановке worker дожидается потоков камер: выход из процесса посреди чтения кадра OpenCV аварийный."""
    import threading

    path = _make_video(tmp_path / "a.avi", frames=50)
    with db.session() as s:
        s.add(Camera(name="A", source_url=path, loop=True, enabled=True))
        s.commit()
    p = Pipeline(FakeDetector())
    stop = threading.Event()
    t = threading.Thread(target=p.run, args=(stop,), daemon=True)
    t.start()
    assert _wait(lambda: 1 in p.sources and p.sources[1].online())
    src = p.sources[1]
    stop.set()
    t.join(15)
    assert not t.is_alive() and not src.is_alive()
    with db.session() as s:
        assert s.get(Camera, 1).status == "offline"
