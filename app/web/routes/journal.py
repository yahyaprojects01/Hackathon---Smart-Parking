"""Журнал стоянок, карточка стоянки, исправление номера, выгрузка Excel (п. 4.2 ТЗ, ARCHITECTURE 6.1, 6.4)."""

import logging
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select

from core.db import get_settings, session
from core.models import Camera, Delivery, ParkingSession, User, Zone, utcnow
from core.plates import CORRECTED_PLATE, normalize_input
from core.timeutil import entry_period_utc
from web.auth import require
from web.params import PathId
from web.export_xlsx import XLSX_MEDIA_TYPE, build_journal_xlsx, export_filename
from web.pagination import page_number, paginate
from web.templating import render, request_lang

log = logging.getLogger("web.journal")
router = APIRouter()
staff = require("admin", "operator")
anyone = require("admin", "operator", "recipient")


@dataclass(frozen=True)
class Filters:
    """Фильтры журнала и выгрузки: часть номера и дата въезда «с» и «по», обе включительно."""

    plate: str = ""
    date_from: date | None = None
    date_to: date | None = None

    @classmethod
    def parse(cls, plate: str | None, date_from: str | None, date_to: str | None) -> "Filters":
        return cls(normalize_input(plate), _parse_date(date_from), _parse_date(date_to))

    def params(self) -> dict:
        out = {"plate": self.plate} if self.plate else {}
        if self.date_from:
            out["from"] = self.date_from.isoformat()
        if self.date_to:
            out["to"] = self.date_to.isoformat()
        return out

    def query_string(self) -> str:
        return urlencode(self.params())

    def apply(self, query, tz: str):
        if self.plate:
            query = query.where(ParkingSession.plate.contains(self.plate, autoescape=True))
        start, end = entry_period_utc(self.date_from, self.date_to, tz)
        if start is not None:
            query = query.where(ParkingSession.entry_at >= start)
        if end is not None:
            query = query.where(ParkingSession.entry_at < end)
        return query


def _parse_date(raw: str | None) -> date | None:
    """Дата из поля `<input type="date">` (ГГГГ-ММ-ДД); другое значение фильтр не применяет."""
    try:
        return date.fromisoformat((raw or "").strip()) if raw and len(raw.strip()) == 10 else None
    except ValueError:
        return None


def _ordered(query):
    return query.order_by(ParkingSession.entry_at.desc(), ParkingSession.id.desc())


def last_deliveries(s, session_ids: list[int]) -> dict[int, Delivery]:
    """Последняя запись отправки каждой стоянки (повторная отправка меняет ту же запись, ARCHITECTURE 5)."""
    if not session_ids:
        return {}
    rows = s.scalars(select(Delivery).where(Delivery.session_id.in_(session_ids)).order_by(Delivery.id))
    return {d.session_id: d for d in rows}


def delivery_key(row: ParkingSession, delivery: Delivery | None) -> str | None:
    """Статус отправки: у активной стоянки — пусто, у завершённой без записи — `delivery.none` (ARCHITECTURE 4)."""
    if row.status != "closed":
        return None
    return f"delivery.{delivery.status}" if delivery else "delivery.none"


def zone_names(s) -> dict[int, str]:
    return {z.id: z.name for z in s.scalars(select(Zone))}  # и удалённые: старые стоянки ссылаются на них


@router.get("/journal")
def journal(request: Request, plate: str | None = None, page: str | None = None, user: User = Depends(staff)):
    params = request.query_params
    filters = Filters.parse(plate, params.get("from"), params.get("to"))
    with session() as s:
        tz = get_settings(s)["timezone"]
        query = _ordered(filters.apply(select(ParkingSession), tz))
        result = paginate(s, query, page_number(page))
        deliveries = last_deliveries(s, [r.id for r in result.items])
        zones = zone_names(s)
    qs = filters.query_string()
    context = {
        "page": result,
        "total": result.total,
        "zones": zones,
        "delivery": {r.id: delivery_key(r, deliveries.get(r.id)) for r in result.items},
        "filters": filters,
        "base": f"/journal?{qs}" if qs else "/journal",
        "export_url": f"/journal/export.xlsx?{qs}" if qs else "/journal/export.xlsx",
    }
    headers = {"Vary": "HX-Request"}
    if request.headers.get("HX-Request") and not request.headers.get("HX-History-Restore-Request"):
        # в адресную строку — адрес только с заданными фильтрами, без пустых полей формы
        headers["HX-Push-Url"] = context["base"]
        return render(request, "_journal_results.html", context, headers=headers)
    return render(request, "journal.html", context, headers=headers)


