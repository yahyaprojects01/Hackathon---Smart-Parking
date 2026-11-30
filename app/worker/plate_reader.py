"""Чтение госномера и записи распознаваний.

Чтение — один проход по треку: детектор номера на кропе машины и обе OCR-модели.
Прочтение — результат одной OCR-модели. Голос прочтения — средняя уверенность по
символам без `_`, ×1.0 для номера по шаблону РК и ×0.3 для остальных. Итог трека —
текст с наибольшей суммой голосов, если за него не меньше 3 прочтений, голосов у него вдвое
больше, чем у следующего текста, и средняя уверенность не ниже порога (0.85 по шаблону РК;
вне шаблонов — 0.9, и текст не короче 5 символов). Иначе номер трека — текст, который обе модели
подтвердили на одном чтении (одна прочла его по шаблону РК с уверенностью от 0.95, вторая — тот же текст
или с отличием в одном символе), если подтверждён только он и голосов у него вдвое больше, чем у непохожих текстов.
"""

import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

from core import plates
from core.config import APP_DIR, data_dir
from core.db import session as db_session
from core.models import Recognition
from worker.live_frame import draw_event_frame, zone_pixels
from worker.tracker import LOST_TRACK_SEC, Track

log = logging.getLogger("worker.plates")

MODELS_DIR = APP_DIR / "models"
PLATE_CONF = 0.4  # порог детектора номера
CROP_MARGIN = 0.10  # запас кропа машины по краям
INVALID_WEIGHT = 0.3  # множитель голоса прочтения вне шаблонов РК
MIN_READS = 3  # прочтений за итоговый номер трека
LEAD_RATIO = 2.0  # голосов у итогового номера — не меньше чем вдвое больше, чем у следующего текста
HIGH_CONF = 0.9  # номер вне шаблонов РК принимается при такой средней уверенности…
MIN_OTHER_LEN = 5  # …и длине: короче — обычно обрывок номера, у которого видна только часть символов (`8031`)
VALID_CONF = 0.85  # номер по шаблону РК — не ниже этой: на размытом номере OCR выдумывает правдоподобный
CONFIRM_CONF = 0.95  # номер подтверждён на одном чтении: одна модель прочла его по шаблону РК не ниже этой…
CONFIRM_MIN_WIDTH = 60  # …а номер в кадре не уже 60 пикселей: на 55 пикселях обе модели уверенно сошлись на неверном `Z124OTM` (на кадре `Z724OTH`)
SETTLED_READS = 10  # номер устоялся: ≥ 10 прочтений
SETTLED_SHARE = 0.7  # …и лидер набрал ≥ 70% суммы голосов
READ_INTERVAL_SEC = 1
SETTLED_INTERVAL_SEC = 10
APPROACH_SHARE = 0.15  # подъезжающий трек: не дальше 0,15 × ширины кадра от зоны
RECORD_AFTER_SEC = 60  # запись распознавания создаётся не позже чем через 60 с жизни трека
FLUSH_SEC = 5  # обновление записей живых треков
BEST_SHOTS_KEPT = 5  # лучшие кадры хранятся для 5 текстов с наибольшей суммой голосов
JPEG_QUALITY = 90

RECOGNIZED = "recognized"
UNRECOGNIZED = "unrecognized"


# --- прочтения и голосование ---

@dataclass(frozen=True)
class Reading:
    """Прочтение одной OCR-модели: нормализованный (и, если нужно, исправленный) текст."""
    text: str
    confidence: float  # средняя по символам без `_`
    valid: bool  # соответствует шаблону ГРНЗ РК

    @property
    def vote(self) -> float:
        return self.confidence * (1.0 if self.valid else INVALID_WEIGHT)


def usable(r: Reading) -> bool:
    """Годное прочтение: может дать статус «распознан»."""
    return acceptable(r.text, r.valid, r.confidence)


