"""Страница «Распознавания» (п. 4.1 ТЗ, ARCHITECTURE 2.4) и кадры визитов и распознаваний."""

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select

from core.config import data_dir
from core.db import session
from core.models import Camera, Recognition, User, Zone, ZoneVisit
from core.plates import format_plate
from web.auth import Forbidden, require
from web.pagination import page_number, paginate
from web.templating import render

router = APIRouter()

# frames/2026/12/05/s000123_entry.jpg, frames/2026/12/05/r000456_vehicle.jpg (ARCHITECTURE 4);
# номер дополняется нулями до 6 цифр, с миллионной записи цифр становится больше
FRAME_PATH = re.compile(r"^frames/\d{4}/\d{2}/\d{2}/(s\d{6,}_(entry|exit)|r\d{6,}_(vehicle|plate))\.jpg$")
VISIT_FRAME = re.compile(r"/s(\d{6,})_(entry|exit)\.jpg$")  # кадр въезда или выезда; группа 1 — номер визита


@router.get("/recognitions")
def recognitions(request: Request, page: str | None = None, user: User = Depends(require("admin", "operator"))):
    query = select(Recognition).order_by(Recognition.captured_at.desc(), Recognition.id.desc())
    with session() as s:
        result = paginate(s, query, page_number(page))
        cameras = {c.id: c.name for c in s.scalars(select(Camera))}
    return render(request, "recognitions.html",
                  {"page": result, "cameras": cameras, "format_plate": format_plate})


def _paid_visit_frame(path: str) -> bool:
    m = VISIT_FRAME.search(path)
    if m is None:
        return False
    with session() as s:
        visit = s.get(ZoneVisit, int(m.group(1)))
        zone = s.get(Zone, visit.zone_id) if visit else None
    return zone is not None and zone.paid


@router.get("/frames/{path:path}")
def frame(path: str, user: User = Depends(require("admin", "operator", "recipient"))):
    """Кадры только после входа (ARCHITECTURE 4): получателю — только кадры въезда и выезда стоянок платных зон."""
    if not FRAME_PATH.match(path):
        raise HTTPException(status_code=404)
    if user.role == "recipient" and not _paid_visit_frame(path):
        raise Forbidden()
    file = data_dir() / path
    if not file.is_file():
        raise HTTPException(status_code=404)
    # кадр выезда и кадры распознаваний перезаписываются: браузер каждый раз сверяет версию
    return FileResponse(file, media_type="image/jpeg", headers={"Cache-Control": "private, no-cache"})
