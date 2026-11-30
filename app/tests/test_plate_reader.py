"""Чтение номеров, записи распознаваний и номер стоянки."""

from datetime import datetime, timedelta

import cv2
import numpy as np
import pytest

from core import db, plates
from core.config import data_dir
from core.models import Camera, ParkingSession, Recognition, Zone
from tools.eval_ocr import char_accuracy, levenshtein, report, evaluate, single_crop_result
from worker.detector import Detection, session_options
from worker.main import CameraState, Pipeline
from worker.plate_reader import (
    PlateRead, PlateReader, PlateTracks, Reading, Votes, make_reading, read_candidates, usable, vehicle_crop_box,
)
from worker.sessions import ZoneMachine
from worker.tracker import Track

T0 = datetime(2026, 12, 5, 9, 0, 0)
IMG = np.full((720, 1280, 3), 90, dtype=np.uint8)
BOX = (500.0, 300.0, 700.0, 450.0)
SETTINGS = {"enter_confirm_sec": 10, "exit_confirm_sec": 20, "timezone": "Asia/Almaty"}
STEP = 0.5


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def R(text: str, conf: float = 0.95) -> Reading:
    return Reading(text, conf, plates.check(text).valid)


def plate_read(*texts, conf=0.95, area_w=100) -> PlateRead:
    return PlateRead([R(t, conf) for t in texts], (550, 400, 550 + area_w, 430), np.zeros((30, area_w, 3), np.uint8))


def track(tid: int, bbox=BOX, index: int = 0) -> Track:
    return Track(tid, Detection(*bbox, 0.9, "car"), index)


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


def sessions():
    with db.session() as s:
        return list(s.query(ParkingSession).order_by(ParkingSession.id))


def recognitions():
    with db.session() as s:
        return list(s.query(Recognition).order_by(Recognition.id))


# --- прочтение и голосование ---

def test_reading_confidence_skips_pad_chars_and_corrects_new_format():
    r = make_reading("191AV002_", [0.9, 0.9, 0.9, 0.8, 0.8, 0.5, 0.9, 0.9, 0.01])
    assert r.text == "191AVO02" and r.valid  # исправление похожих символов по позиции
    assert r.confidence == pytest.approx((0.9 * 5 + 0.8 * 2 + 0.5) / 8)
    assert make_reading("____", [0.9] * 4) is None


def test_invalid_reading_gets_weight_03():
    assert R("191AVO02", 0.9).vote == pytest.approx(0.9)
    assert R("KMI77EV", 0.9).vote == pytest.approx(0.27)  # польский номер вне шаблонов РК


def test_result_needs_three_reads():
    v = Votes()
    v.add(R("191AVO02"))
    v.add(R("191AVO02"))
    assert v.result().status == "unrecognized"
    assert v.result().confidence == pytest.approx(0.95) and v.result().leader == "191AVO02"
    v.add(R("191AVO02"))
    res = v.result()
    assert (res.plate, res.status, res.reads_count) == ("191AVO02", "recognized", 3)


def test_leader_is_max_vote_sum_not_count():
    v = Votes()
    for _ in range(3):
        v.add(R("KMI77EV", 0.95))  # 3 × 0.285 = 0.855
    v.add(R("056AF11", 0.9))  # 0.9 — больше, но 1 прочтение
    assert v.leader()[0] == "056AF11"
    assert v.result().status == "unrecognized"


def test_foreign_plate_recognized_only_with_high_confidence():
    high, low = Votes(), Votes()
    for _ in range(3):
        high.add(R("KMI77EV", 0.96))
        low.add(R("KMI77EV", 0.85))
    assert (high.result().plate, high.result().status) == ("KMI77EV", "recognized")
    assert (low.result().plate, low.result().status) == (None, "unrecognized")


def test_leader_needs_twice_the_votes_of_runner_up():
    """Замер 26.11.2026: спорный мелкий номер (перевес 1,1–1,4) не принимается."""
    close, clear = Votes(), Votes()
    for v in (close, clear):
        for _ in range(3):
            v.add(R("703SA01", 0.86))
    close.add(R("703BPA01", 0.95))
    close.add(R("703BPA01", 0.95))  # 2.58 против 1.90
    clear.add(R("703BPA01", 0.95))  # 2.58 против 0.95
    assert (close.result().plate, close.result().status, close.result().leader) == (None, "unrecognized", "703SA01")
    assert clear.result().plate == "703SA01"
    assert close.result(min_reads=0).plate == "703SA01"  # одиночный кроп при измерении точности — без порога


