"""Страницы: мониторинг (живое видео включённых камер) и личный кабинет (наполняется на этапе 10)."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from core.db import session
from core.models import Camera, User
from web.auth import require
from web.params import PathId
from web.templating import render

router = APIRouter()
staff = require("admin", "operator")


@router.get("/")
def monitoring(request: Request, user: User = Depends(staff)):
    with session() as s:
        cameras = list(s.scalars(select(Camera).where(Camera.enabled.is_(True)).order_by(Camera.id)))
    return render(request, "monitoring.html", {"cameras": cameras})


@router.get("/monitoring/cameras/{camera_id}/status")
def camera_status(request: Request, camera_id: PathId, user: User = Depends(staff)):
    """HTMX-фрагмент: состояние камеры, обновляется на мониторинге каждые 3 с."""
    with session() as s:
        cam = s.get(Camera, camera_id)
    if cam is None:
        raise HTTPException(status_code=404)
    return render(request, "_camera_status.html", {"cam": cam})


@router.get("/cabinet")
def cabinet(request: Request, user: User = Depends(require("admin", "recipient"))):
    return render(request, "cabinet.html")
