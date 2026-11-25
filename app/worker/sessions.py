"""Автомат стоянок одной зоны (ARCHITECTURE 2.2).

OUTSIDE → PARKED: машина непрерывно в зоне enter_confirm_sec (кадр без трека —
пропуск детекции — отсчёт не прерывает, прерывает только трек вне зоны);
въезд = первый кадр в зоне.
PARKED → LOST: трека стоянки нет в зоне. LOST → PARKED: тот же трек снова в зоне
либо новый трек с IoU ≥ 0.5 к last_bbox, если трек стоянки пропал в зоне
(а не уехал на виду). LOST → CLOSED: машины нет в зоне exit_confirm_sec;
выезд = последний кадр в зоне.

Состояние активных стоянок пишется в БД раз в 5 с. После перезапуска (и после
простоя камеры) открытые стоянки загружаются в LOST, отсчёт выезда идёт
с первого обработанного кадра.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy import select

from core.config import data_dir
from core.db import session as db_session
from core.models import ParkingSession, Zone
from worker.live_frame import draw_event_frame, write_jpeg_atomic
from worker.tracker import LOST_TRACK_SEC, iou

log = logging.getLogger("worker.sessions")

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
class ActiveSession:
    id: int
    entry_at: datetime
    last_bbox: tuple
    last_seen_at: datetime
    exit_frame_path: str | None = None
    track_id: int | None = None
    lost_since: datetime | None = None  # None и трек есть — PARKED
    relink_by_iou: bool = True  # False — трек стоянки выдан вне зоны: машина уехала на виду
    exit_shot: Shot | None = None  # последний кадр в зоне (кандидат кадра выезда)
    exit_dirty: bool = False

    @property
    def parked(self) -> bool:
        return self.track_id is not None and self.lost_since is None

    def seen(self, track_id: int, shot: Shot) -> None:
        self.track_id = track_id
        self.lost_since = None
        self.relink_by_iou = True
        self.last_bbox = shot.bbox
        self.last_seen_at = shot.at
        self.exit_shot = shot
        self.exit_dirty = True


def frame_path(session_id: int, entry_at: datetime, kind: str) -> str:
    """Путь кадра стоянки относительно /data (ARCHITECTURE 4): frames/2026/12/05/s000123_entry.jpg."""
    return f"frames/{entry_at:%Y/%m/%d}/s{session_id:06d}_{kind}.jpg"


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
        self.sessions: list[ActiveSession] = self._load_active()
        self._next_save_at: datetime | None = None

    def _load_active(self) -> list[ActiveSession]:
        """Открытые стоянки зоны из БД — в состоянии LOST, трек считается пропавшим в зоне."""
        with db_session() as s:
            rows = s.scalars(
                select(ParkingSession)
                .where(ParkingSession.zone_id == self.zone_id, ParkingSession.status == "active")
                .order_by(ParkingSession.id)
            ).all()
            out = []
            for r in rows:
                bbox = tuple(r.last_bbox) if r.last_bbox and len(r.last_bbox) == 4 else None
                out.append(ActiveSession(
                    id=r.id, entry_at=r.entry_at, last_bbox=bbox,
                    last_seen_at=r.last_seen_at or r.entry_at, exit_frame_path=r.exit_frame_path,
                ))
        if out:
            log.info("zone %d: restored %d active session(s)", self.zone_id, len(out))
        return out

    # --- шаг автомата ---

    def update(self, now: datetime, image: np.ndarray, in_zone: dict[int, tuple], outside: set[int],
               settings: dict) -> None:
        """Один обработанный кадр. in_zone — треки в зоне (id → рамка), outside — треки, выданные вне зоны."""
        enter_sec = settings["enter_confirm_sec"]
        exit_sec = settings["exit_confirm_sec"]
        tz = settings["timezone"]

        # 1. стоянки со своим треком
        for a in self.sessions:
            if a.track_id is not None and a.track_id in in_zone:
                a.seen(a.track_id, Shot(image, in_zone[a.track_id], now))
                continue
            if a.lost_since is None:
                a.lost_since = now
            if a.track_id is not None and a.track_id in outside:
                a.relink_by_iou = False  # уехала на виду: место может занять другая машина

        # 2. треки в зоне без стоянки: привязка к потерянной стоянке или подтверждение въезда
        bound = {a.track_id for a in self.sessions if a.track_id is not None}
        for tid, bbox in in_zone.items():
            if tid in bound:
                continue
            target = self._relink_target(bbox)
            if target is not None:
                log.info("session %d: track %d relinked by IoU", target.id, tid)
                target.seen(tid, Shot(image, bbox, now))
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
                self._open(tid, cand, Shot(image, bbox, now), tz)
                bound.add(tid)

        # 3. кандидаты: трек вне зоны прерывает подтверждение, пропавший надолго — забывается
        for tid in list(self.candidates):
            cand = self.candidates[tid]
            if tid in outside or tid in bound or _secs(now, cand.last_in_at) > LOST_TRACK_SEC:
                del self.candidates[tid]

        # 4. LOST → CLOSED
        for a in list(self.sessions):
            if a.lost_since is not None and _secs(now, a.lost_since) >= exit_sec:
                self._close(a, tz)

        # 5. сохранение состояния раз в 5 с
        if self._next_save_at is None or now >= self._next_save_at:
            self.save(tz)
            self._next_save_at = now + timedelta(seconds=SAVE_STATE_SEC)

    def _relink_target(self, bbox) -> ActiveSession | None:
        best, best_iou = None, RELINK_IOU
        for a in self.sessions:
            if a.parked or not a.relink_by_iou or a.last_bbox is None:
                continue
            v = iou(bbox, a.last_bbox)
            if v >= best_iou:
                best, best_iou = a, v
        return best

    def reset_tracks(self) -> None:
        """Номера треков больше не действительны (новый трекер): как после перезапуска."""
        self.candidates.clear()
        for a in self.sessions:
            a.track_id = None
            a.lost_since = None
            a.relink_by_iou = True

    # --- запись в БД и на диск ---

    def _open(self, tid: int, cand: Candidate, shot: Shot, tz: str) -> None:
        with db_session() as s:
            row = ParkingSession(
                zone_id=self.zone_id, camera_id=self.camera_id, status="active", plate_status="unrecognized",
                entry_at=cand.first.at, last_bbox=_bbox_json(shot.bbox), last_seen_at=shot.at,
            )
            s.add(row)
            s.flush()
            row.entry_frame_path = frame_path(row.id, row.entry_at, "entry")
            row.exit_frame_path = frame_path(row.id, row.entry_at, "exit")
            _write_frame(row.entry_frame_path, cand.first, self.camera_id, tz)
            _write_frame(row.exit_frame_path, shot, self.camera_id, tz)
            s.commit()
            a = ActiveSession(id=row.id, entry_at=row.entry_at, last_bbox=shot.bbox, last_seen_at=shot.at,
                              exit_frame_path=row.exit_frame_path)
        a.seen(tid, shot)
        a.exit_dirty = False
        self.sessions.append(a)
        log.info("session %d opened: zone %d, camera %d, track %d", a.id, self.zone_id, self.camera_id, tid)

    def save(self, tz: str) -> None:
        """last_seen_at, last_bbox и кандидат кадра выезда каждой активной стоянки."""
        if not self.sessions:
            return
        with db_session() as s:
            for a in list(self.sessions):
                row = s.get(ParkingSession, a.id)
                if row is None or row.status != "active":
                    self.sessions.remove(a)
                    continue
                row.last_seen_at = a.last_seen_at
                row.last_bbox = _bbox_json(a.last_bbox) if a.last_bbox else None
                if a.exit_dirty and a.exit_shot is not None:
                    row.exit_frame_path = row.exit_frame_path or frame_path(a.id, a.entry_at, "exit")
                    _write_frame(row.exit_frame_path, a.exit_shot, self.camera_id, tz)
                    a.exit_frame_path = row.exit_frame_path
                    a.exit_dirty = False
            s.commit()

    def _close(self, a: ActiveSession, tz: str) -> None:
        with db_session() as s:
            row = s.get(ParkingSession, a.id)
            if row is not None and row.status == "active":
                if a.exit_shot is not None:  # иначе остаётся сохранённый кандидат
                    row.exit_frame_path = row.exit_frame_path or frame_path(a.id, a.entry_at, "exit")
                    _write_frame(row.exit_frame_path, a.exit_shot, self.camera_id, tz)
                if a.last_bbox:
                    row.last_bbox = _bbox_json(a.last_bbox)
                close_row(row, a.last_seen_at)
                s.commit()
        self.sessions.remove(a)

    def close_all(self, tz: str) -> None:
        """Зону удалили: все её открытые стоянки закрываются как при выезде (ARCHITECTURE 2.2)."""
        for a in list(self.sessions):
            self._close(a, tz)


def close_row(row: ParkingSession, exit_at: datetime) -> None:
    """Закрытие стоянки в БД: выезд — последний кадр машины в зоне. Коммит — у вызывающего."""
    row.status = "closed"
    row.exit_at = exit_at
    row.last_seen_at = exit_at
    log.info("session %d closed: zone %d, camera %d, %.0f s", row.id, row.zone_id, row.camera_id,
             _secs(exit_at, row.entry_at))


def close_sessions_of_deleted_zones(s) -> int:
    """Открытые стоянки удалённых зон, которых нет в памяти worker (зону удалили, пока он не работал):
    выезд — сохранённый last_seen_at, кадр выезда — сохранённый кандидат."""
    rows = s.scalars(
        select(ParkingSession).join(Zone, Zone.id == ParkingSession.zone_id)
        .where(ParkingSession.status == "active", Zone.enabled.is_(False))
    ).all()
    for row in rows:
        close_row(row, row.last_seen_at or row.entry_at)
    if rows:
        s.commit()
    return len(rows)
