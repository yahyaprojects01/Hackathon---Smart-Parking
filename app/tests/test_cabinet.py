"""Личный кабинет (ARCHITECTURE 6.1): завершённые стоянки, итоги за период, фильтр, страницы, доступ."""

from datetime import timedelta

from conftest import login
from test_journal import HX, T0, add_session, place, rows_html  # noqa: F401 (фикстура)


def recipient(client, make_user):
    make_user("rec", "pass-rec-1", "recipient")
    login(client, "rec", "pass-rec-1")


def test_only_closed_sessions_with_columns(client, place, make_user):
    add_session(place, real_sec=4500)  # 1 ч 15 мин: платно 1 ч → 100 ₸
    add_session(place, entry=T0 + timedelta(hours=2), plate="777AAA02", status="active")
    recipient(client, make_user)
    html = client.get("/cabinet").text
    rows = rows_html(html)
    assert "191 AVO 02" in rows and "777 AAA 02" not in rows
    assert "05.12.2026 14:00:00" in rows and "05.12.2026 15:15:00" in rows and "1 ч 15 мин 00 с" in rows
    assert "Статус" not in html.split("<thead", 1)[1].split("</thead>", 1)[0]  # без статуса стоянки и отправки
    assert "Отправить повторно" not in html and "Выгрузить" not in html
    assert 'href="/sessions/1"' in rows
    assert "Итого к оплате за период" in html and ">100 ₸<" in html.replace("\n", "")
    assert "Стоянок: 1" in html and "Из них бесплатных: 0" in html


def test_totals_for_whole_period_not_page(client, place, make_user):
    for k in range(51):
        add_session(place, entry=T0 + timedelta(minutes=k), real_sec=600)  # бесплатные
    add_session(place, entry=T0 + timedelta(hours=3), real_sec=7200)  # 2 ч: платно 1 ч 45 мин → 200 ₸
    recipient(client, make_user)
    html = client.get("/cabinet").text
    assert rows_html(html).count("<tr>") == 50 and "Страница 1 из 2" in html
    assert "Стоянок: 52" in html and "Из них бесплатных: 51" in html and "200 ₸" in html
    page2 = client.get("/cabinet?page=2").text
    assert rows_html(page2).count("<tr>") == 2 and "Стоянок: 52" in page2


def test_period_filter_by_entry_date_and_htmx(client, place, make_user):
    add_session(place, entry=T0, real_sec=4500)  # 05.12 → 100 ₸
    add_session(place, entry=T0 + timedelta(days=1), real_sec=7200, plate="555BBB02")  # 06.12 → 200 ₸
    add_session(place, entry=T0 - timedelta(hours=14, minutes=1), plate="111CCC02")  # 04.12 23:59 по Алматы
    recipient(client, make_user)
    r = client.get("/cabinet?from=2026-12-05&to=2026-12-05", headers=HX)
    assert r.headers["HX-Push-Url"] == "/cabinet?from=2026-12-05&to=2026-12-05"
    assert "<html" not in r.text and "Стоянок: 1" in r.text and "100 ₸" in r.text
    assert "191 AVO 02" in r.text and "555 BBB 02" not in r.text and "111 CCC 02" not in r.text
    full = client.get("/cabinet?from=2026-12-05").text
    assert "Стоянок: 2" in full and "300 ₸" in full and 'value="2026-12-05"' in full
    assert "Стоянок: 3" in client.get("/cabinet?from=bad&to=").text  # дата не в формате — не применяется
    assert "Нет данных" in client.get("/cabinet?from=2027-01-01").text


def test_access(client, place, make_user):
    assert client.get("/cabinet", follow_redirects=False).headers["location"] == "/login?required=1"
    make_user("op", "pass-op-11", "operator")
    login(client, "op", "pass-op-11")
    assert client.get("/cabinet").status_code == 403
    client.get("/logout")
    login(client)
    assert client.get("/cabinet").status_code == 200  # администратор видит кабинет (ARCHITECTURE 6.1)


def test_recipient_card_back_to_cabinet(client, place, make_user):
    sid = add_session(place)
    recipient(client, make_user)
    html = client.get(f"/sessions/{sid}").text
    assert 'href="/cabinet"' in html and "Исправить номер" not in html and "Отправить повторно" not in html


def test_kazakh_cabinet(client, place, make_user):
    add_session(place)
    recipient(client, make_user)
    client.get("/lang/kk")
    html = client.get("/cabinet").text
    for text in ("Жеке кабинет", "Кезеңдегі төлеуге жалпы сома", "Тұрақтар: 1", "Оның ішінде тегін: 0"):
        assert text in html, text
