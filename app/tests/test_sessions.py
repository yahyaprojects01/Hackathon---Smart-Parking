"""Автомат стоянок (ARCHITECTURE 2.2) на синтетических последовательностях треков, трекер и зона."""

from datetime import datetime, timedelta

import cv2
import numpy as np
import pytest

from core import db
from core.config import data_dir
from core.models import Camera, ParkingSession, Zone
from worker.main import CameraTracking, Pipeline, assign_zones, load_zones
from worker.sessions import SAVE_STATE_SEC, ZoneMachine, frame_path
from worker.tracker import Track, VehicleTracker, ZoneChecker, iou, match_tracks
from worker.detector import Detection

T0 = datetime(2026, 12, 5, 9, 0, 0)  # UTC; в Asia/Almaty — 14:00:00
IMG = np.full((720, 1280, 3), 90, dtype=np.uint8)
BOX = (500.0, 300.0, 700.0, 450.0)
SETTINGS = {"enter_confirm_sec": 10, "exit_confirm_sec": 20, "timezone": "Asia/Almaty"}
STEP = 0.5  # 2 кадра в секунду


@pytest.fixture
def zone_ids():
    with db.session() as s:
        cam = Camera(name="Demo", source_url="/data/videos/none.avi")
        s.add(cam)
        s.flush()
        z = Zone(camera_id=cam.id, name="Z", polygon=[[0.3, 0.3], [0.7, 0.3], [0.7, 0.9], [0.3, 0.9]], capacity=3)
        s.add(z)
        s.commit()
        return cam.id, z.id


@pytest.fixture
def machine(zone_ids):
    return ZoneMachine(*zone_ids)


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def run(m: ZoneMachine, start: float, end: float, inside=None, outside=(), settings=SETTINGS) -> float:
    """Кадры с шагом 0,5 с на отрезке [start, end): inside — {трек: рамка}, outside — треки вне зоны."""
    t = start
    while t < end - 1e-9:
        m.update(at(t), IMG, dict(inside or {}), set(outside), settings)
        t += STEP
    return t


def rows():
    with db.session() as s:
        return list(s.query(ParkingSession).order_by(ParkingSession.id))


# --- сценарии плана (этап 5) ---

def test_drive_by_creates_no_session(machine):
    run(machine, 0, 6, {1: BOX})  # 6 с в зоне — меньше подтверждения въезда
    run(machine, 6, 40, outside={1})
    assert rows() == [] and machine.candidates == {}


def test_normal_parking(machine):
    run(machine, 0, 9.5, {1: BOX})
    assert rows() == []
    run(machine, 9.5, 10.5, {1: BOX})  # кадр в 10,0 с подтверждает въезд
    (r,) = rows()
    assert (r.status, r.entry_at, r.zone_id, r.plate_status) == ("active", at(0), machine.zone_id, "unrecognized")
    assert (data_dir() / r.entry_frame_path).is_file() and (data_dir() / r.exit_frame_path).is_file()
    run(machine, 10.5, 60, {1: BOX})
    run(machine, 60, 79.5, outside={1})  # уехала: 19,5 с — ещё LOST
    assert rows()[0].status == "active"
    run(machine, 79.5, 80.5, outside={1})
    (r,) = rows()
    assert r.status == "closed"
    assert r.exit_at == at(59.5)  # последний кадр в зоне
    assert machine.sessions == []


def test_detection_gap_does_not_interrupt_entry(machine):
    run(machine, 0, 4, {1: BOX})
    run(machine, 4, 7)  # трекер не выдал трек: пропуск детекции
    run(machine, 7, 10.5, {1: BOX})
    (r,) = rows()
    assert r.entry_at == at(0)


def test_track_outside_interrupts_entry(machine):
    run(machine, 0, 6, {1: BOX})
    run(machine, 6, 6.5, outside={1})  # трек выдан вне зоны
    run(machine, 6.5, 12, {1: BOX})
    assert rows() == []
    run(machine, 12, 17, {1: BOX})
    assert rows()[0].entry_at == at(6.5)


def test_occlusion_relinks_by_iou(machine):
    run(machine, 0, 30, {1: BOX})
    run(machine, 30, 35)  # машина проехала перед стоящей: трек 1 пропал в зоне
    shifted = (505.0, 302.0, 706.0, 455.0)
    run(machine, 35, 70, {2: shifted})  # новый трек на том же месте
    (r,) = rows()
    assert r.status == "active"
    assert machine.sessions[0].track_id == 2
    run(machine, 70, 95, outside={2})
    (r,) = rows()
    assert r.status == "closed" and r.exit_at == at(69.5)


