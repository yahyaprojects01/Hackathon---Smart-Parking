"""Живое видео и снимок камеры (ARCHITECTURE 6.3). Только для admin и operator."""

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from core.config import data_dir
from core.db import session
from core.models import Camera, User
from web.auth import require
from web.params import PathId

router = APIRouter()

MJPEG_INTERVAL_SEC = 0.2  # 5 кадров в секунду
BOUNDARY = "frame"
NO_CACHE = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}


def _frame_file(camera_id: int, raw: bool) -> Path:
    with session() as s:
        if s.get(Camera, camera_id) is None:
            raise HTTPException(status_code=404)
    return data_dir() / "live" / (f"cam{camera_id}_raw.jpg" if raw else f"cam{camera_id}.jpg")


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _jpeg(path: Path) -> Response:
    data = _read(path)
    if not data:
        raise HTTPException(status_code=404)
    return Response(content=data, media_type="image/jpeg", headers=NO_CACHE)


@router.get("/api/cameras/{camera_id}/live.jpg")
def live_jpg(camera_id: PathId, user: User = Depends(require("admin", "operator"))):
    return _jpeg(_frame_file(camera_id, raw=False))


@router.get("/api/cameras/{camera_id}/snapshot")
def snapshot(camera_id: PathId, user: User = Depends(require("admin", "operator"))):
    """Чистый кадр для редактора зон. Только у включённой камеры в сети: старый кадр
    выключенной камеры мог быть снят с другого источника (ARCHITECTURE 6.2)."""
    path = _frame_file(camera_id, raw=True)
    with session() as s:
        cam = s.get(Camera, camera_id)
        if cam is None or not cam.enabled or cam.status != "online":
            raise HTTPException(status_code=404)
    return _jpeg(path)


@router.get("/api/cameras/{camera_id}/live.mjpeg")
async def live_mjpeg(request: Request, camera_id: PathId, user: User = Depends(require("admin", "operator"))):
    path = _frame_file(camera_id, raw=False)

    async def frames():
        last_mtime = None
        while not await request.is_disconnected():
            try:
                mtime = path.stat().st_mtime_ns
            except OSError:
                mtime = None
            if mtime is not None and mtime != last_mtime:
                data = await asyncio.to_thread(_read, path)
                if data:
                    last_mtime = mtime
                    yield (
                        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(data)}\r\n\r\n".encode()
                        + data
                        + b"\r\n"
                    )
            await asyncio.sleep(MJPEG_INTERVAL_SEC)

    headers = dict(NO_CACHE)
    headers["X-Accel-Buffering"] = "no"
    return StreamingResponse(frames(), media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}", headers=headers)
