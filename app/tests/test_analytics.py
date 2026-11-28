"""Мониторинг (свободные места, «Сейчас на парковке», «Последние события») и аналитика (ARCHITECTURE 6.1, 6.5)."""

from datetime import date, datetime, timedelta

from core import analytics, db
from core.models import ParkingSession, Zone
from conftest import login
from test_journal import HX, T0, add_session, place  # noqa: F401 (фикстура)

H = timedelta(hours=1)
M = timedelta(minutes=1)
TZ = "Asia/Almaty"  # UTC+5; T0 = 05.12.2026 14:00 по Алматы


def close(sid: int, exit_at: datetime, amount: int = 0):
    with db.session() as s:
        row = s.get(ParkingSession, sid)
        row.status, row.exit_at, row.amount = "closed", exit_at, amount
        s.commit()


# --- расчёты ---

def test_max_overlap_half_open_and_clipped():
    a = datetime(2026, 12, 5, 9, 0)
    assert analytics.max_overlap([], a, a + H) == 0
    # выезд в момент въезда следующей — одна машина, а не две
    assert analytics.max_overlap([(a, a + 20 * M), (a + 20 * M, a + 40 * M)], a, a + H) == 1
    assert analytics.max_overlap([(a, a + 30 * M), (a + 10 * M, a + 50 * M), (a + 20 * M, a + 25 * M)], a, a + H) == 3
    # стоянки вне часа и касающиеся его границы не считаются
    assert analytics.max_overlap([(a - H, a), (a + H, a + 2 * H)], a, a + H) == 0
    assert analytics.max_overlap([(a - 5 * H, a + 5 * H)], a, a + H) == 1


def test_hour_bounds_in_local_time_and_future_hours_empty():
    bounds = analytics.hour_starts_utc(date(2026, 12, 5), TZ)
    assert len(bounds) == 25 and bounds[0] == datetime(2026, 12, 4, 19, 0) and bounds[-1] == datetime(2026, 12, 5, 19, 0)
    now = datetime(2026, 12, 5, 9, 30)  # 14:30 по Алматы
    out = analytics.hourly_occupancy([(T0 - 30 * M, now)], bounds, now)
    assert out[:13] == [0] * 13 and out[13] == 1 and out[14] == 1 and out[15:] == [None] * 9


def test_occupancy_for_day_uses_active_sessions_and_local_day(place):
    add_session(place, entry=T0 - 30 * M, real_sec=45 * 60)  # 13:30–14:15
    add_session(place, entry=T0, status="active", plate="777AAA02")  # с 14:00, ещё стоит
    add_session(place, entry=T0 - 10 * H, real_sec=600)  # 04:00 по Алматы
    add_session(place, entry=T0 - 15 * H, real_sec=600)  # 23:00 04.12 — другой день
    now = T0 + 2 * H + 10 * M  # 16:10
    with db.session() as s:
        out = analytics.occupancy_for_day(s, date(2026, 12, 5), TZ, now)
    assert out[4] == 1 and out[13] == 1 and out[14] == 2 and out[15] == 1 and out[16] == 1
    assert out[0] == 0 and out[17] is None
    with db.session() as s:
        assert analytics.occupancy_for_day(s, date(2026, 12, 4), TZ, now)[23] == 1


def test_normalize_period():
    today = date(2026, 12, 5)
    assert analytics.normalize_period(None, None, today) == (date(2026, 11, 29), today)
    assert analytics.normalize_period(date(2026, 12, 1), None, today) == (date(2026, 12, 1), today)
    assert analytics.normalize_period(None, date(2026, 12, 3), today) == (date(2026, 11, 27), date(2026, 12, 3))
    assert analytics.normalize_period(date(2026, 12, 9), date(2026, 12, 1), today) == (date(2026, 12, 1), date(2026, 12, 9))
    start, end = analytics.normalize_period(date(2020, 1, 1), today, today)
    assert end == today and (end - start).days == 365


def test_revenue_by_exit_day_in_local_time(place):
    add_session(place, entry=T0, real_sec=4500)  # выезд 05.12 15:15 → 100 ₸
    add_session(place, entry=T0, real_sec=600)  # бесплатная
    add_session(place, entry=T0 + 5 * H, real_sec=7200)  # 19:00 → выезд 21:00 05.12 → 200 ₸
    add_session(place, entry=T0 + 9 * H + 30 * M, real_sec=3600)  # 23:30 → выезд 00:30 06.12 → 100 ₸
    add_session(place, entry=T0, status="active", plate="777AAA02")  # не считается
    with db.session() as s:
        r = analytics.revenue_by_day(s, date(2026, 12, 4), date(2026, 12, 6), TZ)
    assert r.days == [date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 6)]
    assert r.amounts == [0, 300, 100] and r.counts == [0, 3, 1]
    assert (r.total_amount, r.total_count, r.free_count) == (400, 4, 1)


