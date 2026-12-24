"""Multi-user hardening: login limits, password caps, same-origin check,
closed sign-up with invite code, and admin user management."""

import sqlite3

from fastapi.testclient import TestClient
from test_accounts_search import FakeConnector

from bayan.api import create_app
from bayan.config import Settings

PASSWORD = "correct horse battery"


def make_client(tmp_path, **settings):
    app = create_app(Settings(database_path=tmp_path / "t.sqlite", pdf_root=tmp_path / "pdf",
                              **settings),
                     connector_factory=lambda lib, user_id=None: FakeConnector([]))
    return TestClient(app)


def register(c, email, password=PASSWORD, **extra):
    return c.post("/api/auth/register", json={"email": email, "password": password, **extra})


def login(c, email, password=PASSWORD):
    return c.post("/api/auth/login", json={"email": email, "password": password})


def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


# --- login limits -----------------------------------------------------------

def test_login_locks_after_ten_failures_even_for_right_password(tmp_path):
    with make_client(tmp_path) as c:
        register(c, "a@example.org")
        c.cookies.clear()
        for _ in range(10):
            assert login(c, "a@example.org", "wrong password here").status_code == 401
        assert login(c, "a@example.org").status_code == 429


def test_unknown_email_gives_same_answer_as_wrong_password(tmp_path):
    with make_client(tmp_path) as c:
        register(c, "a@example.org")
        c.cookies.clear()
        unknown = login(c, "nobody@example.org")
        wrong = login(c, "a@example.org", "wrong password here")
        assert unknown.status_code == wrong.status_code == 401
        assert unknown.json() == wrong.json()


# --- password caps ----------------------------------------------------------

def test_long_passwords_are_refused(tmp_path):
    with make_client(tmp_path) as c:
        assert register(c, "a@example.org", "x" * 300).status_code == 422
        assert register(c, "b@example.org", "x" * 2000).status_code == 422
        assert login(c, "a@example.org", "x" * 2000).status_code == 422


# --- same-origin check ------------------------------------------------------

def test_cross_site_post_is_refused(tmp_path):
    with make_client(tmp_path) as c:
        r = c.post("/api/auth/register", headers={"Origin": "https://evil.example"},
                   json={"email": "a@example.org", "password": PASSWORD})
        assert r.status_code == 403
        r = c.post("/api/auth/register", headers={"Referer": "https://evil.example/x"},
                   json={"email": "a@example.org", "password": PASSWORD})
        assert r.status_code == 403


def test_same_origin_and_no_origin_posts_are_allowed(tmp_path):
    with make_client(tmp_path) as c:
        r = c.post("/api/auth/register", headers={"Origin": "http://testserver"},
                   json={"email": "a@example.org", "password": PASSWORD})
        assert r.status_code == 201
        assert register(c, "b@example.org").status_code == 201


def test_proxy_forwarded_host_is_honoured(tmp_path):
    with make_client(tmp_path) as c:
        r = c.post("/api/auth/register",
                   headers={"Origin": "https://bayan.example", "X-Forwarded-Host": "bayan.example"},
                   json={"email": "a@example.org", "password": PASSWORD})
        assert r.status_code == 201


# --- closed sign-up ---------------------------------------------------------

def test_closed_signup_allows_first_user_as_admin_then_needs_invite(tmp_path):
    with make_client(tmp_path, allow_signup=False, signup_invite_code="let-me-in-2027") as c:
        assert register(c, "first@example.org").status_code == 201
        assert c.get("/api/me").json()["is_admin"] is True
        c.cookies.clear()
        assert register(c, "second@example.org").status_code == 403
        assert register(c, "second@example.org", invite_code="wrong").status_code == 403
        r = register(c, "second@example.org", invite_code="let-me-in-2027")
        assert r.status_code == 201
        assert c.get("/api/me").json()["is_admin"] is False


def test_closed_signup_without_invite_code_refuses_everyone_after_first(tmp_path):
    with make_client(tmp_path, allow_signup=False) as c:
        assert register(c, "first@example.org").status_code == 201
        c.cookies.clear()
        assert register(c, "second@example.org", invite_code="").status_code == 403


def test_admin_emails_are_marked_on_start(tmp_path):
    with make_client(tmp_path) as c:
        register(c, "first@example.org")
        register(c, "boss@example.org")
    with make_client(tmp_path, admin_emails=("boss@example.org",)) as c:
        login(c, "boss@example.org")
        assert c.get("/api/me").json()["is_admin"] is True


