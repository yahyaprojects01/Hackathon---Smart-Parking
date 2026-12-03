"""Демо-вход по ссылке с ключом: кнопки входа одним нажатием для заданных учётных записей."""

import pytest

KEY = "demo-key-0123456789abcdef"


@pytest.fixture
def demo_env(monkeypatch, make_user):
    monkeypatch.setenv("DEMO_LOGIN_KEY", KEY)
    monkeypatch.setenv("DEMO_LOGIN_USERS", "demo-admin, demo-operator,demo-akimat")
    make_user("demo-admin", "random-pass-1", "admin")
    make_user("demo-operator", "random-pass-2", "operator")
    make_user("demo-akimat", "random-pass-3", "recipient")


def demo_login(client, username):
    return client.post("/login/demo", data={"username": username}, follow_redirects=False)


def test_disabled_without_env(client, make_user):
    make_user("demo-admin", "random-pass-1", "admin")
    assert "demo-login" not in client.get(f"/login?demo={KEY}").text
    r = demo_login(client, "demo-admin")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303


def test_short_key_disables(client, monkeypatch, make_user):
    monkeypatch.setenv("DEMO_LOGIN_KEY", "short")
    monkeypatch.setenv("DEMO_LOGIN_USERS", "demo-admin")
    make_user("demo-admin", "random-pass-1", "admin")
    assert "demo-login" not in client.get("/login?demo=short").text


def test_wrong_key_shows_nothing(client, demo_env):
    assert "demo-login" not in client.get("/login").text
    assert "demo-login" not in client.get("/login?demo=wrong-key-0123456789").text
    assert demo_login(client, "demo-admin").headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303


def test_key_shows_buttons_for_each_role(client, demo_env):
    page = client.get(f"/login?demo={KEY}").text
    assert "Демо-доступ для жюри" in page
    for name in ("demo-admin", "demo-operator", "demo-akimat"):
        assert f'value="{name}"' in page
    assert "Администратор" in page and "Оператор" in page and "Получатель" in page
    assert page.index("demo-admin") < page.index("demo-operator") < page.index("demo-akimat")


def test_one_click_login_and_role_switch(client, demo_env):
    client.get(f"/login?demo={KEY}")
    r = demo_login(client, "demo-operator")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/journal").status_code == 200
    assert client.get("/admin/settings").status_code == 403
    # после выхода кнопки остаются: можно войти под другой ролью
    client.get("/logout")
    assert "demo-login" in client.get("/login").text
    r = demo_login(client, "demo-akimat")
    assert r.headers["location"] == "/cabinet"
    client.get("/logout")
    assert demo_login(client, "demo-admin").headers["location"] == "/"
    assert client.get("/admin/settings").status_code == 200


def test_only_listed_accounts(client, demo_env):
    client.get(f"/login?demo={KEY}")
    r = demo_login(client, "admin")
    assert r.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303


def test_inactive_account_hidden(client, monkeypatch, make_user):
    monkeypatch.setenv("DEMO_LOGIN_KEY", KEY)
    monkeypatch.setenv("DEMO_LOGIN_USERS", "demo-admin,demo-off")
    make_user("demo-admin", "random-pass-1", "admin")
    make_user("demo-off", "random-pass-2", "operator", active=False)
    page = client.get(f"/login?demo={KEY}").text
    assert 'value="demo-admin"' in page and 'value="demo-off"' not in page
    assert demo_login(client, "demo-off").headers["location"] == "/login"


def test_kazakh_labels(client, demo_env):
    client.get("/lang/kk")
    page = client.get(f"/login?demo={KEY}").text
    assert "Қазылар алқасына арналған демо-кіру" in page and "Бір басумен кіру:" in page and "Әкімші" in page
