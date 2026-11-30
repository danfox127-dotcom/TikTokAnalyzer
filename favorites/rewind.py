"""Rewind: a month on TikTok, told from your own data export.

The export lists every video you opened, every like and every search, each
with the time in UTC -- and nothing more. A watched or liked video is a bare
id: no creator, no caption. So:

- How much, and when, comes straight from the export: videos opened, a
  week-by-hour clock (in your own time zone), likes, searches.
- Who and what comes from the videos you liked or saved. Saves already carry
  their creator and topics; likes are looked up by the Mac a few at a time
  (:func:`look_up_likes`) and kept in ``videos``, apart from the library, so
  a month of likes never buries what you chose to keep.

Every number is a count of rows you own, or read from their times: how long
you stayed on a video is the gap until the next one opened (see
:func:`attention`), so hours are an estimate, and say so.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from . import backfill, db, tagging
from . import themes as theme_vocabulary
from .museum import MONTH_NAMES
from .resolve import resolve

#: Likes looked up per pass of the Mac's minute loop.
LOOKUP_BATCH = 20
#: A like that couldn't be looked up is tried again after this long.
RETRY_AFTER = timedelta(days=1)
#: Where the time zone the page last reported is kept.
TZ_KEY = "timezone"
#: Watch time, read from the gaps: a video lasts until the next one starts,
#: but counts for at most CAP seconds (a phone set down on the counter), and a
#: gap of more than BREAK seconds ends a session. The last video of a session
#: has no next one, and counts for the month's typical time.
CAP, BREAK = 180, 600
#: How long you stayed on a video, in four bands: under 2 seconds, under 10,
#: under 45, and longer.
BANDS = (("Flicked past", 2), ("Sampled", 10), ("Watched", 45), ("Stayed", None))
#: Sessions that start between these hours count as late at night.
LATE_FROM, LATE_TO = 23, 4
#: Fewest videos a "what holds you" figure is worked out from.
ENOUGH = 5
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# --- looking up likes (the Mac) ------------------------------------------------

def likes_to_look_up(conn: sqlite3.Connection, limit: int = LOOKUP_BATCH,
                     now: Optional[datetime] = None) -> list[str]:
    """Liked video ids still without details, newest like first.

    A like that is also a save is skipped: the save has its details. One
    that failed waits a day before another try, and gives up after
    ``backfill.MAX_ATTEMPTS``.
    """
    retry = ((now or datetime.now(timezone.utc)) - RETRY_AFTER).replace(microsecond=0).isoformat()
    rows = conn.execute(
        "SELECT a.ref, max(a.at) AS latest FROM activity a"
        " WHERE a.platform = 'tiktok' AND a.kind = 'like'"
        " AND NOT EXISTS (SELECT 1 FROM videos v WHERE v.platform = 'tiktok' AND v.external_id = a.ref"
        "   AND (v.status = 'ok' OR v.attempts >= ? OR v.looked_at > ?))"
        " AND NOT EXISTS (SELECT 1 FROM items i WHERE i.platform = 'tiktok' AND i.external_id = a.ref)"
        " GROUP BY a.ref ORDER BY latest DESC LIMIT ?",
        (backfill.MAX_ATTEMPTS, retry, limit)).fetchall()
    return [r[0] for r in rows]


def _store(conn: sqlite3.Connection, video_id: str, found, rules) -> bool:
    ok = found is not None and found.resolve_status == "ok"
    themes: list[str] = []
    if ok:
        tags, _ = tagging.enrich(title=found.title, description=found.description)
        themes = theme_vocabulary.themes_for(
            tags, (found.title, found.description),
            creator=theme_vocabulary.creator_key(found.creator_handle, found.creator_name), rules=rules)
    conn.execute(
        "INSERT INTO videos (platform, external_id, creator_handle, creator_name, title, themes,"
        " status, attempts, looked_at) VALUES ('tiktok', ?, ?, ?, ?, ?, ?, 1, ?)"
        " ON CONFLICT (platform, external_id) DO UPDATE SET creator_handle = excluded.creator_handle,"
        " creator_name = excluded.creator_name, title = excluded.title, themes = excluded.themes,"
        " status = excluded.status, attempts = videos.attempts + 1, looked_at = excluded.looked_at",
        (video_id, found.creator_handle if ok else None, found.creator_name if ok else None,
         found.title if ok else None, json.dumps(themes), "ok" if ok else "unresolved", db.now_iso()))
    return ok


async def look_up_likes(conn: sqlite3.Connection, limit: int = LOOKUP_BATCH) -> int:
    """Look up a few liked videos; returns how many were found."""
    ids = likes_to_look_up(conn, limit)
    if not ids:
        return 0
    sem = asyncio.Semaphore(backfill.CONCURRENCY)

    async def one(video_id: str, client: httpx.AsyncClient):
        async with sem:
            try:
                return video_id, await resolve(f"https://www.tiktok.com/video/{video_id}", client)
            except Exception:  # resolve() doesn't raise; a background job must not die on one like regardless
                return video_id, None

    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(*(one(v, client) for v in ids))
    rules = db.load_rules(conn)
    found = sum(_store(conn, video_id, r, rules) for video_id, r in results)
    conn.commit()
    return found


# --- a month's numbers -----------------------------------------------------------

def zone(name: Optional[str]) -> Optional[ZoneInfo]:
    """A time zone by its name ("America/New_York"), or None if it isn't one."""
    if not name or len(name) > 64:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def latest(conn: sqlite3.Connection, tz: Optional[ZoneInfo] = None) -> Optional[str]:
    """``YYYY-MM`` of the newest month with TikTok activity, if any."""
    found = months(conn, tz)
    return found[0] if found else None


