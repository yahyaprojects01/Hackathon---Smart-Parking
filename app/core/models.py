"""Модели SQLAlchemy по ARCHITECTURE, раздел 4. Все даты — UTC без часового пояса."""

from datetime import datetime, timezone
from urllib.parse import urlsplit

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


ROLES = ("admin", "operator", "recipient")
ZONE_KINDS = ("paid", "no_stopping")  # платная парковка, запрет остановки (ARCHITECTURE 4)
LANGUAGES = ("ru", "kk")


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String, nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False)
    full_name: Mapped[str] = mapped_column(String, default="", nullable=False)
    language: Mapped[str] = mapped_column(String, default="ru", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class Camera(Base):
    __tablename__ = "cameras"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    address: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    loop: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    frame_width: Mapped[int | None] = mapped_column(Integer)
    frame_height: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, default="offline", nullable=False)
    last_frame_at: Mapped[datetime | None] = mapped_column(DateTime)


class Zone(Base):
    __tablename__ = "zones"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    camera_id: Mapped[int] = mapped_column(ForeignKey("cameras.id"), nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, default="paid", server_default="paid", nullable=False)
    polygon: Mapped[list] = mapped_column(JSON, nullable=False)
    capacity: Mapped[int | None] = mapped_column(Integer)  # только у платной зоны
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    @property
    def paid(self) -> bool:
        return self.kind == "paid"


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class Recognition(Base):
    __tablename__ = "recognitions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    camera_id: Mapped[int] = mapped_column(ForeignKey("cameras.id"), nullable=False)
    track_uid: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plate: Mapped[str | None] = mapped_column(String)
    plate_status: Mapped[str] = mapped_column(String, nullable=False)
    plate_confidence: Mapped[float | None] = mapped_column(Float)
    reads_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    vehicle_frame_path: Mapped[str] = mapped_column(String, nullable=False)
    plate_crop_path: Mapped[str | None] = mapped_column(String)
    captured_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class ZoneVisit(Base):
    __tablename__ = "zone_visits"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    zone_id: Mapped[int] = mapped_column(ForeignKey("zones.id"), nullable=False)
    camera_id: Mapped[int] = mapped_column(ForeignKey("cameras.id"), nullable=False)
    recognition_id: Mapped[int | None] = mapped_column(ForeignKey("recognitions.id"))
    plate: Mapped[str | None] = mapped_column(String)
    plate_status: Mapped[str] = mapped_column(String, default="unrecognized", nullable=False)
    status: Mapped[str] = mapped_column(String, default="active", nullable=False)
    entry_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    exit_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_sec: Mapped[int | None] = mapped_column(Integer)
    paid_sec: Mapped[int | None] = mapped_column(Integer)
    amount: Mapped[int | None] = mapped_column(Integer)
    tariff_per_hour: Mapped[int | None] = mapped_column(Integer)
    free_minutes: Mapped[int | None] = mapped_column(Integer)
    time_scale: Mapped[int | None] = mapped_column(Integer)
    entry_frame_path: Mapped[str | None] = mapped_column(String)
    exit_frame_path: Mapped[str | None] = mapped_column(String)
    last_bbox: Mapped[list | None] = mapped_column(JSON)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    corrected_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    __table_args__ = (
        Index("ix_visits_plate", "plate"),
        Index("ix_visits_entry_at", "entry_at"),
        Index("ix_visits_status", "status"),
        Index("ix_visits_zone_status", "zone_id", "status"),
    )


def in_paid_zone():
    """Условие запроса: визит платной зоны — стоянка (личный кабинет, аналитика, мониторинг, выгрузка)."""
    return ZoneVisit.zone_id.in_(select(Zone.id).where(Zone.kind == "paid"))


class Delivery(Base):
    __tablename__ = "deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    visit_id: Mapped[int] = mapped_column(ForeignKey("zone_visits.id"), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String, default="telegram", nullable=False)
    status: Mapped[str] = mapped_column(String, default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (Index("ix_deliveries_status_next", "status", "next_attempt_at"),)


def mask_source_ui(source: str) -> str:
    """Адрес камеры в интерфейсе и логах: `rtsp://***` (ARCHITECTURE 7); путь к файлу — как есть."""
    return "rtsp://***" if "://" in source else source


def mask_source_host(source: str) -> str:
    """Адрес камеры в выводе `core.add_camera`: `rtsp://***@хост/…` (ARCHITECTURE 2.5).

    Логин, пароль и путь потока не показываются никогда; хост виден, чтобы
    проверить, что введён нужный адрес. Путь к видеофайлу показывается как есть.
    """
    if "://" not in source:
        return source
    try:
        parts = urlsplit(source)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
    except ValueError:
        return "rtsp://***"
    if not host:
        return "rtsp://***"
    creds = "***@" if "@" in parts.netloc else ""
    return f"{parts.scheme}://{creds}{host}/…"
