"""Session cookie Secure flag and per-user model-answer cache keys."""

import pytest
from fastapi.testclient import TestClient
from test_accounts_search import FakeConnector, register

from bayan import concepts, planner, reader
from bayan.api import create_app
from bayan.config import Settings, _tristate


def client(tmp_path, base_url="http://testserver", **settings):
    app = create_app(Settings(database_path=tmp_path / "t.sqlite", **settings),
                     connector_factory=lambda lib, user_id=None: FakeConnector([]))
    return TestClient(app, base_url=base_url)


def set_cookie(response):
    return response.headers["set-cookie"].lower()


def test_cookie_not_secure_over_plain_http(tmp_path):
    with client(tmp_path) as c:
        r = register(c)
        assert r.status_code == 201 and "secure" not in set_cookie(r)


def test_cookie_secure_over_https(tmp_path):
    with client(tmp_path, base_url="https://testserver") as c:
        assert "; secure" in set_cookie(register(c))


def test_cookie_secure_behind_tls_proxy(tmp_path):
    with client(tmp_path) as c:
        r = c.post("/api/auth/register", headers={"X-Forwarded-Proto": "https"},
                   json={"email": "a@example.org", "password": "correct horse battery"})
        assert r.status_code == 201 and "; secure" in set_cookie(r)


@pytest.mark.parametrize("forced, base, secure", [
    (True, "http://testserver", True), (False, "https://testserver", False),
])
def test_setting_forces_the_flag(tmp_path, forced, base, secure):
    with client(tmp_path, base_url=base, cookie_secure=forced) as c:
        assert ("; secure" in set_cookie(register(c))) is secure


def test_logout_clears_cookie_with_same_flags(tmp_path):
    with client(tmp_path, base_url="https://testserver") as c:
        register(c)
        r = c.post("/api/auth/logout")
        assert r.status_code == 200
        cookie = set_cookie(r)
        assert "max-age=0" in cookie and "; secure" in cookie and "httponly" in cookie


@pytest.mark.parametrize("value, expected", [
    ("1", True), ("TRUE", True), ("yes", True), ("0", False), ("false", False), ("No", False),
    ("", None), ("auto", None),
])
def test_env_value(value, expected):
    assert _tristate(value) is expected


def test_cache_keys_differ_per_user():
    assert reader._cache_key(1, "m", "p") != reader._cache_key(2, "m", "p")
    assert reader._cache_key(1, "m", "p") == reader._cache_key(1, "m", "p")
    assert planner._cache_key(1, "m", "p") != planner._cache_key(2, "m", "p")
    assert concepts._cache_key(1, "v", "s", "m", "p") != concepts._cache_key(2, "v", "s", "m", "p")
