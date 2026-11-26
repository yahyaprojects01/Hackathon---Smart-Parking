from sqlalchemy import func, select, text

from conftest import login
from core import db
from core.models import User


def test_login_page(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert "Вход в систему" in r.text


def test_pages_require_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?required=1"
    assert "Войдите, чтобы продолжить" in client.get("/login?required=1").text


def test_wrong_password(client):
    r = login(client, password="wrong-password")
    assert r.status_code == 401
    assert "Неверный логин или пароль" in r.text
    assert login(client, username="nobody").status_code == 401


def test_admin_login_logout(client):
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/"
    page = client.get("/")
    assert page.status_code == 200
    assert "Мониторинг" in page.text and "Администрирование" in page.text
    assert client.get("/cabinet").status_code == 200
    client.get("/logout")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_session_cookie_flags(client):
    cookie = login(client).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=43200" in cookie


def test_language_switch(client):
    login(client)
    r = client.get("/lang/kk", headers={"referer": "http://testserver/cabinet"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/cabinet"
    page = client.get("/cabinet").text
    assert "Жеке кабинет" in page and 'lang="kk"' in page
    client.get("/lang/ru")
    assert "Личный кабинет" in client.get("/cabinet").text
    assert client.get("/lang/en", follow_redirects=False).status_code == 404


def test_language_chosen_before_login_is_kept(client):
    client.get("/lang/kk")
    assert "Жүйеге кіру" in client.get("/login").text
    login(client)
    page = client.get("/").text
    assert 'lang="kk"' in page and "Әкімшілік" in page
    with db.session() as s:
        assert s.scalar(select(User.language).where(User.username == "admin")) == "kk"


def test_lang_redirect_stays_on_site(client):
    r = client.get("/lang/ru", headers={"referer": "https://evil.example//x"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_recipient_roles(client, make_user):
    make_user("rec", "recipient-pass", "recipient")
    assert login(client, "rec", "recipient-pass").headers["location"] == "/cabinet"
    assert client.get("/cabinet").status_code == 200
    forbidden = client.get("/")
    assert forbidden.status_code == 403 and "Недостаточно прав" in forbidden.text
    assert "Администрирование" not in client.get("/cabinet").text


def test_operator_roles(client, make_user):
    make_user("op", "operator-pass", "operator")
    assert login(client, "op", "operator-pass").headers["location"] == "/"
    assert client.get("/").status_code == 200
    assert client.get("/cabinet").status_code == 403


def test_inactive_user_cannot_login(client, make_user):
    make_user("blocked", "blocked-pass", "operator", active=False)
    assert login(client, "blocked", "blocked-pass").status_code == 401


def test_blocked_after_login_loses_access(client, make_user):
    make_user("op2", "operator-pass", "operator")
    login(client, "op2", "operator-pass")
    with db.session() as s:
        s.execute(text("UPDATE users SET is_active=0 WHERE username='op2'"))
        s.commit()
    assert client.get("/", follow_redirects=False).status_code == 303


def test_not_found_page(client):
    login(client)
    r = client.get("/no-such-page")
    assert r.status_code == 404 and "Страница не найдена" in r.text


def test_very_long_password_rejected_safely(client):
    assert login(client, password="x" * 200).status_code == 401


def test_first_admin_created_once(client):
    from web.auth import ensure_admin

    ensure_admin()
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(User)) == 1


def test_demo_banner(client):
    login(client)
    assert "ускоренное время" not in client.get("/").text
    with db.session() as s:
        s.execute(text("UPDATE settings SET value='60' WHERE key='time_scale'"))
        s.commit()
    assert "Демо-режим: ускоренное время ×60" in client.get("/").text


def test_htmx_without_login_reloads_whole_page(client, make_user):
    """Вход истёк или пользователь заблокирован, пока открыт мониторинг: фрагмент не получает страницу входа,
    а перезагружает всю страницу на вход (ARCHITECTURE 6.1)."""
    hx = {"HX-Request": "true"}
    for url in ("/monitoring/summary", "/monitoring/cameras/1/status", "/journal?plate=1", "/cabinet?from=2026-12-05"):
        r = client.get(url, headers=hx, follow_redirects=False)
        assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login?required=1", url
        assert r.text == "" and "location" not in r.headers
    r = client.post("/sessions/1/resend", headers=hx, follow_redirects=False)
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login?required=1"
    make_user("op", "pass-op-11", "operator")
    login(client, "op", "pass-op-11")
    assert client.get("/monitoring/summary", headers=hx).status_code == 200
    with db.session() as s:
        s.execute(text("UPDATE users SET is_active = 0 WHERE username = 'op'"))
        s.commit()
    r = client.get("/monitoring/summary", headers=hx, follow_redirects=False)
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login?required=1"


def test_htmx_forbidden_reloads_whole_page(client, make_user):
    """Роль сменили, пока страница открыта: 403 без вставки страницы ошибки, HX-Refresh показывает её целиком."""
    make_user("rec", "pass-rec-11", "recipient")
    login(client, "rec", "pass-rec-11")
    r = client.get("/monitoring/summary", headers={"HX-Request": "true"})
    assert r.status_code == 403 and r.headers["HX-Refresh"] == "true" and r.text == ""
    page = client.get("/")
    assert page.status_code == 403 and "Недостаточно прав для этой страницы" in page.text
