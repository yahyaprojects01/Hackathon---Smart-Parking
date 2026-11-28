"""Подключение SQLite (WAL), создание схемы, настройки по умолчанию (ARCHITECTURE 4)."""

import logging
import sqlite3
import time

from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

from core.config import data_dir, db_path
from core.models import Base, Setting, Zone

log = logging.getLogger(__name__)

# Значения по умолчанию таблицы settings (ARCHITECTURE 4). Хранятся строками.
DEFAULT_SETTINGS: dict[str, str] = {
    "tariff_per_hour": "100",
    "free_minutes": "15",
    "time_scale": "1",
    "enter_confirm_sec": "10",
    "exit_confirm_sec": "20",
    "process_fps": "2",
    "timezone": "Asia/Almaty",
    "telegram_enabled": "false",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "telegram_language": "ru",
}

INT_SETTINGS = {"tariff_per_hour", "free_minutes", "time_scale", "enter_confirm_sec", "exit_confirm_sec", "process_fps"}
BOOL_SETTINGS = {"telegram_enabled"}

_engine: Engine | None = None
_session_factory: sessionmaker | None = None


def _on_connect(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=10000")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.close()


def engine() -> Engine:
    global _engine, _session_factory
    if _engine is None:
        data_dir().mkdir(parents=True, exist_ok=True)
        _engine = create_engine(f"sqlite:///{db_path()}", connect_args={"timeout": 10})
        event.listen(_engine, "connect", _on_connect)
        _session_factory = sessionmaker(_engine, expire_on_commit=False)
    return _engine


def reset_engine() -> None:
    """Для тестов: закрыть подключение, чтобы следующий вызов открыл новую БД."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


def session() -> Session:
    engine()
    assert _session_factory is not None
    return _session_factory()


# индексы таблицы визитов первой версии: старое имя, новое имя, столбцы
_RENAMED_INDEXES = (
    ("ix_sessions_plate", "ix_visits_plate", "plate"),
    ("ix_sessions_entry_at", "ix_visits_entry_at", "entry_at"),
    ("ix_sessions_status", "ix_visits_status", "status"),
    ("ix_sessions_zone_status", "ix_visits_zone_status", "zone_id, status"),
)


def _rebuild_zones(cur) -> None:
    """Таблица zones первой версии: без kind, capacity NOT NULL. SQLite не снимает NOT NULL со столбца,
    поэтому строки копируются в новую таблицу (kind = paid), старая удаляется, новая получает её имя."""
    ddl = str(CreateTable(Zone.__table__).compile(dialect=sqlite_dialect.dialect())).strip()
    cur.execute(ddl.replace("CREATE TABLE zones", "CREATE TABLE zones_new", 1))
    cur.execute("INSERT INTO zones_new (id, camera_id, name, kind, polygon, capacity, enabled, created_at, updated_at) "
                "SELECT id, camera_id, name, 'paid', polygon, capacity, enabled, created_at, updated_at FROM zones")
    cur.execute("DROP TABLE zones")
    cur.execute("ALTER TABLE zones_new RENAME TO zones")


def _migrate(eng: Engine) -> None:
    """Перенос существующей БД к текущей схеме в одной транзакции (ARCHITECTURE 4). Повторный вызов ничего не меняет."""
    raw = eng.raw_connection()
    try:
        con = raw.driver_connection
        level = con.isolation_level
        con.isolation_level = None  # транзакцией управляем сами: DDL внутри BEGIN IMMEDIATE
        cur = con.cursor()
        try:
            # пересоздание zones удаляет таблицу, на которую ссылаются визиты: проверка ключей — в конце, вручную;
            # PRAGMA foreign_keys внутри транзакции не действует, поэтому до BEGIN. Обе команды — внутри try:
            # если BEGIN не дождался блокировки, подключение всё равно вернётся в пул с проверкой ключей
            cur.execute("PRAGMA foreign_keys=OFF")
            cur.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            # визиты в зону назывались parking_sessions; ссылка из deliveries переименовывается вместе с таблицей
            if "parking_sessions" in tables and "zone_visits" not in tables:
                cur.execute("ALTER TABLE parking_sessions RENAME TO zone_visits")
                log.info("init_db: parking_sessions -> zone_visits")
            indexes = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            for old, new, columns in _RENAMED_INDEXES:
                if old in indexes:
                    cur.execute(f"DROP INDEX {old}")
                    cur.execute(f"CREATE INDEX IF NOT EXISTS {new} ON zone_visits ({columns})")
                    log.info("init_db: index %s -> %s", old, new)
            if "deliveries" in tables:
                columns = {r[1] for r in cur.execute("PRAGMA table_info(deliveries)")}
                if "session_id" in columns and "visit_id" not in columns:
                    cur.execute("ALTER TABLE deliveries RENAME COLUMN session_id TO visit_id")
                    cur.execute("DROP INDEX IF EXISTS ix_deliveries_session_id")
                    cur.execute("CREATE INDEX IF NOT EXISTS ix_deliveries_visit_id ON deliveries (visit_id)")
                    log.info("init_db: deliveries.session_id -> visit_id")
            # тип зоны и необязательное число мест (этап 16): у существующих зон — платная парковка
            if "zones" in tables:
                columns = {r[1]: r[3] for r in cur.execute("PRAGMA table_info(zones)")}  # имя → notnull
                if "kind" not in columns or columns.get("capacity"):
                    _rebuild_zones(cur)
                    log.info("init_db: zones rebuilt with kind = paid, capacity nullable")
            if "cameras" in tables:
                if "address" not in {r[1] for r in cur.execute("PRAGMA table_info(cameras)")}:
                    cur.execute("ALTER TABLE cameras ADD COLUMN address VARCHAR DEFAULT '' NOT NULL")
                    log.info("init_db: cameras.address added")
            broken = cur.execute("PRAGMA foreign_key_check").fetchall()
            if broken:
                raise RuntimeError(f"init_db: foreign key check failed: {broken[:5]}")
            cur.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                cur.execute("ROLLBACK")
            raise
        finally:
            cur.execute("PRAGMA foreign_keys=ON")
            con.isolation_level = level
            cur.close()
    finally:
        raw.close()


def init_db() -> None:
    """Перенос, схема и настройки по умолчанию. Безопасно вызывать из web и worker одновременно."""
    for attempt in range(5):
        try:
            _migrate(engine())
            Base.metadata.create_all(engine())
            with session() as s:
                for key, value in DEFAULT_SETTINGS.items():
                    s.execute(sqlite_insert(Setting).values(key=key, value=value).on_conflict_do_nothing())
                s.commit()
            return
        except (OperationalError, sqlite3.OperationalError) as e:
            # второй сервис мог переносить БД или создавать те же таблицы в этот момент;
            # перенос идёт через подключение sqlite3 напрямую, его ошибка — sqlite3.OperationalError
            log.warning("init_db: попытка %d не удалась: %s", attempt + 1, getattr(e, "orig", e))
            time.sleep(1)
    raise RuntimeError("Не удалось инициализировать БД")


def get_settings(s: Session) -> dict:
    raw = dict(DEFAULT_SETTINGS)
    raw.update({row.key: row.value for row in s.scalars(select(Setting))})
    out: dict = {}
    for key, value in raw.items():
        if key in INT_SETTINGS:
            try:
                out[key] = int(value)
            except ValueError:
                out[key] = int(DEFAULT_SETTINGS[key])
        elif key in BOOL_SETTINGS:
            out[key] = value == "true"
        else:
            out[key] = value
    return out
