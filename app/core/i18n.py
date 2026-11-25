"""Переводы RU/KK из app/locales (строки — docs/I18N.md, одобрены носителем языка)."""

import json
import logging
from functools import lru_cache

from core.config import APP_DIR
from core.models import LANGUAGES

DEFAULT_LANG = "ru"
log = logging.getLogger(__name__)


@lru_cache(maxsize=None)
def catalog(lang: str) -> dict[str, str]:
    with open(APP_DIR / "locales" / f"{lang}.json", encoding="utf-8") as f:
        return json.load(f)


def normalize_lang(lang: str | None) -> str:
    return lang if lang in LANGUAGES else DEFAULT_LANG


def translate(lang: str, key: str, **params) -> str:
    text = catalog(normalize_lang(lang)).get(key)
    if text is None:
        log.warning("Нет перевода: %s", key)
        return key
    if params:
        try:
            return text.format(**params)
        except (KeyError, IndexError, ValueError):
            log.warning("Неверные подстановки для %s: %s", key, sorted(params))
    return text