def acceptable(text: str, valid: bool, confidence: float) -> bool:
    """Текст с такой уверенностью может стать итоговым номером: по шаблону РК — от 0.85,
    вне шаблонов — от 0.9, не короче MIN_OTHER_LEN символов и не хвост номера нового образца (`AMX09`)."""
    if valid:
        return confidence >= VALID_CONF
    return confidence >= HIGH_CONF and len(text) >= MIN_OTHER_LEN and not plates.region_tail(text)


def one_char_apart(a: str, b: str) -> bool:
    """Тексты одной длины, отличаются не больше чем в одном символе."""
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 1


def confirmed_text(readings: list[Reading], plate_width: int) -> str | None:
    """Текст, подтверждённый обеими моделями на одном чтении: одна прочла его по шаблону РК с уверенностью
    от CONFIRM_CONF, вторая — тот же текст или с отличием в одном символе; номер не уже CONFIRM_MIN_WIDTH.
    Если условие проходят оба прочтения — более уверенное (`899WHA09` 0,997 против `899HHA09` 0,955)."""
    if len(readings) != 2 or plate_width < CONFIRM_MIN_WIDTH:
        return None
    ok = [r for r, other in zip(readings, reversed(readings))
          if r.valid and r.confidence >= CONFIRM_CONF and one_char_apart(r.text, other.text)]
    return max(ok, key=lambda r: r.confidence).text if ok else None


def make_reading(raw: str, char_probs, pad_char: str = "_") -> Reading | None:
    """Прочтение из сырого вывода OCR (с символами заполнения). Пустой текст — не прочтение."""
    raw = raw or ""
    probs = [float(p) for ch, p in zip(raw, char_probs) if ch != pad_char]
    checked = plates.check(raw)
    if not checked.text:
        return None
    confidence = sum(probs) / len(probs) if probs else 0.0
    return Reading(checked.text, confidence, checked.valid)


@dataclass
class Tally:
    votes: float = 0.0
    count: int = 0
    conf_sum: float = 0.0
    valid: bool = False

    @property
    def mean_confidence(self) -> float:
        return self.conf_sum / self.count if self.count else 0.0


@dataclass(frozen=True)
class PlateResult:
    plate: str | None  # None — «номер не распознан»
    status: str  # recognized, unrecognized
    confidence: float | None  # средняя уверенность прочтений лидера; None при 0 прочтений
    reads_count: int  # число прочтений в голосовании
    leader: str | None  # текст с наибольшей суммой голосов