def test_valid_plate_needs_confidence_085():
    """Замер 29.11.2026: на размытом номере одна OCR выдумывает правдоподобный номер
    старого образца с уверенностью 0,36–0,83 (`P406FV`), вторая молчит — такой номер не принимается."""
    blurred, clear = Votes(), Votes()
    for _ in range(5):
        blurred.add(R("P406FV", 0.83))
        clear.add(R("P406FV", 0.85))
    assert (blurred.result().plate, blurred.result().status, blurred.result().leader) == (None, "unrecognized", "P406FV")
    assert (clear.result().plate, clear.result().status) == ("P406FV", "recognized")
    assert not usable(R("P406FV", 0.83)) and usable(R("P406FV", 0.85))  # очередь чтения: вторая группа


def test_short_plate_outside_templates_not_accepted():
    """Проверка 29.11.2026 на демо-ролике: у проезжающей машины первые символы номера смазаны,
    обе OCR 34 раза уверенно читали обрывок `8031`. Вне шаблонов РК номер короче 5 символов не принимается."""
    fragment, five = Votes(), Votes()
    for _ in range(34):
        fragment.add(R("8031", 0.976))
    for _ in range(5):
        five.add(R("190AV", 0.95))
    assert (fragment.result().plate, fragment.result().status, fragment.result().leader) == (None, "unrecognized", "8031")
    assert (five.result().plate, five.result().status) == ("190AV", "recognized")
    assert single_crop_result([R("8031", 0.976), R("8031", 0.97)]) is None  # и на одиночном кропе
    assert not usable(R("8031", 0.976)) and usable(R("190AV", 0.95))  # очередь чтения: вторая группа
    # хвост номера нового образца без цифр (цифры не попали в кадр) — тоже обрывок
    tail = Votes()
    for _ in range(5):
        tail.add(R("AMX09", 0.95))
    assert tail.result().status == "unrecognized" and not usable(R("AMX09", 0.95))
    assert plates.region_tail("AMX09") and not plates.region_tail("UN091") and not plates.region_tail("KMI77EV")


def read_once(v: Votes, readings, width=80) -> Votes:
    for r in readings:
        v.add(r)
    v.confirm(readings, width)
    return v


def test_plate_confirmed_on_one_read():
    """Замер 29.11.2026 на видео из Караганды: камера проходит мимо стоящей машины и читает номер 1–2 раза.
    Номер, который обе модели подтвердили на одном чтении, принимается без 3 прочтений."""
    one = read_once(Votes(), [R("706ANZ09", 0.97), R("106ANZ09", 0.74)])  # вторая модель — отличие в 1 символе
    assert (one.result().plate, one.result().status) == ("706ANZ09", "recognized")
    assert one.result().confidence == pytest.approx(0.97)
    same = read_once(Votes(), [R("859ARB09", 0.995), R("859ARB09", 0.99)])
    assert same.result().plate == "859ARB09"
    both = read_once(Votes(), [R("899HHA09", 0.955), R("899WHA09", 0.997)])  # оба проходят — более уверенный
    assert both.confirmed == {"899WHA09"} and both.result().plate == "899WHA09"
    # спор об одном символе, перевеса вдвое нет: решает подтверждение
    dispute = Votes()
    for _ in range(3):
        read_once(dispute, [R("101QAA09", 0.99), R("101OAA09", 0.96)])
    assert dispute.result().plate == "101QAA09"


