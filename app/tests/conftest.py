import os
import tempfile

# Тесты никогда не трогают /data: своя временная папка и тестовые секреты.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="uv-test-")
os.environ["SECRET_KEY"] = "test-secret-key-0123456789abcdef0123456789"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "test-admin-pass"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core import db  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    db.reset_engine()
    db.init_db()
    yield tmp_path
    db.reset_engine()


@pytest.fixture
def client():
    from web.main import create_app

    with TestClient(create_app(start_sender=False)) as c:
        yield c


@pytest.fixture
def make_user():
    from core.models import User
    from web.auth import hash_password

    def _make(username, password, role, active=True, language="ru"):
        with db.session() as s:
            u = User(username=username, password_hash=hash_password(password), role=role,
                     full_name="", language=language, is_active=active)
            s.add(u)
            s.commit()
            return u

    return _make


def login(client, username="admin", password="test-admin-pass"):
    return client.post("/login", data={"username": username, "password": password}, follow_redirects=False)
