"""Страницы. На этапе 1 — заготовки мониторинга и личного кабинета (наполняются на этапах 3–10)."""

from fastapi import APIRouter, Depends, Request

from core.models import User
from web.auth import require
from web.templating import render

router = APIRouter()


@router.get("/")
def monitoring(request: Request, user: User = Depends(require("admin", "operator"))):
    return render(request, "monitoring.html")


@router.get("/cabinet")
def cabinet(request: Request, user: User = Depends(require("admin", "recipient"))):
    return render(request, "cabinet.html")