class Votes:
    """Голоса за тексты номера: у трека — его прочтения, у стоянки — сумма треков."""

    def __init__(self):
        self.by_text: dict[str, Tally] = {}
        self.count = 0
        self.total = 0.0
        self.confirmed: set[str] = set()  # тексты, подтверждённые обеими моделями на одном чтении

    def confirm(self, readings: list[Reading], plate_width: int) -> None:
        """Учесть подтверждение чтения (прочтения уже добавлены через add)."""
        text = confirmed_text(readings, plate_width)
        if text is not None:
            self.confirmed.add(text)

    def add(self, r: Reading) -> None:
        t = self.by_text.setdefault(r.text, Tally(valid=r.valid))
        t.votes += r.vote
        t.count += 1
        t.conf_sum += r.confidence
        self.count += 1
        self.total += r.vote

    @classmethod
    def merged(cls, parts) -> "Votes":
        out = cls()
        for v in parts:
            for text, t in v.by_text.items():
                m = out.by_text.setdefault(text, Tally(valid=t.valid))
                m.votes += t.votes
                m.count += t.count
                m.conf_sum += t.conf_sum
            out.count += v.count
            out.total += v.total
            out.confirmed |= v.confirmed
        return out

    def leader(self) -> tuple[str, Tally] | None:
        if not self.by_text:
            return None
        return max(self.by_text.items(), key=lambda kv: (kv[1].votes, kv[1].count))

    def runner_up_votes(self, leader: str) -> float:
        return max((t.votes for text, t in self.by_text.items() if text != leader), default=0.0)

    def result(self, min_reads: int = MIN_READS) -> PlateResult:
        """min_reads = 0 — одиночный кроп при измерении точности:
        без порогов числа прочтений и перевеса над следующим текстом."""
        lead = self.leader()
        if lead is None:
            return PlateResult(None, UNRECOGNIZED, None, 0, None)
        text, t = lead
        conf = t.mean_confidence
        clear = min_reads == 0 or t.votes >= LEAD_RATIO * self.runner_up_votes(text)
        if t.count >= min_reads and clear and acceptable(text, t.valid, conf):
            return PlateResult(text, RECOGNIZED, conf, self.count, text)
        sure = self.confirmed_plate() if min_reads else None
        if sure is not None:
            return PlateResult(sure, RECOGNIZED, self.by_text[sure].mean_confidence, self.count, text)
        return PlateResult(None, UNRECOGNIZED, conf, self.count, text)

    def confirmed_plate(self) -> str | None:
        """Номер, подтверждённый на одном чтении: подтверждён только он, и голосов у него вместе с текстами,
        отличающимися от него одним символом, не меньше чем вдвое больше, чем у любого другого текста."""
        if len(self.confirmed) != 1:
            return None
        (text,) = self.confirmed
        near = sum(t.votes for k, t in self.by_text.items() if one_char_apart(k, text))
        other = max((t.votes for k, t in self.by_text.items() if not one_char_apart(k, text)), default=0.0)
        return text if near >= LEAD_RATIO * other else None

    def settled(self) -> bool:
        lead = self.leader()
        return (self.count >= SETTLED_READS and lead is not None and self.total > 0
                and lead[1].votes / self.total >= SETTLED_SHARE)


# --- модели ---

@dataclass
class PlateRead:
    """Одно чтение: прочтения обеих OCR, рамка номера в координатах кадра, кроп номера."""
    readings: list[Reading]
    plate_bbox: tuple[int, int, int, int]
    crop: np.ndarray

    @property
    def area(self) -> int:
        x1, y1, x2, y2 = self.plate_bbox
        return max(0, x2 - x1) * max(0, y2 - y1)


def vehicle_crop_box(bbox, width: int, height: int) -> tuple[int, int, int, int]:
    """Рамка машины с запасом 10% по краям, в пределах кадра."""
    x1, y1, x2, y2 = bbox
    mx, my = (x2 - x1) * CROP_MARGIN, (y2 - y1) * CROP_MARGIN
    return (max(0, int(x1 - mx)), max(0, int(y1 - my)), min(width, int(round(x2 + mx))),
            min(height, int(round(y2 + my))))