def test_plate_not_confirmed():
    weak = read_once(Votes(), [R("706ANZ09", 0.94), R("706ANZ09", 0.94)])  # ниже 0.95
    far = read_once(Votes(), [R("706ANZ09", 0.97), R("106AMZ09", 0.9)])  # отличие в 2 символах
    alone = read_once(Votes(), [R("706ANZ09", 0.99)])  # вторая модель ничего не прочла
    small = read_once(Votes(), [R("Z585LHM", 0.997), R("Z505LHM", 0.85)], width=43)  # мельче 60 пикселей
    narrow = read_once(Votes(), [R("Z124OTM", 0.98), R("Z124OTH", 0.94)], width=55)  # 55 пикселей, на кадре Z724OTH
    other = read_once(Votes(), [R("KMI77EV", 0.99), R("KMI77EV", 0.99)])  # вне шаблонов РК
    for v in (weak, far, alone, small, narrow, other):
        assert v.result().status == "unrecognized"
    assert not small.confirmed and not other.confirmed
    # подтверждены два разных номера (в треке две машины) — номер не выбирается
    two = read_once(read_once(Votes(), [R("706ANZ09", 0.97), R("706ANZ09", 0.97)]),
                    [R("317ASE09", 0.97), R("317ASE09", 0.97)])
    assert two.result().status == "unrecognized"
    # у непохожего текста больше половины голосов подтверждённого: номер не выбирается
    crowded = read_once(Votes(), [R("706ANZ09", 0.97), R("706ANZ09", 0.97)])
    for _ in range(2):
        crowded.add(R("579ARP09", 0.98))
    assert crowded.result().status == "unrecognized"
    # одиночный кроп при замере точности правилом не затрагивается
    assert read_once(Votes(), [R("706ANZ09", 0.97), R("106ANZ09", 0.74)]).result(min_reads=0).plate == "706ANZ09"


def test_confirmation_merged_for_session():
    a = read_once(Votes(), [R("706ANZ09", 0.97), R("106ANZ09", 0.74)])
    b = Votes()
    b.add(R("706ANZ09", 0.9))
    m = Votes.merged([a, b])
    assert m.confirmed == {"706ANZ09"} and m.result().plate == "706ANZ09"


def test_add_read_confirms_by_crop_width():
    tracks = PlateTracks(1)
    img = np.zeros((720, 1280, 3), np.uint8)
    tracks.add_read(1, at(0), img, BOX, plate_read("706ANZ09", "706ANZ09", conf=0.97, area_w=60), "Asia/Almaty")
    tracks.add_read(2, at(0), img, BOX, plate_read("706ANZ09", "706ANZ09", conf=0.97, area_w=40), "Asia/Almaty")
    assert tracks.result(1).plate == "706ANZ09"
    assert tracks.result(2).status == "unrecognized"


def test_single_crop_has_no_read_threshold():
    assert single_crop_result([R("191AVO02", 0.9), None]) == "191AVO02"
    assert single_crop_result([R("191AVO02", 0.7), None]) is None  # по шаблону, но уверенность < 0.85
    assert single_crop_result([R("0007AA", 0.8), R("SA0007A", 0.6)]) is None  # вне шаблонов, < 0.9
    assert single_crop_result([R("704EA02", 0.95), R("704FA02", 0.9)]) == "704EA02"


def test_votes_merge_and_settled():
    a, b = Votes(), Votes()
    for _ in range(6):
        a.add(R("191AVO02"))
    for _ in range(4):
        b.add(R("191AVO02"))
    assert not a.settled()
    m = Votes.merged([a, b])
    assert m.count == 10 and m.settled() and m.by_text["191AVO02"].count == 10
    for _ in range(15):
        b.add(R("056AF11"))  # 14.25 против 9.5: у лидера 60% суммы голосов — не устоялся
    m = Votes.merged([a, b])
    assert m.leader()[0] == "056AF11" and not m.settled()


# --- бюджет чтения и подъезжающие треки ---

def test_pick_fewest_reads_and_interval():
    p = PlateTracks(1)
    t1, t2 = track(1), track(2, (100, 100, 200, 200), 1)
    assert p.pick(at(0), [t1, t2]).id == 1
    p.add_read(1, at(0), IMG, t1.bbox, plate_read("191AVO02", "191AVO02"), "Asia/Almaty")
    assert p.pick(at(0.5), [t1, t2]).id == 2  # у трека 2 меньше прочтений
    p.add_read(2, at(0.5), IMG, t2.bbox, None, "Asia/Almaty")  # номер не найден: чтение всё равно было
    assert p.pick(at(0.9), [t1, t2]) is None  # оба читались меньше секунды назад
    assert p.pick(at(1.0), [t1, t2]).id == 1


def run_queue(p, tracks, cycles, read_for):
    """Цикл раз в 0,5 с, одно чтение за цикл; read_for(id) — результат чтения трека."""
    picked = []
    for k in range(cycles):
        t = p.pick(at(k * 0.5), tracks)
        if t is None:
            continue
        picked.append(t.id)
        p.add_read(t.id, at(k * 0.5), IMG, t.bbox, read_for(t.id), "Asia/Almaty")
    return picked