def test_left_on_view_and_other_car_takes_place(machine):
    run(machine, 0, 30, {1: BOX})
    run(machine, 30, 32, outside={1})  # уехала на виду
    run(machine, 32, 43, {2: BOX})  # другая машина встала на то же место до истечения exit_confirm_sec
    first, second = rows()
    assert second.entry_at == at(32) and second.status == "active"
    run(machine, 43, 60, {2: BOX})
    first, second = rows()
    assert first.status == "closed" and first.exit_at == at(29.5)
    assert second.status == "active"


def test_same_track_returns_before_exit_confirm(machine):
    run(machine, 0, 30, {1: BOX})
    run(machine, 30, 40, outside={1})
    run(machine, 40, 60, {1: BOX})  # тот же трек снова в зоне
    (r,) = rows()
    assert r.status == "active"
    assert machine.sessions[0].parked


def test_closed_track_can_open_new_session(machine):
    run(machine, 0, 30, {1: BOX})
    run(machine, 30, 52, outside={1})
    assert rows()[0].status == "closed"
    run(machine, 52, 63, {1: BOX})  # трекер вернул машине прежний ID
    assert [r.status for r in rows()] == ["closed", "active"]


def test_restart_does_not_duplicate(zone_ids):
    m = ZoneMachine(*zone_ids)
    run(m, 0, 30, {1: BOX})
    m.save("Asia/Almaty")
    # перезапуск worker: новый автомат, трекер начинает номера заново
    m2 = ZoneMachine(*zone_ids)
    assert len(m2.sessions) == 1 and m2.sessions[0].track_id is None
    run(m2, 31, 60, {1: (502.0, 301.0, 701.0, 452.0)})
    (r,) = rows()
    assert r.status == "active" and m2.sessions[0].track_id == 1 and m2.candidates == {}


def test_restart_after_long_downtime_keeps_parked_car(zone_ids):
    m = ZoneMachine(*zone_ids)
    run(m, 0, 30, {1: BOX})
    m.save("Asia/Almaty")
    m2 = ZoneMachine(*zone_ids)
    # простой worker 2 часа — дольше exit_confirm_sec; машина на месте
    run(m2, 7200, 7203)  # первые кадры без трека (трекер ещё не выдал)
    run(m2, 7203, 7260, {5: BOX})
    (r,) = rows()
    assert r.status == "active"


def test_car_left_during_downtime(zone_ids):
    m = ZoneMachine(*zone_ids)
    run(m, 0, 30, {1: BOX})
    m.save("Asia/Almaty")  # last_seen_at = 29,5 с, кандидат кадра выезда на диске
    saved = rows()[0]
    candidate = data_dir() / saved.exit_frame_path
    before = candidate.read_bytes()
    m2 = ZoneMachine(*zone_ids)
    run(m2, 7200, 7219.5)
    assert rows()[0].status == "active"  # отсчёт выезда — с первого кадра после старта
    run(m2, 7219.5, 7221)
    (r,) = rows()
    assert r.status == "closed" and r.exit_at == at(29.5)
    assert r.exit_frame_path == saved.exit_frame_path and candidate.read_bytes() == before


def test_state_saved_every_5_seconds(machine):
    run(machine, 0, 10.5, {1: BOX})
    opened_seen = rows()[0].last_seen_at
    run(machine, 10.5, 10.5 + SAVE_STATE_SEC + 1, {1: (510.0, 300.0, 710.0, 450.0)})
    r = rows()[0]
    assert r.last_seen_at > opened_seen
    assert r.last_bbox == [510.0, 300.0, 710.0, 450.0]


def test_entry_and_exit_frames_have_stamp(machine):
    run(machine, 0, 10.5, {1: BOX})
    r = rows()[0]
    assert r.entry_frame_path == frame_path(r.id, at(0), "entry") == f"frames/2026/12/05/s{r.id:06d}_entry.jpg"
    entry = cv2.imread(str(data_dir() / r.entry_frame_path))
    assert entry.shape == IMG.shape
    assert (entry[5:40, 5:300] < 30).mean() > 0.4  # чёрная плашка с датой и камерой в углу
    x1, y1, x2, y2 = (int(v) for v in BOX)
    edge = entry[y1, x1 + 20:x2 - 20]
    assert (edge[:, 2] > 180).all() and (edge[:, 1] < 80).all()  # красная рамка машины


def test_free_places_follow_sessions(machine, zone_ids):
    cid, zid = zone_ids
    run(machine, 0, 10.5, {1: BOX})
    with db.session() as s:
        assert load_zones(s)[cid][0].free == 2


# --- трекер и зона ---

