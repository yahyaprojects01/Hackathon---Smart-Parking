"""Страница «Тариф и параметры» (ARCHITECTURE 4, 6.1). Только для администратора.

Форма сохраняется целиком или не сохраняется совсем. Тариф применяется к стоянкам,
которые закроются после сохранения: worker читает его при закрытии (ARCHITECTURE 3.1).
"""

import logging
from functools import lru_cache
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from core.db import get_settings, session
from core.models import Setting, User
from web.auth import require
from web.templating import render

log = logging.getLogger("web.settings")
router = APIRouter(prefix="/admin/settings")
admin_only = require("admin")

# (ключ настройки, ключ подписи, минимум, максимум) — ARCHITECTURE 4
NUMBER_FIELDS = [
    ("tariff_per_hour", "set.tariff", 0, 100_000),
    ("free_minutes", "set.free_minutes", 0, 1440),
    ("time_scale", "set.time_scale", 1, 3600),
    ("enter_confirm_sec", "set.enter_confirm", 1, 300),
    ("exit_confirm_sec", "set.exit_confirm", 1, 300),
    ("process_fps", "set.process_fps", 1, 5),
]
KEYS = [key for key, *_ in NUMBER_FIELDS] + ["timezone"]


@lru_cache(maxsize=1)
def timezones() -> list[str]:
    return sorted(tz for tz in available_timezones() if "/" in tz and not tz.startswith(("Etc/", "SystemV/")))


def parse_number(raw: str, low: int, high: int) -> int | None:
    try:
        value = int(raw.strip())
    except (AttributeError, ValueError):
        return None
    return value if low <= value <= high else None


def _page(request: Request, form: dict, errors: dict | None = None, saved: bool = False, status_code: int = 200):
    return render(
        request,
        "settings.html",
        {"fields": NUMBER_FIELDS, "timezones": timezones(), "form": form, "errors": errors or {}, "saved": saved},
        status_code=status_code,
    )


@router.get("")
def settings_page(request: Request, user: User = Depends(admin_only)):
    with session() as s:
        current = get_settings(s)
    form = {key: str(current[key]) for key in KEYS}
    return _page(request, form, saved=request.query_params.get("saved") == "1")


@router.post("")
async def settings_save(request: Request, user: User = Depends(admin_only)):
    data = await request.form()
    form = {key: str(data.get(key, "")).strip() for key in KEYS}
    errors, values = {}, {}
    for key, _label, low, high in NUMBER_FIELDS:
        value = parse_number(form[key], low, high)
        if value is None:
            errors[key] = "common.invalid_number"
        else:
            values[key] = str(value)
    if form["timezone"] in timezones():
        values["timezone"] = form["timezone"]
    else:
        errors["timezone"] = "common.required"
    if errors:
        return _page(request, form, errors, status_code=400)

    with session() as s:
        before = get_settings(s)
        for key, value in values.items():
            stmt = sqlite_insert(Setting).values(key=key, value=value)
            s.execute(stmt.on_conflict_do_update(index_elements=[Setting.key], set_={"value": value}))
        s.commit()
    changed = [f"{k} {before[k]}→{v}" for k, v in values.items() if str(before[k]) != v]
    log.info("settings saved by %s: %s", user.username, ", ".join(changed) or "no changes")
    return RedirectResponse("/admin/settings?saved=1", status_code=303)