def test_track_without_plate_does_not_starve_others():
    """Трек с ненайденным номером не забирает чтения у машины с читаемым номером, а сам читается
    в свободных циклах (камера без зон, много машин в кадре)."""
    p = PlateTracks(1)
    tracks = [track(1), track(2, (100, 100, 140, 130), 1), track(3, (900, 100, 940, 130), 2)]
    picked = run_queue(p, tracks, 12, lambda tid: plate_read("191AVO02", "191AVO02") if tid == 1 else None)
    # новые треки читаются по разу, дальше машина с номером — каждую секунду, пока номер не устоялся
    assert picked == [1, 2, 3, 1, 2, 1, 3, 1, 2, 1, 3, 2]
    assert p.tracks[2].votes.count == 0 and p.tracks[1].votes.settled()
    assert p.result(1).status == "recognized"


def test_readable_plate_read_every_second_among_many_far_cars():
    """Замер 26.11.2026: 10–15 машин в кадре видеорегистратора. Дальние машины
    с мусорными прочтениями (вне шаблонов, уверенность < 0.9) не отнимают чтения у ближней."""
    p = PlateTracks(1)
    far = [track(i, (100 * i, 100, 100 * i + 40, 130), i) for i in range(2, 12)]
    near = track(1)
    garbage = plate_read("1111", "HX1832", conf=0.4)
    picked = run_queue(p, [near] + far, 30, lambda tid: plate_read("315MTA01") if tid == 1 else garbage)
    # первый круг — каждый новый трек по разу, затем ближняя машина каждую секунду (при очереди
    # по кругу — раз в 5,5 с), дальние — в свободных циклах; после 10 прочтений номер устоялся
    assert picked == [1, *range(2, 12), 1, 2, 1, 3, 1, 4, 1, 5, 1, 6, 1, 7, 1, 8, 1, 9, 1, 10, 11]
    assert p.result(1).plate == "315MTA01"


def test_unusable_track_returns_to_first_group_after_usable_read():
    p = PlateTracks(1)
    t1, t2 = track(1), track(2, (100, 100, 200, 200), 1)
    p.add_read(1, at(0), IMG, t1.bbox, None, "Asia/Almaty")  # номер не найден
    p.add_read(2, at(0), IMG, t2.bbox, plate_read("191AVO02", "191AVO02"), "Asia/Almaty")
    assert p.pick(at(1), [t1, t2]).id == 2
    p.add_read(1, at(1.5), IMG, t1.bbox, plate_read("KMI77EV", "KMI77EV", conf=0.95), "Asia/Almaty")
    assert p.tracks[1].last_usable  # номер вне шаблонов, но уверенность ≥ 0.9 — годное прочтение
    p.add_read(2, at(1.5), IMG, t2.bbox, plate_read("191AVO02", "191AVO02"), "Asia/Almaty")
    assert p.pick(at(2.5), [t1, t2]).id == 1  # снова в первой группе, у трека 1 меньше чтений


def test_settled_track_read_every_10_seconds():
    p = PlateTracks(1)
    t = track(1)
    for k in range(5):
        p.add_read(1, at(k), IMG, t.bbox, plate_read("191AVO02", "191AVO02"), "Asia/Almaty")
    assert p.tracks[1].votes.settled()
    assert p.pick(at(5), [t]) is None
    assert p.pick(at(13.9), [t]) is None
    assert p.pick(at(14), [t]).id == 1


def test_read_candidates_in_zone_and_approaching():
    from worker.main import ZoneConfig
    z = ZoneConfig(1, 1, ((0.4, 0.4), (0.6, 0.4), (0.6, 0.8), (0.4, 0.8)), 2, 2)
    near = track(1, (300, 300, 450, 500))  # нижний центр (375, 500): 137 px левее зоны (≤ 0,15 × 1280 = 192)
    far = track(2, (0, 0, 120, 200), 1)
    inside = track(3, (560, 300, 700, 500), 2)
    assert [t.id for t in read_candidates([near, far, inside], [z], {3}, 1280, 720)] == [1, 3]


def test_camera_without_zones_reads_every_track():
    """Камера без зон только распознаёт номера: кандидаты — все треки."""
    tracks = [track(1, (300, 300, 450, 500)), track(2, (0, 0, 120, 200), 1)]
    assert [t.id for t in read_candidates(tracks, (), set(), 1280, 720)] == [1, 2]
    assert read_candidates([], (), set(), 1280, 720) == []


