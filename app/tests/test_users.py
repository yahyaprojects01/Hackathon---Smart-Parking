"""Страница «Пользователи» (ARCHITECTURE 6.1): создание, роль, пароль, блокировка, свои ограничения."""

import logging

from sqlalchemy import select

from core import db
from core.models import User
from conftest import login
from web.auth import verify_password

NEW = {"username": "op1", "full_name": "Оператор Один", "role": "operator", "password": "pass-op-111"}


def get_user(username: str) -> User | None:
    with db.session() as s:
        return s.scalar(select(User).where(User.username == username))


def add(client, **data):
    return client.post("/admin/users", data=NEW | data, follow_redirects=False)


def test_admin_only(client, make_user):
    assert client.get("/admin/users", follow_redirects=False).headers["location"] == "/login?required=1"
    make_user("rec", "pass-rec-1", "recipient")
    login(client, "rec", "pass-rec-1")
    assert client.get("/admin/users").status_code == 403
    assert add(client).status_code == 403 and get_user("op1") is None


def test_create_user_and_login(client, caplog):
    login(client)
    caplog.set_level(logging.INFO)
    r = add(client, username="  op1  ")
    assert r.status_code == 303 and r.headers["location"] == "/admin/users?saved=1"
    u = get_user("op1")
    assert (u.role, u.full_name, u.is_active, u.language) == ("operator", "Оператор Один", True, "ru")
    assert u.password_hash != "pass-op-111" and verify_password("pass-op-111", u.password_hash)
    assert "pass-op-111" not in caplog.text and "op1" in caplog.text
    html = client.get("/admin/users?saved=1").text
    assert "Сохранено" in html and "Оператор Один" in html and 'data-username="op1"' in html
    client.get("/logout")
    assert login(client, "op1", "pass-op-111").headers["location"] == "/"


def test_create_validation(client):
    login(client)
    r = add(client, username=" ", password="", role="boss")
    assert r.status_code == 400 and r.text.count("is-invalid") == 3 and "Заполните это поле" in r.text
    r = add(client, password="short7!")
    assert r.status_code == 400 and "Пароль должен быть не короче 8 символов" in r.text
    r = add(client, password="ж" * 37)  # 37 символов, 74 байта — больше предела bcrypt
    assert r.status_code == 400 and "Пароль слишком длинный" in r.text
    assert get_user("op1") is None
    assert add(client, password="ж" * 36).status_code == 303  # ровно 72 байта
    r = add(client, full_name="Другой")
    assert r.status_code == 400 and "Такой логин уже занят" in r.text
    assert add(client, username="admin").status_code == 400
    assert 'value="op1"' in r.text and "pass-op-111" not in r.text  # введённый пароль в форму не возвращается
    assert add(client, username="x" * 65).status_code == 404  # длиннее поля формы — только подделанный запрос


def test_edit_role_name_password(client, make_user):
    u = make_user("op1", "pass-op-111", "operator")
    login(client)
    html = client.get(f"/admin/users/{u.id}").text
    assert "op1" in html and 'placeholder="Оставьте пустым, чтобы не менять пароль"' in html
    r = client.post(f"/admin/users/{u.id}", data={"full_name": " Получатель ", "role": "recipient", "password": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    got = get_user("op1")
    assert (got.full_name, got.role) == ("Получатель", "recipient") and verify_password("pass-op-111", got.password_hash)
    r = client.post(f"/admin/users/{u.id}", data={"full_name": "", "role": "recipient", "password": "1234567"})
    assert r.status_code == 400 and "Пароль должен быть не короче 8 символов" in r.text
    assert client.post(f"/admin/users/{u.id}", data={"role": "root"}).status_code == 400
    client.post(f"/admin/users/{u.id}", data={"full_name": "", "role": "recipient", "password": "new-pass-222"})
    assert verify_password("new-pass-222", get_user("op1").password_hash)
    assert client.get("/admin/users/999").status_code == 404
    assert client.get("/admin/users/abc").status_code == 404


def test_role_and_block_apply_on_next_request(client, make_user):
    """Роль и блокировка действуют сразу: у вошедшего пользователя — со следующего запроса."""
    from fastapi.testclient import TestClient

    u = make_user("op1", "pass-op-111", "operator")
    login(client)
    with TestClient(client.app) as other:
        login(other, "op1", "pass-op-111")
        assert other.get("/journal").status_code == 200
        client.post(f"/admin/users/{u.id}", data={"full_name": "", "role": "recipient", "password": ""})
        assert other.get("/journal").status_code == 403 and other.get("/cabinet").status_code == 200
        r = client.post(f"/admin/users/{u.id}/active", data={}, follow_redirects=False)
        assert r.status_code == 303 and get_user("op1").is_active is False
        assert other.get("/cabinet", follow_redirects=False).headers["location"] == "/login?required=1"
        assert login(other, "op1", "pass-op-111").status_code == 401
        html = client.get("/admin/users").text
        assert "Разблокировать" in html
        client.post(f"/admin/users/{u.id}/active", data={"active": "1"})
        assert get_user("op1").is_active is True
        assert login(other, "op1", "pass-op-111").headers["location"] == "/cabinet"


def test_admin_cannot_block_self_or_change_own_role(client):
    login(client)
    me = get_user("admin")
    html = client.get("/admin/users").text
    row = html.split('data-username="admin"', 1)[1].split("</tr>", 1)[0]
    assert "disabled" in row and 'title="Нельзя заблокировать свою учётную запись"' in row
    r = client.post(f"/admin/users/{me.id}/active", data={})
    assert r.status_code == 400 and "Нельзя заблокировать свою учётную запись" in r.text
    assert get_user("admin").is_active is True
    select_tag = client.get(f"/admin/users/{me.id}").text.split('id="u-role"', 1)[1].split(">", 1)[0]
    assert "disabled" in select_tag
    r = client.post(f"/admin/users/{me.id}", data={"full_name": "Главный", "role": "operator", "password": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    got = get_user("admin")
    assert (got.role, got.full_name) == ("admin", "Главный")


def test_other_admin_can_be_blocked(client, make_user):
    a2 = make_user("admin2", "pass-adm-22", "admin")
    login(client)
    client.post(f"/admin/users/{a2.id}/active", data={})
    assert get_user("admin2").is_active is False


def test_kazakh_page(client):
    login(client)
    client.get("/lang/kk")
    html = client.get("/admin/users").text
    for text in ("Пайдаланушылар", "Логин", "Аты-жөні", "Рөлі", "Белсенді", "Кемінде 8 таңба", "Әкімші", "Алушы"):
        assert text in html, text