# --- admin endpoints --------------------------------------------------------

def two_users(c):
    register(c, "admin@example.org")
    admin_cookies = dict(c.cookies)
    c.cookies.clear()
    register(c, "user@example.org")
    user_cookies = dict(c.cookies)
    c.cookies.clear()
    return admin_cookies, user_cookies


def as_(c, cookies):
    c.cookies.clear()
    for k, v in cookies.items():
        c.cookies.set(k, v)


def user_id(c, email):
    return next(u["id"] for u in c.get("/api/admin/users").json() if u["email"] == email)


def test_non_admin_cannot_use_admin_endpoints(tmp_path):
    with make_client(tmp_path) as c:
        _, user = two_users(c)
        as_(c, user)
        assert c.get("/api/admin/users").status_code == 403
        assert c.post("/api/admin/users/1/disable").status_code == 403
        assert c.delete("/api/admin/users/1").status_code == 403


def test_admin_lists_users(tmp_path):
    with make_client(tmp_path) as c:
        admin, _ = two_users(c)
        as_(c, admin)
        users = c.get("/api/admin/users").json()
        assert {u["email"] for u in users} == {"admin@example.org", "user@example.org"}
        assert "password_hash" not in users[0]


def test_disable_signs_user_out_and_blocks_login_until_enabled(tmp_path):
    with make_client(tmp_path) as c:
        admin, user = two_users(c)
        as_(c, admin)
        uid = user_id(c, "user@example.org")
        assert c.post(f"/api/admin/users/{uid}/disable").status_code == 200
        as_(c, user)
        assert c.get("/api/me").status_code == 401
        c.cookies.clear()
        assert login(c, "user@example.org").status_code == 401
        as_(c, admin)
        assert c.post(f"/api/admin/users/{uid}/enable").status_code == 200
        c.cookies.clear()
        assert login(c, "user@example.org").status_code == 200


def test_admin_cannot_act_on_self_or_unknown_user(tmp_path):
    with make_client(tmp_path) as c:
        admin, _ = two_users(c)
        as_(c, admin)
        me = user_id(c, "admin@example.org")
        assert c.post(f"/api/admin/users/{me}/disable").status_code == 400
        assert c.delete(f"/api/admin/users/{me}").status_code == 400
        assert c.post("/api/admin/users/9999/disable").status_code == 404


def test_delete_removes_user_rows_and_files(tmp_path):
    with make_client(tmp_path) as c:
        admin, _ = two_users(c)
        as_(c, admin)
        uid = user_id(c, "user@example.org")
        with db(tmp_path) as conn:
            conn.execute("INSERT INTO page_search(user_id, source, paper_id, page, body) "
                         "VALUES(?, 'pdf', 'p1', 1, 'text')", (uid,))
            conn.execute("INSERT INTO usage(user_id, month, model, input_tokens, output_tokens)"
                         " VALUES(?, '2026-12', 'm', 1, 1)", (str(uid),))
        folder = tmp_path / "pdf" / str(uid)
        folder.mkdir(parents=True)
        (folder / "a.pdf").write_bytes(b"%PDF-1.4")
        assert c.delete(f"/api/admin/users/{uid}").status_code == 200
        with db(tmp_path) as conn:
            assert conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is None
            assert conn.execute("SELECT 1 FROM page_search WHERE user_id=?",
                                (uid,)).fetchone() is None
            assert conn.execute("SELECT 1 FROM usage WHERE user_id=?",
                                (str(uid),)).fetchone() is None
        assert not folder.exists()
        assert user_id(c, "admin@example.org")


# --- review fixes -----------------------------------------------------------

def test_public_origins_setting_is_accepted(tmp_path):
    with make_client(tmp_path, public_origins=("bayan.example.org",)) as c:
        r = c.post("/api/auth/register", headers={"Origin": "https://bayan.example.org"},
                   json={"email": "a@example.org", "password": PASSWORD})
        assert r.status_code == 201
        r = c.post("/api/auth/register", headers={"Origin": "https://evil.example"},
                   json={"email": "b@example.org", "password": PASSWORD})
        assert r.status_code == 403


