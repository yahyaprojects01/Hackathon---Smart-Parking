"""Страница «Камеры» (ARCHITECTURE 6.1, 7). Только для администратора.

Адрес rtsp://… показывается маской rtsp://***; при изменении поле адреса пустое,
пустое значение означает «без изменений». Введённый адрес обратно в форму не выводится.
"""

import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from core.add_camera import validate_source
from core.db import session
from core.models import Camera, User, mask_source_ui
from web.auth import require
from web.params import PathId
from web.templating import render

log = logging.getLogger("web.cameras")
router = APIRouter(prefix="/admin/cameras")
admin_only = require("admin")

NAME_MAX = 100
ADDRESS_MAX = 200


def _cameras() -> list[Camera]:
    with session() as s:
        return list(s.scalars(select(Camera).order_by(Camera.id)))


def _page(request: Request, form: dict | None = None, errors: dict | None = None, status_code: int = 200):
    return render(
        request,
        "cameras.html",
        {"cameras": _cameras(), "mask": mask_source_ui, "form": form or {}, "errors": errors or {}},
        status_code=status_code,
    )


def _edit_page(request: Request, cam: Camera, form: dict | None = None, errors: dict | None = None, status_code=200):
    form = form or {"name": cam.name, "address": cam.address, "loop": cam.loop, "enabled": cam.enabled}
    return render(
        request,
        "camera_edit.html",
        {"cam": cam, "mask": mask_source_ui, "form": form, "errors": errors or {}},
        status_code=status_code,
    )


def _validate(name: str, source: str, source_required: bool) -> dict:
    errors = {}
    if not name:
        errors["name"] = "common.required"
    if source_required and not source:
        errors["source"] = "common.required"
    elif source and not validate_source(source):
        errors["source"] = "cam.source_invalid"
    return errors


@router.get("")
def cameras_page(request: Request, user: User = Depends(admin_only)):
    return _page(request)


@router.post("")
def camera_add(
    request: Request,
    name: str = Form(""),
    address: str = Form(""),
    source: str = Form(""),
    loop: str | None = Form(None),
    enabled: str | None = Form(None),
    user: User = Depends(admin_only),
):
    name, source = name.strip()[:NAME_MAX], source.strip()
    form = {"name": name, "address": address.strip()[:ADDRESS_MAX], "loop": loop is not None,
            "enabled": enabled is not None}
    errors = _validate(name, source, source_required=True)
    if errors:
        return _page(request, form, errors, status_code=400)
    with session() as s:
        cam = Camera(name=name, address=form["address"], source_url=source, loop=form["loop"],
                     enabled=form["enabled"], status="offline")
        s.add(cam)
        s.commit()
        log.info("camera %d added by %s: %s", cam.id, user.username, mask_source_ui(source))
    return RedirectResponse("/admin/cameras", status_code=303)


def _get(camera_id: int) -> Camera:
    with session() as s:
        cam = s.get(Camera, camera_id)
    if cam is None:
        raise HTTPException(status_code=404)
    return cam


@router.get("/{camera_id}")
def camera_edit_page(request: Request, camera_id: PathId, user: User = Depends(admin_only)):
    return _edit_page(request, _get(camera_id))


@router.post("/{camera_id}")
def camera_save(
    request: Request,
    camera_id: PathId,
    name: str = Form(""),
    address: str = Form(""),
    source: str = Form(""),
    loop: str | None = Form(None),
    enabled: str | None = Form(None),
    user: User = Depends(admin_only),
):
    cam = _get(camera_id)
    name, source = name.strip()[:NAME_MAX], source.strip()
    form = {"name": name, "address": address.strip()[:ADDRESS_MAX], "loop": loop is not None,
            "enabled": enabled is not None}
    errors = _validate(name, source, source_required=False)
    if errors:
        return _edit_page(request, cam, form, errors, status_code=400)
    with session() as s:
        cam = s.get(Camera, camera_id)
        cam.name, cam.address, cam.loop, cam.enabled = name, form["address"], form["loop"], form["enabled"]
        if source:
            cam.source_url = source
        s.commit()
    log.info("camera %d saved by %s%s", camera_id, user.username, ", new source" if source else "")
    return RedirectResponse("/admin/cameras", status_code=303)


@router.post("/{camera_id}/enabled")
def camera_toggle(camera_id: PathId, enabled: str | None = Form(None), user: User = Depends(admin_only)):
    """Переключатель «Включена» прямо в списке камер."""
    _get(camera_id)
    with session() as s:
        cam = s.get(Camera, camera_id)
        cam.enabled = enabled is not None
        s.commit()
    log.info("camera %d %s by %s", camera_id, "enabled" if enabled is not None else "disabled", user.username)
    return RedirectResponse("/admin/cameras", status_code=303)
