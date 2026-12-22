import base64

import pytest
from fastapi.testclient import TestClient

from bayan import twofactor
from bayan.api import create_app
from bayan.config import Settings

EMAIL, PASSWORD = "ada@example.org", "correct horse battery"
NEW_PASSWORD = "a brand new long passphrase"
TEST_SECRET_KEY = "test-only-app-secret-for-two-factor-tests"


@pytest.fixture
def clock(monkeypatch):
    """A fixed TOTP time step that a test can move forward."""
    state = {"step": 1_000_000}
    monkeypatch.setattr(twofactor, "current_step", lambda now=None: state["step"])
    return state


@pytest.fixture
def client(tmp_path, clock):
    settings = Settings(database_path=tmp_path / "t.sqlite",
                        app_secret_key=TEST_SECRET_KEY)
    with TestClient(create_app(settings)) as c:
        yield c


def register(client, email=EMAIL, password=PASSWORD):
    return client.post("/api/auth/register", json={"email": email, "password": password})


def login(client, password=PASSWORD):
    return client.post("/api/auth/login", json={"email": EMAIL, "password": password})


def turn_on(client, clock) -> tuple[str, list[str]]:
    setup = client.post("/api/auth/2fa/setup", json={"password": PASSWORD})
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")
    confirm = client.post("/api/auth/2fa/confirm",
                          json={"code": twofactor.code_at(secret, clock["step"])})
    assert confirm.status_code == 200, confirm.text
    codes = confirm.json()["backup_codes"]
    clock["step"] += 2  # leave the step used to confirm
    return secret, codes


