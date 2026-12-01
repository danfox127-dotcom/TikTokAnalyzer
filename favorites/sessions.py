"""Signed-in browsers: what the sign-in cookie holds instead of the password.

Typing the Faves password once signs a browser in for a year. The cookie it
gets is a sign-in made *from* the password, never the password itself:

    v1.<round>.<issued>.<nonce>.<signature>

``signature`` is an HMAC over the rest, keyed by the password. So a cookie
copied off a phone can't be turned back into the password the shortcuts
carry, and every sign-in can be cancelled at once ("Sign out everywhere") by
starting a new ``round`` -- kept in the library, so the cloud copy and the
Mac agree. Changing the password cancels every sign-in too.

The round is read from the library at most once a minute per running copy,
so a cancellation reaches every copy within a minute.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time

from . import db

#: How long a sign-in lasts, in seconds: a year.
LASTS = 365 * 24 * 3600
#: Where the current round is kept (the ``meta`` table).
ROUND = "signin_round"
#: How long a running copy trusts the round it last read, in seconds.
FRESH = 60.0

_lock = threading.Lock()
_known: dict[tuple, tuple[str, float]] = {}


def _library() -> tuple:
    """Which library this process is using, so tests with separate libraries
    never share a remembered round."""
    if db.on_postgres():
        return ("pg", os.environ.get("DATABASE_URL"), os.environ.get("FAVORITES_PG_SCHEMA"))
    return ("file", db.resolve_path())


def current_round() -> str:
    key = _library()
    with _lock:
        got = _known.get(key)
        if got and time.monotonic() - got[1] < FRESH:
            return got[0]
    conn = db.connect()
    try:
        value = db.get_meta(conn, ROUND) or "0"
    finally:
        conn.close()
    with _lock:
        _known[key] = (value, time.monotonic())
    return value


def _sign(password: str, body: str) -> str:
    key = hashlib.sha256(b"faves-signin|" + password.encode()).digest()
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def new(password: str, now: float | None = None) -> str:
    """A fresh sign-in for one browser."""
    issued = int(time.time() if now is None else now)
    body = f"v1.{current_round()}.{issued}.{secrets.token_urlsafe(12)}"
    return f"{body}.{_sign(password, body)}"


def valid(cookie: str, password: str, now: float | None = None) -> bool:
    """Whether a browser's cookie is a live sign-in made with this password."""
    parts = cookie.split(".")
    if len(parts) != 5 or parts[0] != "v1" or not parts[2].isdigit():
        return False
    body, signature = ".".join(parts[:4]), parts[4]
    if not hmac.compare_digest(signature, _sign(password, body)):
        return False
    age = (time.time() if now is None else now) - int(parts[2])
    if not -300 <= age <= LASTS:  # a few minutes' grace between two copies' clocks
        return False
    return hmac.compare_digest(parts[1], current_round())


def cancel_all() -> str:
    """Sign every browser out: start a new round. Returns it."""
    value = secrets.token_hex(4)
    conn = db.connect()
    try:
        db.set_meta(conn, ROUND, value)
    finally:
        conn.close()
    with _lock:
        _known[_library()] = (value, time.monotonic())
    return value


def forget() -> None:
    """Drop the remembered rounds (the tests' clean-up)."""
    with _lock:
        _known.clear()