def months(conn: sqlite3.Connection, tz: Optional[ZoneInfo] = None) -> list[str]:
    """``YYYY-MM`` of every month with TikTok activity in your time zone,
    newest first. Times are kept in UTC, so a late evening on the 31st in New
    York is the 1st in UTC: each UTC month and its neighbours are checked
    against the local month's own bounds."""
    tz = tz or timezone.utc
    utc = {r[0] for r in conn.execute(
        "SELECT DISTINCT substr(at, 1, 7) AS m FROM activity"
        " WHERE platform = 'tiktok' AND kind IN ('watch', 'like')")}
    out = []
    for key in sorted(utc | {_previous(k) for k in utc} | {_next(k) for k in utc}, reverse=True):
        lo, hi = (_utc(t) for t in _bounds(key, tz))
        if conn.execute(
                "SELECT 1 FROM activity WHERE platform = 'tiktok' AND kind IN ('watch', 'like')"
                " AND at >= ? AND at < ? LIMIT 1", (lo, hi)).fetchone():
            out.append(key)
    return out


def _bounds(key: str, tz: ZoneInfo) -> tuple[datetime, datetime]:
    year, month = (int(p) for p in key.split("-"))
    start = datetime(year, month, 1, tzinfo=tz)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=tz)
    return start, end


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _when(iso: str, tz: ZoneInfo) -> datetime:
    return datetime.fromisoformat(iso).astimezone(tz)


def _previous(key: str) -> str:
    year, month = (int(p) for p in key.split("-"))
    return f"{year - (month == 1)}-{(month - 2) % 12 + 1:02d}"


def _next(key: str) -> str:
    year, month = (int(p) for p in key.split("-"))
    return f"{year + (month == 12)}-{month % 12 + 1:02d}"


def month_name(key: str) -> str:
    return MONTH_NAMES[int(key[5:7]) - 1]