def test_vehicle_crop_box_margin_clipped():
    assert vehicle_crop_box((100, 100, 300, 200), 1280, 720) == (80, 90, 320, 210)
    assert vehicle_crop_box((0, 0, 100, 100), 1280, 720)[:2] == (0, 0)


# --- записи распознаваний ---

def test_record_created_when_track_finished(zone_ids):
    cid, _ = zone_ids
    p = PlateTracks(cid)
    t = track(1)
    for k in range(4):
        p.add_read(1, at(k), IMG, t.bbox, plate_read("191AVO02", "191AVO02", area_w=60 + 10 * k), "Asia/Almaty")
        p.observe(at(k), [t])
        p.maintain(at(k))
    assert recognitions() == []  # трек жив, 60 с ещё не прошло
    p.maintain(at(13.5))  # трекер не выдаёт трек больше 10 с
    (r,) = recognitions()
    assert (r.plate, r.plate_status, r.reads_count, r.camera_id) == ("191AVO02", "recognized", 8, cid)
    assert r.track_uid == f"{p.run_id}-1" and r.plate_confidence == pytest.approx(0.95)
    assert r.captured_at == at(3)  # лучший кадр — наибольшая площадь рамки номера
    assert r.vehicle_frame_path == f"frames/2026/12/05/r{r.id:06d}_vehicle.jpg"
    assert (data_dir() / r.vehicle_frame_path).is_file() and (data_dir() / r.plate_crop_path).is_file()
    assert p.tracks == {}


def test_track_without_reads_creates_no_record(zone_ids):
    p = PlateTracks(zone_ids[0])
    p.add_read(1, at(0), IMG, BOX, None, "Asia/Almaty")
    p.maintain(at(20))
    assert recognitions() == [] and p.tracks == {}


def test_record_after_60_seconds_and_updates_every_5(zone_ids):
    p = PlateTracks(zone_ids[0])
    t = track(1)
    tt = 0.0
    while tt < 60:
        if tt % 1 == 0:
            p.add_read(1, at(tt), IMG, t.bbox, plate_read("191AVO02", conf=0.9), "Asia/Almaty")
        p.observe(at(tt), [t])
        p.maintain(at(tt))
        tt += STEP
    assert recognitions() == []
    p.maintain(at(60))
    (r,) = recognitions()
    n = r.reads_count
    p.add_read(1, at(61), IMG, t.bbox, plate_read("191AVO02", conf=0.9), "Asia/Almaty")
    p.observe(at(61), [t])
    p.maintain(at(61))
    assert recognitions()[0].reads_count == n  # обновление — раз в 5 с
    p.maintain(at(65))
    assert recognitions()[0].reads_count == n + 1


# --- номер стоянки ---

def run(m, plates_, start, end, inside=None, outside=(), reads=None):
    """Кадры с шагом 0,5 с; reads — {трек: текст}: чтение раз в секунду, как в конвейере."""
    t = start
    while t < end - 1e-9:
        for tid, text in (reads or {}).items():
            if t % 1 == 0:
                plates_.add_read(tid, at(t), IMG, BOX, plate_read(text, text), "Asia/Almaty")
        m.update(at(t), IMG, dict(inside or {}), set(outside), SETTINGS, plates_)
        t += STEP
    return t


def test_opening_track_without_reads_gets_record_with_entry_frame(zone_ids):
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    run(m, p, 0, 10.5, {1: BOX})
    (s,) = sessions()
    (r,) = recognitions()
    assert s.recognition_id == r.id
    assert (r.reads_count, r.plate_status, r.plate, r.plate_confidence) == (0, "unrecognized", None, None)
    assert (r.vehicle_frame_path, r.captured_at) == (s.entry_frame_path, s.entry_at)


def test_session_plate_written_while_active_and_final_at_close(zone_ids):
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    run(m, p, 0, 10.5, {1: BOX})
    assert sessions()[0].plate is None
    run(m, p, 10.5, 12.5, {1: BOX}, reads={1: "191AVO02"})  # 2 чтения = 4 прочтения
    s = sessions()[0]
    assert (s.status, s.plate, s.plate_status) == ("active", "191AVO02", "recognized")
    run(m, p, 12.5, 40, {1: BOX})
    run(m, p, 40, 61, outside={1})
    s = sessions()[0]
    assert (s.status, s.plate, s.plate_status) == ("closed", "191AVO02", "recognized")


