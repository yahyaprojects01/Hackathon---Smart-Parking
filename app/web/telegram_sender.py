"""Отправщик Telegram — фоновая задача в web (ARCHITECTURE 5, п. 4.2 ТЗ).

Каждые 5 с берёт записи deliveries со статусом pending или failed, у которых подошло
next_attempt_at, и отправляет альбом из кадров въезда и выезда с текстом записи.
Повторы: после 1–4-й неудачи через 30 с, после 5-й — статус failed и дальше раз в 5 мин до успеха.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

import httpx
from sqlalchemy import select, update

from core.config import data_dir, mask_secrets
from core.db import get_settings, session
from core.i18n import translate
from core.models import Delivery, ParkingSession, Zone, utcnow
from core.plates import format_plate
from core.timeutil import fmt_datetime, fmt_duration

log = logging.getLogger("web.telegram")

API_URL = "https://api.telegram.org"
POLL_SEC = 5
BATCH = 20
TIMEOUT_SEC = 20
RETRY_SHORT = timedelta(seconds=30)
RETRY_LONG = timedelta(minutes=5)
FAILED_AFTER = 5
ERROR_MAX_LEN = 300


class SendError(Exception):
    """Неудачная попытка: текст уже без токена и не длиннее ERROR_MAX_LEN."""


def make_client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_SEC)


def mask_token(token: str) -> str:
    """Маска токена на странице «Каналы отправки»: `••••••••` и последние 4 символа."""
    if not token:
        return ""
    return "••••••••" + (token[-4:] if len(token) > 8 else "")


def _error_text(text: str, token: str) -> str:
    if token:
        text = text.replace(token, "***")
    return mask_secrets(text)[:ERROR_MAX_LEN]


def _call(client: httpx.Client, token: str, method: str, data: dict, files: dict | None = None) -> None:
    """Один вызов Bot API; любая неудача — SendError с текстом ошибки (ARCHITECTURE 5)."""
    try:
        r = client.post(f"{API_URL}/bot{token}/{method}", data=data, files=files)
    except httpx.HTTPError as e:
        raise SendError(_error_text(f"{type(e).__name__}: {e}", token)) from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code == 200 and body.get("ok"):
        return
    description = body.get("description") if isinstance(body, dict) else None
    raise SendError(_error_text(description or f"HTTP {r.status_code}", token))


def send_text(client: httpx.Client, token: str, chat_id: str, text: str) -> None:
    _call(client, token, "sendMessage", {"chat_id": chat_id, "text": text})


@dataclass(frozen=True)
class Record:
    text: str
    entry_frame: Path | None
    exit_frame: Path | None


def record_text(row: ParkingSession, zone_name: str, lang: str, tz: str) -> str:
    """Текст записи — 7 строк п. 4.2 ТЗ и строка демо-режима при ускорении (I18N, раздел 15)."""
    t = partial(translate, lang)
    plate = format_plate(row.plate) if row.plate else t("plate.unrecognized")
    lines = [
        t("tg.header"),
        t("tg.plate", plate=plate),
        t("tg.zone", zone=zone_name),
        t("tg.entry", time=fmt_datetime(row.entry_at, tz)),
        t("tg.exit", time=fmt_datetime(row.exit_at, tz)),
        t("tg.duration", duration=fmt_duration(row.duration_sec, t)),
        t("tg.paid", paid=fmt_duration(row.paid_sec, t)),
        t("tg.amount", amount=row.amount),
    ]
    if row.time_scale and row.time_scale != 1:
        lines.append(t("tg.demo", k=row.time_scale))
    return "\n".join(lines)


def _frame(rel: str | None) -> Path | None:
    if not rel:
        return None
    path = data_dir() / rel
    return path if path.is_file() else None


def send_record(client: httpx.Client, token: str, chat_id: str, record: Record) -> None:
    """Альбом из двух кадров; без файла кадра — оставшийся кадр или только текст (ARCHITECTURE 5).
    Подпись — только у первого фото: Telegram показывает подпись под альбомом, лишь когда она одна."""
    photos = [(name, path) for name, path in (("entry", record.entry_frame), ("exit", record.exit_frame)) if path]
    if len(photos) == 2:
        media = [
            {"type": "photo", "media": "attach://entry", "caption": record.text},
            {"type": "photo", "media": "attach://exit"},
        ]
        files = {name: (f"{name}.jpg", path.read_bytes(), "image/jpeg") for name, path in photos}
        _call(client, token, "sendMediaGroup", {"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)}, files)
    elif photos:
        name, path = photos[0]
        _call(client, token, "sendPhoto", {"chat_id": chat_id, "caption": record.text},
              {"photo": (f"{name}.jpg", path.read_bytes(), "image/jpeg")})
    else:
        send_text(client, token, chat_id, record.text)


def next_after_failure(attempts: int, now: datetime) -> tuple[str, datetime]:
    """Статус и время следующей попытки после неудачи номер `attempts` (ARCHITECTURE 5)."""
    if attempts < FAILED_AFTER:
        return "pending", now + RETRY_SHORT
    return "failed", now + RETRY_LONG


def run_once(client: httpx.Client, clock: Callable[[], datetime] = utcnow) -> int:
    """Один обход очереди. Возвращает число попыток отправки. clock — часы UTC (в тестах — свои)."""
    now = clock()
    with session() as s:
        settings = get_settings(s)
        if not settings["telegram_enabled"]:
            return 0
        token, chat_id = settings["telegram_bot_token"], settings["telegram_chat_id"]
        lang, tz = settings["telegram_language"], settings["timezone"]
        due = list(s.scalars(
            select(Delivery)
            .where(Delivery.channel == "telegram", Delivery.status.in_(("pending", "failed")),
                   Delivery.next_attempt_at <= now)
            .order_by(Delivery.next_attempt_at, Delivery.id)
            .limit(BATCH)
        ))
        jobs = []
        for d in due:
            row = s.get(ParkingSession, d.session_id)
            zone = s.get(Zone, row.zone_id) if row else None
            record = None
            if row is not None:
                record = Record(record_text(row, zone.name if zone else "", lang, tz),
                                _frame(row.entry_frame_path), _frame(row.exit_frame_path))
            jobs.append((d.id, d.session_id, d.status, d.attempts, d.next_attempt_at, record))

    for delivery_id, session_id, status, attempts, next_at, record in jobs:
        error = None
        try:
            if not token or not chat_id:
                raise SendError("bot token or chat ID is not set")
            if record is None:
                raise SendError("parking session not found")
            send_record(client, token, chat_id, record)
        except SendError as e:
            error = str(e)
        except Exception as e:  # чтение кадра и прочее: попытка неудачна, обход продолжается
            error = _error_text(f"{type(e).__name__}: {e}", token)
        done = clock()
        if error is None:
            values = {"status": "sent", "sent_at": done, "next_attempt_at": None}
        else:
            new_status, next_attempt = next_after_failure(attempts + 1, done)
            values = {"status": new_status, "attempts": attempts + 1, "last_error": error, "next_attempt_at": next_attempt}
        with session() as s:
            # запись поставили в очередь повторно во время попытки — результат не пишется (ARCHITECTURE 5)
            changed = s.execute(
                update(Delivery)
                .where(Delivery.id == delivery_id, Delivery.status == status, Delivery.attempts == attempts,
                       Delivery.next_attempt_at == next_at)
                .values(**values)
            ).rowcount
            s.commit()
        if error is None:
            log.info("delivery %d (session %d) sent", delivery_id, session_id)
        else:
            log.warning("delivery %d (session %d) attempt %d failed: %s", delivery_id, session_id, attempts + 1, error)
        if not changed:
            log.info("delivery %d requeued during the attempt, result not stored", delivery_id)
    return len(jobs)


async def sender_loop() -> None:
    log.info("telegram sender started")
    with make_client() as client:
        while True:
            try:
                await asyncio.to_thread(run_once, client)
            except Exception:
                log.exception("telegram sender pass failed")
            await asyncio.sleep(POLL_SEC)
