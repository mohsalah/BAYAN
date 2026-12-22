"""Two-step sign-in with an authenticator app (TOTP, RFC 6238) and one-time backup codes.

Any free authenticator app (Google Authenticator, Microsoft Authenticator, Aegis, FreeOTP, ...)
works: the app and the server share a secret and both turn the current 30-second window into a
6-digit code. No SMS and no paid service are involved.

The shared secret is stored encrypted with a key derived from APP_SECRET_KEY. Backup codes are
stored only as SHA-256 hashes and each works once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import sqlite3
import struct
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .membership import SecretNotConfigured, secret_problem

log = logging.getLogger(__name__)

ISSUER = "BAYAN"
STEP_SECONDS = 30
DIGITS = 6
WINDOW = 1  # accept the code of the previous and the next 30-second window (clock drift)
BACKUP_CODE_COUNT = 10
CHALLENGE_MINUTES = 5
CHALLENGE_MAX_TRIES = 5
KDF_CONTEXT = b"bayan.twofactor.totp-secret.v1"


# ---------------------------------------------------------------- TOTP maths (RFC 4226 / 6238)


def new_secret() -> str:
    """A random 160-bit secret in base32 without padding, as authenticator apps expect."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret_b32: str) -> bytes:
    padded = secret_b32.upper() + "=" * (-len(secret_b32) % 8)
    return base64.b32decode(padded)


def code_at(secret_b32: str, step: int) -> str:
    digest = hmac.new(_key(secret_b32), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def matching_step(secret_b32: str, code: str, now: float | None = None) -> int | None:
    """The time step whose code equals `code` within the allowed window, else None."""
    code = clean_code(code)
    if len(code) != DIGITS or not code.isdigit():
        return None
    here = current_step(now)
    found = None
    for step in range(here - WINDOW, here + WINDOW + 1):
        if hmac.compare_digest(code_at(secret_b32, step), code):
            found = step
    return found


def otpauth_uri(email: str, secret_b32: str) -> str:
    label = quote(f"{ISSUER}:{email}")
    return (f"otpauth://totp/{label}?secret={secret_b32}&issuer={ISSUER}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}")


def qr_svg(uri: str) -> str | None:
    """An SVG QR code when the optional `segno` package is installed, else None."""
    try:
        import segno  # type: ignore[import-not-found]
    except ImportError:
        return None
    return segno.make(uri, error="m").svg_inline(scale=5, dark="#000", light="#fff")


def clean_code(code: object) -> str:
    """Keep ASCII letters and digits; turn other digits (e.g. Arabic-Indic) into ASCII ones."""
    out = []
    for ch in str(code or ""):
        if ch.isascii():
            if ch.isalnum():
                out.append(ch.lower())
            continue
        digit = unicodedata.digit(ch, None)
        if digit is not None:
            out.append(str(digit))
    return "".join(out)


# ---------------------------------------------------------------- storage


def _fernet(app_secret: str | None) -> Fernet:
    problem = secret_problem(app_secret)
    if problem:
        raise SecretNotConfigured(
            f"Two-step sign-in cannot be set up: {problem}. Set a random APP_SECRET_KEY on "
            "the server.")
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=KDF_CONTEXT).derive(
        (app_secret or "").strip().encode())
    return Fernet(base64.urlsafe_b64encode(derived))


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def is_enabled(conn: sqlite3.Connection, user_id: int) -> bool:
    row = conn.execute("SELECT enabled FROM user_totp WHERE user_id = ?", (user_id,)).fetchone()
    return bool(row and row["enabled"])


def status(conn: sqlite3.Connection, user_id: int) -> dict:
    left = conn.execute(
        "SELECT COUNT(*) FROM backup_codes WHERE user_id = ? AND used_at IS NULL", (user_id,),
    ).fetchone()[0]
    return {"enabled": is_enabled(conn, user_id), "backup_codes_left": left}


def begin_setup(conn: sqlite3.Connection, app_secret: str | None, user_id: int,
                email: str) -> dict:
    """Store a new, not yet active secret and return what the user needs to add it to an app."""
    if is_enabled(conn, user_id):
        raise ValueError("Two-step sign-in is already on. Turn it off first to replace it.")
    secret = new_secret()
    token = _fernet(app_secret).encrypt(secret.encode()).decode()
    conn.execute(
        "INSERT INTO user_totp(user_id, ciphertext, enabled, last_step, created_at)"
        " VALUES(?,?,0,0,?) ON CONFLICT(user_id) DO UPDATE SET ciphertext = excluded.ciphertext,"
        " enabled = 0, last_step = 0, created_at = excluded.created_at",
        (user_id, token, _now()))
    conn.commit()
    uri = otpauth_uri(email, secret)
    return {"secret": secret, "otpauth_uri": uri, "qr_svg": qr_svg(uri)}


def _secret_of(conn: sqlite3.Connection, app_secret: str | None,
               user_id: int) -> tuple[str, int, bool] | None:
    row = conn.execute("SELECT ciphertext, last_step, enabled FROM user_totp WHERE user_id = ?",
                       (user_id,)).fetchone()
    if row is None:
        return None
    fernet = _fernet(app_secret)  # SecretNotConfigured propagates: the server must say so
    try:
        secret = fernet.decrypt(row["ciphertext"].encode()).decode()
    except (InvalidToken, ValueError):
        log.warning("Two-step secret of user %s cannot be decrypted (APP_SECRET_KEY changed?)",
                    user_id)
        return None
    return secret, row["last_step"], bool(row["enabled"])


