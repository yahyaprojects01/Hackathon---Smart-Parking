"""Выгрузка журнала в Excel (ARCHITECTURE 6.4): фильтры, только завершённые, колонка ускорения, итог."""

from datetime import datetime, timedelta
from io import BytesIO

from openpyxl import load_workbook

from conftest import login
from test_journal import T0, add_delivery, add_session, place  # noqa: F401 (фикстура)

HEADERS_RU = ["№", "Госномер", "Статус номера", "Зона", "Въезд", "Выезд", "Длительность", "Платное время",
              "Сумма, ₸", "Ускорение времени", "Отправка"]


def sheet(client, **params):
    r = client.get("/journal/export.xlsx", params=params)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert r.headers["content-disposition"].startswith('attachment; filename="journal_')
    return load_workbook(BytesIO(r.content)).active


def values(ws) -> list[list]:
    return [list(r) for r in ws.iter_rows(values_only=True)]


def test_export_closed_filtered_with_scale_and_total(client, place):
    a = add_session(place, real_sec=4560)  # 200 ₸
    add_delivery(a, "sent")
    add_session(place, entry=T0 + timedelta(hours=1), real_sec=80, scale=60, plate=None,
                plate_status="unrecognized")  # 80 мин учётных → 200 ₸
    add_session(place, entry=T0 + timedelta(hours=2), status="active")  # активная в выгрузку не попадает
    add_session(place, entry=T0 + timedelta(days=3), plate="056AF11")  # вне периода
    login(client)
    ws = sheet(client, **{"from": "2026-12-05", "to": "2026-12-06"})
    rows = values(ws)
    assert ws.title == "Журнал"
    assert rows[0][0] == "Журнал платной парковки за период 05.12.2026 — 06.12.2026"
    assert rows[1][0].startswith("Сформировано: ")
    assert rows[3] == HEADERS_RU
    unrec, first = rows[4], rows[5]  # новые по въезду — первыми, как в журнале
    assert first == [2, "191 AVO 02", "Распознан", "Зона А", datetime(2026, 12, 5, 14, 0),
                     datetime(2026, 12, 5, 15, 16), "1 ч 16 мин 00 с", "1 ч 01 мин 00 с", 200, None, "Отправлено"]
    assert unrec == [1, None, "Номер не распознан", "Зона А", datetime(2026, 12, 5, 15, 0),
                     datetime(2026, 12, 5, 15, 1, 20), "1 ч 20 мин 00 с", "1 ч 05 мин 00 с", 200, "×60",
                     "Не отправлялось"]
    assert rows[6][0] == "Итого" and rows[6][8] == 400 and len(rows) == 7
    assert ws.cell(row=5, column=5).number_format == "DD.MM.YYYY HH:MM:SS"


def test_export_times_in_whole_seconds(client, place):
    add_session(place, entry=T0.replace(microsecond=930000), real_sec=60)  # Excel округлил бы до :01
    login(client)
    row = values(sheet(client))[4]
    assert (row[4], row[5]) == (datetime(2026, 12, 5, 14, 0, 0), datetime(2026, 12, 5, 14, 1, 0))


def test_export_plate_filter_and_corrected_status(client, place):
    add_session(place, plate="777KZZ02", plate_status="corrected")
    add_session(place, plate="056AF11")
    login(client)
    rows = values(sheet(client, plate="kzz"))
    assert [r[1:3] for r in rows[4:-1]] == [["777 KZZ 02", "Исправлен оператором"]]
    assert rows[-1][8] == 100


def test_export_period_from_rows_or_today(client, place):
    add_session(place, entry=datetime(2026, 12, 3, 4, 0))
    add_session(place, entry=datetime(2026, 12, 8, 4, 0))
    login(client)
    assert values(sheet(client))[0][0] == "Журнал платной парковки за период 03.12.2026 — 08.12.2026"
    assert values(sheet(client, **{"from": "2026-12-01"}))[0][0].endswith("01.12.2026 — 08.12.2026")
    empty = values(sheet(client, plate="NOPE"))
    assert empty[0][0].count(datetime.now().strftime("%Y")) == 2 and empty[4][0] == "Итого" and empty[4][8] == 0


def test_export_in_kazakh(client, place):
    add_session(place)
    login(client)
    client.get("/lang/kk")
    ws = sheet(client)
    rows = values(ws)
    assert ws.title == "Журнал" and rows[0][0].endswith("кезеңіндегі ақылы тұрақ журналы")
    assert rows[3][:3] == ["№", "Мемлекеттік нөмір", "Нөмір күйі"] and rows[3][9] == "Уақытты жеделдету"
    assert rows[4][2] == "Танылды" and rows[4][6] == "1 сағ 15 мин 00 с" and rows[-1][0] == "Барлығы"
