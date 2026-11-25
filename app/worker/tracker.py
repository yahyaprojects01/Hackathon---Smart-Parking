"""Трекинг машин и проверка зоны (ARCHITECTURE 2.1, п. 4–5).

ByteTrack из supervision 0.30.9 (STACK, раздел 1): frame_rate = process_fps,
буфер потери трека 10 с. Машина в зоне, если нижний центр её рамки внутри
полигона (supervision.PolygonZone).
"""

import warnings
from dataclasses import dataclass

import numpy as np

# supervision при импорте и при создании ByteTrack пишет предупреждения об устаревании
# (ByteTrack вынесен в пакет trackers, STACK, раздел 1) — в логе worker они не нужны
warnings.filterwarnings("ignore", category=FutureWarning, module=r"supervision(\.|$)")
warnings.filterwarnings("ignore", message=r".*ByteTrack.*deprecated")

import supervision as sv  # noqa: E402

from worker.detector import Detection  # noqa: E402
from worker.live_frame import zone_pixels  # noqa: E402

LOST_TRACK_SEC = 10  # буфер потери трека (ARCHITECTURE 2.1, п. 4)
_ANCHOR = (sv.Position.BOTTOM_CENTER,)


@dataclass(frozen=True)
class Track:
    id: int
    detection: Detection
    index: int  # номер рамки в списке детекций кадра

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return self.detection.bbox


class VehicleTracker:
    def __init__(self, fps: int):
        self.fps = fps
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            # lost_track_buffer задаётся в кадрах при 30 кадрах/с: max_time_lost = fps / 30 × buffer
            self._bt = sv.ByteTrack(frame_rate=fps, lost_track_buffer=LOST_TRACK_SEC * 30)

    def update(self, detections: list[Detection]) -> list[Track]:
        if detections:
            dets = sv.Detections(
                xyxy=np.array([d.bbox for d in detections], dtype=np.float32),
                confidence=np.array([d.score for d in detections], dtype=np.float32),
                class_id=np.arange(len(detections)),  # номер рамки: по нему находим исходную детекцию
            )
        else:
            dets = sv.Detections.empty()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tracked = self._bt.update_with_detections(dets)
        return [
            Track(int(tid), detections[int(i)], int(i))
            for tid, i in zip(tracked.tracker_id, tracked.class_id if tracked.class_id is not None else [])
        ]


class ZoneChecker:
    """Нижний центр рамки внутри полигона зоны. Полигон в пикселях кэшируется по размеру кадра."""

    def __init__(self):
        self._cache: dict[tuple, sv.PolygonZone] = {}

    def _zone(self, polygon, width: int, height: int) -> sv.PolygonZone:
        key = (tuple(map(tuple, polygon)), width, height)
        pz = self._cache.get(key)
        if pz is None:
            if len(self._cache) > 64:
                self._cache.clear()
            pz = sv.PolygonZone(polygon=zone_pixels(polygon, width, height).astype(np.int64),
                                triggering_anchors=_ANCHOR)
            self._cache[key] = pz
        return pz

    def inside(self, polygon, tracks: list[Track], width: int, height: int) -> list[bool]:
        if not tracks:
            return []
        dets = sv.Detections(xyxy=np.array([t.bbox for t in tracks], dtype=np.float32))
        return [bool(v) for v in self._zone(polygon, width, height).trigger(dets)]


def iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    iw = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    ih = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0
