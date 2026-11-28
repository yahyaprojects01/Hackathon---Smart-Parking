"""Живой кадр с разметкой (ARCHITECTURE 2.1, п. 8): зоны, счётчик мест, рамки машин.

На кадре — только цифры и латиница.
"""

import os
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from core.config import data_dir
from core.timeutil import fmt_datetime
from worker.detector import Detection

JPEG_QUALITY = 80
VEHICLE_COLOR = (255, 170, 0)  # BGR, голубой
ZONE_COLORS = {  # BGR, по типу зоны (ARCHITECTURE 6.6)
    "paid": (120, 220, 40),  # зелёный
    "no_stopping": (60, 40, 235),  # красный
}
ZONE_FILL_ALPHA = 0.22
FONT = cv2.FONT_HERSHEY_SIMPLEX


def live_dir() -> Path:
    path = data_dir() / "live"
    path.mkdir(parents=True, exist_ok=True)
    return path


def live_path(camera_id: int) -> Path:
    return live_dir() / f"cam{camera_id}.jpg"


def raw_path(camera_id: int) -> Path:
    return live_dir() / f"cam{camera_id}_raw.jpg"


def _scale(image: np.ndarray) -> float:
    return max(0.5, image.shape[1] / 1280)


def draw_label(image: np.ndarray, text: str, x: int, y: int, color, scale: float) -> None:
    font_scale = 0.55 * scale
    thickness = max(1, round(1.5 * scale))
    (tw, th), base = cv2.getTextSize(text, FONT, font_scale, thickness)
    y = max(th + base + 2, y)
    cv2.rectangle(image, (x, y - th - base - 4), (x + tw + 6, y), color, -1)
    cv2.putText(image, text, (x + 3, y - base - 1), FONT, font_scale, (0, 0, 0), thickness, cv2.LINE_AA)


def zone_pixels(polygon, width: int, height: int) -> np.ndarray:
    """Полигон из долей кадра 0..1 в пиксели (int32, форма N×2)."""
    pts = np.asarray(polygon, dtype=np.float64).reshape(-1, 2) * (width, height)
    return np.round(pts).astype(np.int32)


def zone_color(kind: str) -> tuple:
    return ZONE_COLORS.get(kind, ZONE_COLORS["paid"])


def draw_zones(image: np.ndarray, zones) -> None:
    """Полигоны зон с полупрозрачной заливкой цвета их типа и счётчик свободных мест `3/10`
    у платных зон (рисует на месте)."""
    if not zones:
        return
    h, w = image.shape[:2]
    scale = _scale(image)
    polys = [zone_pixels(z.polygon, w, h) for z in zones]
    colors = [zone_color(z.kind) for z in zones]
    overlay = image.copy()
    for pts, color in zip(polys, colors):
        cv2.fillPoly(overlay, [pts], color)
    cv2.addWeighted(overlay, ZONE_FILL_ALPHA, image, 1 - ZONE_FILL_ALPHA, 0, dst=image)
    thickness = max(2, round(2 * scale))
    for zone, pts, color in zip(zones, polys, colors):
        cv2.polylines(image, [pts], True, color, thickness, cv2.LINE_AA)
        if zone.free is not None:
            top = pts[np.argmin(pts[:, 1])]
            draw_label(image, f"{zone.free}/{zone.capacity}", int(top[0]), int(top[1]) - 4, color, scale)


def draw_detections(frame: np.ndarray, detections: list[Detection], zones=(), track_ids=None,
                    plates=None) -> np.ndarray:
    """Живой кадр. По индексу рамки: track_ids — номер трека, plates — номер машины для показа:
    подпись `car #12 191 AVO 02` (ARCHITECTURE 2.3, п. 9)."""
    image = frame.copy()
    draw_zones(image, zones)
    scale = _scale(image)
    thickness = max(2, round(2 * scale))
    track_ids = track_ids or {}
    plates = plates or {}
    for i, d in enumerate(detections):
        x1, y1, x2, y2 = (int(round(v)) for v in d.bbox)
        cv2.rectangle(image, (x1, y1), (x2, y2), VEHICLE_COLOR, thickness)
        tid = track_ids.get(i)
        label = f"{d.label} #{tid}" if tid is not None else f"{d.label} {d.score:.2f}"
        if plates.get(i):
            label = f"{label} {plates[i]}"
        draw_label(image, label, x1, y1, VEHICLE_COLOR, scale)
    return image


EVENT_BOX_COLOR = (0, 0, 255)  # BGR, красный: рамка машины на кадре въезда и выезда


def draw_event_frame(frame: np.ndarray, bbox, at: datetime, camera_id: int, tz_name: str) -> np.ndarray:
    """Кадр въезда или выезда (ARCHITECTURE 2.2): рамка машины, в углу дата и время
    в часовом поясе из настроек и ID камеры — `05.12.2026 14:02:10  CAM 1`."""
    image = frame.copy()
    scale = _scale(image)
    x1, y1, x2, y2 = (int(round(v)) for v in bbox)
    cv2.rectangle(image, (x1, y1), (x2, y2), EVENT_BOX_COLOR, max(2, round(3 * scale)))
    text = f"{fmt_datetime(at, tz_name)}  CAM {camera_id}"
    font_scale = 0.8 * scale
    thickness = max(1, round(2 * scale))
    (tw, th), base = cv2.getTextSize(text, FONT, font_scale, thickness)
    pad = round(8 * scale)
    cv2.rectangle(image, (0, 0), (tw + 2 * pad, th + base + 2 * pad), (0, 0, 0), -1)
    cv2.putText(image, text, (pad, pad + th), FONT, font_scale, (255, 255, 255), thickness, cv2.LINE_AA)
    return image


def write_jpeg_atomic(path: Path, image: np.ndarray, quality: int = JPEG_QUALITY) -> None:
    """Сначала временный файл, затем переименование: web никогда не читает недописанный кадр."""
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        return
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(buf.tobytes())
    os.replace(tmp, path)
