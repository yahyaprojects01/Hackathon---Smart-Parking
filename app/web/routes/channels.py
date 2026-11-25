"""Страница «Каналы отправки» (ARCHITECTURE 5, 6.1). Только для администратора.

Токен в форму не возвращается: поле пустое, в подсказке — маска; пустое поле — «без изменений».
"""

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from core.db import get_settings, session
from core.i18n import translate
from core.models import LANGUAGES, Setting, User
from web import telegram_sender
from web.auth import require
from web.templating import render

log = logging.getLogger("web.channels")
router = APIRouter(prefix="/admin/channels")
admin_only = require("admin")


def _current() -> dict:
    with session() as s:
        return get_settings(s)


def _page(request: Request, form: dict, current: dict, errors: dict | None = None, saved: bool = False,
          test: tuple[str, str] | None = None, status_code: int = 200):
    return render(request, "channels.html", {
        "form": form,
        "errors": errors or {},
        "saved": saved,
        "test": test,
        "token_mask": telegram_sender.mask_token(current["telegram_bot_token"]),
        "can_test": bool(current["telegram_bot_token"] and current["telegram_chat_id"]),
        "languages": LANGUAGES,
    }, status_code=status_code)


def _form_from(current: dict) -> dict:
    return {"enabled": current["telegram_enabled"], "chat_id": current["telegram_chat_id"],
            "language": current["telegram_language"]}


@router.get("")
def channels_page(request: Request, user: User = Depends(admin_only)):
    current = _current()
    test = request.session.pop("channels_test", None)  # результат тестового сообщения — один раз
    return _page(request, _form_from(current), current, saved=request.query_params.get("saved") == "1",
                 test=tuple(test) if test else None)


@router.post("")
async def channels_save(request: Request, user: User = Depends(admin_only)):
    data = await request.form()
    current = _current()
    new_token = str(data.get("bot_token", "")).strip()
    form = {"enabled": data.get("enabled") == "1", "chat_id": str(data.get("chat_id", "")).strip(),
            "language": str(data.get("language", "")).strip()}
    token = new_token or current["telegram_bot_token"]
    errors = {}
    if form["enabled"] and not token:
        errors["bot_token"] = "common.required"
    if form["enabled"] and not form["chat_id"]:
        errors["chat_id"] = "common.required"
    if form["language"] not in LANGUAGES:
        errors["language"] = "common.required"
    if errors:
        return _page(request, form, current, errors, status_code=400)

    values = {"telegram_enabled": "true" if form["enabled"] else "false", "telegram_bot_token": token,
              "telegram_chat_id": form["chat_id"], "telegram_language": form["language"]}
    with session() as s:
        for key, value in values.items():
            stmt = sqlite_insert(Setting).values(key=key, value=value)
            s.execute(stmt.on_conflict_do_update(index_elements=[Setting.key], set_={"value": value}))
        s.commit()
    # значения токена и ID чата в лог не пишутся
    log.info("channels saved by %s: enabled %s, token %s, chat ID %s, language %s", user.username,
             values["telegram_enabled"], "changed" if token != current["telegram_bot_token"] else "unchanged",
             "changed" if form["chat_id"] != current["telegram_chat_id"] else "unchanged", form["language"])
    return RedirectResponse("/admin/channels?saved=1", status_code=303)


@router.post("/test")
def channels_test(request: Request, user: User = Depends(admin_only)):
    """Тестовое сообщение по сохранённым настройкам, в том числе при выключенной отправке.
    Результат — через сессию и переход на страницу: обновление страницы не отправляет сообщение ещё раз."""
    current = _current()
    token, chat_id = current["telegram_bot_token"], current["telegram_chat_id"]
    try:
        if not token or not chat_id:
            raise telegram_sender.SendError("bot token or chat ID is not set")
        with telegram_sender.make_client() as client:
            telegram_sender.send_text(client, token, chat_id, translate(current["telegram_language"], "tg.test"))
        test = ("success", "ch.test_ok")
        log.info("telegram test message sent by %s", user.username)
    except telegram_sender.SendError as e:
        test = ("danger", str(e))
        log.warning("telegram test message by %s failed: %s", user.username, e)
    request.session["channels_test"] = list(test)
    return RedirectResponse("/admin/channels", status_code=303)