class PlateReader:
    """Детектор номера и обе OCR-модели с общими SessionOptions."""

    def __init__(self, options, models_dir: Path = MODELS_DIR):
        # библиотеки импортируются здесь: тестам без моделей они не нужны
        from fast_plate_ocr import LicensePlateRecognizer
        from open_image_models.detection.core.yolo_v9.inference import YoloV9Detector

        self.detector = YoloV9Detector(
            model_path=str(models_dir / "plate_detector" / "yolo-v9-t-384-license-plates-end2end.onnx"),
            class_labels=["License Plate"], conf_thresh=PLATE_CONF,
            providers=["CPUExecutionProvider"], sess_options=options,
        )
        self.ocr_main = LicensePlateRecognizer(  # ждёт чёрно-белый кроп
            onnx_model_path=str(models_dir / "ocr_main" / "global_mobile_vit_v2_ocr.onnx"),
            plate_config_path=str(models_dir / "ocr_main" / "global_mobile_vit_v2_ocr_config.yaml"),
            device="cpu", sess_options=options,
        )
        self.ocr_second = LicensePlateRecognizer(  # ждёт RGB
            onnx_model_path=str(models_dir / "ocr_second" / "cct_xs_v2_global.onnx"),
            plate_config_path=str(models_dir / "ocr_second" / "cct_xs_v2_global_plate_config.yaml"),
            device="cpu", sess_options=options,
        )

    def find_plate(self, frame: np.ndarray, bbox) -> tuple[tuple[int, int, int, int], np.ndarray] | None:
        h, w = frame.shape[:2]
        cx1, cy1, cx2, cy2 = vehicle_crop_box(bbox, w, h)
        if cx2 - cx1 < 8 or cy2 - cy1 < 8:
            return None
        boxes = self.detector.predict(frame[cy1:cy2, cx1:cx2])
        if not boxes:
            return None
        best = max(boxes, key=lambda b: b.confidence)
        if best.confidence < PLATE_CONF:
            return None
        b = best.bounding_box
        x1, y1 = max(0, cx1 + int(b.x1)), max(0, cy1 + int(b.y1))
        x2, y2 = min(w, cx1 + int(b.x2)), min(h, cy1 + int(b.y2))
        if x2 - x1 < 4 or y2 - y1 < 4:
            return None
        return (x1, y1, x2, y2), frame[y1:y2, x1:x2].copy()

    def ocr_each(self, crop_bgr: np.ndarray) -> list[Reading | None]:
        """Прочтение каждой модели по порядку (ocr_main, ocr_second); None — модель ничего не прочла."""
        out = []
        for model, image in (
            (self.ocr_main, cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)),
            (self.ocr_second, cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)),
        ):
            p = model.run_one(image, return_confidence=True, remove_pad_char=False)
            out.append(make_reading(p.plate, p.char_probs, model.config.pad_char))
        return out

    def ocr(self, crop_bgr: np.ndarray) -> list[Reading]:
        return [r for r in self.ocr_each(crop_bgr) if r is not None]

    def read(self, frame: np.ndarray, bbox) -> PlateRead | None:
        found = self.find_plate(frame, bbox)
        if found is None:
            return None
        plate_bbox, crop = found
        return PlateRead(self.ocr(crop), plate_bbox, crop)


# --- выбор трека для чтения ---

def read_candidates(tracks: list[Track], zones, in_zone_ids: set[int], width: int, height: int) -> list[Track]:
    """Треки в зоне и подъезжающие: нижний центр рамки не дальше 0,15 × ширины кадра от полигона.
    Камера без зон только распознаёт номера: читаются все треки."""
    if not zones:
        return list(tracks)
    limit = APPROACH_SHARE * width
    polys = [zone_pixels(z.polygon, width, height).astype(np.float32) for z in zones]
    out = []
    for t in tracks:
        if t.id in in_zone_ids:
            out.append(t)
            continue
        x1, _, x2, y2 = t.bbox
        point = ((x1 + x2) / 2, y2)
        if any(cv2.pointPolygonTest(p, point, True) >= -limit for p in polys):
            out.append(t)
    return out


# --- состояние треков камеры и записи распознаваний ---

@dataclass
class BestShot:
    """Лучший кадр номера для одного текста: кадр машины с отметками и кроп номера (JPEG)."""
    area: int
    at: datetime
    vehicle_jpg: bytes
    plate_jpg: bytes


@dataclass
class TrackPlate:
    uid: str
    first_seen: datetime
    last_seen: datetime
    votes: Votes = field(default_factory=Votes)
    attempts: int = 0  # чтений (проходов детектора номера), в том числе без найденного номера
    last_usable: bool = True  # последнее чтение дало годное прочтение (или чтений ещё не было)
    last_read_at: datetime | None = None
    best: dict[str, BestShot] = field(default_factory=dict)
    record_id: int | None = None
    record_dir: str | None = None  # frames/YYYY/MM/DD — дата создания записи (UTC)
    written: tuple | None = None  # (текст, площадь) кадра, уже записанного на диск
    dirty: bool = False

    def due(self, now: datetime) -> bool:
        if self.last_read_at is None:
            return True
        interval = SETTLED_INTERVAL_SEC if self.votes.settled() else READ_INTERVAL_SEC
        return (now - self.last_read_at).total_seconds() >= interval - 1e-6


