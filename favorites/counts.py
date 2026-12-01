"""Which pages you actually open: a private count, kept in the library.

Each page a browser opens adds one to that page's count for the day (UTC).
Only the page's pattern is kept -- ``/item/{item_id}``, ``/search`` -- never
which save, what was searched, a link or anything else typed. Pictures, the
phone's saves and the pages' own background requests aren't pages and aren't
counted: a page is a request a browser makes to show it (``Accept: text/html``).

Nothing leaves the library: no analytics service, no cookie. The cloud keeps
its own logs for a day only, so this is what can say, a month from now, which
pages earn their place.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

#: Pages whose visits say nothing about use: the front door and set-up.
NOT_COUNTED = ("/signin", "/unlock", "/lock", "/healthz", "/counts")


def page_of(request) -> str | None:
    """The page a request opens, as its route's pattern; None if it isn't one."""
    if request.method != "GET" or "text/html" not in request.headers.get("accept", ""):
        return None
    route = request.scope.get("route")
    page = getattr(route, "path", None)
    if not page or page in NOT_COUNTED or page.startswith("/static"):
        return None
    return page


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def page_opened(conn: sqlite3.Connection, request) -> None:
    """Count this request if it opens a page. Never stops the page: a count
    that can't be kept is skipped."""
    page = page_of(request)
    if page is None:
        return
    try:
        conn.execute("INSERT INTO page_counts (day, page, n) VALUES (?, ?, 1)"
                     " ON CONFLICT (day, page) DO UPDATE SET n = page_counts.n + 1", (today(), page))
        conn.commit()
    except Exception:  # an older library without the table, a busy file
        logging.getLogger("uvicorn.error").debug("couldn't count %s", page, exc_info=True)
        try:
            conn.rollback()
        except Exception:
            pass


def since(conn: sqlite3.Connection, days: int) -> tuple[list[dict], str | None, int]:
    """Each page opened in the last ``days`` days, most-opened first, with
    the day counting began and how many days had any page opened."""
    start = (datetime.now(timezone.utc) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT page, sum(n) AS opened, count(*) AS days, max(day) AS last FROM page_counts"
        " WHERE day >= ? GROUP BY page ORDER BY sum(n) DESC, page", (start,)).fetchall()
    first = conn.execute("SELECT min(day) AS d FROM page_counts").fetchone()
    active = conn.execute("SELECT count(DISTINCT day) AS n FROM page_counts WHERE day >= ?",
                          (start,)).fetchone()
    return ([{"page": r["page"], "opened": r["opened"], "days": r["days"], "last": r["last"]} for r in rows],
            first["d"] if first else None, active["n"] if active else 0)
