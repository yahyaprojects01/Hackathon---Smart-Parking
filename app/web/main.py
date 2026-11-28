"""Веб-сервер FastAPI. Запуск: uvicorn web.main:app (один процесс, ARCHITECTURE 1)."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from core.config import APP_DIR, secret_key, setup_logging
from core.db import init_db
from web import auth, telegram_sender
from web.routes import cabinet, cameras, channels, journal, live, pages, recognitions, settings, users, zones
from web.templating import render

log = logging.getLogger("web")

SESSION_MAX_AGE = 12 * 3600  # 12 часов (ARCHITECTURE 7)
LOGIN_REQUIRED_URL = "/login?required=1"
# все маршруты приложения; матрица доступа (tests/test_access_matrix.py) сверяется с этим списком
ROUTERS = [auth.router, pages.router, cameras.router, live.router, zones.router, recognitions.router,
           settings.router, channels.router, journal.router, cabinet.router, users.router]


def create_app(start_sender: bool = True) -> FastAPI:
    """start_sender=False — в тестах: отправщик Telegram не запускается, обход вызывается из теста."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        setup_logging()
        init_db()
        auth.ensure_admin()
        task = asyncio.create_task(telegram_sender.sender_loop()) if start_sender else None
        log.info("web started")
        yield
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # cookie подписана SECRET_KEY, HttpOnly (по умолчанию в Starlette), SameSite=Lax
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key(),
        session_cookie="uv_session",
        max_age=SESSION_MAX_AGE,
        same_site="lax",
    )
    app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
    for router in ROUTERS:
        app.include_router(router)

    # HTMX-запрос: перезагрузка всей страницы, а не страница входа или ошибки внутри фрагмента (ARCHITECTURE 6.1)
    @app.exception_handler(auth.LoginRequired)
    async def _login_required(request: Request, _exc):
        if request.headers.get("HX-Request"):
            return Response(status_code=401, headers={"HX-Redirect": LOGIN_REQUIRED_URL})
        return RedirectResponse(LOGIN_REQUIRED_URL, status_code=303)

    @app.exception_handler(auth.Forbidden)
    async def _forbidden(request: Request, _exc):
        if request.headers.get("HX-Request"):
            return Response(status_code=403, headers={"HX-Refresh": "true"})
        return render(request, "error.html", {"message": "login.forbidden"}, status_code=403)

    @app.exception_handler(RequestValidationError)
    async def _bad_request(request: Request, _exc):
        # ID не число или вне диапазона (web.params): такой записи нет — страница 404, а не JSON и не 500
        return render(request, "error.html", {"message": "common.not_found"}, status_code=404)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        key = "common.not_found" if exc.status_code == 404 else "common.error"
        return render(request, "error.html", {"message": key}, status_code=exc.status_code)

    return app


app = create_app()
