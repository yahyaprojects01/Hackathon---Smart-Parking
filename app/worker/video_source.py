"""Поток чтения кадров камеры (ARCHITECTURE 2.1, п. 1).

Отдельный поток на каждую включённую камеру хранит только последний кадр.
RTSP при обрыве переподключается каждые 5 с. Видеофайл идёт в реальном темпе:
по кругу при loop = true, один раз при loop = false (затем камера не в сети).
"""

import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime

import cv2
import numpy as np

from core.models import mask_source_ui, utcnow

log = logging.getLogger("worker.video")

RECONNECT_SEC = 5
STALE_SEC = 5  # кадра нет дольше — камера не в сети
OPEN_TIMEOUT_MS = 5000
READ_TIMEOUT_MS = 5000
DEFAULT_FILE_FPS = 25.0

# RTSP по TCP: надёжнее через Docker и NAT, чем UDP
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")


@dataclass(frozen=True)
class Frame:
    image: np.ndarray
    seq: int  # номер кадра в потоке: новый кадр — новый номер
    captured_at: datetime  # UTC
    monotonic: float


def is_stream(source: str) -> bool:
    return "://" in source


class VideoSource(threading.Thread):
    def __init__(self, camera_id: int, source: str, loop: bool):
        super().__init__(name=f"cam{camera_id}", daemon=True)
        self.camera_id = camera_id
        self.source = source
        self.loop = loop
        self.finished = False  # файл проигран один раз (loop = false)
        self.width: int | None = None
        self.height: int | None = None
        self._lock = threading.Lock()
        self._frame: Frame | None = None
        self._seq = 0
        self._stop_event = threading.Event()

    # --- для основного цикла ---

    def latest(self) -> Frame | None:
        with self._lock:
            return self._frame

    def online(self) -> bool:
        frame = self.latest()
        return not self.finished and frame is not None and time.monotonic() - frame.monotonic < STALE_SEC

    def stop(self) -> None:
        self._stop_event.set()

    # --- поток ---

    def _label(self) -> str:
        return f"camera {self.camera_id}"

    def _open(self) -> cv2.VideoCapture | None:
        if is_stream(self.source):
            params = [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, OPEN_TIMEOUT_MS, cv2.CAP_PROP_READ_TIMEOUT_MSEC, READ_TIMEOUT_MS]
            cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG, params)
        else:
            cap = cv2.VideoCapture(self.source)
        if not cap.isOpened():
            cap.release()
            return None
        return cap

    def _publish(self, image: np.ndarray) -> None:
        self._seq += 1
        frame = Frame(image=image, seq=self._seq, captured_at=utcnow(), monotonic=time.monotonic())
        with self._lock:
            self._frame = frame
            self.height, self.width = image.shape[:2]

    def run(self) -> None:
        log.info("%s: start, source %s", self._label(), mask_source_ui(self.source))
        while not self._stop_event.is_set():
            cap = self._open()
            if self._stop_event.is_set():
                if cap is not None:
                    cap.release()
                break
            if cap is None:
                log.warning("%s: no connection, retry in %d s", self._label(), RECONNECT_SEC)
                self._stop_event.wait(RECONNECT_SEC)
                continue
            log.info("%s: connected", self._label())
            seq_before = self._seq
            try:
                ended = self._read_file(cap) if not is_stream(self.source) else self._read_stream(cap)
            finally:
                cap.release()
            if self._stop_event.is_set():
                break
            if not is_stream(self.source) and ended and self._seq > seq_before:
                if self.loop:
                    continue  # файл с начала, без паузы
                self.finished = True
                log.info("%s: file finished (loop off)", self._label())
                return
            log.warning("%s: stream lost, reconnect in %d s", self._label(), RECONNECT_SEC)
            self._stop_event.wait(RECONNECT_SEC)
        log.info("%s: stop", self._label())

    def _read_stream(self, cap: cv2.VideoCapture) -> bool:
        while not self._stop_event.is_set():
            ok, image = cap.read()
            if not ok or image is None:
                return False
            self._publish(image)
        return False

    def _read_file(self, cap: cv2.VideoCapture) -> bool:
        """Читает файл в реальном темпе. True — файл дочитан до конца."""
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not fps or fps <= 0 or fps > 120:
            fps = DEFAULT_FILE_FPS
        interval = 1.0 / fps
        next_at = time.monotonic()
        while not self._stop_event.is_set():
            ok, image = cap.read()
            if not ok or image is None:
                return True
            self._publish(image)
            next_at += interval
            delay = next_at - time.monotonic()
            if delay > 0:
                self._stop_event.wait(delay)
            elif delay < -1.0:
                next_at = time.monotonic()  # отстали больше чем на секунду — темп заново
        return False
