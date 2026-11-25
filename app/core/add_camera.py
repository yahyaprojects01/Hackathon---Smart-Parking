"""Добавление камеры из командной строки (ARCHITECTURE 2.5).

    docker compose run --rm web python -m core.add_camera

Название вводится обычным вводом, адрес — без эха (getpass): он не попадает
в аргументы процесса, историю команд и на экран. В выводе адрес показывается
маской `rtsp://***@хост/…`, в логах — `rtsp://***`.
"""

import getpass
import logging
import sys

from core.config import setup_logging
from core.db import init_db, session
from core.models import Camera, mask_source_host, mask_source_ui

log = logging.getLogger("core.add_camera")

ALLOWED_SCHEMES = ("rtsp://", "rtsps://")
VIDEO_DIR = "/data/videos/"


def validate_source(source: str) -> bool:
    low = source.lower()
    if low.startswith(ALLOWED_SCHEMES):
        return len(source) > len("rtsp://") and " " not in source
    return source.startswith(VIDEO_DIR) and ".." not in source and len(source) > len(VIDEO_DIR)


def add_camera(name: str, source: str) -> Camera:
    with session() as s:
        cam = Camera(name=name, source_url=source, loop=True, enabled=True, status="offline")
        s.add(cam)
        s.commit()
        log.info("Камера добавлена: id=%d, адрес %s", cam.id, mask_source_ui(source))
        return cam


def main(input_fn=input, secret_fn=getpass.getpass) -> int:
    setup_logging()
    init_db()
    name = input_fn("Название камеры: ").strip()
    if not name:
        print("Название не может быть пустым.")
        return 1
    source = secret_fn("Адрес потока rtsp://… или путь /data/videos/… (ввод скрыт): ").strip()
    if not validate_source(source):
        # сам адрес не выводится: в нём может быть пароль
        print("Адрес не принят: нужен rtsp://… или путь к файлу в /data/videos/.")
        return 1
    cam = add_camera(name, source)
    print(f"Камера добавлена: ID {cam.id}, «{cam.name}», адрес {mask_source_host(source)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