def test_deleted_user_id_is_never_reused(tmp_path):
    with make_client(tmp_path) as c:
        admin, _ = two_users(c)
        as_(c, admin)
        uid = user_id(c, "user@example.org")
        assert c.delete(f"/api/admin/users/{uid}").status_code == 200
        c.cookies.clear()
        assert register(c, "third@example.org").status_code == 201
        as_(c, admin)
        assert user_id(c, "third@example.org") > uid


def test_invite_code_guessing_is_limited(tmp_path):
    with make_client(tmp_path, allow_signup=False, signup_invite_code="let-me-in-2027") as c:
        assert register(c, "first@example.org").status_code == 201
        c.cookies.clear()
        for i in range(10):
            assert register(c, f"x{i}@example.org", invite_code="wrong").status_code == 403
        r = register(c, "late@example.org", invite_code="let-me-in-2027")
        assert r.status_code == 429


def test_successful_login_clears_the_failure_count(tmp_path):
    with make_client(tmp_path) as c:
        register(c, "a@example.org")
        c.cookies.clear()
        for _ in range(9):
            assert login(c, "a@example.org", "wrong password here").status_code == 401
        assert login(c, "a@example.org").status_code == 200
        c.cookies.clear()
        for _ in range(9):
            assert login(c, "a@example.org", "wrong password here").status_code == 401


def _add_job(tmp_path, uid, status, updated_at=None):
    with db(tmp_path) as conn:
        cur = conn.execute("INSERT INTO jobs(kind, payload, status, updated_at) VALUES"
                           " ('download', ?, ?, COALESCE(?, CURRENT_TIMESTAMP))",
                           (f'{{"user_id": {uid}}}', status, updated_at))
        return cur.lastrowid


def _job_status(tmp_path, job_id):
    with db(tmp_path) as conn:
        return conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()[0]


def test_disable_cancels_the_users_jobs_and_auto_refreshes(tmp_path):
    from bayan.refresh import queue_auto_refreshes
    with make_client(tmp_path) as c:
        admin, _ = two_users(c)
        as_(c, admin)
        uid = user_id(c, "user@example.org")
        admin_id = user_id(c, "admin@example.org")
        mine = _add_job(tmp_path, admin_id, "pending")
        theirs = _add_job(tmp_path, uid, "pending")
        r = c.post(f"/api/admin/users/{uid}/disable")
        assert r.status_code == 200 and r.json()["jobs_cancelled"] == 1
        assert _job_status(tmp_path, theirs) == "cancelled"
        assert _job_status(tmp_path, mine) == "pending"
        with db(tmp_path) as conn:
            for owner in (uid, admin_id):
                conn.execute("INSERT INTO collections(user_id, name, profile, libraries,"
                             " created_at) VALUES(?, 'c', '{}', '[\"openalex\"]',"
                             " datetime('now', '-30 days'))", (owner,))
            conn.commit()
            queue_auto_refreshes(conn, 7, 5)
            owners = {r[0] for r in conn.execute(
                "SELECT c.user_id FROM collection_refreshes r"
                " JOIN collections c ON c.id = r.collection_id")}
        assert owners == {admin_id}


def test_delete_waits_for_a_fresh_running_job_but_not_a_stale_one(tmp_path):
    with make_client(tmp_path) as c:
        admin, _ = two_users(c)
        as_(c, admin)
        uid = user_id(c, "user@example.org")
        fresh = _add_job(tmp_path, uid, "running")
        assert c.delete(f"/api/admin/users/{uid}").status_code == 409
        with db(tmp_path) as conn:
            conn.execute("UPDATE jobs SET updated_at = datetime('now', '-1 day') WHERE id=?",
                         (fresh,))
        assert c.delete(f"/api/admin/users/{uid}").status_code == 200
        assert _job_status(tmp_path, fresh) == "cancelled"


def test_set_job_keeps_a_cancelled_job_cancelled(tmp_path):
    from bayan.downloads import set_job
    with make_client(tmp_path) as c:
        register(c, "a@example.org")
    job = _add_job(tmp_path, 1, "cancelled")
    with db(tmp_path) as conn:
        assert set_job(conn, job, "running") is False
    assert _job_status(tmp_path, job) == "cancelled"
    other = _add_job(tmp_path, 1, "pending")
    with db(tmp_path) as conn:
        assert set_job(conn, other, "running") is True