def test_session_votes_sum_over_relinked_tracks(zone_ids):
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    # польский номер с уверенностью 0.95 ≥ 0.9 — «распознан»
    run(m, p, 0, 11, {1: BOX}, reads={1: "KMI77EV"})
    assert sessions()[0].plate == "KMI77EV"
    run(m, p, 11, 14)  # трек пропал в зоне
    run(m, p, 14, 22, {2: BOX}, reads={2: "056AF11"})  # новый трек привязан по IoU, его голоса — тоже стоянки
    a = m.sessions[0]
    assert a.track_id == 2 and len(a.votes) == 2
    # 16 прочтений 056AF11: 16 × 0.95 = 15.2 против 22 × 0.95 × 0.3 = 6.3, перевес ≥ 2 — номер стоянки сменился
    assert sessions()[0].plate == "056AF11"


def test_reused_track_id_after_close_starts_fresh_plate(zone_ids):
    """Трекер отдал ID уехавшей машины новой машине на том же месте: её номер считается заново,
    запись распознавания — новая, с номером захода в track_uid."""
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    run(m, p, 0, 15, {1: BOX}, reads={1: "191AVO02"})
    run(m, p, 15, 36)  # машина пропала в зоне, через 20 с стоянка закрыта
    first = sessions()[0]
    assert (first.status, first.plate) == ("closed", "191AVO02") and 1 not in p.tracks
    run(m, p, 36, 47, {1: BOX})  # другая машина, тот же ID трека, номер пока не прочитан
    second = sessions()[1]
    assert (second.status, second.plate, second.plate_status) == ("active", None, "unrecognized")
    run(m, p, 47, 50, {1: BOX}, reads={1: "056AF11"})
    assert sessions()[1].plate == "056AF11"
    r1, r2 = recognitions()
    assert (r1.plate, r1.track_uid) == ("191AVO02", f"{p.run_id}-1")
    assert r2.track_uid == f"{p.run_id}-1-2" and second.recognition_id == r2.id


def test_relink_by_plate_after_leaving_on_view(zone_ids):
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    run(m, p, 0, 15, {1: BOX}, reads={1: "191AVO02"})
    run(m, p, 15, 16, outside={1})  # уехала на виду: привязка по IoU запрещена
    assert m.sessions[0].relink_by_iou is False
    other = (520.0, 310.0, 720.0, 460.0)
    for k in range(2):  # новый трек подъезжает: 2 чтения = 4 прочтения того же номера
        p.add_read(2, at(16 + k), IMG, other, plate_read("191AVO02", "191AVO02"), "Asia/Almaty")
    run(m, p, 18, 30, {2: other})
    (s,) = sessions()  # та же стоянка, новой нет
    assert s.status == "active" and m.sessions[0].track_id == 2


def test_restored_session_keeps_plate_until_new_recognized(zone_ids):
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    run(m, p, 0, 15, {1: BOX}, reads={1: "191AVO02"})
    m.save("Asia/Almaty")
    m2, p2 = ZoneMachine(cid, zid), PlateTracks(cid)  # перезапуск worker
    assert m2.sessions[0].plate == "191AVO02"
    run(m2, p2, 100, 101, {5: BOX}, reads={5: "XX1"})  # 2 прочтения мусора после перезапуска
    assert sessions()[0].plate == "191AVO02"
    run(m2, p2, 101, 104, {5: BOX}, reads={5: "056AF11"})
    assert sessions()[0].plate == "056AF11"  # новые голоса дали «распознан»


def test_corrected_plate_not_overwritten(zone_ids):
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    run(m, p, 0, 12, {1: BOX}, reads={1: "191AVO02"})
    with db.session() as s:
        row = s.query(ParkingSession).one()
        row.plate, row.plate_status = "191AVO03", "corrected"
        s.commit()
    run(m, p, 12, 30, {1: BOX}, reads={1: "056AF11"})
    run(m, p, 30, 51, outside={1})
    s = sessions()[0]
    assert (s.status, s.plate, s.plate_status) == ("closed", "191AVO03", "corrected")


