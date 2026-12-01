"""Who you follow, set beside what you save and like.

The list comes from a platform's own download
(:mod:`favorites.importers.instagram_dossier`). Set beside your library it
answers two questions a follow list alone can't:

- whom you follow but never like or save anything from -- the ones to let go;
- whom you keep saving from but don't follow -- the ones you meant to.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from . import db, known

#: Handles compared the way each table may write them: "@Name" or "name".
_KEY = "lower(ltrim({col}, '@'))"


def key(handle: Optional[str]) -> str:
    return (handle or "").strip().lstrip("@").lower()


def since(conn: sqlite3.Connection, handle: Optional[str], platform: str = "instagram") -> Optional[str]:
    """When you followed this account, if you do. ``""`` when you follow it
    but the download didn't say since when; None when you don't."""
    if not key(handle):
        return None
    row = conn.execute("SELECT followed_at FROM follows WHERE platform = ? AND handle = ?",
                       (platform, key(handle))).fetchone()
    if row is None:
        return None
    return row["followed_at"] or ""


def summary(conn: sqlite3.Connection, platform: str = "instagram", limit: int = 60) -> Optional[dict]:
    """Who you follow, against what you save and like; None before any list."""
    followed = {r["handle"]: r["followed_at"] for r in conn.execute(
        "SELECT handle, followed_at FROM follows WHERE platform = ?", (platform,))}
    if not followed:
        return None
    saved = {r["h"]: (r["n"], r["name"]) for r in conn.execute(
        f"SELECT {_KEY.format(col='creator_handle')} AS h, count(*) AS n, max(creator_name) AS name FROM items"
        " WHERE platform = ? AND creator_handle IS NOT NULL AND creator_handle <> ''"
        " AND resolve_status <> ? GROUP BY h", (platform, db.GONE))}
    liked = {r["h"]: r["n"] for r in conn.execute(
        f"SELECT {_KEY.format(col='v.creator_handle')} AS h, count(*) AS n FROM activity a"
        " JOIN videos v ON v.platform = a.platform AND v.external_id = a.ref"
        " WHERE a.platform = ? AND a.kind = 'like' AND v.creator_handle IS NOT NULL GROUP BY h", (platform,))}
    me = key((known.latest(conn, platform) or {}).get("username"))
    saved.pop(me, None)
    quiet = sorted(((h, at) for h, at in followed.items() if h not in saved and h not in liked),
                   key=lambda r: (r[1] or "", r[0]))
    missing = sorted(((h, n, name) for h, (n, name) in saved.items() if h and h not in followed),
                     key=lambda r: (-r[1], r[0]))
    return {
        "count": len(followed),
        "first": min((at for at in followed.values() if at), default=None),
        "saved_from": sum(1 for h in followed if h in saved),
        "liked": sum(1 for h in followed if h in liked),
        "quiet_count": len(quiet),
        "quiet": [{"handle": h, "since": at} for h, at in quiet[:limit]],
        "not_followed_count": len(missing),
        "not_followed": [{"handle": h, "saves": n, "name": name} for h, n, name in missing[:limit]],
    }
