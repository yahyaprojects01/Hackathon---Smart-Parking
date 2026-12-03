"""Вход, выход, смена языка, проверка роли."""

import hmac
import logging
from urllib.parse import urlsplit

import bcrypt
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from core.config import admin_credentials, demo_login
from core.db import session
from core.i18n import normalize_lang
from core.models import LANGUAGES, User
from web.templating import render

log = logging.getLogger(__name__)
router = APIRouter()

MIN_PASSWORD_LEN = 8
_BCRYPT_MAX_BYTES = 72
# Хеш для сравнения, когда логина нет: время ответа не выдаёт существование логина.
_DUMMY_HASH = bcrypt.hashpw(b"dummy-password", bcrypt.gensalt()).decode()


class LoginRequired(Exception):
    pass


class Forbidden(Exception):
    pass


def hash_password(password: str) -> str:
    raw = password.encode("utf-8")
    if len(raw) > _BCRYPT_MAX_BYTES:
        raise ValueError("password too long")
    return bcrypt.hashpw(raw, bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    raw = password.encode("utf-8")
    if len(raw) > _BCRYPT_MAX_BYTES:
        return False
    try:
        return bcrypt.checkpw(raw, password_hash.encode())
    except ValueError:
        return False


def ensure_admin() -> None:
    """Первый администратор из ADMIN_USERNAME / ADMIN_PASSWORD, если пользователей ещё нет."""
    username, password = admin_credentials()
    with session() as s:
        if s.scalar(select(func.count()).select_from(User)):
            return
        if len(password) < MIN_PASSWORD_LEN:
            log.error("ADMIN_PASSWORD не задан или короче %d символов: администратор не создан", MIN_PASSWORD_LEN)
            return
        s.add(User(username=username, password_hash=hash_password(password), role="admin", full_name="", language="ru"))
        s.commit()
        log.info("Создан первый администратор: %s", username)


def current_user(request: Request) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    with session() as s:
        user = s.get(User, uid)
    if user is None or not user.is_active:
        request.session.pop("uid", None)
        return None
    return user


def require(*roles: str):
    """Зависимость FastAPI: пользователь вошёл и его роль разрешена для маршрута."""

    def dependency(request: Request) -> User:
        user = current_user(request)
        if user is None:
            raise LoginRequired()
        if user.role not in roles:
            raise Forbidden()
        request.state.user = user
        return user

    return dependency


def home_for(user: User) -> str:
    return "/cabinet" if user.role == "recipient" else "/"


def _demo_accounts(request: Request) -> list[User]:
    """Учётные записи для демо-входа, если ссылка с ключом уже открывалась в этой сессии."""
    _key, usernames = demo_login()
    if not usernames or not request.session.get("demo"):
        return []
    with session() as s:
        users = {u.username: u for u in s.scalars(select(User).where(User.username.in_(usernames))) if u.is_active}
    return [users[name] for name in usernames if name in users]


def _start_session(request: Request, s, user: User) -> RedirectResponse:
    # язык, выбранный на странице входа, сохраняется в учётной записи
    lang = normalize_lang(request.session.get("lang") or user.language)
    user.language = lang
    s.commit()
    demo = request.session.get("demo")
    request.session.clear()
    request.session["uid"] = user.id
    request.session["lang"] = lang
    if demo:
        request.session["demo"] = True
    log.info("Вход: %s (%s)", user.username, user.role)
    return RedirectResponse(home_for(user), status_code=303)


def _login_page(request: Request, context: dict, status_code: int = 200):
    context["demo_accounts"] = _demo_accounts(request)
    return render(request, "login.html", context, status_code=status_code)


@router.get("/login")
def login_page(request: Request, required: int = 0, demo: str = ""):
    key, _users = demo_login()
    # ссылка с верным ключом открывает демо-вход до конца сессии, в том числе после выхода
    if key and demo and hmac.compare_digest(demo.encode(), key.encode()):
        request.session["demo"] = True
    user = current_user(request)
    if user is not None:
        return RedirectResponse(home_for(user), status_code=303)
    return _login_page(request, {"message": "login.required" if required else None})


@router.post("/login")
def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
    username = username.strip()
    with session() as s:
        user = s.scalar(select(User).where(User.username == username))
        ok = verify_password(password, user.password_hash if user else _DUMMY_HASH)
        if not (user and ok and user.is_active):
            log.info("Неудачный вход: %s", username[:64])
            return _login_page(request, {"error": "login.error", "username": username}, status_code=401)
        return _start_session(request, s, user)


@router.post("/login/demo")
def login_demo(request: Request, username: str = Form("")):
    """Вход одним нажатием: только из сессии, где открывалась ссылка с ключом, и только в демо-логины."""
    _key, usernames = demo_login()
    if not request.session.get("demo") or username not in usernames:
        return RedirectResponse("/login", status_code=303)
    with session() as s:
        user = s.scalar(select(User).where(User.username == username))
        if user is None or not user.is_active:
            return RedirectResponse("/login", status_code=303)
        log.info("Демо-вход по ссылке")
        return _start_session(request, s, user)


@router.get("/logout")
def logout(request: Request):
    lang = request.session.get("lang")
    demo = request.session.get("demo")
    request.session.clear()
    if lang:
        request.session["lang"] = lang
    if demo:
        request.session["demo"] = True
    return RedirectResponse("/login", status_code=303)


def _safe_back(referer: str | None) -> str:
    """Возврат на страницу, где переключили язык; только путь этого же сайта."""
    if not referer:
        return "/"
    parts = urlsplit(referer)
    path = parts.path or "/"
    if not path.startswith("/") or path.startswith("//") or path.startswith("/lang/"):
        return "/"
    return path + (f"?{parts.query}" if parts.query else "")


@router.get("/lang/{code}")
def set_language(request: Request, code: str):
    if code not in LANGUAGES:
        raise HTTPException(status_code=404)
    request.session["lang"] = code
    uid = request.session.get("uid")
    if uid:
        with session() as s:
            user = s.get(User, uid)
            if user is not None:
                user.language = code
                s.commit()
    return RedirectResponse(_safe_back(request.headers.get("referer")), status_code=303)
