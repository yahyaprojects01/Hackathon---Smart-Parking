"""Заготовки демо-роликов (ARCHITECTURE 2.5, этап 11 плана): размытие номера и титр с источниками.

Склейку роликов делает FFmpeg из образа `camera` (`camera/build_videos.sh`), а этот инструмент
готовит для неё файлы — в образе `web` есть детектор номеров и шрифт с кириллицей:

    docker compose run --rm web python -m tools.demo_video blur /data/videos/agh_src18_hrc0.avi /data/videos/build/agh_src18_blur.avi
    docker compose run --rm web python -m tools.demo_video title /data/videos/build/title_demo.png "Строка 1" "Строка 2"

Размытие: на каждом кадре машины находит RF-DETR, номер в кропе машины — детектор номеров конвейера;
рамка номера расширяется и размывается. Если на кадре номер не найден, размывается рамка предыдущего
кадра (до HOLD_FRAMES кадров подряд): номер не должен прочитаться ни на одном кадре — имитация грязного номера (R4).
"""

import argparse
import sys
from pathlib import Path

import cv2
import numpy as np

SIZE = (1280, 720)
HOLD_FRAMES = 15  # 0,6 с при 25 кадрах/с
PAD_X, PAD_Y = 0.35, 0.8  # запас рамки номера по ширине и высоте


def expand(box, width: int, height: int) -> tuple[int, int, int, int]:
    """Рамка номера с запасом по краям, в пределах кадра."""
    x1, y1, x2, y2 = box
    mx, my = (x2 - x1) * PAD_X, (y2 - y1) * PAD_Y
    return (max(0, int(x1 - mx)), max(0, int(y1 - my)), min(width, int(x2 + mx)), min(height, int(y2 + my)))


def blur_boxes(image: np.ndarray, boxes) -> np.ndarray:
    """Сильное размытие каждой рамки: номер не читается, машина и рамка номера видны."""
    out = image.copy()
    h, w = out.shape[:2]
    for box in boxes:
        x1, y1, x2, y2 = expand(box, w, h)
        if x2 - x1 < 2 or y2 - y1 < 2:
            continue
        region = out[y1:y2, x1:x2]
        k = max(15, (max(x2 - x1, y2 - y1) // 2) | 1)
        small = cv2.resize(region, (max(1, (x2 - x1) // 8), max(1, (y2 - y1) // 8)), interpolation=cv2.INTER_AREA)
        region = cv2.resize(small, (x2 - x1, y2 - y1), interpolation=cv2.INTER_LINEAR)
        out[y1:y2, x1:x2] = cv2.GaussianBlur(region, (k, k), 0)
    return out


class BoxHold:
    """Рамки номеров кадра; если номеров на кадре не нашлось, держатся рамки последнего кадра с номерами."""

    def __init__(self, hold: int = HOLD_FRAMES):
        self.hold = hold
        self.last: list = []
        self.missed = 0

    def update(self, found: list) -> list:
        if found:
            self.last, self.missed = found, 0
            return found
        self.missed += 1
        return self.last if self.missed <= self.hold else []


def blur_video(src: Path, dst: Path) -> int:
    from worker.detector import VehicleDetector, session_options
    from worker.plate_reader import PlateReader

    options = session_options()
    detector, reader = VehicleDetector(options), PlateReader(options)
    cap = cv2.VideoCapture(str(src))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    size = (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
    dst.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(dst), cv2.VideoWriter_fourcc(*"MJPG"), fps, size)
    hold, frames = BoxHold(), 0
    while True:
        ok, image = cap.read()
        if not ok:
            break
        found = []
        for d in detector(image):
            plate = reader.find_plate(image, d.bbox)
            if plate is not None:
                found.append(plate[0])
        writer.write(blur_boxes(image, hold.update(found)))
        frames += 1
    writer.release()
    cap.release()
    return frames


def font_path() -> str:
    """DejaVu Sans из matplotlib (зависимость образа): кириллица и казахские буквы."""
    import matplotlib

    return str(Path(matplotlib.get_data_path()) / "fonts" / "ttf" / "DejaVuSans.ttf")


def render_title(lines: list[str], size=SIZE) -> "Image.Image":
    """Тёмный кадр с текстом по центру: первая строка крупнее, длинные строки переносятся по ширине."""
    from PIL import Image, ImageDraw, ImageFont

    width, height = size
    image = Image.new("RGB", size, (18, 24, 32))
    draw = ImageDraw.Draw(image)
    big, normal = ImageFont.truetype(font_path(), 40), ImageFont.truetype(font_path(), 26)
    wrapped = []
    for i, line in enumerate(lines):
        font = big if i == 0 else normal
        words, current = line.split(), ""
        for word in words:
            trial = f"{current} {word}".strip()
            if draw.textlength(trial, font=font) > width - 120 and current:
                wrapped.append((current, font))
                current = word
            else:
                current = trial
        wrapped.append((current, font))
    gap = 14
    total = sum(f.size + gap for _, f in wrapped)
    y = max(20, (height - total) // 2)
    for text, font in wrapped:
        draw.text(((width - draw.textlength(text, font=font)) / 2, y), text, font=font, fill=(235, 240, 245))
        y += font.size + gap
    return image


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Заготовки демо-роликов: размытие номера и титр")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_blur = sub.add_parser("blur", help="размыть номера машин в ролике")
    p_blur.add_argument("src", type=Path)
    p_blur.add_argument("dst", type=Path)
    p_title = sub.add_parser("title", help="кадр титра 1280×720 (PNG)")
    p_title.add_argument("dst", type=Path)
    p_title.add_argument("lines", nargs="+")
    args = parser.parse_args(argv)
    if args.cmd == "blur":
        print(f"{blur_video(args.src, args.dst)} кадров → {args.dst}")
    else:
        args.dst.parent.mkdir(parents=True, exist_ok=True)
        render_title(args.lines).save(args.dst)
        print(f"титр → {args.dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
