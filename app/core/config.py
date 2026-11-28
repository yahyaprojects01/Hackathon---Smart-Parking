"""Конфигурация из переменных окружения и настройка логов (ARCHITECTURE 7, 8)."""

import logging
import os
import re
import sys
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
# Токен Telegram в адресе запроса: https://api.telegram.org/bot<токен>/… (ARCHITECTURE 7)
_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def mask_secrets(text: str) -> str:
    return _BOT_TOKEN_RE.sub("bot***", _RTSP_RE.sub("rtsp://***", text))


class MaskRtspFilter(logging.Filter):
    """Маска адресов камер и токена Telegram в любом сообщении лога."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        masked = mask_secrets(msg)
        if masked != msg:
            record.msg = masked
            record.args = None
        return True


class _StderrHandler(logging.StreamHandler):
    """Пишет в текущий sys.stderr, а не в тот, что был при создании (pytest подменяет и закрывает его)."""

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, _value):
        pass


def setup_logging() -> None:
    root = logging.getLogger()
    if getattr(root, "_ulytau_vision", False):
        return
    handler = _StderrHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(MaskRtspFilter())
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    root._ulytau_vision = True  # type: ignore[attr-defined]
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    for name in ("httpx", "httpcore"):  # адрес запроса к Telegram содержит токен
        logging.getLogger(name).setLevel(logging.WARNING)
