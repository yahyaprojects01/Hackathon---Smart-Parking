"""Страница «Пользователи» (ARCHITECTURE 6.1). Только для администратора.

Логин после создания не меняется. Свою учётную запись администратор не блокирует и роль себе
не меняет: в системе всегда остаётся хотя бы один администратор. Пароли в лог не пишутся.
"""

import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core.db import session
from core.models import ROLES, User
from web.auth import MIN_PASSWORD_LEN, hash_password, require
from web.params import PathId
from web.templating import render

log = logging.getLogger("web.users")
router = APIRouter(prefix="/admin/users")
admin_only = require("admin")

USERNAME_MAX = 64
FULL_NAME_MAX = 100
PASSWORD_MAX_BYTES = 72  # предел bcrypt


def _users() -> list[User]:
    with session() as s:
        return list(s.scalars(select(User).order_by(User.id)))


def _page(request: Request, me: User, form: dict | None = None, errors: dict | None = None,
          message: str | None = None, status_code: int = 200):
    return render(request, "users.html", {
        "users": _users(),
        "me": me,
        "roles": ROLES,
        "form": form or {"role": "operator"},
        "errors": errors or {},
        "message": message,
        "saved": request.query_params.get("saved") == "1",
    }, status_code=status_code)


def _edit_page(request: Request, target: User, me: User, form: dict | None = None, errors: dict | None = None,
               status_code: int = 200):
    return render(request, "user_edit.html", {
        "u": target,
        "me": me,
        "roles": ROLES,
        "form": form or {"full_name": target.full_name, "role": target.role},
        "errors": errors or {},
    }, status_code=status_code)


def password_error(password: str, required: bool) -> str | None:
    if not password:
        return "common.required" if required else None
    if len(password) < MIN_PASSWORD_LEN:
        return "users.password_short"
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        return "users.password_long"
    return None


def _get(user_id: int) -> User:
    with session() as s:
        target = s.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404)
    return target


@router.get("")
def users_page(request: Request, user: User = Depends(admin_only)):
    return _page(request, user)


@router.post("")
def user_add(
    request: Request,
    username: str = Form("", max_length=USERNAME_MAX),
    full_name: str = Form(""),
    role: str = Form(""),
    password: str = Form(""),
    user: User = Depends(admin_only),
):
    username, full_name = username.strip(), full_name.strip()[:FULL_NAME_MAX]
    form = {"username": username, "full_name": full_name, "role": role}
    errors = {}
    if not username:
        errors["username"] = "common.required"
    if role not in ROLES:
        errors["role"] = "common.required"
    if error := password_error(password, required=True):
        errors["password"] = error
    if not errors:
        with session() as s:
            if s.scalar(select(User.id).where(User.username == username)) is not None:
                errors["username"] = "users.username_taken"
            else:
                s.add(User(username=username, password_hash=hash_password(password), role=role,
                           full_name=full_name, language="ru", is_active=True))
                try:
                    s.commit()
                except IntegrityError:  # тот же логин создан параллельно
                    s.rollback()
                    errors["username"] = "users.username_taken"
    if errors:
        return _page(request, user, form, errors, status_code=400)
    log.info("user %s (%s) created by %s", username, role, user.username)
    return RedirectResponse("/admin/users?saved=1", status_code=303)


@router.get("/{user_id}")
def user_edit_page(request: Request, user_id: PathId, user: User = Depends(admin_only)):
    return _edit_page(request, _get(user_id), user)


@router.post("/{user_id}")
def user_save(
    request: Request,
    user_id: PathId,
    full_name: str = Form(""),
    role: str = Form(""),
    password: str = Form(""),
    user: User = Depends(admin_only),
):
    target = _get(user_id)
    full_name = full_name.strip()[:FULL_NAME_MAX]
    if target.id == user.id:
        role = target.role  # свою роль администратор не меняет (поле в форме недоступно)
    form = {"full_name": full_name, "role": role}
    errors = {}
    if role not in ROLES:
        errors["role"] = "common.required"
    if error := password_error(password, required=False):
        errors["password"] = error
    if errors:
        return _edit_page(request, target, user, form, errors, status_code=400)
    with session() as s:
        row = s.get(User, user_id)
        old_role = row.role
        row.full_name, row.role = full_name, role
        if password:
            row.password_hash = hash_password(password)
        s.commit()
    log.info("user %s saved by %s: role %s%s", target.username, user.username,
             f"{old_role} -> {role}" if role != old_role else role, ", new password" if password else "")
    return RedirectResponse("/admin/users?saved=1", status_code=303)


@router.post("/{user_id}/active")
def user_active(request: Request, user_id: PathId, active: str | None = Form(None), user: User = Depends(admin_only)):
    """«Заблокировать» и «Разблокировать» в списке пользователей."""
    target = _get(user_id)
    if target.id == user.id:
        return _page(request, user, message="users.self_block", status_code=400)
    with session() as s:
        row = s.get(User, user_id)
        row.is_active = active is not None
        s.commit()
    log.info("user %s %s by %s", target.username, "unblocked" if active is not None else "blocked", user.username)
    return RedirectResponse("/admin/users", status_code=303)