def _videos(conn: sqlite3.Connection, start: str, end: str) -> tuple[dict[str, dict], dict]:
    """The month's liked and saved TikToks with what's known of them, by
    video id; and the likes (all, kept, still being looked up)."""
    out: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT external_id, creator_handle, creator_name, themes FROM items"
            " WHERE platform = 'tiktok' AND resolve_status = 'ok' AND external_id IS NOT NULL"
            " AND saved_at >= ? AND saved_at < ?", (start, end)):
        out[r["external_id"]] = dict(r)
    liked = {r[0] for r in conn.execute(
        "SELECT DISTINCT ref FROM activity WHERE platform = 'tiktok' AND kind = 'like'"
        " AND at >= ? AND at < ?", (start, end))}
    kept: set[str] = set()
    waiting = 0
    for chunk in _chunks(sorted(liked), 500):
        marks = ", ".join("?" * len(chunk))
        saves = {r["external_id"]: dict(r) for r in conn.execute(
            f"SELECT external_id, creator_handle, creator_name, themes, resolve_status FROM items"
            f" WHERE platform = 'tiktok' AND external_id IN ({marks})", chunk)}
        kept |= set(saves)
        known = {r["external_id"]: dict(r) for r in conn.execute(
            f"SELECT external_id, creator_handle, creator_name, themes, status, attempts FROM videos"
            f" WHERE platform = 'tiktok' AND external_id IN ({marks})", chunk)}
        for vid in chunk:
            if vid in saves:
                if saves[vid]["resolve_status"] == "ok":
                    out.setdefault(vid, saves[vid])
            elif vid in known and known[vid]["status"] == "ok":
                out.setdefault(vid, known[vid])
            elif vid not in known or known[vid]["attempts"] < backfill.MAX_ATTEMPTS:
                waiting += 1
    return out, {"liked": len(liked), "kept": len(kept), "waiting": waiting}


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _themes(raw) -> list[str]:
    if not raw:
        return []
    return json.loads(raw) if isinstance(raw, str) else list(raw)


def _mix(videos: dict[str, dict]) -> tuple[Counter, dict[str, str], Counter, int]:
    """Who and what: creators by count (and their names), and each video's
    main topic by count."""
    creators: Counter[str] = Counter()
    names: dict[str, str] = {}
    topics: Counter[str] = Counter()
    for v in videos.values():
        key = (v.get("creator_handle") or v.get("creator_name") or "").strip()
        if key:
            creators[key.lower()] += 1
            # A name from any of their videos beats the handle.
            if v.get("creator_name") or key.lower() not in names:
                names[key.lower()] = v.get("creator_name") or key
        first = (_themes(v.get("themes")) or [None])[0]
        topics[first or ""] += 1
    return creators, names, topics, len(videos)


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _dwell(times: list[datetime], after: Optional[datetime] = None) -> tuple[list[float], list[list[int]]]:
    """How long each video held you, and the sessions (lists of indexes).

    ``times`` are when each video opened, oldest first; ``after`` is when the
    next one opened, past the end of the list, if any."""
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    gaps.append((after - times[-1]).total_seconds() if after and times else BREAK + 1)
    inside = [g for g in gaps if g <= BREAK]
    typical = min(median(inside), CAP) if inside else 12.0
    dwell = [min(g, CAP) if g <= BREAK else typical for g in gaps]
    sessions, current = [], []
    for i, g in enumerate(gaps):
        current.append(i)
        if g > BREAK:
            sessions.append(current)
            current = []
    if current:
        sessions.append(current)
    return dwell, sessions


def _clock_words(t: datetime) -> str:
    return f"{DAYS[t.weekday()]} {t.day} {MONTH_NAMES[t.month - 1]}, from {_hour(t.hour)}"


def _hour(h: int) -> str:
    return f"{(h % 12) or 12}{'am' if h < 12 else 'pm'}"


def attention(conn: sqlite3.Connection, key: str, tz: Optional[ZoneInfo] = None) -> Optional[dict]:
    """How a month's watching went, read from the times alone: how long you
    stayed on each video (in four bands), the hours that adds up to, your
    sessions, how many started late at night, the videos you came back to in
    another session, and how much longer you stayed on what you liked and
    saved than on everything else."""
    tz = tz or timezone.utc
    start, end = _bounds(key, tz)
    return attention_between(conn, _utc(start), _utc(end), tz)