def _use_totp(conn: sqlite3.Connection, app_secret: str | None, user_id: int, code: str,
              want_enabled: bool) -> bool:
    found = _secret_of(conn, app_secret, user_id)
    if found is None:
        return False
    secret, last_step, enabled = found
    if enabled != want_enabled:
        return False
    step = matching_step(secret, code)
    if step is None or step <= last_step:  # a code works once, even inside its window
        return False
    cur = conn.execute(
        "UPDATE user_totp SET last_step = ? WHERE user_id = ? AND last_step < ?",
        (step, user_id, step))
    conn.commit()
    return cur.rowcount == 1


def new_backup_codes(conn: sqlite3.Connection, user_id: int) -> list[str]:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = []
    for _ in range(BACKUP_CODE_COUNT):
        raw = "".join(secrets.choice(alphabet) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    conn.execute("DELETE FROM backup_codes WHERE user_id = ?", (user_id,))
    conn.executemany("INSERT INTO backup_codes(user_id, code_hash) VALUES(?,?)",
                     [(user_id, _sha(clean_code(c))) for c in codes])
    conn.commit()
    return codes


def confirm_setup(conn: sqlite3.Connection, app_secret: str | None, user_id: int,
                  code: str) -> list[str]:
    """Turn two-step sign-in on once the app shows a correct code. Returns the backup codes."""
    if is_enabled(conn, user_id):
        raise ValueError("Two-step sign-in is already on.")
    if not _use_totp(conn, app_secret, user_id, code, want_enabled=False):
        raise ValueError("That code is not right. Check the time on your phone and try again.")
    conn.execute("UPDATE user_totp SET enabled = 1, enabled_at = ? WHERE user_id = ?",
                 (_now(), user_id))
    conn.commit()
    return new_backup_codes(conn, user_id)


def check_second_factor(conn: sqlite3.Connection, app_secret: str | None, user_id: int,
                        code: str) -> bool:
    """True for a fresh authenticator code or an unused backup code (which is then used up)."""
    if not is_enabled(conn, user_id):
        return False
    cleaned = clean_code(code)
    if len(cleaned) == DIGITS and cleaned.isdigit():
        return _use_totp(conn, app_secret, user_id, cleaned, want_enabled=True)
    if len(cleaned) != 10:
        return False
    cur = conn.execute(
        "UPDATE backup_codes SET used_at = ? WHERE id = (SELECT id FROM backup_codes"
        " WHERE user_id = ? AND code_hash = ? AND used_at IS NULL LIMIT 1)",
        (_now(), user_id, _sha(cleaned)))
    conn.commit()
    return cur.rowcount == 1


def disable(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute("DELETE FROM user_totp WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM backup_codes WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM twofa_challenges WHERE user_id = ?", (user_id,))
    conn.commit()


# ---------------------------------------------------------------- sign-in challenge


def new_challenge(conn: sqlite3.Connection, user_id: int) -> str:
    """A short-lived token proving the password step passed; the code step must follow."""
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(UTC) + timedelta(minutes=CHALLENGE_MINUTES)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    conn.execute("DELETE FROM twofa_challenges WHERE expires_at < ?", (_now(),))
    conn.execute("INSERT INTO twofa_challenges(token_hash, user_id, expires_at) VALUES(?,?,?)",
                 (_sha(token), user_id, expires))
    conn.commit()
    return token


def challenge_user(conn: sqlite3.Connection, token: str) -> int | None:
    """The user of a live challenge, counting this try; None when expired or out of tries."""
    row = conn.execute(
        "SELECT user_id, expires_at, tries FROM twofa_challenges WHERE token_hash = ?",
        (_sha(token or ""),)).fetchone()
    if row is None:
        return None
    if row["expires_at"] < _now() or row["tries"] >= CHALLENGE_MAX_TRIES:
        conn.execute("DELETE FROM twofa_challenges WHERE token_hash = ?", (_sha(token),))
        conn.commit()
        return None
    conn.execute("UPDATE twofa_challenges SET tries = tries + 1 WHERE token_hash = ?",
                 (_sha(token),))
    conn.commit()
    return row["user_id"]


def end_challenge(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM twofa_challenges WHERE token_hash = ?", (_sha(token or ""),))
    conn.commit()


# ---------------------------------------------------------------- rate limit


def limit_reached(conn: sqlite3.Connection, key: str, limit: int, window_seconds: int) -> bool:
    """Say whether `key` already has `limit` recorded attempts in the window."""
    now = time.time()
    conn.execute("DELETE FROM auth_code_attempts WHERE created_at < ?", (now - 86400,))
    count = conn.execute(
        "SELECT COUNT(*) FROM auth_code_attempts WHERE key = ? AND created_at >= ?",
        (key, now - window_seconds)).fetchone()[0]
    conn.commit()
    return count >= limit


def record_attempt(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("INSERT INTO auth_code_attempts(key, created_at) VALUES(?,?)",
                 (key, time.time()))
    conn.commit()


def too_many(conn: sqlite3.Connection, key: str, limit: int, window_seconds: int) -> bool:
    """Record one attempt for `key` and say whether the limit in the window is passed."""
    if limit_reached(conn, key, limit, window_seconds):
        return True
    record_attempt(conn, key)
    return False
