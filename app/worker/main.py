"""ИИ-конвейер (ARCHITECTURE 2.1). Запуск: python -m worker.main

Потоки чтения камер, детекция машин с частотой process_fps, живой кадр
с зонами и рамками, чистый кадр для редактора зон, статус камер в БД.
Настройки и камеры перечитываются из БД каждые 3 с, зоны — каждую секунду.
"""

import logging
import signal
import threading
import time
from dataclasses import dataclass, field

from sqlalchemy import func, select

from core.config import setup_logging
from core.db import get_settings, init_db, session
from core.models import Camera, ParkingSession, Zone
from worker.detector import VehicleDetector, session_options
from worker.live_frame import draw_detections, live_path, raw_path, write_jpeg_atomic
from worker.video_source import VideoSource

log = logging.getLogger("worker")

SETTINGS_RELOAD_SEC = 3  # настройки и камеры (ARCHITECTURE 2.1, п. 9)
ZONES_RELOAD_SEC = 1  # зоны: изменение видно на живом видео не позже чем через 3 с
RAW_FRAME_SEC = 3  # чистый кадр для редактора зон (ARCHITECTURE 2.1, п. 8)
STATS_SEC = 10  # строка скорости обработки в логе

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
    capacity: int
    free: int  # capacity − число активных стоянок, не меньше 0


def load_zones(s) -> dict[int, list[ZoneConfig]]:
    """Включённые зоны по камерам и свободные места в каждой (ARCHITECTURE 6.5)."""
    active = dict(
        s.execute(
            select(ParkingSession.zone_id, func.count())
            .where(ParkingSession.status == "active")
            .group_by(ParkingSession.zone_id)
        ).all()
    )
    zones: dict[int, list[ZoneConfig]] = {}
    for z in s.scalars(select(Zone).where(Zone.enabled).order_by(Zone.id)):
        if not z.polygon or len(z.polygon) < 3:
            continue
        polygon = tuple((float(x), float(y)) for x, y in z.polygon)
        free = max(0, z.capacity - active.get(z.id, 0))
        zones.setdefault(z.camera_id, []).append(ZoneConfig(z.id, z.camera_id, polygon, z.capacity, free))
    return zones


@dataclass
class CameraState:
    last_seq: int = 0
    last_raw_at: float = 0.0
    frames: int = 0
    detect_ms: float = 0.0
    window_start: float = field(default_factory=time.monotonic)


class Pipeline:
    def __init__(self, detector):
        self.detector = detector
        self.sources: dict[int, VideoSource] = {}
        self.states: dict[int, CameraState] = {}
        self.zones: dict[int, list[ZoneConfig]] = {}
        self.process_fps = 2

    # --- камеры ---

    def sync_cameras(self, cameras: list[CameraConfig]) -> None:
        """Запускает потоки включённых камер; при выключении и смене источника — останавливает."""
        enabled = {c.id: c for c in cameras if c.enabled}
        for cid in list(self.sources):
            cam = enabled.get(cid)
            if cam is None or cam.source != self.sources[cid].source:
                self.sources.pop(cid).stop()
                self.states.pop(cid, None)
        for cid, cam in enabled.items():
            src = self.sources.get(cid)
            if src is not None and src.finished and cam.loop and not src.loop:
                # файл уже проигран один раз, а повтор включили — запускаем заново
                self.sources.pop(cid).stop()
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

    # --- обработка ---

    def process_camera(self, cid: int, src: VideoSource) -> None:
        state = self.states[cid]
        frame = src.latest()
        if frame is None or frame.seq == state.last_seq or not src.online():
            return
        state.last_seq = frame.seq
        t0 = time.perf_counter()
        detections = self.detector(frame.image)
        state.detect_ms += (time.perf_counter() - t0) * 1000
        state.frames += 1
        write_jpeg_atomic(live_path(cid), draw_detections(frame.image, detections, self.zones.get(cid, ())))
        now = time.monotonic()
        if now - state.last_raw_at >= RAW_FRAME_SEC:
            write_jpeg_atomic(raw_path(cid), frame.image)
            state.last_raw_at = now

    def log_stats(self) -> None:
        now = time.monotonic()
        for cid, state in self.states.items():
            elapsed = now - state.window_start
            if elapsed < STATS_SEC:
                continue
            if state.frames:
                log.info(
                    "camera %d: %.1f frames/s, detection %.0f ms per frame",
                    cid, state.frames / elapsed, state.detect_ms / state.frames,
                )
            state.frames, state.detect_ms, state.window_start = 0, 0.0, now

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
            for cid, src in list(self.sources.items()):
                try:
                    self.process_camera(cid, src)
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
    pipeline = Pipeline(VehicleDetector(session_options()))
    log.info("worker started")
    pipeline.run(_stop)
    log.info("worker stopped")


if __name__ == "__main__":
    main()