def attention_between(conn: sqlite3.Connection, lo: str, hi: str, tz: Optional[ZoneInfo] = None) -> Optional[dict]:
    """:func:`attention` for any stretch of time, ``lo`` to ``hi`` in UTC."""
    tz = tz or timezone.utc
    rows = conn.execute(
        "SELECT at, ref FROM activity WHERE platform = 'tiktok' AND kind = 'watch' AND at >= ? AND at < ?"
        " ORDER BY at", (lo, hi)).fetchall()
    if not rows:
        return None
    nxt = conn.execute(
        "SELECT at FROM activity WHERE platform = 'tiktok' AND kind = 'watch' AND at >= ? ORDER BY at LIMIT 1",
        (hi,)).fetchone()
    times = [_when(r["at"], tz) for r in rows]
    refs = [r["ref"] for r in rows]
    dwell, sessions = _dwell(times, _when(nxt[0], tz) if nxt else None)

    bands, low = [], 0.0
    for name, upto in BANDS:
        n = sum(1 for d in dwell if d >= low and (upto is None or d < upto))
        bands.append({"name": name, "count": n, "share": round(100 * n / len(dwell)),
                      "from": low, "to": upto})
        low = upto or low

    per = [{"videos": len(s), "seconds": sum(dwell[i] for i in s), "start": times[s[0]]} for s in sessions]
    longest = max(per, key=lambda x: (x["seconds"], x["videos"]))
    late = [x for x in per if x["start"].hour >= LATE_FROM or x["start"].hour < LATE_TO]
    days_seen = len({t.date() for t in times})

    session_of = {}
    for n, s in enumerate(sessions):
        for i in s:
            session_of.setdefault(refs[i], set()).add(n)
    came_back = sum(1 for v in session_of.values() if len(v) > 1)

    liked = {r[0] for r in conn.execute("SELECT DISTINCT ref FROM activity WHERE platform = 'tiktok' AND kind = 'like'")}
    saved = {r[0] for r in conn.execute("SELECT external_id FROM items WHERE platform = 'tiktok' AND external_id IS NOT NULL")}

    def typical_for(keep: set) -> Optional[int]:
        picked = [d for d, r in zip(dwell, refs) if r in keep]
        return round(median(picked)) if len(picked) >= ENOUGH else None

    every = round(median(dwell))
    return {
        "hours": round(sum(dwell) / 3600), "bands": bands, "typical": every,
        "sessions": len(per), "per_day": round(len(per) / days_seen, 1) if days_seen else 0,
        "session_minutes": round(median(x["seconds"] for x in per) / 60),
        "session_videos": round(median(x["videos"] for x in per)),
        "longest": {"videos": longest["videos"], "minutes": round(longest["seconds"] / 60),
                    "when": _clock_words(longest["start"])},
        "late": len(late), "late_share": round(100 * len(late) / len(per)),
        "came_back": came_back,
        "liked": typical_for(liked), "saved": typical_for(saved),
    }


def trend(conn: sqlite3.Connection, tz: Optional[ZoneInfo] = None) -> list[dict]:
    """Every month at a glance, oldest first: videos opened, likes, saves and
    searches, each counted in your own time zone, like the month itself."""
    tz = tz or timezone.utc
    keys = sorted(months(conn, tz))
    if not keys:
        return []
    opened: Counter[str] = Counter()
    searched: Counter[str] = Counter()
    liked: dict[str, set] = {}
    watches: list[datetime] = []
    for r in conn.execute("SELECT kind, at, ref FROM activity WHERE platform = 'tiktok' ORDER BY at"):
        when = _when(r["at"], tz)
        key = when.strftime("%Y-%m")
        if r["kind"] == "watch":
            opened[key] += 1
            watches.append(when)
        elif r["kind"] == "search":
            searched[key] += 1
        elif r["kind"] == "like":
            liked.setdefault(key, set()).add(r["ref"])
    saved: Counter[str] = Counter()
    lo = _utc(_bounds(keys[0], tz)[0])
    for r in conn.execute("SELECT saved_at FROM items WHERE platform = 'tiktok' AND saved_at >= ?", (lo,)):
        try:
            saved[_when(r[0], tz).strftime("%Y-%m")] += 1
        except (TypeError, ValueError):
            continue
    # Attention, month by month: hours, and how much of it was flicking past.
    seconds: Counter[str] = Counter()
    flicked: Counter[str] = Counter()
    if watches:
        dwell, _ = _dwell(watches)
        for when, d in zip(watches, dwell):
            key = when.strftime("%Y-%m")
            seconds[key] += d
            flicked[key] += d < BANDS[0][1]
    return [{"key": k, "name": month_name(k), "year": int(k[:4]), "opened": opened[k],
             "liked": len(liked.get(k, ())), "saved": saved[k], "searched": searched[k],
             "hours": round(seconds[k] / 3600),
             "flicked": round(100 * flicked[k] / opened[k]) if opened[k] else 0} for k in keys]


