"""Детекция машин: RF-DETR Nano через ONNX Runtime (ARCHITECTURE 2.1, п. 3).

Вход и выход модели — hackathon-kit/README.md: вход 384×384 RGB с нормализацией
ImageNet, выход — 300 рамок (cx, cy, w, h в долях кадра) и логиты 91 класса COCO.
"""

from dataclasses import dataclass

import cv2
import numpy as np
import onnxruntime as ort

from core.config import APP_DIR

MODEL_PATH = APP_DIR / "models" / "vehicle" / "rfdetr-nano.onnx"
INPUT_SIZE = 384
CONF_THRESHOLD = 0.4
VEHICLE_CLASSES = {3: "car", 4: "motorcycle", 6: "bus", 8: "truck"}  # ID классов COCO

_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def session_options() -> ort.SessionOptions:
    """Общие настройки всех моделей (ARCHITECTURE 2.1): без спиннинга потоков, без шумного лога."""
    so = ort.SessionOptions()
    so.log_severity_level = 3
    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return so


@dataclass(frozen=True)
class Detection:
    x1: float
    y1: float
    x2: float
    y2: float
    score: float
    label: str

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.x1, self.y1, self.x2, self.y2)


class VehicleDetector:
    def __init__(self, options: ort.SessionOptions, model_path=MODEL_PATH, conf_threshold: float = CONF_THRESHOLD):
        self.session = ort.InferenceSession(str(model_path), options, providers=["CPUExecutionProvider"])
        self.conf_threshold = conf_threshold
        self._class_ids = np.array(sorted(VEHICLE_CLASSES), dtype=np.int64)

    @staticmethod
    def preprocess(frame_bgr: np.ndarray) -> np.ndarray:
        img = cv2.resize(frame_bgr, (INPUT_SIZE, INPUT_SIZE), interpolation=cv2.INTER_LINEAR)
        img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        img = (img - _MEAN) / _STD
        return np.ascontiguousarray(img.transpose(2, 0, 1)[None])

    def __call__(self, frame_bgr: np.ndarray) -> list[Detection]:
        h, w = frame_bgr.shape[:2]
        dets, logits = self.session.run(None, {"input": self.preprocess(frame_bgr)})
        logits = logits[0]
        classes = logits.argmax(axis=1)
        scores = 1.0 / (1.0 + np.exp(-logits[np.arange(len(classes)), classes]))
        keep = (scores >= self.conf_threshold) & np.isin(classes, self._class_ids)
        out = []
        for (cx, cy, bw, bh), cls, score in zip(dets[0][keep], classes[keep], scores[keep]):
            x1 = max(0.0, (cx - bw / 2) * w)
            y1 = max(0.0, (cy - bh / 2) * h)
            x2 = min(float(w), (cx + bw / 2) * w)
            y2 = min(float(h), (cy + bh / 2) * h)
            if x2 > x1 and y2 > y1:
                out.append(Detection(x1, y1, x2, y2, float(score), VEHICLE_CLASSES[int(cls)]))
        out.sort(key=lambda d: d.score, reverse=True)
        return out