@router.get("/journal/export.xlsx")
def journal_export(request: Request, plate: str | None = None, user: User = Depends(staff)):
    params = request.query_params
    filters = Filters.parse(plate, params.get("from"), params.get("to"))
    now = utcnow()
    with session() as s:
        tz = get_settings(s)["timezone"]
        query = _ordered(filters.apply(select(ParkingSession).where(ParkingSession.status == "closed"), tz))
        rows = list(s.scalars(query))
        deliveries = last_deliveries(s, [r.id for r in rows])
        zones = zone_names(s)
    content = build_journal_xlsx(
        rows, zones, {r.id: delivery_key(r, deliveries.get(r.id)) for r in rows},
        request_lang(request), tz, filters.date_from, filters.date_to, now,
    )
    log.info("journal exported by %s: %d sessions (%s)", user.username, len(rows), filters.query_string() or "all")
    return Response(content, media_type=XLSX_MEDIA_TYPE,
                    headers={"Content-Disposition": f'attachment; filename="{export_filename(now, tz)}"'})


def _card(request: Request, session_id: int, user: User, form_plate: str | None = None,
          error: str | None = None, status_code: int = 200):
    with session() as s:
        row = s.get(ParkingSession, session_id)
        if row is None:
            raise HTTPException(status_code=404)
        zone = s.get(Zone, row.zone_id)
        camera = s.get(Camera, row.camera_id)
        delivery = last_deliveries(s, [row.id]).get(row.id)
    hours = -(-row.paid_sec // 3600) if row.paid_sec is not None else None
    return render(request, "session.html", {
        "r": row,
        "zone_name": zone.name if zone else "",
        "camera_name": camera.name if camera else "",
        "paid_hours": hours,
        "can_edit": user.role in ("admin", "operator"),
        "back_url": "/cabinet" if user.role == "recipient" else "/journal",
        "form_plate": form_plate if form_plate is not None else (row.plate or ""),
        "error": error,
        "saved": request.query_params.get("saved") == "1",
        "queued": request.query_params.get("queued") == "1",
        "dl": delivery,
    }, status_code=status_code)


@router.get("/sessions/{session_id}")
def session_card(request: Request, session_id: PathId, user: User = Depends(anyone)):
    return _card(request, session_id, user)


@router.post("/sessions/{session_id}/plate")
def correct_plate(request: Request, session_id: PathId, plate: str = Form(""), user: User = Depends(staff)):
    """Исправление номера оператором (ARCHITECTURE 6.1): `corrected`, сумма и отправка не меняются."""
    value = normalize_input(plate)
    error = None if CORRECTED_PLATE.match(value) else ("common.required" if not value else "journal.filter_plate_hint")
    if error:
        return _card(request, session_id, user, form_plate=plate, error=error, status_code=400)
    with session() as s:
        row = s.get(ParkingSession, session_id)
        if row is None:
            raise HTTPException(status_code=404)
        old = row.plate
        row.plate, row.plate_status, row.corrected_by = value, "corrected", user.id
        s.commit()
    log.info("session %d plate corrected by %s: %s -> %s", session_id, user.username, old or "-", value)
    return RedirectResponse(f"/sessions/{session_id}?saved=1", status_code=303)


@router.post("/sessions/{session_id}/resend")
def resend(request: Request, session_id: PathId, user: User = Depends(staff)):
    """«Отправить повторно» (ARCHITECTURE 5): pending, attempts = 0, при любом статусе; нет записи — создаётся."""
    now = utcnow()
    with session() as s:
        row = s.get(ParkingSession, session_id)
        if row is None:
            raise HTTPException(status_code=404)
        if row.status != "closed":
            raise HTTPException(status_code=409)  # у активной стоянки отправлять нечего
        delivery = last_deliveries(s, [row.id]).get(row.id)
        if delivery is None:
            delivery = Delivery(session_id=row.id, channel="telegram", created_at=now)
            s.add(delivery)
        delivery.status, delivery.attempts, delivery.next_attempt_at = "pending", 0, now
        s.commit()
    log.info("session %d delivery requeued by %s", session_id, user.username)
    if request.headers.get("HX-Request"):
        return render(request, "_delivery_cell.html", {"r": row, "d": "delivery.pending", "queued": True})
    return RedirectResponse(f"/sessions/{session_id}?queued=1", status_code=303)