def month(conn: sqlite3.Connection, key: str, tz: Optional[ZoneInfo] = None,
          now: Optional[datetime] = None, creators: int = 5, topics: Optional[int] = 5,
          searches: int = 8) -> Optional[dict]:
    """Everything Rewind says about one month, or None with nothing to say.

    ``creators``, ``topics`` and ``searches`` say how many of each to list:
    the story's five, or more for the stats page (``topics=None`` is every one).
    """
    n_creators, n_topics, n_searches = creators, topics, searches
    tz = tz or timezone.utc
    now = now or datetime.now(timezone.utc)
    start, end = _bounds(key, tz)
    lo, hi = _utc(start), _utc(end)
    rows = conn.execute(
        "SELECT kind, at, ref FROM activity WHERE platform = 'tiktok' AND at >= ? AND at < ?",
        (lo, hi)).fetchall()
    watched = [_when(r["at"], tz) for r in rows if r["kind"] == "watch"]
    searched = [r["ref"] for r in rows if r["kind"] == "search"]
    if not watched and not any(r["kind"] == "like" for r in rows):
        return None

    prev = _previous(key)
    p_start, p_end = _bounds(prev, tz)
    p_lo, p_hi = _utc(p_start), _utc(p_end)
    prev_opened = conn.execute(
        "SELECT count(*) FROM activity WHERE platform = 'tiktok' AND kind = 'watch' AND at >= ? AND at < ?",
        (p_lo, p_hi)).fetchone()[0]

    # When: a week of hours, and how much of the month the export covers.
    clock = [[0] * 24 for _ in range(7)]
    last_day = calendar.monthrange(start.year, start.month)[1]
    days = [0] * last_day
    for t in watched:
        clock[t.weekday()][t.hour] += 1
        days[t.day - 1] += 1
    busiest = max(((d, h) for d in range(7) for h in range(24)), key=lambda dh: clock[dh[0]][dh[1]])
    first_seen = min(watched).day if watched else None
    last_seen = max(watched).day if watched else None
    ongoing = start <= now.astimezone(tz) < end
    partial = bool(watched) and (first_seen > 1 or (last_seen < last_day and not ongoing))
    short = MONTH_NAMES[start.month - 1][:3]
    coverage = (f"{short} {first_seen}–{last_seen}" if partial else
                f"{short} 1–{last_seen}, so far" if ongoing and watched else "")

    # Who and what, from likes and saves -- this month's and last month's.
    videos, likes = _videos(conn, lo, hi)
    who, names, what, total = _mix(videos)
    p_videos, _ = _videos(conn, p_lo, p_hi)
    p_creators, _, p_topics, p_total = _mix(p_videos)
    p_rank = {k: i + 1 for i, (k, _) in enumerate(p_creators.most_common())}
    top = []
    for i, (k, n) in enumerate(who.most_common(n_creators)):
        before = p_rank.get(k)
        top.append({"name": names[k], "handle": k if k.startswith("@") else "", "count": n,
                    "was": ("new" if not before else f"up from {_ordinal(before)}" if before > i + 1 else "")})

    named = [(t, n) for t, n in what.most_common() if t]
    shown = named if n_topics is None else named[:n_topics]
    rest = total - sum(n for _, n in shown)
    themes = [{"name": t, "count": n, "share": round(100 * n / total)} for t, n in shown]
    if rest and total:
        themes.append({"name": "Everything else", "count": rest, "share": round(100 * rest / total), "rest": True})
    jump = None
    if p_total:
        for t, n in named:
            share, before = n / total, p_topics.get(t, 0) / p_total
            if n >= 3 and share >= 0.05 and share >= max(1.5 * before, before + 0.04):
                if not jump or share - before > jump["by"]:
                    jump = {"name": t, "share": round(100 * share), "before": round(100 * before),
                            "by": share - before}

    # How the watching went, and the hours it adds up to.
    att = attention(conn, key, tz)

    words = Counter(s.strip().lower() for s in searched if s.strip())
    return {
        "key": key, "name": MONTH_NAMES[start.month - 1], "year": start.year,
        "prev": prev, "prev_name": month_name(prev),
        "opened": len(watched), "prev_opened": prev_opened,
        "change": round(100 * (len(watched) - prev_opened) / prev_opened) if prev_opened else None,
        "coverage": coverage, "ongoing": ongoing,
        "hours": att["hours"] if att else 0, "attention": att,
        "clock": clock, "peak": max(max(r) for r in clock),
        "days": days, "day_peak": max(days) if days else 0, "weekday_one": start.weekday(),
        "busiest": {"day": DAYS[busiest[0]], "hour": busiest[1]} if watched else None,
        "liked": likes["liked"], "kept": likes["kept"], "waiting": likes["waiting"],
        "saved": conn.execute(
            "SELECT count(*) FROM items WHERE platform = 'tiktok' AND saved_at >= ? AND saved_at < ?",
            (lo, hi)).fetchone()[0],
        "creators": top, "looked_at": total,
        "themes": themes, "jump": jump,
        "searched": len(searched), "searches": [w for w, _ in words.most_common(n_searches)],
        "tz": getattr(tz, "key", "UTC"),
    }