def test_free_places_enabled_zones_not_below_zero(place):
    cid, zid = place
    with db.session() as s:
        s.add(Zone(camera_id=cid, name="Off", polygon=[[0, 0], [1, 0], [1, 1]], capacity=3, enabled=False))
        s.get(Zone, zid).capacity = 1
        s.commit()
    for k in range(2):
        add_session(place, entry=T0 + k * M, status="active", plate=f"77{k}AAA02")
    with db.session() as s:
        zones = analytics.free_places(s)
    assert [(z.name, z.free, z.capacity) for z in zones] == [("Зона А", 0, 1)]


def test_recent_events_newest_first_with_limit(place):
    a = add_session(place, entry=T0, real_sec=600)  # въезд 14:00, выезд 14:10
    b = add_session(place, entry=T0 + 5 * M, status="active", plate="777AAA02")  # въезд 14:05
    with db.session() as s:
        ev = analytics.recent_events(s)
        assert [(e.kind, e.row.id) for e in ev] == [("exit", a), ("entry", b), ("entry", a)]
    for k in range(12):
        add_session(place, entry=T0 + (20 + k) * M, real_sec=60)
    with db.session() as s:
        ev = analytics.recent_events(s)
    assert len(ev) == 10 and ev[0].kind == "exit" and ev[0].at == T0 + 32 * M


# --- страницы ---

def test_monitoring_summary_changes_on_entry_and_exit(client, place):
    login(client)
    html = client.get("/").text
    assert 'id="mon-summary"' in html and 'hx-get="/monitoring/summary"' in html and 'hx-trigger="every 3s"' in html
    assert "Свободно: 5 из 5" in html and html.split('id="mon-summary"', 1)[1].count("Нет данных") == 2
    sid = add_session(place, entry=T0, status="active")
    frag = client.get("/monitoring/summary", headers=HX).text
    assert "<html" not in frag and "Свободно: 4 из 5" in frag
    active = frag.split('id="mon-active"', 1)[1].split("</ul>", 1)[0]
    assert "191 AVO 02" in active and f'href="/sessions/{sid}"' in active and "05.12.2026 14:00:00" in active
    events = frag.split('id="mon-events"', 1)[1].split("</ul>", 1)[0]
    assert events.count("Въезд") == 1 and "Выезд" not in events
    close(sid, T0 + 20 * M)
    frag = client.get("/monitoring/summary", headers=HX).text
    assert "Свободно: 5 из 5" in frag
    assert "Нет данных" in frag.split('id="mon-active"', 1)[1].split("</ul>", 1)[0]
    events = frag.split('id="mon-events"', 1)[1].split("</ul>", 1)[0]
    assert events.index("Выезд") < events.index("Въезд") and "05.12.2026 14:20:00" in events


def test_monitoring_unrecognized_plate_and_no_zones(client, place):
    cid, zid = place
    add_session(place, entry=T0, status="active", plate=None, plate_status="unrecognized")
    login(client)
    frag = client.get("/monitoring/summary", headers=HX).text
    assert "Номер не распознан" in frag.split('id="mon-active"', 1)[1]
    with db.session() as s:
        s.get(Zone, zid).enabled = False
        s.commit()
    frag = client.get("/monitoring/summary", headers=HX).text
    assert "Зоны не заданы" in frag and "Свободно:" not in frag


def test_analytics_page_with_data(client, place, make_user, monkeypatch):
    monkeypatch.setattr("web.routes.pages.utcnow", lambda: T0 + 48 * H)  # данные теста — в прошлом
    add_session(place, entry=T0, real_sec=4500)  # 05.12: 100 ₸
    add_session(place, entry=T0 + 24 * H, real_sec=600)  # 06.12: бесплатная
    make_user("rec", "pass-rec-1", "recipient")
    login(client, "rec", "pass-rec-1")
    html = client.get("/analytics?day=2026-12-05&from=2026-12-05&to=2026-12-06").text
    assert "Свободно: 5 из 5" in html and "Стоянок за период" in html and "Из них бесплатных: 1" in html
    assert 'id="an-revenue-total">100 ₸<' in html and 'id="an-sessions-total">2<' in html
    assert '"amounts": [100, 0]' in html and '"counts": [1, 1]' in html
    assert '"days": ["2026-12-05", "2026-12-06"]' in html
    occupancy = html.split("var occupancy = ", 1)[1].split(";", 1)[0]
    assert occupancy.startswith("[0, 0,") and occupancy.count("1") == 2  # 14:00 и 15:00
    assert 'value="2026-12-05"' in html and "/static/vendor/chartjs/chart.umd.min.js" in html


def test_analytics_bad_dates_fall_back_to_defaults(client, place):
    login(client)
    html = client.get("/analytics?day=bad&from=2026-13-01&to=").text
    assert html.count('"amounts": [0, 0, 0, 0, 0, 0, 0]') == 1  # последние 7 дней
    assert client.get("/analytics?from=2026-12-09&to=2026-12-01").status_code == 200


def test_summary_forbidden_for_recipient(client, place, make_user):
    make_user("rec", "pass-rec-1", "recipient")
    login(client, "rec", "pass-rec-1")
    assert client.get("/monitoring/summary", headers=HX).status_code == 403
