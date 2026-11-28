"""Автомат визитов одной зоны (ARCHITECTURE 2.2): один для платной зоны и зоны запрета остановки;
тип зоны решает, что происходит при закрытии визита (close_row).

OUTSIDE → PARKED: машина непрерывно в зоне enter_confirm_sec (кадр без трека —
пропуск детекции — отсчёт не прерывает, прерывает только трек вне зоны);
въезд = первый кадр в зоне.
PARKED → LOST: трека визита нет в зоне. LOST → PARKED: тот же трек снова в зоне;
новый трек с IoU ≥ 0.5 к last_bbox, если трек визита пропал в зоне
(а не уехал на виду); новый трек, чей лидер голосования набрал ≥ 3 прочтений
и совпал с номером визита. LOST → CLOSED: машины нет в зоне exit_confirm_sec;
выезд = последний кадр в зоне.

Номер визита — итог суммы голосов всех привязанных к нему треков (ARCHITECTURE 2.3, п. 8).
Состояние активных визитов пишется в БД раз в 5 с. После перезапуска (и после
простоя камеры) открытые визиты загружаются в LOST, отсчёт выезда идёт
с первого обработанного кадра.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy import select, update

from core.config import data_dir
from core.db import get_settings
from core.db import session as db_session
from core.models import Delivery, ZoneVisit, Zone, utcnow
from core.tariff import calculate, real_duration_sec
from worker.live_frame import draw_event_frame, write_jpeg_atomic
from worker.plate_reader import MIN_READS, RECOGNIZED, UNRECOGNIZED, PlateTracks, Votes
from worker.tracker import LOST_TRACK_SEC, iou

log = logging.getLogger("worker.visits")

SAVE_STATE_SEC = 5
RELINK_IOU = 0.5


@dataclass
class Shot:
    """Кадр с машиной: изображение без разметки, рамка, время кадра (UTC)."""
    image: np.ndarray
    bbox: tuple
    at: datetime


@dataclass
class Candidate:
    """Трек в зоне, въезд ещё не подтверждён (состояние OUTSIDE)."""
    first: Shot
    last_in_at: datetime


@dataclass
class ActiveVisit:
    id: int
    entry_at: datetime
    last_bbox: tuple
    last_seen_at: datetime
    exit_frame_path: str | None = None
    track_id: int | None = None
    lost_since: datetime | None = None  # None и трек есть — PARKED
    relink_by_iou: bool = True  # False — трек визита выдан вне зоны: машина уехала на виду
    exit_shot: Shot | None = None  # последний кадр в зоне (кандидат кадра выезда)
    exit_dirty: bool = False
    plate: str | None = None
    plate_status: str = UNRECOGNIZED
    keep_stored_plate: bool = False  # после перезапуска: сохранённый номер — пока новые голоса не дадут «распознан»
    votes: list = field(default_factory=list)  # голоса привязанных треков (общие объекты Votes)

    @property
    def parked(self) -> bool:
        return self.track_id is not None and self.lost_since is None

    def bind(self, votes: Votes | None) -> None:
        if votes is not None and not any(v is votes for v in self.votes):
            self.votes.append(votes)

    def refresh_plate(self) -> bool:
        """Текущий итог номера визита (ARCHITECTURE 2.3, п. 6, 8). True — номер или статус изменились."""
        if self.plate_status == "corrected":
            return False
        res = Votes.merged(self.votes).result()
        if res.status == RECOGNIZED:
            self.keep_stored_plate = False
            new = (res.plate, RECOGNIZED)
        elif self.keep_stored_plate:
            return False
        else:
            new = (None, UNRECOGNIZED)
        if new == (self.plate, self.plate_status):
            return False
        self.plate, self.plate_status = new
        return True

    def seen(self, track_id: int, shot: Shot) -> None:
        self.track_id = track_id
        self.lost_since = None
        self.relink_by_iou = True
        self.last_bbox = shot.bbox
        self.last_seen_at = shot.at
        self.exit_shot = shot
        self.exit_dirty = True


def frame_path(visit_id: int, entry_at: datetime, kind: str) -> str:
    """Путь кадра визита относительно /data (ARCHITECTURE 4): frames/2026/12/05/s000123_entry.jpg."""
    return f"frames/{entry_at:%Y/%m/%d}/s{visit_id:06d}_{kind}.jpg"


def _write_frame(rel_path: str, shot: Shot, camera_id: int, tz: str) -> None:
    path = data_dir() / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    write_jpeg_atomic(path, draw_event_frame(shot.image, shot.bbox, shot.at, camera_id, tz), quality=90)


def _bbox_json(bbox) -> list[float]:
    return [round(float(v), 1) for v in bbox]


def _secs(a: datetime, b: datetime) -> float:
    return (a - b).total_seconds()


class ZoneMachine:
    def __init__(self, camera_id: int, zone_id: int):
        self.camera_id = camera_id
        self.zone_id = zone_id
        self.candidates: dict[int, Candidate] = {}
        self.visits: list[ActiveVisit] = self._load_active()
        self._next_save_at: datetime | None = None

    def _load_active(self) -> list[ActiveVisit]:
        """Открытые визиты зоны из БД — в состоянии LOST, трек считается пропавшим в зоне."""
        with db_session() as s:
            rows = s.scalars(
                select(ZoneVisit)
                .where(ZoneVisit.zone_id == self.zone_id, ZoneVisit.status == "active")
                .order_by(ZoneVisit.id)
            ).all()
            out = []
            for r in rows:
                bbox = tuple(r.last_bbox) if r.last_bbox and len(r.last_bbox) == 4 else None
                out.append(ActiveVisit(
                    id=r.id, entry_at=r.entry_at, last_bbox=bbox,
                    last_seen_at=r.last_seen_at or r.entry_at, exit_frame_path=r.exit_frame_path,
                    plate=r.plate, plate_status=r.plate_status, keep_stored_plate=r.plate_status == RECOGNIZED,
                ))
        if out:
            log.info("zone %d: restored %d active visit(s)", self.zone_id, len(out))
        return out

    # --- шаг автомата ---

    def update(self, now: datetime, image: np.ndarray, in_zone: dict[int, tuple], outside: set[int],
               settings: dict, plates: PlateTracks | None = None) -> None:
        """Один обработанный кадр. in_zone — треки в зоне (id → рамка), outside — треки, выданные вне зоны,
        plates — голоса и записи распознаваний треков камеры."""
        enter_sec = settings["enter_confirm_sec"]
        exit_sec = settings["exit_confirm_sec"]
        tz = settings["timezone"]

        # 1. визиты со своим треком
        for a in self.visits:
            if a.track_id is not None and a.track_id in in_zone:
                a.seen(a.track_id, Shot(image, in_zone[a.track_id], now))
                continue
            if a.lost_since is None:
                a.lost_since = now
            if a.track_id is not None and a.track_id in outside:
                a.relink_by_iou = False  # уехала на виду: место может занять другая машина

        # 2. треки в зоне без визита: привязка к потерянному визиту или подтверждение въезда
        bound = {a.track_id for a in self.visits if a.track_id is not None}
        for tid, bbox in in_zone.items():
            if tid in bound:
                continue
            target, how = self._relink_target(bbox), "IoU"
            if target is None:
                target, how = self._plate_target(tid, plates), "plate"
            if target is not None:
                log.info("visit %d: track %d relinked by %s", target.id, tid, how)
                target.seen(tid, Shot(image, bbox, now))
                if plates is not None:
                    target.bind(plates.votes(tid, now))
                bound.add(tid)
                self.candidates.pop(tid, None)
                continue
            cand = self.candidates.get(tid)
            if cand is None:
                cand = self.candidates[tid] = Candidate(Shot(image, bbox, now), now)
            else:
                cand.last_in_at = now
            if _secs(now, cand.first.at) >= enter_sec:
                del self.candidates[tid]
                self._open(tid, cand, Shot(image, bbox, now), tz, plates)
                bound.add(tid)

        # 3. кандидаты: трек вне зоны прерывает подтверждение, пропавший надолго — забывается
        for tid in list(self.candidates):
            cand = self.candidates[tid]
            if tid in outside or tid in bound or _secs(now, cand.last_in_at) > LOST_TRACK_SEC:
                del self.candidates[tid]

        # 4. LOST → CLOSED
        for a in list(self.visits):
            if a.lost_since is not None and _secs(now, a.lost_since) >= exit_sec:
                self._close(a, tz, plates, now)

        # 5. номер визита: при смене итога — сразу в БД
        for a in self.visits:
            if a.refresh_plate():
                self._write_plate(a)

        # 6. сохранение состояния раз в 5 с
        if self._next_save_at is None or now >= self._next_save_at:
            self.save(tz)
            self._next_save_at = now + timedelta(seconds=SAVE_STATE_SEC)

    def _relink_target(self, bbox) -> ActiveVisit | None:
        best, best_iou = None, RELINK_IOU
        for a in self.visits:
            if a.parked or not a.relink_by_iou or a.last_bbox is None:
                continue
            v = iou(bbox, a.last_bbox)
            if v >= best_iou:
                best, best_iou = a, v
        return best

    def _plate_target(self, tid: int, plates: PlateTracks | None) -> ActiveVisit | None:
        """Лидер голосования нового трека набрал ≥ 3 прочтений и совпал с номером визита (ARCHITECTURE 2.2)."""
        votes = plates.peek(tid) if plates is not None else None
        lead = votes.leader() if votes is not None else None
        if lead is None or lead[1].count < MIN_READS:
            return None
        for a in self.visits:
            if not a.parked and a.plate == lead[0] and a.plate_status in (RECOGNIZED, "corrected"):
                return a
        return None

    # --- запись в БД и на диск ---

    def _open(self, tid: int, cand: Candidate, shot: Shot, tz: str, plates: PlateTracks | None) -> None:
        with db_session() as s:
            row = ZoneVisit(
                zone_id=self.zone_id, camera_id=self.camera_id, status="active", plate_status=UNRECOGNIZED,
                entry_at=cand.first.at, last_bbox=_bbox_json(shot.bbox), last_seen_at=shot.at,
            )
            s.add(row)
            s.flush()
            row.entry_frame_path = frame_path(row.id, row.entry_at, "entry")
            row.exit_frame_path = frame_path(row.id, row.entry_at, "exit")
            _write_frame(row.entry_frame_path, cand.first, self.camera_id, tz)
            _write_frame(row.exit_frame_path, shot, self.camera_id, tz)
            a = ActiveVisit(id=row.id, entry_at=row.entry_at, last_bbox=shot.bbox, last_seen_at=shot.at,
                              exit_frame_path=row.exit_frame_path)
            if plates is not None:
                # запись трека, открывшего визит (ARCHITECTURE 2.4), и его голоса — голоса визита
                row.recognition_id = plates.open_record(s, tid, row.entry_frame_path, row.entry_at)
                a.bind(plates.votes(tid, shot.at))
                a.refresh_plate()
                row.plate, row.plate_status = a.plate, a.plate_status
            s.commit()
        a.seen(tid, shot)
        a.exit_dirty = False
        self.visits.append(a)
        log.info("visit %d opened: zone %d, camera %d, track %d, plate %s", a.id, self.zone_id, self.camera_id,
                 tid, a.plate or "unrecognized")

    @staticmethod
    def _apply_plate(s, row: ZoneVisit, a: ActiveVisit) -> None:
        """Номер визита в строку БД. Исправленный оператором номер не перезаписывается (ARCHITECTURE 2.3, п. 8).

        Запись условная (`WHERE plate_status <> 'corrected'`) и строка перечитывается в той же транзакции:
        исправление, которое оператор сохранил между чтением строки и записью, тоже остаётся.
        """
        if row.plate_status != "corrected" and (row.plate, row.plate_status) != (a.plate, a.plate_status):
            s.execute(
                update(ZoneVisit)
                .where(ZoneVisit.id == row.id, ZoneVisit.plate_status != "corrected")
                .values(plate=a.plate, plate_status=a.plate_status)
                .execution_options(synchronize_session=False)
            )
            s.refresh(row, ["plate", "plate_status"])
        if row.plate_status == "corrected":
            a.plate, a.plate_status = row.plate, row.plate_status

    def _write_plate(self, a: ActiveVisit) -> None:
        with db_session() as s:
            row = s.get(ZoneVisit, a.id)
            if row is None or row.status != "active":
                return
            self._apply_plate(s, row, a)
            s.commit()
        log.info("visit %d: plate %s (%s)", a.id, a.plate or "-", a.plate_status)

    def save(self, tz: str) -> None:
        """last_seen_at, last_bbox, текущий номер и кандидат кадра выезда каждого активного визита."""
        if not self.visits:
            return
        with db_session() as s:
            for a in list(self.visits):
                row = s.get(ZoneVisit, a.id)
                if row is None or row.status != "active":
                    self.visits.remove(a)
                    continue
                row.last_seen_at = a.last_seen_at
                row.last_bbox = _bbox_json(a.last_bbox) if a.last_bbox else None
                self._apply_plate(s, row, a)
                if a.exit_dirty and a.exit_shot is not None:
                    row.exit_frame_path = row.exit_frame_path or frame_path(a.id, a.entry_at, "exit")
                    _write_frame(row.exit_frame_path, a.exit_shot, self.camera_id, tz)
                    a.exit_frame_path = row.exit_frame_path
                    a.exit_dirty = False
            s.commit()

    def _close(self, a: ActiveVisit, tz: str, plates: PlateTracks | None = None, now: datetime | None = None) -> None:
        a.refresh_plate()  # итог номера фиксируется окончательно
        with db_session() as s:
            row = s.get(ZoneVisit, a.id)
            if row is not None and row.status == "active":
                if a.exit_shot is not None:  # иначе остаётся сохранённый кандидат
                    row.exit_frame_path = row.exit_frame_path or frame_path(a.id, a.entry_at, "exit")
                    _write_frame(row.exit_frame_path, a.exit_shot, self.camera_id, tz)
                if a.last_bbox:
                    row.last_bbox = _bbox_json(a.last_bbox)
                self._apply_plate(s, row, a)
                close_row(s, row, a.last_seen_at)
                s.commit()
        self.visits.remove(a)
        if plates is not None:
            # трекер может отдать ID этих треков другой машине: её номер — заново (ARCHITECTURE 2.2)
            plates.release(a.votes, now or a.last_seen_at)

    def close_all(self, tz: str, plates: PlateTracks | None = None, now: datetime | None = None) -> None:
        """Зону удалили: все её открытые визиты закрываются как при выезде (ARCHITECTURE 2.2)."""
        for a in list(self.visits):
            self._close(a, tz, plates, now)


def close_row(s, row: ZoneVisit, exit_at: datetime) -> None:
    """Единственный путь закрытия визита (ARCHITECTURE 3.1, 4): выезд — последний кадр машины в зоне.
    Платная зона: расчёт по настройкам, прочитанным в этой же транзакции, снимок тарифа в записи и запись
    deliveries, если Telegram включён. Зона запрета: только реальная длительность, без оплаты и без
    deliveries (ARCHITECTURE 2.6). Тип берётся у зоны в момент закрытия. Коммит — у вызывающего."""
    zone = s.get(Zone, row.zone_id)
    if zone is not None and not zone.paid:
        row.status = "closed"
        row.exit_at = exit_at
        row.last_seen_at = exit_at
        row.duration_sec = real_duration_sec(row.entry_at, exit_at)
        row.paid_sec = row.amount = row.tariff_per_hour = row.free_minutes = row.time_scale = None
        log.info("visit %d closed: zone %d (no_stopping), camera %d, %d s, plate %s",
                 row.id, row.zone_id, row.camera_id, row.duration_sec, row.plate or "unrecognized")
        return
    settings = get_settings(s)
    charge = calculate(row.entry_at, exit_at, settings["tariff_per_hour"], settings["free_minutes"],
                       settings["time_scale"])
    row.status = "closed"
    row.exit_at = exit_at
    row.last_seen_at = exit_at
    row.duration_sec, row.paid_sec, row.amount = charge.duration_sec, charge.paid_sec, charge.amount
    row.tariff_per_hour = settings["tariff_per_hour"]
    row.free_minutes = settings["free_minutes"]
    row.time_scale = settings["time_scale"]
    if settings["telegram_enabled"]:
        now = utcnow()
        s.add(Delivery(visit_id=row.id, channel="telegram", status="pending", attempts=0,
                       next_attempt_at=now, created_at=now))
    log.info("visit %d closed: zone %d, camera %d, %d s ×%d, %d ₸ (%d ₸/h, %d min free), plate %s%s",
             row.id, row.zone_id, row.camera_id, charge.duration_sec, row.time_scale, charge.amount,
             row.tariff_per_hour, row.free_minutes, row.plate or "unrecognized",
             ", delivery queued" if settings["telegram_enabled"] else "")


def close_visits_of_deleted_zones(s) -> int:
    """Открытые визиты удалённых зон, которых нет в памяти worker (зону удалили, пока он не работал):
    выезд — сохранённый last_seen_at, кадр выезда — сохранённый кандидат."""
    rows = s.scalars(
        select(ZoneVisit).join(Zone, Zone.id == ZoneVisit.zone_id)
        .where(ZoneVisit.status == "active", Zone.enabled.is_(False))
    ).all()
    for row in rows:
        close_row(s, row, row.last_seen_at or row.entry_at)
    if rows:
        s.commit()
    return len(rows)
