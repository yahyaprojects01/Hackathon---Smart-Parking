"""Шаблоны Jinja2: перевод `t()`, навигация по ролям, плашка демо-режима."""

import hashlib
from functools import cache, partial

from fastapi import Request
from fastapi.templating import Jinja2Templates

from core.config import APP_DIR
from core.db import get_settings, session
from core.i18n import normalize_lang, translate
from core.models import User
from core.plates import format_plate
from core.timeutil import fmt_datetime, fmt_duration

# (ключ перевода, путь, роли) — ARCHITECTURE 6.1
NAV_MAIN = [
    ("nav.monitoring", "/", {"admin", "operator"}),
    ("nav.journal", "/journal", {"admin", "operator"}),
    ("nav.recognitions", "/recognitions", {"admin", "operator"}),
    ("nav.cabinet", "/cabinet", {"admin", "recipient"}),
    ("nav.analytics", "/analytics", {"admin", "operator", "recipient"}),
]
NAV_ADMIN = [
    ("nav.cameras", "/admin/cameras"),
    ("nav.zones", "/admin/zones"),
    ("nav.settings", "/admin/settings"),
    ("nav.channels", "/admin/channels"),
    ("nav.users", "/admin/users"),
]


@cache
def static_url(path: str) -> str:
    """Адрес своего статического файла с отпечатком содержимого (ARCHITECTURE 6): после обновления браузер берёт новую версию."""
    digest = hashlib.sha256((APP_DIR / "static" / path).read_bytes()).hexdigest()[:10]
    return f"/static/{path}?v={digest}"

def request_lang(request: Request) -> str:
    return normalize_lang(request.session.get("lang"))


def _user(request: Request) -> User | None:
    user = getattr(request.state, "user", None)
    if user is not None:
        return user
    uid = request.session.get("uid")
    if not uid:
        return None
    with session() as s:
        user = s.get(User, uid)
    return user if user is not None and user.is_active else None


def _context(request: Request) -> dict:
    lang = request_lang(request)
    user = _user(request)
    with session() as s:
        settings = get_settings(s)
    scale = settings["time_scale"]
    tr = partial(translate, lang)
    nav = [(k, p) for k, p, roles in NAV_MAIN if user and user.role in roles]
    return {
        "lang": lang,
        "t": tr,
        "user": user,
        "nav": nav,
        "nav_admin": NAV_ADMIN if user and user.role == "admin" else [],
        "demo_scale": scale if scale != 1 else None,
        "path": request.url.path,
        "fmt_dt": partial(fmt_datetime, tz_name=settings["timezone"]),
        "fmt_dur": partial(fmt_duration, t=tr),
        "format_plate": format_plate,
        "static_url": static_url,
    }


templates = Jinja2Templates(directory=str(APP_DIR / "templates"), context_processors=[_context])


def render(request: Request, name: str, context: dict | None = None, status_code: int = 200,
           headers: dict | None = None):
    return templates.TemplateResponse(request, name, context or {}, status_code=status_code, headers=headers)
