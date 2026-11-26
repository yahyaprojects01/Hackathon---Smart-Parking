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
MATCH_MIN_IOU = 0.1  # трек ↔ рамка детектора (ARCHITECTURE 2.1, п. 4)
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
        """Активные треки кадра с их рамками детектора (ARCHITECTURE 2.1, п. 4).

        Не update_with_detections: тот сверяет рамку с рамкой фильтра Калмана при IoU ≥ 0.5 и молча
        не выдаёт трек машины, рамка которой быстро растёт (машина подъезжает к камере)."""
        tensors = np.array([[*d.bbox, d.score] for d in detections], dtype=np.float32).reshape(-1, 5)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            stracks = self._bt.update_with_tensors(tensors)
        pairs = match_tracks([d.bbox for d in detections], [tuple(s.tlbr) for s in stracks])
        return [Track(int(stracks[j].external_track_id), detections[i], i) for i, j in pairs]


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


def match_tracks(det_boxes: list, track_boxes: list) -> list[tuple[int, int]]:
    """Пары (номер рамки детектора, номер трека) по убыванию IoU, каждая рамка и каждый трек — один раз,
    IoU ≥ MATCH_MIN_IOU; в порядке рамок детектора. Каждый трек ByteTrack в этом кадре сопоставлен
    ровно с одной рамкой, а его рамка после фильтра Калмана смещена к ней — поэтому порог низкий."""
    scored = sorted(((iou(d, t), i, j) for i, d in enumerate(det_boxes) for j, t in enumerate(track_boxes)),
                    reverse=True)
    used_d, used_t, pairs = set(), set(), []
    for v, i, j in scored:
        if v < MATCH_MIN_IOU:
            break
        if i not in used_d and j not in used_t:
            used_d.add(i)
            used_t.add(j)
            pairs.append((i, j))
    return sorted(pairs)


def iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    iw = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    ih = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0
