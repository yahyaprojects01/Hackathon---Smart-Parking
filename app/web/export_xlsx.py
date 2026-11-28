"""Выгрузка журнала в Excel (ARCHITECTURE 6.4): только завершённые стоянки, итог по сумме."""

from datetime import date, datetime
from functools import partial
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from core.i18n import translate
from core.models import ParkingSession
from core.plates import format_plate
from core.timeutil import fmt_datetime, fmt_duration, to_local

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DATE_FORMAT = "%d.%m.%Y"
EXCEL_DATETIME = "DD.MM.YYYY HH:MM:SS"

# (ключ подписи, ширина колонки)
COLUMNS = [
    ("xlsx.col_n", 6),
    ("journal.col_plate", 14),
    ("xlsx.col_plate_status", 22),
    ("journal.col_zone", 20),
    ("journal.col_entry", 20),
    ("journal.col_exit", 20),
    ("journal.col_duration", 18),
    ("journal.col_paid", 18),
    ("journal.col_amount", 11),
    ("xlsx.col_scale", 12),
    ("journal.col_delivery", 20),
]
AMOUNT_COL = 9  # «Сумма, ₸» — колонка I
HEADER_ROW = 4

PLATE_STATUS_KEY = {"recognized": "rec.recognized", "unrecognized": "plate.unrecognized",
                    "corrected": "plate.corrected"}


def export_filename(now: datetime, tz: str) -> str:
    return f"journal_{to_local(now, tz):%Y%m%d_%H%M}.xlsx"


def _cell_time(value: datetime, tz: str) -> datetime:
    """Дата Excel в часовом поясе настроек, целые секунды: как в журнале (Excel округлил бы доли секунды)."""
    return to_local(value, tz).replace(tzinfo=None, microsecond=0)


def _period(rows: list[ParkingSession], date_from: date | None, date_to: date | None, now: datetime, tz: str):
    """Даты периода для шапки: из фильтра; если не задана — по датам въезда строк; строк нет — дата формирования."""
    days = sorted(to_local(r.entry_at, tz).date() for r in rows)
    today = to_local(now, tz).date()
    start = date_from or (days[0] if days else today)
    end = date_to or (days[-1] if days else today)
    return start.strftime(DATE_FORMAT), end.strftime(DATE_FORMAT)


def build_journal_xlsx(rows: list[ParkingSession], zones: dict[int, str], delivery: dict[int, str | None],
                       lang: str, tz: str, date_from: date | None, date_to: date | None, now: datetime) -> bytes:
    t = partial(translate, lang)
    wb = Workbook()
    ws = wb.active
    ws.title = t("xlsx.sheet")

    start, end = _period(rows, date_from, date_to, now, tz)
    ws.cell(row=1, column=1, value=t("xlsx.header", **{"from": start, "to": end})).font = Font(bold=True, size=13)
    ws.cell(row=2, column=1, value=t("xlsx.generated", time=fmt_datetime(now, tz)))

    fill = PatternFill("solid", fgColor="E9ECEF")
    for col, (key, width) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=HEADER_ROW, column=col, value=t(key))
        cell.font = Font(bold=True)
        cell.fill = fill
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col)].width = width

    total = 0
    for n, r in enumerate(rows, start=1):
        scale = r.time_scale if r.time_scale and r.time_scale != 1 else None
        values = [
            n,
            format_plate(r.plate) if r.plate else None,
            t(PLATE_STATUS_KEY.get(r.plate_status, "plate.unrecognized")),
            zones.get(r.zone_id),
            _cell_time(r.entry_at, tz),
            _cell_time(r.exit_at, tz) if r.exit_at else None,
            fmt_duration(r.duration_sec, t),
            fmt_duration(r.paid_sec, t),
            r.amount or 0,
            f"×{scale}" if scale else None,
            t(delivery[r.id]) if delivery.get(r.id) else None,
        ]
        row_idx = HEADER_ROW + n
        for col, value in enumerate(values, start=1):
            cell = ws.cell(row=row_idx, column=col, value=value)
            if isinstance(value, datetime):
                cell.number_format = EXCEL_DATETIME
        total += r.amount or 0

    total_row = HEADER_ROW + len(rows) + 1
    ws.cell(row=total_row, column=1, value=t("common.total")).font = Font(bold=True)
    ws.cell(row=total_row, column=AMOUNT_COL, value=total).font = Font(bold=True)
    ws.freeze_panes = ws.cell(row=HEADER_ROW + 1, column=1)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