def span(conn: sqlite3.Connection, start: datetime, end: datetime, tz: Optional[ZoneInfo] = None,
         name: str = "", creators: int = 10, topics: Optional[int] = None,
         searches: int = 20) -> Optional[dict]:
    """What :func:`month` says, for any stretch of time -- a year, or all of
    it -- without comparing it to the one before: the numbers, the clock and
    the week, how you watched, who and what you liked and saved, and what you
    searched for. None when there is nothing in it."""
    tz = tz or timezone.utc
    lo, hi = _utc(start), _utc(end)
    rows = conn.execute(
        "SELECT kind, at, ref FROM activity WHERE platform = 'tiktok' AND at >= ? AND at < ?",
        (lo, hi)).fetchall()
    watched = [_when(r["at"], tz) for r in rows if r["kind"] == "watch"]
    searched = [r["ref"] for r in rows if r["kind"] == "search"]
    if not watched and not any(r["kind"] == "like" for r in rows):
        return None

    clock = [[0] * 24 for _ in range(7)]
    for t in watched:
        clock[t.weekday()][t.hour] += 1
    weekdays = [sum(row) for row in clock]
    busiest = max(((d, h) for d in range(7) for h in range(24)), key=lambda dh: clock[dh[0]][dh[1]])

    videos, likes = _videos(conn, lo, hi)
    who, names, what, total = _mix(videos)
    top = [{"name": names[k], "handle": k if k.startswith("@") else "", "count": n, "was": ""}
           for k, n in who.most_common(creators)]
    named = [(t, n) for t, n in what.most_common() if t]
    shown = named if topics is None else named[:topics]
    rest = total - sum(n for _, n in shown)
    themes = [{"name": t, "count": n, "share": round(100 * n / total)} for t, n in shown]
    if rest and total:
        themes.append({"name": "Everything else", "count": rest, "share": round(100 * rest / total), "rest": True})

    att = attention_between(conn, lo, hi, tz)
    words = Counter(s.strip().lower() for s in searched if s.strip())
    return {
        "name": name, "opened": len(watched),
        "hours": att["hours"] if att else 0, "attention": att,
        "clock": clock, "peak": max(max(r) for r in clock), "weekdays": weekdays,
        "busiest": {"day": DAYS[busiest[0]], "hour": busiest[1]} if watched else None,
        "busiest_day": DAYS[weekdays.index(max(weekdays))] if watched else None,
        "liked": likes["liked"], "kept": likes["kept"], "waiting": likes["waiting"],
        "saved": conn.execute(
            "SELECT count(*) FROM items WHERE platform = 'tiktok' AND saved_at >= ? AND saved_at < ?",
            (lo, hi)).fetchone()[0],
        "creators": top, "looked_at": total, "themes": themes, "jump": None,
        "searched": len(searched), "searches": [w for w, _ in words.most_common(searches)],
        "first": min(watched) if watched else None, "last": max(watched) if watched else None,
        "tz": getattr(tz, "key", "UTC"),
    }
