"""Инструменты этапа 11: заготовки демо-роликов (tools.demo_video) и выборка для разметки (tools.label_set)."""

import csv
from datetime import datetime

import cv2
import numpy as np

from core import db
from core.config import data_dir
from core.models import Camera, Recognition
from tools import demo_video, label_set


def test_expand_box_inside_frame():
    assert demo_video.expand((100, 100, 200, 120), 1280, 720) == (65, 84, 235, 136)
    assert demo_video.expand((0, 0, 50, 10), 1280, 720)[:2] == (0, 0)
    assert demo_video.expand((1250, 700, 1280, 720), 1280, 720)[2:] == (1280, 720)


def test_blur_changes_only_plate_region():
    rng = np.random.default_rng(0)
    image = rng.integers(0, 255, (720, 1280, 3), dtype=np.uint8)
    out = demo_video.blur_boxes(image, [(600, 400, 700, 430)])
    x1, y1, x2, y2 = demo_video.expand((600, 400, 700, 430), 1280, 720)
    assert np.array_equal(out[:y1], image[:y1]) and np.array_equal(out[:, x2:], image[:, x2:])
    assert out[y1:y2, x1:x2].std() < image[y1:y2, x1:x2].std() / 3  # шум номера размыт
    assert image is not out


def test_box_hold_keeps_last_boxes_for_a_while():
    hold = demo_video.BoxHold(hold=2)
    assert hold.update([(1, 1, 5, 5)]) == [(1, 1, 5, 5)]
    assert hold.update([]) == [(1, 1, 5, 5)] and hold.update([]) == [(1, 1, 5, 5)]
    assert hold.update([]) == []
    assert hold.update([(2, 2, 6, 6)]) == [(2, 2, 6, 6)]


def test_title_frame():
    image = demo_video.render_title(["Источники", "Длинная строка " * 12])
    assert image.size == (1280, 720)
    pixels = np.asarray(image)
    assert (pixels > 200).any() and (pixels[0, 0] == (18, 24, 32)).all()  # светлый текст на тёмном фоне


def test_label_set(tmp_path):
    t0 = datetime(2026, 12, 5, 9, 0, 0)
    with db.session() as s:
        cam = Camera(name="Демо: номера РК", source_url="/data/videos/kz.mp4", enabled=True)
        other = Camera(name="Другая", source_url="/data/videos/a.mp4", enabled=False)
        s.add_all([cam, other])
        s.flush()
        rows = [
            Recognition(camera_id=cam.id, track_uid="a-1", plate="191AVO02", plate_status="recognized", reads_count=5,
                        vehicle_frame_path="v1.jpg", plate_crop_path="frames/p1.jpg", captured_at=t0),
            Recognition(camera_id=cam.id, track_uid="a-2", plate=None, plate_status="unrecognized", reads_count=2,
                        vehicle_frame_path="v2.jpg", plate_crop_path="frames/p2.jpg", captured_at=t0),
            Recognition(camera_id=cam.id, track_uid="a-3", plate="A553ZYM", plate_status="recognized", reads_count=4,
                        vehicle_frame_path="v3.jpg", plate_crop_path="frames/missing.jpg", captured_at=t0),
            Recognition(camera_id=cam.id, track_uid="a-4", plate=None, plate_status="unrecognized", reads_count=0,
                        vehicle_frame_path="v4.jpg", plate_crop_path=None, captured_at=t0),
            Recognition(camera_id=other.id, track_uid="b-1", plate="777AAA02", plate_status="recognized",
                        reads_count=3, vehicle_frame_path="v5.jpg", plate_crop_path="frames/p5.jpg", captured_at=t0),
        ]
        s.add_all(rows)
        s.commit()
        cam_id = cam.id
    for name, width in (("p1", 60), ("p2", 40), ("p5", 80), ("p6", 39)):
        path = data_dir() / "frames" / f"{name}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(path), np.full((14, width, 3), 200, np.uint8))
    with db.session() as s:  # кроп уже 40 пикселей в выборку не входит
        s.add(Recognition(camera_id=cam_id, track_uid="a-6", plate="555BBB02", plate_status="recognized",
                          reads_count=3, vehicle_frame_path="v6.jpg", plate_crop_path="frames/p6.jpg", captured_at=t0))
        s.commit()
    folder = tmp_path / "kz_video"
    assert label_set.main([str(folder), "--camera", str(cam_id)]) == 0
    with open(folder / "labels.csv", encoding="utf-8") as f:
        got = list(csv.DictReader(f))
    assert got == [{"crop": "r000001.jpg", "plate": "191AVO02", "category": "kz_new"},
                   {"crop": "r000002.jpg", "plate": "", "category": "other"}]
    assert (folder / "plate_crops" / "r000001.jpg").read_bytes() == (data_dir() / "frames" / "p1.jpg").read_bytes()
    assert not (folder / "plate_crops" / "r000006.jpg").exists()
    page = (folder / "review.html").read_text(encoding="utf-8")
    assert 'src="plate_crops/r000002.jpg"' in page and "Сохранить labels.csv" in page
    assert label_set.main([str(folder), "--camera", str(cam_id)]) == 2  # проверенная разметка не затирается


def test_category():
    assert [label_set.category(p) for p in ("056AF11", "191AVO02", "A553ZYM", "KR9764S", None)] == \
        ["kz_new", "kz_new", "kz_old", "other", "other"]