def test_iou():
    assert iou(BOX, BOX) == 1.0
    assert iou(BOX, (800, 300, 900, 400)) == 0.0
    assert iou((0, 0, 10, 10), (5, 0, 15, 10)) == pytest.approx(1 / 3)


def test_tracker_keeps_id_and_buffer():
    tr = VehicleTracker(fps=2)
    det = Detection(*BOX, 0.9, "car")
    ids = set()
    for i in range(6):
        moved = Detection(BOX[0] + i * 3, BOX[1], BOX[2] + i * 3, BOX[3], 0.9, "car")
        ids.update(t.id for t in tr.update([moved]))
    assert len(ids) == 1
    for _ in range(8):  # 4 с без детекции — меньше буфера 10 с
        assert tr.update([]) == []
    (t,) = tr.update([Detection(BOX[0] + 18, BOX[1], BOX[2] + 18, BOX[3], 0.9, "car")])
    assert t.id in ids and t.detection.label == "car" and t.index == 0
    assert tr._bt.max_time_lost == 20  # 10 с при 2 кадрах/с
    assert det.bbox == BOX


# Рамки детектора на демо-ролике, 2 кадра/с: Toyota KR642LU стоит вдали, затем подъезжает к камере
# (рамка растёт втрое за 4 с), рядом — машины на заднем плане. Раньше трек пропадал с 304,0 по 308,0 с.
TOYOTA = [(571, 0, 1081, 121)] * 6 + [
    (525, 0, 1078, 124), (406, 0, 948, 136), (334, 0, 846, 152), (283, 0, 763, 168), (245, 0, 694, 180),
    (225, 0, 653, 188), (225, 0, 641, 190), (225, 0, 638, 193), (226, 0, 622, 196), (231, 0, 583, 205),
    (246, 0, 561, 220), (232, 0, 547, 249), (219, 3, 558, 294), (213, 15, 559, 334), (222, 29, 576, 362),
    (221, 45, 578, 379), (223, 35, 583, 386), (222, 45, 582, 384), (223, 42, 574, 384), (223, 42, 585, 384)]
BACKGROUND = {8: (1101, 0, 1279, 94), 9: (983, 0, 1278, 96), 10: (801, 0, 1277, 106), 11: (643, 0, 1238, 110),
              12: (619, 0, 1100, 106), 13: (617, 0, 883, 111), 17: (931, 0, 1151, 102), 18: (627, 0, 1121, 109),
              19: (464, 0, 858, 110), 24: (956, 0, 1277, 100), 25: (619, 0, 1143, 110)}


def test_tracker_keeps_car_whose_box_grows_fast():
    tr = VehicleTracker(fps=2)
    ids = []
    for k, box in enumerate(TOYOTA):
        dets = [Detection(*box, 0.93, "car")]
        if k in BACKGROUND:
            dets.append(Detection(*BACKGROUND[k], 0.8, "car"))
        car = [t for t in tr.update(dets) if t.index == 0]
        assert len(car) == 1, f"кадр {k}: трек машины не выдан"
        assert car[0].detection.bbox == box
        ids.append(car[0].id)
    assert len(set(ids)) == 1


def test_match_tracks_pairs_each_box_once():
    dets = [(0, 0, 100, 100), (200, 0, 300, 100), (600, 0, 700, 100)]
    tracks = [(210, 0, 310, 100), (-40, 0, 60, 100), (0, 0, 120, 100)]
    # рамка 0 ближе к треку 2 (IoU 0.83), чем к треку 1 (0.43); рамке 2 трека нет
    assert match_tracks(dets, tracks) == [(0, 2), (1, 0)]
    assert match_tracks(dets, [(0, 0, 100, 950)]) == [(0, 0)]  # IoU 0.105 ≥ 0.1
    assert match_tracks(dets, [(0, 0, 100, 1100)]) == []  # IoU 0.091 < 0.1
    assert match_tracks([], tracks) == [] and match_tracks(dets, []) == []


def test_zone_checker_uses_bottom_center():
    poly = [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6]]  # 512..768 × 288..432 при 1280×720
    checker = ZoneChecker()
    top_inside = Track(1, Detection(560, 300, 700, 500, 0.9, "car"), 0)  # верх в зоне, низ ниже зоны
    bottom_inside = Track(2, Detection(560, 200, 700, 400, 0.9, "car"), 1)  # нижний центр (630, 400) в зоне
    assert checker.inside(poly, [top_inside, bottom_inside], 1280, 720) == [False, True]
    assert checker.inside(poly, [], 1280, 720) == []


