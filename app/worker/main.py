"""ИИ-конвейер (ARCHITECTURE 2.1). Запуск: python -m worker.main

Потоки чтения камер, детекция машин с частотой process_fps, трекинг, чтение
номеров (не больше одного за цикл), автомат стоянок по зонам, живой кадр с зонами,
рамками и номерами, чистый кадр для редактора зон, статус камер в БД.
Настройки и камеры перечитываются из БД каждые 3 с, зоны — каждую секунду.
"""

import logging
import signal
import threading
import time
from dataclasses import dataclass, field

from sqlalchemy import func, select

from core.config import setup_logging
from core.db import DEFAULT_SETTINGS, get_settings, init_db, session
from core.models import Camera, ZoneVisit, Zone, utcnow
from core.plates import format_plate
from worker.detector import VehicleDetector, session_options
from worker.live_frame import draw_detections, live_path, raw_path, write_jpeg_atomic
from worker.plate_reader import RECOGNIZED, PlateReader, PlateTracks, read_candidates
from worker.visits import ZoneMachine, close_visits_of_deleted_zones
from worker.tracker import Track, VehicleTracker, ZoneChecker
from worker.video_source import VideoSource

log = logging.getLogger("worker")

SETTINGS_RELOAD_SEC = 3  # настройки и камеры (ARCHITECTURE 2.1, п. 9)
ZONES_RELOAD_SEC = 1  # зоны: изменение видно на живом видео не позже чем через 3 с
RAW_FRAME_SEC = 3  # чистый кадр для редактора зон (ARCHITECTURE 2.1, п. 8)
STATS_SEC = 10  # строка скорости обработки в логе
STOP_JOIN_SEC = 6  # ожидание потоков камер при остановке (чтение RTSP прерывается не дольше 5 с)

_stop = threading.Event()


def _handle_stop(signum, _frame) -> None:
    log.info("worker: signal %s, stopping", signum)
    _stop.set()


@dataclass(frozen=True)
class CameraConfig:
    id: int
    source: str
    loop: bool
    enabled: bool


@dataclass(frozen=True)
class ZoneConfig:
    id: int
    camera_id: int
    polygon: tuple  # ((x, y), …) в долях кадра 0..1
    capacity: int | None  # только у платной зоны
    free: int | None  # capacity − число активных стоянок, не меньше 0; у зоны запрета — None
    kind: str = "paid"


def load_zones(s) -> dict[int, list[ZoneConfig]]:
    """Включённые зоны по камерам и свободные места в каждой платной (ARCHITECTURE 2.1, п. 8; 6.5)."""
    active = dict(
        s.execute(
            select(ZoneVisit.zone_id, func.count())
            .where(ZoneVisit.status == "active")
            .group_by(ZoneVisit.zone_id)
        ).all()
    )
    zones: dict[int, list[ZoneConfig]] = {}
    for z in s.scalars(select(Zone).where(Zone.enabled).order_by(Zone.id)):
        if not z.polygon or len(z.polygon) < 3:
            continue
        polygon = tuple((float(x), float(y)) for x, y in z.polygon)
        capacity = z.capacity if z.paid else None
        free = max(0, (capacity or 0) - active.get(z.id, 0)) if z.paid else None
        zones.setdefault(z.camera_id, []).append(ZoneConfig(z.id, z.camera_id, polygon, capacity, free, z.kind))
    return zones


@dataclass
class CameraState:
    last_seq: int = 0
    last_raw_at: float = 0.0
    frames: int = 0
    detect_ms: float = 0.0
    plate_reads: int = 0
    plate_ms: float = 0.0
    window_start: float = field(default_factory=time.monotonic)


@dataclass
class CameraTracking:
    """Трекер камеры, голоса номеров её треков и автоматы её зон. Создаётся на первом
    кадре после запуска worker, включения камеры или возврата в сеть: открытые стоянки
    загружаются из БД как после перезапуска (ARCHITECTURE 2.1, п. 1; 2.2)."""
    tracker: VehicleTracker
    plates: PlateTracks
    machines: dict[int, ZoneMachine] = field(default_factory=dict)


