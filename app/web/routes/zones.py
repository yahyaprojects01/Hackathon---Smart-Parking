"""Редактор зон `/admin/zones` (ARCHITECTURE 6.2). Только для администратора.

Полигон приходит из формы JSON-строкой `[[x, y], …]` в долях кадра 0..1.
Удаление мягкое: `enabled = false`, зона скрыта из списка, старые визиты
сохраняют ссылку на неё (ARCHITECTURE 4).
"""

import json
import logging
import math

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from core.db import session
from core.models import Camera, User, Zone
from web.auth import require
from web.params import FormId, PathId, QueryId
from web.templating import render

log = logging.getLogger("web.zones")
router = APIRouter(prefix="/admin/zones")
admin_only = require("admin")

NAME_MAX = 100
CAPACITY_MIN, CAPACITY_MAX = 1, 1000
POINTS_MIN, POINTS_MAX = 3, 100


def parse_polygon(raw: str) -> list[list[float]] | None:
    """Точки в долях кадра, обрезанные до 0..1. None — меньше 3 точек или неверный формат."""
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return None
    if not isinstance(data, list) or not POINTS_MIN <= len(data) <= POINTS_MAX:
        return None
    points = []
    for p in data:
        if not isinstance(p, list) or len(p) != 2:
            return None
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        points.append([round(min(1.0, max(0.0, x)), 4), round(min(1.0, max(0.0, y)), 4)])
    return points


def parse_capacity(raw: str) -> int | None:
    try:
        value = int(raw.strip())
    except (AttributeError, ValueError):
        return None
    return value if CAPACITY_MIN <= value <= CAPACITY_MAX else None


def _cameras() -> list[Camera]:
    with session() as s:
        return list(s.scalars(select(Camera).order_by(Camera.id)))


def _zones(camera_id: int) -> list[Zone]:
    with session() as s:
        return list(s.scalars(select(Zone).where(Zone.camera_id == camera_id, Zone.enabled).order_by(Zone.id)))


def _get_zone(zone_id: int) -> Zone:
    with session() as s:
        zone = s.get(Zone, zone_id)
    if zone is None or not zone.enabled:
        raise HTTPException(status_code=404)
    return zone


def _page(request: Request, camera_id: int | None, zone_key: str | None,
          form: dict | None = None, errors: dict | None = None, status_code: int = 200):
    cameras = _cameras()
    camera = next((c for c in cameras if c.id == camera_id), None)
    if camera is None and cameras:
        camera = next((c for c in cameras if c.enabled), cameras[0])
    zones = _zones(camera.id) if camera else []
    current = None
    if zone_key != "new":
        current = next((z for z in zones if str(z.id) == zone_key), None)
        if current is None and zone_key is None and zones:
            current = zones[0]
    if form is None:
        form = {"name": current.name, "capacity": str(current.capacity), "polygon": current.polygon} if current \
            else {"name": "", "capacity": "1", "polygon": []}
    others = [{"polygon": z.polygon} for z in zones if current is None or z.id != current.id]
    return render(
        request,
        "zones.html",
        {
            "cameras": cameras,
            "camera": camera,
            "zones": zones,
            "current": current,
            "form": form,
            "errors": errors or {},
            "others": others,
            "saved": request.query_params.get("saved") == "1",
            "capacity_min": CAPACITY_MIN,
            "capacity_max": CAPACITY_MAX,
        },
        status_code=status_code,
    )


def _validate(name: str, capacity: str, polygon: str) -> tuple[dict, dict]:
    errors = {}
    if not name:
        errors["name"] = "common.required"
    cap = parse_capacity(capacity)
    if cap is None:
        errors["capacity"] = "common.invalid_number"
    points = parse_polygon(polygon)
    if points is None:
        errors["polygon"] = "zone.min_points"
    return errors, {"name": name, "capacity": cap, "polygon": points}


def _form_back(name: str, capacity: str, polygon: str) -> dict:
    """Введённые значения для повторного показа формы с ошибкой."""
    try:
        points = json.loads(polygon or "[]")
        points = points if isinstance(points, list) else []
    except ValueError:
        points = []
    return {"name": name, "capacity": capacity.strip(), "polygon": points}


def _redirect(camera_id: int, zone_id: int | None = None, saved: bool = False) -> RedirectResponse:
    url = f"/admin/zones?camera={camera_id}"
    if zone_id is not None:
        url += f"&zone={zone_id}"
    if saved:
        url += "&saved=1"
    return RedirectResponse(url, status_code=303)


@router.get("")
def zones_page(request: Request, camera: QueryId = None, zone: str | None = None,
               user: User = Depends(admin_only)):
    return _page(request, camera, zone)


@router.post("")
def zone_create(
    request: Request,
    camera_id: FormId,
    name: str = Form(""),
    capacity: str = Form(""),
    polygon: str = Form(""),
    user: User = Depends(admin_only),
):
    with session() as s:
        if s.get(Camera, camera_id) is None:
            raise HTTPException(status_code=404)
    name = name.strip()[:NAME_MAX]
    errors, clean = _validate(name, capacity, polygon)
    if errors:
        return _page(request, camera_id, "new", _form_back(name, capacity, polygon), errors, status_code=400)
    with session() as s:
        zone = Zone(camera_id=camera_id, name=clean["name"], capacity=clean["capacity"],
                    polygon=clean["polygon"], enabled=True)
        s.add(zone)
        s.commit()
        zone_id = zone.id
    log.info("zone %d created on camera %d by %s", zone_id, camera_id, user.username)
    return _redirect(camera_id, zone_id, saved=True)


@router.post("/{zone_id}")
def zone_save(
    request: Request,
    zone_id: PathId,
    name: str = Form(""),
    capacity: str = Form(""),
    polygon: str = Form(""),
    user: User = Depends(admin_only),
):
    zone = _get_zone(zone_id)
    name = name.strip()[:NAME_MAX]
    errors, clean = _validate(name, capacity, polygon)
    if errors:
        return _page(request, zone.camera_id, str(zone_id), _form_back(name, capacity, polygon), errors,
                     status_code=400)
    with session() as s:
        zone = s.get(Zone, zone_id)
        zone.name, zone.capacity, zone.polygon = clean["name"], clean["capacity"], clean["polygon"]
        s.commit()
    log.info("zone %d saved by %s", zone_id, user.username)
    return _redirect(zone.camera_id, zone_id, saved=True)


@router.post("/{zone_id}/delete")
def zone_delete(zone_id: PathId, user: User = Depends(admin_only)):
    zone = _get_zone(zone_id)
    with session() as s:
        s.get(Zone, zone_id).enabled = False
        s.commit()
    log.info("zone %d deleted by %s", zone_id, user.username)
    return _redirect(zone.camera_id)