def test_assign_zones_one_zone_per_track():
    from worker.main import ZoneConfig
    square = ((0.3, 0.3), (0.7, 0.3), (0.7, 0.9), (0.3, 0.9))
    zones = [ZoneConfig(1, 1, square, 3, 3), ZoneConfig(2, 1, square, 3, 3)]
    tracks = [Track(7, Detection(*BOX, 0.9, "car"), 0), Track(8, Detection(0, 0, 100, 100, 0.9, "car"), 1)]
    out = assign_zones(tracks, zones, ZoneChecker(), 1280, 720)
    assert out == {1: {7: BOX}, 2: {}}


# --- конвейер ---

class FakeSource:
    def __init__(self):
        self.seq = 0
        self.is_online = True
        self.frame = None

    def push(self, t: float):
        from worker.video_source import Frame
        self.seq += 1
        self.frame = Frame(image=IMG, seq=self.seq, captured_at=at(t), monotonic=0.0)

    def latest(self):
        return self.frame

    def online(self):
        return self.is_online


def test_pipeline_opens_and_restores_after_offline(zone_ids):
    cid, zid = zone_ids
    p = Pipeline(lambda frame: [Detection(*BOX, 0.9, "car")])
    p.settings = dict(SETTINGS, enter_confirm_sec=3, exit_confirm_sec=2)
    p.reload_zones()
    src = FakeSource()
    from worker.main import CameraState
    p.states[cid] = CameraState()
    t = 0.0
    while t < 5:
        src.push(t)
        p.process_camera(cid, src)
        t += STEP
    (r,) = rows()
    assert r.status == "active"
    assert isinstance(p.tracking[cid], CameraTracking)
    src.is_online = False  # камера пропала: состояние сохранено, трекинг сброшен
    p.process_camera(cid, src)
    assert cid not in p.tracking
    src.is_online = True
    for k in range(10):  # машина на месте: стоянка привязана заново, дубля нет
        src.push(100 + k * STEP)
        p.process_camera(cid, src)
    (r,) = rows()
    assert r.status == "active"
    assert p.tracking[cid].machines[zid].sessions[0].parked
    assert (data_dir() / "live" / f"cam{cid}.jpg").is_file()


def test_pipeline_new_tracker_on_fps_change(zone_ids):
    cid, _ = zone_ids
    p = Pipeline(lambda frame: [])
    first = p.camera_tracking(cid)
    assert p.camera_tracking(cid) is first
    p.process_fps = 4
    second = p.camera_tracking(cid)
    assert second is not first and second.tracker.fps == 4


def _set_zone_enabled(zid, enabled):
    with db.session() as s:
        s.get(Zone, zid).enabled = enabled
        s.commit()


def test_zone_deleted_while_car_parked_closes_session(zone_ids):
    cid, zid = zone_ids
    p = Pipeline(lambda frame: [Detection(*BOX, 0.9, "car")])
    p.settings = dict(SETTINGS, enter_confirm_sec=3, exit_confirm_sec=2)
    p.reload_zones()
    src = FakeSource()
    from worker.main import CameraState
    p.states[cid] = CameraState()
    for k in range(12):  # 6 с в зоне: стоянка открыта
        src.push(k * STEP)
        p.process_camera(cid, src)
    assert rows()[0].status == "active"
    _set_zone_enabled(zid, False)  # администратор удалил зону
    p.reload_zones()
    (r,) = rows()
    assert r.status == "closed" and r.exit_at == at(5.5)  # последний кадр машины в зоне
    assert (data_dir() / r.exit_frame_path).is_file()
    assert zid not in p.tracking[cid].machines
    src.push(6.0)
    p.process_camera(cid, src)  # удалённая зона больше не создаёт стоянок
    assert len(rows()) == 1


def test_zone_deleted_while_worker_stopped_closes_session(zone_ids):
    cid, zid = zone_ids
    with db.session() as s:
        s.add(ParkingSession(zone_id=zid, camera_id=cid, status="active", entry_at=at(0), last_seen_at=at(40),
                             exit_frame_path="frames/2026/12/05/s000001_exit.jpg"))
        s.commit()
    _set_zone_enabled(zid, False)
    Pipeline(lambda frame: []).reload_zones()
    (r,) = rows()
    assert (r.status, r.exit_at, r.exit_frame_path) == ("closed", at(40), "frames/2026/12/05/s000001_exit.jpg")


def test_active_session_of_enabled_zone_is_kept_on_reload(zone_ids):
    cid, zid = zone_ids
    with db.session() as s:
        s.add(ParkingSession(zone_id=zid, camera_id=cid, status="active", entry_at=at(0), last_seen_at=at(40)))
        s.commit()
    Pipeline(lambda frame: []).reload_zones()
    assert rows()[0].status == "active"