def test_correction_saved_between_worker_read_and_write_is_kept(zone_ids):
    """Гонка: оператор сохранил номер после того, как worker прочитал строку, но до его записи."""
    cid, zid = zone_ids
    m, p = ZoneMachine(cid, zid), PlateTracks(cid)
    run(m, p, 0, 12, {1: BOX}, reads={1: "191AVO02"})
    a = m.sessions[0]
    a.plate, a.plate_status = "056AF11", "recognized"  # лидер голосования только что сменился
    with db.session() as worker_s:
        row = worker_s.get(ParkingSession, a.id)  # worker прочитал строку: номер ещё не исправлен
        with db.session() as web_s:
            web_row = web_s.get(ParkingSession, a.id)
            web_row.plate, web_row.plate_status = "191AVO03", "corrected"
            web_s.commit()
        ZoneMachine._apply_plate(worker_s, row, a)
        worker_s.commit()
    s = sessions()[0]
    assert (s.plate, s.plate_status) == ("191AVO03", "corrected")
    assert (a.plate, a.plate_status) == ("191AVO03", "corrected")  # worker перенял исправление


# --- конвейер ---

class FakeReader:
    def __init__(self, text="191AVO02"):
        self.text = text
        self.calls = 0

    def read(self, frame, bbox):
        self.calls += 1
        return plate_read(self.text, self.text)


class FakeSource:
    def __init__(self):
        self.seq = 0
        self.frame = None

    def push(self, t):
        from worker.video_source import Frame
        self.seq += 1
        self.frame = Frame(image=IMG, seq=self.seq, captured_at=at(t), monotonic=0.0)

    def latest(self):
        return self.frame

    def online(self):
        return True


def test_pipeline_reads_once_per_cycle_and_labels_plate(zone_ids):
    cid, zid = zone_ids
    reader = FakeReader()
    p = Pipeline(lambda frame: [Detection(*BOX, 0.9, "car"), Detection(560, 300, 700, 460, 0.8, "car")], reader)
    p.settings = dict(SETTINGS, enter_confirm_sec=3, exit_confirm_sec=2)
    p.reload_zones()
    p.states[cid] = CameraState()
    src = FakeSource()
    src.push(0)
    assert p.process_camera(cid, src, allow_read=False) is False and reader.calls == 0
    for k in range(1, 9):
        src.push(k * STEP)
        p.process_camera(cid, src)
    assert reader.calls == 8  # одно чтение за кадр, два трека по очереди
    tracking = p.tracking[cid]
    tracks = list(tracking.plates.tracks)
    assert len(tracks) == 2 and all(tracking.plates.tracks[t].votes.count == 8 for t in tracks)
    labels = p.plate_labels(tracking, [track(tracks[0])])
    assert labels == {0: "191 AVO 02"}
    s = sessions()
    assert s and s[0].plate == "191AVO02" and s[0].recognition_id is not None


def test_suspend_tracking_finishes_tracks(zone_ids):
    cid, _ = zone_ids
    p = Pipeline(lambda frame: [Detection(*BOX, 0.9, "car")], FakeReader())
    p.settings = SETTINGS
    p.reload_zones()  # читаются только треки в зоне и подъезжающие
    p.states[cid] = CameraState()
    src = FakeSource()
    for k in range(3):
        src.push(k)
        p.process_camera(cid, src)
    assert recognitions() == []
    p.suspend_tracking(cid)
    (r,) = recognitions()
    assert r.plate == "191AVO02" and r.reads_count == 6


# --- модели (настоящие веса из образа) ---

def test_real_models_load_and_find_no_plate_on_blank_frame():
    reader = PlateReader(session_options())
    assert reader.read(IMG, BOX) is None
    each = reader.ocr_each(np.full((30, 100, 3), 200, np.uint8))
    assert len(each) == 2


# --- оценка точности ---

def test_levenshtein_and_char_accuracy():
    assert levenshtein("191AVO02", "191AV002") == 1
    assert char_accuracy("191AV002", "191AVO02") == pytest.approx(7 / 8)
    assert char_accuracy(None, "191AVO02") == 0.0


def test_eval_report_by_category(tmp_path):
    (tmp_path / "plate_crops").mkdir()
    for name in ("a.png", "b.png"):
        cv2.imwrite(str(tmp_path / "plate_crops" / name), np.zeros((20, 60, 3), np.uint8))
    (tmp_path / "labels.csv").write_text("crop,plate,category\na.png,191AVO02,kz_new\nb.png,A553ZYM,kz_old\n")

    class Reader:
        def ocr_each(self, image):
            return [R("191AVO02"), None]

    rows = evaluate(tmp_path, Reader())
    text = report(rows)
    assert "| kz_new | 1 | 1 из 1 |" in text and "| kz_old | 1 | 0 из 1 |" in text
    assert "b.png [kz_old]: A553ZYM → 191AVO02" in text
