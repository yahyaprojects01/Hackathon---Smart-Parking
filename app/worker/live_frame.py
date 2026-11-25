"""Живой кадр с разметкой (ARCHITECTURE 2.1, п. 8). На кадре — только цифры и латиница."""

import os
from pathlib import Path

import cv2
import numpy as np

from core.config import data_dir
from worker.detector import Detection

JPEG_QUALITY = 80
VEHICLE_COLOR = (255, 170, 0)  # BGR, голубой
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


def draw_detections(frame: np.ndarray, detections: list[Detection]) -> np.ndarray:
    image = frame.copy()
    scale = _scale(image)
    thickness = max(2, round(2 * scale))
    for d in detections:
        x1, y1, x2, y2 = (int(round(v)) for v in d.bbox)
        cv2.rectangle(image, (x1, y1), (x2, y2), VEHICLE_COLOR, thickness)
        draw_label(image, f"{d.label} {d.score:.2f}", x1, y1, VEHICLE_COLOR, scale)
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
