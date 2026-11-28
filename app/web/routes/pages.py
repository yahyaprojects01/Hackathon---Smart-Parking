"""Страницы: мониторинг (живое видео, свободные места, стоянки и события) и аналитика (ARCHITECTURE 6.1, 6.5)."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from core import analytics
from core.db import get_settings, session
from core.models import Camera, User, utcnow
from web.auth import require
from web.params import PathId
from web.routes.journal import parse_date, zone_names
from web.templating import render

router = APIRouter()
staff = require("admin", "operator")


def _summary(s) -> dict:
    zones = analytics.free_places(s)
    return {
        "zones": zones,
        "active": analytics.active_sessions(s),
        "events": analytics.recent_events(s),
        "zone_names": zone_names(s),
    }


@router.get("/")
def monitoring(request: Request, user: User = Depends(staff)):
    with session() as s:
        cameras = list(s.scalars(select(Camera).where(Camera.enabled.is_(True)).order_by(Camera.id)))
        context = {"cameras": cameras, **_summary(s)}
    return render(request, "monitoring.html", context)


@router.get("/monitoring/summary")
def monitoring_summary(request: Request, user: User = Depends(staff)):
    """HTMX-фрагмент: свободные места, «Сейчас на парковке», «Последние события» — каждые 3 с вместе."""
    with session() as s:
        context = _summary(s)
    return render(request, "_monitoring_summary.html", context)


@router.get("/monitoring/cameras/{camera_id}/status")
def camera_status(request: Request, camera_id: PathId, user: User = Depends(staff)):
    """HTMX-фрагмент: состояние камеры, обновляется на мониторинге каждые 3 с."""
    with session() as s:
        cam = s.get(Camera, camera_id)
    if cam is None:
        raise HTTPException(status_code=404)
    return render(request, "_camera_status.html", {"cam": cam})


@router.get("/analytics")
def analytics_page(request: Request, user: User = Depends(require("admin", "operator", "recipient"))):
    params = request.query_params
    now = utcnow()
    with session() as s:
        tz = get_settings(s)["timezone"]
        today = analytics.today_local(tz, now)
        day = parse_date(params.get("day")) or today
        date_from, date_to = analytics.normalize_period(parse_date(params.get("from")),
                                                        parse_date(params.get("to")), today)
        zones = analytics.free_places(s)
        occupancy = analytics.occupancy_for_day(s, day, tz, now)
        revenue = analytics.revenue_by_day(s, date_from, date_to, tz)
    context = {
        "day": day,
        "date_from": date_from,
        "date_to": date_to,
        "free": sum(z.free for z in zones),
        "capacity": sum(z.capacity for z in zones),
        "occupancy": occupancy,
        "revenue": revenue,
    }
    return render(request, "analytics.html", context)
