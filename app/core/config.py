"""Конфигурация из переменных окружения и настройка логов (ARCHITECTURE 7, 8)."""

import logging
import os
import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "/data"))


def db_path() -> Path:
    return data_dir() / "app.db"


def secret_key() -> str:
    key = os.environ.get("SECRET_KEY", "")
    if len(key) < 32:
        raise RuntimeError("SECRET_KEY не задан или короче 32 символов (.env)")
    return key


def admin_credentials() -> tuple[str, str]:
    return os.environ.get("ADMIN_USERNAME", "admin"), os.environ.get("ADMIN_PASSWORD", "")


# Адрес камеры с логином и паролем не должен попасть в логи ни одного сервиса:
# любой rtsp-адрес в сообщении заменяется маской (ARCHITECTURE 7).
_RTSP_RE = re.compile(r"rtsps?://\S+", re.IGNORECASE)


class MaskRtspFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if _RTSP_RE.search(msg):
            record.msg = _RTSP_RE.sub("rtsp://***", msg)
            record.args = None
        return True


def setup_logging() -> None:
    root = logging.getLogger()
    if getattr(root, "_smart_parking", False):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(MaskRtspFilter())
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    root._smart_parking = True  # type: ignore[attr-defined]
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