def test_code_matches_rfc6238_vector():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert twofactor.code_at(secret, 59 // 30) == "287082"


def test_setup_needs_a_right_code_and_gives_ten_backup_codes(client, clock):
    register(client)
    secret = client.post("/api/auth/2fa/setup", json={"password": PASSWORD}).json()["secret"]
    wrong = client.post("/api/auth/2fa/confirm", json={"code": "000000"})
    assert wrong.status_code == 400
    assert client.get("/api/auth/2fa").json()["enabled"] is False
    ok = client.post("/api/auth/2fa/confirm",
                     json={"code": twofactor.code_at(secret, clock["step"])})
    assert ok.status_code == 200
    assert len(ok.json()["backup_codes"]) == twofactor.BACKUP_CODE_COUNT
    assert client.get("/api/auth/2fa").json() == {"enabled": True, "backup_codes_left": 10}
    assert client.get("/api/me").json()["two_factor"] is True
    assert client.post("/api/auth/2fa/setup", json={"password": PASSWORD}).status_code == 409


def test_setup_without_app_secret_is_refused(tmp_path, clock):
    settings = Settings(database_path=tmp_path / "t.sqlite", app_secret_key=None)
    with TestClient(create_app(settings)) as c:
        register(c)
        assert c.post("/api/auth/2fa/setup", json={"password": PASSWORD}).status_code == 503


def test_login_asks_for_a_code_and_rejects_a_replay(client, clock):
    register(client)
    secret, _ = turn_on(client, clock)
    client.post("/api/auth/logout")

    first = login(client)
    assert first.status_code == 200
    assert first.json()["needs_2fa"] is True
    assert client.get("/api/me").status_code == 401  # no session yet
    code = twofactor.code_at(secret, clock["step"])
    done = client.post("/api/auth/login/2fa",
                       json={"challenge": first.json()["challenge"], "code": code})
    assert done.status_code == 200
    assert client.get("/api/me").json()["email"] == EMAIL

    client.post("/api/auth/logout")
    again = login(client).json()["challenge"]
    replay = client.post("/api/auth/login/2fa", json={"challenge": again, "code": code})
    assert replay.status_code == 401


def test_backup_code_works_once(client, clock):
    register(client)
    _, codes = turn_on(client, clock)
    client.post("/api/auth/logout")

    challenge = login(client).json()["challenge"]
    ok = client.post("/api/auth/login/2fa", json={"challenge": challenge, "code": codes[0]})
    assert ok.status_code == 200
    assert client.get("/api/auth/2fa").json()["backup_codes_left"] == 9

    client.post("/api/auth/logout")
    challenge = login(client).json()["challenge"]
    used = client.post("/api/auth/login/2fa", json={"challenge": challenge, "code": codes[0]})
    assert used.status_code == 401


def test_challenge_ends_after_too_many_wrong_codes(client, clock):
    register(client)
    secret, _ = turn_on(client, clock)
    client.post("/api/auth/logout")
    challenge = login(client).json()["challenge"]
    for _ in range(twofactor.CHALLENGE_MAX_TRIES):
        client.post("/api/auth/login/2fa", json={"challenge": challenge, "code": "000000"})
    right = twofactor.code_at(secret, clock["step"])
    late = client.post("/api/auth/login/2fa", json={"challenge": challenge, "code": right})
    assert late.status_code == 401
    assert "expired" in late.json()["detail"]


def test_forgot_password_gives_one_answer_for_unknown_email_and_wrong_code(client, clock):
    register(client)
    turn_on(client, clock)
    unknown = client.post("/api/auth/forgot", json={
        "email": "nobody@example.org", "code": "123456", "new_password": NEW_PASSWORD})
    wrong = client.post("/api/auth/forgot", json={
        "email": EMAIL, "code": "000000", "new_password": NEW_PASSWORD})
    assert unknown.status_code == wrong.status_code == 400
    assert unknown.json() == wrong.json()


def test_forgot_password_without_2fa_is_refused(client, clock):
    register(client)
    r = client.post("/api/auth/forgot", json={
        "email": EMAIL, "code": "123456", "new_password": NEW_PASSWORD})
    assert r.status_code == 400


def test_forgot_password_resets_and_ends_old_sessions(client, clock):
    register(client)
    _, codes = turn_on(client, clock)
    old_cookies = dict(client.cookies)

    weak = client.post("/api/auth/forgot", json={
        "email": EMAIL, "code": codes[0], "new_password": "short"})
    assert weak.status_code == 422
    assert client.get("/api/auth/2fa").json()["backup_codes_left"] == 10  # not used up

    ok = client.post("/api/auth/forgot", json={
        "email": EMAIL, "code": codes[0], "new_password": NEW_PASSWORD})
    assert ok.status_code == 200
    client.cookies.clear()
    client.cookies.update(old_cookies)
    assert client.get("/api/me").status_code == 401
    assert login(client).status_code == 401
    assert login(client, NEW_PASSWORD).json()["needs_2fa"] is True


def test_forgot_password_is_rate_limited(client, clock):
    register(client)
    turn_on(client, clock)
    body = {"email": EMAIL, "code": "000000", "new_password": NEW_PASSWORD}
    answers = [client.post("/api/auth/forgot", json=body).status_code for _ in range(6)]
    assert answers[:5] == [400] * 5
    assert answers[5] == 429


def test_change_password_needs_the_current_one(client, clock):
    register(client)
    bad = client.post("/api/auth/change-password", json={
        "current_password": "not it at all", "new_password": NEW_PASSWORD})
    assert bad.status_code == 400
    ok = client.post("/api/auth/change-password", json={
        "current_password": PASSWORD, "new_password": NEW_PASSWORD})
    assert ok.status_code == 200
    assert client.get("/api/me").status_code == 200  # a fresh session was started
    client.post("/api/auth/logout")
    assert login(client).status_code == 401
    assert login(client, NEW_PASSWORD).status_code == 200


def test_disable_needs_password_and_code(client, clock):
    register(client)
    secret, _ = turn_on(client, clock)
    code = twofactor.code_at(secret, clock["step"])
    bad = client.post("/api/auth/2fa/disable", json={"password": "wrong one here", "code": code})
    assert bad.status_code == 400
    ok = client.post("/api/auth/2fa/disable", json={"password": PASSWORD, "code": code})
    assert ok.status_code == 200
    assert client.get("/api/me").json()["two_factor"] is False
    client.post("/api/auth/logout")
    assert "needs_2fa" not in login(client).json()


def test_secret_is_not_stored_in_plain_text(client, clock, tmp_path):
    import sqlite3

    register(client)
    secret, _ = turn_on(client, clock)
    raw = sqlite3.connect(tmp_path / "t.sqlite").execute(
        "SELECT * FROM user_totp").fetchall()
    assert raw and all(secret not in str(row) for row in raw)


def test_setup_needs_the_current_password(client, clock):
    register(client)
    bad = client.post("/api/auth/2fa/setup", json={"password": "not it at all"})
    assert bad.status_code == 400
    assert client.post("/api/auth/2fa/setup").status_code == 422


def test_codes_in_arabic_indic_digits_are_accepted(client, clock):
    register(client)
    secret, _ = turn_on(client, clock)
    client.post("/api/auth/logout")
    challenge = login(client).json()["challenge"]
    code = twofactor.code_at(secret, clock["step"]).translate(
        str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
    ok = client.post("/api/auth/login/2fa", json={"challenge": challenge, "code": code})
    assert ok.status_code == 200, ok.text


def test_wrong_codes_lock_the_account_for_a_while(client, clock):
    register(client)
    secret, _ = turn_on(client, clock)
    client.post("/api/auth/logout")
    wrong_left = 10  # CODE_CHECK_LIMIT
    while wrong_left:
        challenge = login(client).json()["challenge"]
        for _ in range(min(wrong_left, twofactor.CHALLENGE_MAX_TRIES)):
            r = client.post("/api/auth/login/2fa",
                            json={"challenge": challenge, "code": "000000"})
            assert r.status_code == 401
            wrong_left -= 1
    challenge = login(client).json()["challenge"]
    right = twofactor.code_at(secret, clock["step"])
    locked = client.post("/api/auth/login/2fa", json={"challenge": challenge, "code": right})
    assert locked.status_code == 429


def test_right_codes_do_not_count_toward_the_lock(client, clock):
    register(client)
    secret, _ = turn_on(client, clock)
    for _ in range(12):
        client.post("/api/auth/logout")
        challenge = login(client).json()["challenge"]
        clock["step"] += 1
        r = client.post("/api/auth/login/2fa", json={
            "challenge": challenge, "code": twofactor.code_at(secret, clock["step"])})
        assert r.status_code == 200, r.text


def test_password_reset_ends_pending_sign_in_steps(client, clock):
    register(client)
    _, codes = turn_on(client, clock)
    client.post("/api/auth/logout")
    challenge = login(client).json()["challenge"]
    ok = client.post("/api/auth/forgot", json={
        "email": EMAIL, "code": codes[0], "new_password": NEW_PASSWORD})
    assert ok.status_code == 200
    late = client.post("/api/auth/login/2fa", json={"challenge": challenge, "code": codes[1]})
    assert late.status_code == 401
    assert "expired" in late.json()["detail"]


def test_code_check_without_app_secret_is_refused(tmp_path, clock):
    db = tmp_path / "t.sqlite"
    with TestClient(create_app(Settings(database_path=db,
                                        app_secret_key=TEST_SECRET_KEY))) as c:
        register(c)
        turn_on(c, clock)
    with TestClient(create_app(Settings(database_path=db, app_secret_key=None))) as c:
        challenge = login(c).json()["challenge"]
        r = c.post("/api/auth/login/2fa", json={"challenge": challenge, "code": "123456"})
        assert r.status_code == 503