def _encode(image: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    return buf.tobytes() if ok else b""


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class PlateTracks:
    """Голоса, бюджет чтения и записи распознаваний треков одной камеры.

    Создаётся вместе с трекером камеры: при сбросе трекинга все треки завершаются,
    у нового трекера — новый идентификатор запуска в track_uid.
    """

    def __init__(self, camera_id: int):
        self.camera_id = camera_id
        self.run_id = uuid.uuid4().hex[:8]
        self.tracks: dict[int, TrackPlate] = {}
        self._uses: dict[int, int] = {}  # сколько раз ID трека начинал голоса (после закрытия стоянки — заново)
        self._next_flush: datetime | None = None

    def _get(self, tid: int, now: datetime) -> TrackPlate:
        tp = self.tracks.get(tid)
        if tp is None:
            n = self._uses[tid] = self._uses.get(tid, 0) + 1
            uid = f"{self.run_id}-{tid}" if n == 1 else f"{self.run_id}-{tid}-{n}"
            tp = self.tracks[tid] = TrackPlate(uid=uid, first_seen=now, last_seen=now)
        return tp

    def observe(self, now: datetime, tracks: list[Track]) -> None:
        for t in tracks:
            tp = self.tracks.get(t.id)
            if tp is not None:
                tp.last_seen = now

    def votes(self, tid: int, now: datetime) -> Votes:
        """Голоса трека (общий объект: стоянка видит и следующие прочтения трека)."""
        return self._get(tid, now).votes

    def peek(self, tid: int) -> Votes | None:
        tp = self.tracks.get(tid)
        return tp.votes if tp is not None else None

    def result(self, tid: int) -> PlateResult | None:
        tp = self.tracks.get(tid)
        return tp.votes.result() if tp is not None else None

    # --- бюджет чтения ---

    def pick(self, now: datetime, candidates: list[Track]) -> Track | None:
        """Трек для чтения в этом цикле, не чаще раза в 1 с (устоялся — в 10 с).
        Сначала треки без чтений и треки, чьё последнее чтение дало годное прочтение; трек, чьё последнее
        чтение годного прочтения не дало (дальняя машина, нечитаемый номер), — только если таких нет.
        Внутри группы — с наименьшим числом чтений: считаются чтения, а не прочтения, иначе трек с
        ненайденным номером оставался бы первым в очереди."""
        best, best_key = None, None
        for t in candidates:
            tp = self.tracks.get(t.id)
            if tp is not None and not tp.due(now):
                continue
            key = (tp is not None and not tp.last_usable, tp.attempts if tp else 0,
                   tp.last_read_at if tp and tp.last_read_at else datetime.min, t.id)
            if best_key is None or key < best_key:
                best, best_key = t, key
        return best

    def add_read(self, tid: int, now: datetime, image: np.ndarray, vehicle_bbox, pr: PlateRead | None,
                 tz: str) -> None:
        tp = self._get(tid, now)
        tp.attempts += 1
        tp.last_read_at = now
        tp.last_seen = now
        tp.last_usable = pr is not None and any(usable(r) for r in pr.readings)
        if pr is None or not pr.readings:
            return
        shot = None
        for r in pr.readings:
            tp.votes.add(r)
            old = tp.best.get(r.text)
            if old is None or pr.area > old.area:
                if shot is None:
                    vehicle = draw_event_frame(image, vehicle_bbox, now, self.camera_id, tz)
                    shot = BestShot(pr.area, now, _encode(vehicle), _encode(pr.crop))
                tp.best[r.text] = shot
        tp.votes.confirm(pr.readings, pr.crop.shape[1])
        if len(tp.best) > BEST_SHOTS_KEPT:
            keep = sorted(tp.best, key=lambda k: tp.votes.by_text[k].votes, reverse=True)[:BEST_SHOTS_KEPT]
            tp.best = {k: tp.best[k] for k in keep}
        tp.dirty = True

    # --- записи распознаваний ---

    def _fill(self, row: Recognition, tp: TrackPlate) -> None:
        res = tp.votes.result()
        row.plate, row.plate_status = res.plate, res.status
        row.plate_confidence = round(res.confidence, 4) if res.confidence is not None else None
        row.reads_count = res.reads_count
        text = res.plate or res.leader
        shot = tp.best.get(text) if text else None
        if shot is not None:
            if tp.written != (text, shot.area):
                base = f"{tp.record_dir}/r{row.id:06d}"
                _write_bytes(data_dir() / f"{base}_vehicle.jpg", shot.vehicle_jpg)
                _write_bytes(data_dir() / f"{base}_plate.jpg", shot.plate_jpg)
                row.vehicle_frame_path, row.plate_crop_path = f"{base}_vehicle.jpg", f"{base}_plate.jpg"
                tp.written = (text, shot.area)
            row.captured_at = shot.at
        tp.dirty = False

    def _create(self, s, tp: TrackPlate, now: datetime, vehicle_frame_path: str | None = None,
                captured_at: datetime | None = None) -> Recognition:
        row = Recognition(camera_id=self.camera_id, track_uid=tp.uid, plate_status=UNRECOGNIZED, reads_count=0,
                          vehicle_frame_path=vehicle_frame_path or "", captured_at=captured_at or now)
        s.add(row)
        s.flush()
        tp.record_id = row.id
        tp.record_dir = f"frames/{now:%Y/%m/%d}"
        self._fill(row, tp)
        log.info("recognition %d: track %s, %s", row.id, tp.uid, row.plate or "unrecognized")
        return row

    def open_record(self, s, tid: int, entry_frame_path: str, entry_at: datetime) -> int:
        """Запись трека, открывшего стоянку, — в транзакции открытия стоянки. Без прочтений:
        reads_count = 0, «не распознан», кадр с автомобилем — кадр въезда."""
        tp = self._get(tid, entry_at)
        if tp.record_id is None:
            self._create(s, tp, entry_at, entry_frame_path, entry_at)
        return tp.record_id

    def _save(self, tp: TrackPlate, now: datetime) -> None:
        with db_session() as s:
            row = s.get(Recognition, tp.record_id) if tp.record_id is not None else None
            if row is None:
                self._create(s, tp, now)
            else:
                self._fill(row, tp)
            s.commit()

    def maintain(self, now: datetime) -> None:
        """Завершение пропавших треков, записи через 60 с жизни трека, обновление раз в 5 с."""
        flush = self._next_flush is None or now >= self._next_flush
        if flush:
            self._next_flush = now + timedelta(seconds=FLUSH_SEC)
        for tid, tp in list(self.tracks.items()):
            if (now - tp.last_seen).total_seconds() > LOST_TRACK_SEC:
                self._finish(tid, now)
            elif tp.record_id is None and tp.votes.count and (now - tp.first_seen).total_seconds() >= RECORD_AFTER_SEC:
                self._safe_save(tp, now)
            elif flush and tp.record_id is not None and tp.dirty:
                self._safe_save(tp, now)

    def _safe_save(self, tp: TrackPlate, now: datetime) -> None:
        try:
            self._save(tp, now)
        except Exception:
            log.exception("camera %d: could not save recognition of track %s", self.camera_id, tp.uid)

    def _finish(self, tid: int, now: datetime) -> None:
        tp = self.tracks.pop(tid)
        if (tp.record_id is None and tp.votes.count) or (tp.record_id is not None and tp.dirty):
            self._safe_save(tp, now)

    def release(self, votes: list, now: datetime) -> None:
        """Стоянка закрыта: треки с этими голосами завершаются. Если трекер отдаст
        тот же ID другой машине, её номер считается заново, а не наследует прочтения уехавшей."""
        for tid, tp in list(self.tracks.items()):
            if any(tp.votes is v for v in votes):
                self._finish(tid, now)

    def finish_all(self, now: datetime) -> None:
        """Трекинг камеры сброшен: все треки завершены."""
        for tid in list(self.tracks):
            self._finish(tid, now)