def assign_zones(tracks: list[Track], zones, checker: ZoneChecker, width: int, height: int) -> dict[int, dict]:
    """Треки в каждой зоне: id зоны → {id трека: рамка}. Трек относится не больше чем к одной зоне
    (первой по порядку id), даже если зоны пересекаются."""
    taken: set[int] = set()
    out: dict[int, dict] = {}
    for z in zones:
        mask = checker.inside(z.polygon, tracks, width, height)
        out[z.id] = {t.id: t.bbox for t, m in zip(tracks, mask) if m and t.id not in taken}
        taken.update(out[z.id])
    return out


class Pipeline:
    def __init__(self, detector, plate_reader=None):
        self.detector = detector
        self.plate_reader = plate_reader  # None — без чтения номеров (тесты автомата стоянок)
        self.sources: dict[int, VideoSource] = {}
        self.states: dict[int, CameraState] = {}
        self.zones: dict[int, list[ZoneConfig]] = {}
        self.tracking: dict[int, CameraTracking] = {}
        self.zone_checker = ZoneChecker()
        self.process_fps = 2
        self.settings = {
            "enter_confirm_sec": int(DEFAULT_SETTINGS["enter_confirm_sec"]),
            "exit_confirm_sec": int(DEFAULT_SETTINGS["exit_confirm_sec"]),
            "timezone": DEFAULT_SETTINGS["timezone"],
        }

    # --- камеры ---

    def sync_cameras(self, cameras: list[CameraConfig]) -> None:
        """Запускает потоки включённых камер; при выключении и смене источника — останавливает."""
        enabled = {c.id: c for c in cameras if c.enabled}
        for cid in list(self.sources):
            cam = enabled.get(cid)
            if cam is None or cam.source != self.sources[cid].source:
                self.sources.pop(cid).stop()
                self.states.pop(cid, None)
                self.suspend_tracking(cid)
        for cid, cam in enabled.items():
            src = self.sources.get(cid)
            if src is not None and src.finished and cam.loop and not src.loop:
                # файл уже проигран один раз, а повтор включили — запускаем заново
                self.sources.pop(cid).stop()
                self.suspend_tracking(cid)
                src = None
            if src is None:
                src = VideoSource(cid, cam.source, cam.loop)
                self.sources[cid] = src
                self.states[cid] = CameraState()
                src.start()
            else:
                src.loop = cam.loop

    def reload(self) -> None:
        with session() as s:
            settings = get_settings(s)
            cams = s.scalars(select(Camera)).all()
            configs = [CameraConfig(c.id, c.source_url, c.loop, c.enabled) for c in cams]
            self.process_fps = max(1, settings["process_fps"])
            self.settings = {k: settings[k] for k in ("enter_confirm_sec", "exit_confirm_sec", "timezone")}
            self.sync_cameras(configs)
            for cam in cams:
                src = self.sources.get(cam.id)
                online = src is not None and src.online()
                cam.status = "online" if online else "offline"
                if online:
                    frame = src.latest()
                    cam.last_frame_at = frame.captured_at
                    cam.frame_width, cam.frame_height = src.width, src.height
            s.commit()

    def reload_zones(self) -> None:
        with session() as s:
            self.zones = load_zones(s)
        # удалённые зоны: открытые стоянки закрываются как при выезде (ARCHITECTURE 2.2)
        current = {z.id for zones in self.zones.values() for z in zones}
        for tracking in self.tracking.values():
            for zid in set(tracking.machines) - current:
                tracking.machines.pop(zid).close_all(self.settings["timezone"], tracking.plates, utcnow())
        with session() as s:
            close_visits_of_deleted_zones(s)

    # --- трекинг и стоянки ---

    def suspend_tracking(self, cid: int) -> None:
        """Камера выключена, не в сети или сменился трекер: состояние стоянок — в БД, трекинг — заново."""
        tracking = self.tracking.pop(cid, None)
        if tracking is None:
            return
        for machine in tracking.machines.values():
            try:
                machine.save(self.settings["timezone"])
            except Exception:
                log.exception("camera %d: could not save visit state", cid)
        tracking.plates.finish_all(utcnow())  # треки завершены: записи распознаваний — в БД

    def camera_tracking(self, cid: int) -> CameraTracking:
        tracking = self.tracking.get(cid)
        if tracking is not None and tracking.tracker.fps != self.process_fps:
            self.suspend_tracking(cid)  # ByteTrack считает буфер в кадрах: при новой частоте — новый трекер
            tracking = None
        if tracking is None:
            tracking = self.tracking[cid] = CameraTracking(VehicleTracker(self.process_fps), PlateTracks(cid))
        return tracking

    def read_plate(self, cid: int, tracking: CameraTracking, frame, tracks: list[Track], in_zones) -> bool:
        """Одно чтение номера (ARCHITECTURE 2.3, п. 7): трек в зоне или подъезжающий, с наименьшим
        числом прочтений. True — чтение было."""
        if self.plate_reader is None or not tracks:
            return False
        h, w = frame.image.shape[:2]
        in_ids = {tid for inside in in_zones.values() for tid in inside}
        candidates = read_candidates(tracks, self.zones.get(cid, ()), in_ids, w, h)
        track = tracking.plates.pick(frame.captured_at, candidates)
        if track is None:
            return False
        state = self.states[cid]
        t0 = time.perf_counter()
        try:
            result = self.plate_reader.read(frame.image, track.bbox)
        except Exception:
            log.exception("camera %d: plate reading failed", cid)
            result = None
        state.plate_ms += (time.perf_counter() - t0) * 1000
        state.plate_reads += 1
        tracking.plates.add_read(track.id, frame.captured_at, frame.image, track.bbox, result,
                                 self.settings["timezone"])
        return True

    def update_visits(self, cid: int, tracking: CameraTracking, frame, tracks: list[Track], in_zones) -> None:
        all_ids = {t.id for t in tracks}
        for z in self.zones.get(cid, ()):
            machine = tracking.machines.get(z.id)
            if machine is None:
                machine = tracking.machines[z.id] = ZoneMachine(cid, z.id)
            inside = in_zones[z.id]
            machine.update(frame.captured_at, frame.image, inside, all_ids - inside.keys(), self.settings,
                           tracking.plates)

    @staticmethod
    def plate_labels(tracking: CameraTracking, tracks: list[Track]) -> dict[int, str]:
        """Номер над рамкой (ARCHITECTURE 2.3, п. 9): итог трека «распознан», иначе — номер его стоянки."""
        visit_plates = {a.track_id: a.plate for m in tracking.machines.values() for a in m.visits
                          if a.parked and a.plate}
        out = {}
        for t in tracks:
            res = tracking.plates.result(t.id)
            plate = res.plate if res is not None and res.status == RECOGNIZED else visit_plates.get(t.id)
            if plate:
                out[t.index] = format_plate(plate)
        return out

    # --- обработка ---

    def process_camera(self, cid: int, src: VideoSource, allow_read: bool = True) -> bool:
        """Один кадр камеры. allow_read — бюджет чтения номера в этом цикле не израсходован.
        Возвращает True, если номер читался."""
        state = self.states[cid]
        if not src.online():
            self.suspend_tracking(cid)
            return False
        frame = src.latest()
        if frame is None or frame.seq == state.last_seq:
            return False
        state.last_seq = frame.seq
        t0 = time.perf_counter()
        detections = self.detector(frame.image)
        state.detect_ms += (time.perf_counter() - t0) * 1000
        state.frames += 1
        tracking = self.camera_tracking(cid)
        tracks = tracking.tracker.update(detections)
        h, w = frame.image.shape[:2]
        in_zones = assign_zones(tracks, self.zones.get(cid, ()), self.zone_checker, w, h)
        tracking.plates.observe(frame.captured_at, tracks)
        read = allow_read and self.read_plate(cid, tracking, frame, tracks, in_zones)
        try:
            self.update_visits(cid, tracking, frame, tracks, in_zones)
        except Exception:
            log.exception("camera %d: visit update failed", cid)
        tracking.plates.maintain(frame.captured_at)
        track_ids = {t.index: t.id for t in tracks}
        live = draw_detections(frame.image, detections, self.zones.get(cid, ()), track_ids,
                               self.plate_labels(tracking, tracks))
        write_jpeg_atomic(live_path(cid), live)
        now = time.monotonic()
        if now - state.last_raw_at >= RAW_FRAME_SEC:
            write_jpeg_atomic(raw_path(cid), frame.image)
            state.last_raw_at = now
        return read

    def log_stats(self) -> None:
        now = time.monotonic()
        for cid, state in self.states.items():
            elapsed = now - state.window_start
            if elapsed < STATS_SEC:
                continue
            if state.frames:
                plate = (f", plate reading {state.plate_ms / state.plate_reads:.0f} ms × {state.plate_reads}"
                         if state.plate_reads else "")
                log.info(
                    "camera %d: %.1f frames/s, detection %.0f ms per frame%s",
                    cid, state.frames / elapsed, state.detect_ms / state.frames, plate,
                )
            state.frames, state.detect_ms, state.window_start = 0, 0.0, now
            state.plate_reads, state.plate_ms = 0, 0.0

    def run(self, stop: threading.Event) -> None:
        next_reload = next_zones = 0.0
        next_tick = time.monotonic()
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_reload:
                try:
                    self.reload()
                except Exception:
                    log.exception("worker: settings reload failed")
                next_reload = now + SETTINGS_RELOAD_SEC
            if now >= next_zones:
                try:
                    self.reload_zones()
                except Exception:
                    log.exception("worker: zones reload failed")
                next_zones = now + ZONES_RELOAD_SEC
            read_done = False  # за один цикл читается не больше одного номера (ARCHITECTURE 2.3, п. 7)
            for cid, src in list(self.sources.items()):
                try:
                    read_done = self.process_camera(cid, src, allow_read=not read_done) or read_done
                except Exception:
                    log.exception("camera %d: frame processing failed", cid)
            self.log_stats()
            next_tick += 1.0 / self.process_fps
            delay = next_tick - time.monotonic()
            if delay > 0:
                stop.wait(delay)
            else:
                next_tick = time.monotonic()  # не успели — следующий кадр сразу, без догоняния
        for src in self.sources.values():
            src.stop()
        # дождаться потоков камер: выход из процесса, пока поток внутри чтения кадра OpenCV,
        # обрывается аварийно («FATAL: exception not rethrown»)
        deadline = time.monotonic() + STOP_JOIN_SEC
        for src in self.sources.values():
            if src.is_alive():
                src.join(max(0.1, deadline - time.monotonic()))
        for cid in list(self.tracking):
            self.suspend_tracking(cid)  # последнее состояние стоянок — в БД
        try:
            with session() as s:
                for cam in s.scalars(select(Camera)):
                    cam.status = "offline"
                s.commit()
        except Exception:
            log.exception("worker: could not mark cameras offline")


def main() -> None:
    setup_logging()
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    init_db()
    options = session_options()  # общие для всех четырёх моделей (ARCHITECTURE 2.1)
    pipeline = Pipeline(VehicleDetector(options), PlateReader(options))
    log.info("worker started")
    pipeline.run(_stop)
    log.info("worker stopped")


if __name__ == "__main__":
    main()
