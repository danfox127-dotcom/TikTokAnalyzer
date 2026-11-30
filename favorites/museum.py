"""The front door: shelves and a digest, assembled from the library itself.

A search box is a fine way to find something you already remember. It is a
useless way to be reminded of something you forgot, which is most of what a
library of favourites is for. So the front page is arranged like a small
museum -- recent acquisitions, a themed room, a month, a creator you keep
coming back to -- and the arrangement rotates on its own so that opening the
app on a Tuesday shows you something different from Monday.

Nothing here needs a language model. Every sentence in the digest is computed
from counts the library already holds, which means it works on day one with an
empty API key and never invents a fact. :func:`digest` returns its components
alongside the prose so an optional model can rewrite it later without having to
re-derive anything.
"""

from __future__ import annotations

import random
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote, urlencode

from . import avatars, db
from .resolve import platform_label

# The museum only arranges items it can actually describe. A backfilled import
# is a dated URL until it resolves, and a shelf of untitled links is worse than
# no shelf -- so unresolved items contribute their dates to the counts but stay
# out of the display until they have a title.
RESOLVED = "resolve_status = 'ok'"

MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def _cutoff(days: int, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(days=days)).replace(microsecond=0).isoformat()


def _month_title(key: str) -> str:
    """``2026-09`` -> ``September 2026``."""
    try:
        year, month = key.split("-")
        return f"{MONTH_NAMES[int(month) - 1]} {year}"
    except (ValueError, IndexError):
        return key


def _plural(n: int, one: str, many: Optional[str] = None) -> str:
    return one if n == 1 else (many or one + "s")


def _join(names: list[str]) -> str:
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:-1]) + f" and {names[-1]}"


def _creator_label(item: dict) -> str:
    return item.get("creator_name") or item.get("creator_handle") or "Unknown"


def _creator_key(item: dict) -> Optional[str]:
    return item.get("creator_handle") or item.get("creator_name")


def digest(conn: sqlite3.Connection, days: int = 30, now: Optional[datetime] = None) -> dict:
    """A summary of the recent past, with the numbers that produced it.

    The comparison against the previous window is the point. A count on its own
    says nothing; "twelve, up from four" is the sentence that tells you
    something has shifted in what you are paying attention to.
    """
    now = now or datetime.now(timezone.utc)
    start = _cutoff(days, now)
    prev_start = _cutoff(days * 2, now)

    current = db.rows_to_dicts(conn.execute(
        "SELECT * FROM items WHERE saved_at >= ? ORDER BY saved_at DESC", (start,)
    ).fetchall())
    previous = db.rows_to_dicts(conn.execute(
        "SELECT * FROM items WHERE saved_at >= ? AND saved_at < ?", (prev_start, start)
    ).fetchall())

    platforms = Counter(platform_label(i["platform"]) for i in current)
    creators = Counter(
        _creator_label(i) for i in current if _creator_key(i)
    )
    themes = theme_counts(current, min_items=2, limit=6)

    earlier_keys = {
        row["k"] for row in conn.execute(
            "SELECT DISTINCT coalesce(creator_handle, creator_name) AS k"
            " FROM items WHERE saved_at < ? AND coalesce(creator_handle, creator_name) IS NOT NULL",
            (start,),
        ).fetchall()
    }
    new_creators = []
    for item in current:
        key = _creator_key(item)
        label = _creator_label(item)
        if key and key not in earlier_keys and label not in new_creators:
            new_creators.append(label)

    result = {
        "days": days,
        "count": len(current),
        "previous_count": len(previous),
        "platforms": platforms.most_common(),
        "creators": creators.most_common(5),
        "themes": themes,
        "new_creators": new_creators[:4],
        "with_notes": sum(1 for i in current if (i.get("note") or "").strip()),
        "with_transcripts": sum(1 for i in current if (i.get("transcript") or "").strip()),
        "entries": current,
    }
    result["prose"] = _digest_prose(result)
    return result


def _digest_prose(d: dict) -> str:
    n, prev, days = d["count"], d["previous_count"], d["days"]
    window = "month" if 28 <= days <= 31 else f"{days} days"
    preposition = "this past " + window if window == "month" else f"in the last {window}"

    if n == 0:
        return (
            f"Nothing saved {preposition}."
            if prev == 0 else
            f"Nothing saved {preposition}, after {prev} the {window} before."
        )

    sentences = []
    opener = f"{n} {_plural(n, 'save')} {preposition}"
    if prev == 0:
        sentences.append(opener + ".")
    elif n > prev:
        sentences.append(f"{opener}, up from {prev}.")
    elif n < prev:
        sentences.append(f"{opener}, down from {prev}.")
    else:
        sentences.append(f"{opener}, the same as the {window} before.")

    platforms = d["platforms"]
    if len(platforms) == 1:
        sentences.append(f"All of it from {platforms[0][0]}.")
    elif platforms and platforms[0][1] * 2 >= n:
        # "Mostly" is only true when one platform actually holds a majority.
        rest = [name for name, _ in platforms[1:3]]
        lead = f"Mostly {platforms[0][0]} ({platforms[0][1]})"
        sentences.append(f"{lead}, with {_join(rest)}." if rest else lead + ".")
    elif platforms:
        spread = [f"{name} ({c})" for name, c in platforms[:3]]
        sentences.append(f"Spread across {_join(spread)}.")

    themes = d["themes"]
    if themes:
        named = [t for t, _ in themes[:3]]
        lead = "The thread running through them is" if len(named) == 1 else "Recurring threads:"
        sentences.append(f"{lead} {_join(named)}.")

    creators = d["creators"]
    if creators and creators[0][1] >= 2:
        name, c = creators[0]
        sentences.append(f"{name} accounts for {c} of them.")

    new = d["new_creators"]
    if new:
        sentences.append(
            f"{_plural(len(new), 'One creator is', f'{len(new)} creators are')} "
            f"new to the library: {_join(new)}."
        )

    missing = n - d["with_notes"]
    if missing and n >= 4 and missing >= n // 2:
        sentences.append(
            f"{missing} of them {_plural(missing, 'has', 'have')} no note yet."
        )

    return " ".join(sentences)


def theme_counts(items: list[dict], min_items: int = 1, limit: int = 12) -> list[tuple[str, int]]:
    """How many of these saves fall under each theme, most first."""
    counts: Counter[str] = Counter()
    for item in items:
        counts.update(set(item.get("themes") or []))
    return [(t, n) for t, n in counts.most_common() if n >= min_items][:limit]


def months(conn: sqlite3.Connection, limit: int = 12) -> list[dict]:
    """The months you saved something in, newest first, for Browse."""
    rows = conn.execute(
        f"SELECT substr(saved_at, 1, 7) AS m, count(*) AS n FROM items"
        f" WHERE {RESOLVED} GROUP BY m ORDER BY m DESC LIMIT ?", (limit,)).fetchall()
    return [{"label": _month_title(r["m"]), "count": r["n"], "href": f"/month/{r['m']}"}
            for r in rows if r["m"]]


#: The thin years at the very start of a library -- each with fewer saves
#: than this -- fold into one "Earlier" on Browse's When tab.
EARLIER_UNDER = 5


def year_counts(conn: sqlite3.Connection) -> dict:
    """Every year you saved something in, newest first, for Browse's When tab:
    how many, from which apps, month by month, and the topic it leaned to.
    The thin years at the very start fold into one "Earlier"."""
    years: dict[str, dict] = {}
    for r in conn.execute(
            f"SELECT substr(saved_at, 1, 4) AS y, substr(saved_at, 6, 2) AS m, platform AS p, count(*) AS n"
            f" FROM items WHERE {RESOLVED} GROUP BY y, m, p").fetchall():
        y, m = r["y"] or "", r["m"] or ""
        if not (len(y) == 4 and y.isdigit()):
            continue
        e = years.setdefault(y, {"year": y, "count": 0, "months": [0] * 12, "apps": Counter()})
        n = int(r["n"])
        e["count"] += n
        if m.isdigit() and 1 <= int(m) <= 12:
            e["months"][int(m) - 1] += n
        e["apps"][r["p"] or "web"] += n
    tops: dict[str, tuple[int, str]] = {}
    for r in conn.execute(
            f"SELECT substr(i.saved_at, 1, 4) AS y, j.value AS t, count(*) AS n"
            f" FROM items i, json_each(i.themes) j WHERE i.{RESOLVED} GROUP BY y, t").fetchall():
        n, best = int(r["n"]), tops.get(r["y"])
        if best is None or n > best[0] or (n == best[0] and r["t"] < best[1]):
            tops[r["y"]] = (n, r["t"])

    ordered = sorted(years.values(), key=lambda e: e["year"], reverse=True)
    earlier: list[dict] = []
    while len(ordered) > 1 and ordered[-1]["count"] < EARLIER_UNDER:
        earlier.append(ordered.pop())

    def apps(counter: Counter, total: int) -> list[dict]:
        return [{"platform": p, "label": platform_label(p), "count": n, "share": round(100 * n / total, 1)}
                for p, n in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))]

    out = [{"year": e["year"], "count": e["count"], "months": e["months"], "peak": max(e["months"]) or 1,
            "apps": apps(e["apps"], e["count"]), "topic": tops.get(e["year"], (0, ""))[1],
            "href": "/search?" + urlencode({"year": e["year"]})} for e in ordered]
    folded = None
    if earlier:
        counter: Counter = Counter()
        for e in earlier:
            counter.update(e["apps"])
        total = sum(e["count"] for e in earlier)
        folded = {"count": total, "years": sorted(e["year"] for e in earlier), "apps": apps(counter, total),
                  "href": "/search?sort=oldest"}
    return {"years": out, "earlier": folded,
            "busiest": max(out, key=lambda e: e["count"]) if out else None}


def platform_counts(conn: sqlite3.Connection) -> list[dict]:
    """Where your saves came from, biggest first: Browse's From tab."""
    rows = conn.execute(
        f"SELECT platform AS p, count(*) AS n, min(saved_at) AS first FROM items"
        f" WHERE {RESOLVED} GROUP BY p ORDER BY n DESC, p").fetchall()
    total = sum(int(r["n"]) for r in rows) or 1
    return [{"platform": r["p"] or "web", "label": platform_label(r["p"] or "web"), "count": int(r["n"]),
             "share": round(100 * int(r["n"]) / total), "since": (r["first"] or "")[:4],
             "href": "/search?" + urlencode({"platform": r["p"] or "web"})} for r in rows]


def length_counts(conn: sqlite3.Connection) -> dict:
    """How long your saves run, in the bands Search offers, and how many
    haven't been measured yet."""
    from .explore import LENGTHS  # explore imports nothing from here
    case = "CASE " + " ".join(
        f"WHEN duration >= {lo}" + (f" AND duration < {hi}" if hi else "") + f" THEN '{key}'"
        for key, (_, _, lo, hi) in LENGTHS.items()) + " END"
    found = {r["v"]: int(r["n"]) for r in conn.execute(
        f"SELECT {case} AS v, count(*) AS n FROM items WHERE {RESOLVED} AND duration IS NOT NULL GROUP BY v")
        if r["v"]}
    unmeasured = conn.execute(f"SELECT count(*) FROM items WHERE {RESOLVED} AND duration IS NULL").fetchone()[0]
    return {"bands": [{"key": k, "label": LENGTHS[k][0], "count": found[k], "href": "/search?" + urlencode({"length": k})}
                      for k in LENGTHS if k in found],
            "measured": sum(found.values()), "unmeasured": int(unmeasured)}


def format_counts(conn: sqlite3.Connection) -> list[dict]:
    """Shorts and long videos, where Faves knows which is which."""
    from .explore import FORMATS
    return [{"key": r["v"], "label": FORMATS[r["v"]], "count": int(r["n"]), "href": "/search?" + urlencode({"format": r["v"]})}
            for r in conn.execute(f"SELECT format AS v, count(*) AS n FROM items WHERE {RESOLVED}"
                                  " AND format IS NOT NULL GROUP BY v ORDER BY n DESC, v").fetchall()
            if r["v"] in FORMATS]


def day_saves(conn: sqlite3.Connection, when, week: bool, limit: int = 24) -> tuple[list[dict], int]:
    """Saves from one date -- or the week around it -- in that date's own
    year, newest first, and how many there are in all."""
    from .explore import _day_clause
    clause, params = _day_clause(when.strftime("%m-%d"), week)
    where = f"i.{RESOLVED} AND {clause} AND substr(i.saved_at, 1, 4) = ?"
    args = (*params, f"{when.year:04d}")
    found = conn.execute(f"SELECT count(*) FROM items i WHERE {where}", args).fetchone()[0]
    rows = conn.execute(f"SELECT i.* FROM items i WHERE {where} ORDER BY i.saved_at DESC, i.id DESC LIMIT ?",
                        (*args, limit)).fetchall()
    return db.rows_to_dicts(rows), int(found)


def day_years(conn: sqlite3.Connection, day: str, week: bool) -> list[tuple[str, int]]:
    """How many saves fell on this date (``MM-DD``), or in its week, in each
    year you saved something then, newest first."""
    from .explore import _day_clause
    clause, params = _day_clause(day, week)
    return [(r["y"], int(r["n"])) for r in conn.execute(
        f"SELECT substr(i.saved_at, 1, 4) AS y, count(*) AS n FROM items i"
        f" WHERE i.{RESOLVED} AND {clause} GROUP BY y ORDER BY y DESC", params).fetchall() if r["y"]]


def shared_terms(conn: sqlite3.Connection, item: dict, limit: int = 10) -> list[str]:
    """Terms this item has in common with the rest of the library.

    Extracted terms are noisy on a single item -- a caption yields phrases like
    "went sideways" that describe nothing. They become meaningful only where
    they recur, so the item page shows hashtags (author-written, precise) plus
    the terms that lead somewhere other than back here. A pill that matches
    one item is a dead end, not a label.
    """
    others = db.rows_to_dicts(conn.execute(
        "SELECT tags, terms FROM items WHERE id != ?", (item.get("id"),)
    ).fetchall())
    pool: Counter[str] = Counter()
    for other in others:
        pool.update(set((other.get("tags") or []) + (other.get("terms") or [])[:8]))
    mine = list(dict.fromkeys((item.get("terms") or [])[:12]))
    ranked = sorted(((t, pool[t]) for t in mine if pool.get(t)), key=lambda kv: -kv[1])
    return [t for t, _ in ranked[:limit]]


def _shelf(kind: str, title: str, subtitle: str, entries: list[dict], href: str = "") -> dict:
    # Deliberately not called "items": Jinja resolves ``shelf.items`` to the
    # dict's own ``items()`` method before it looks for a key of that name,
    # so a shelf keyed that way silently renders nothing.
    return {"kind": kind, "title": title, "subtitle": subtitle,
            "entries": entries, "href": href}


def _items_where(conn: sqlite3.Connection, clause: str, params: tuple, limit: int = 8) -> list[dict]:
    return db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE {RESOLVED} AND ({clause}) ORDER BY saved_at DESC LIMIT ?",
        (*params, limit),
    ).fetchall())


def resolved_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        f"SELECT count(*) AS n FROM items WHERE {RESOLVED}").fetchone()["n"])


def pending_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        f"SELECT count(*) AS n FROM items WHERE {db.MISSING}").fetchone()["n"])


def shelves(
    conn: sqlite3.Connection,
    now: Optional[datetime] = None,
    max_shelves: int = 4,
) -> list[dict]:
    """Build the front page.

    "Recently saved" is always first, because that is the question you have
    most often. The rest are drawn from a pool and seeded by the date, so the
    arrangement is stable through the day and different tomorrow.
    """
    now = now or datetime.now(timezone.utc)
    total = resolved_count(conn)
    out: list[dict] = []

    recent = db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE {RESOLVED} ORDER BY saved_at DESC, id DESC LIMIT 8"
    ).fetchall())
    if recent:
        out.append(_shelf(
            "recent", "Recently saved",
            f"The last {len(recent)} things you kept", recent, href="/all",
        ))
    if total <= 3:
        return out

    everything = db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE {RESOLVED}").fetchall())
    rng = random.Random(f"{now.date().isoformat()}:{total}")
    candidates: list[dict] = []

    # A themed room.
    for theme, n in theme_counts(everything, min_items=2, limit=8):
        hits = sorted((i for i in everything if theme in (i.get("themes") or [])),
                      key=lambda i: i["saved_at"], reverse=True)[:8]
        candidates.append(_shelf(
            "theme", theme, f"{n} {_plural(n, 'save')} on this theme", hits,
            href=f"/search?{urlencode({'theme': theme})}",
        ))

    # A month you were busy.
    months = conn.execute(
        f"SELECT substr(saved_at, 1, 7) AS m, count(*) AS n FROM items"
        f" WHERE {RESOLVED} GROUP BY m HAVING count(*) >= 3 ORDER BY n DESC LIMIT 6"
    ).fetchall()
    for row in months:
        if row["m"] == now.strftime("%Y-%m"):
            continue  # the current month is already the "recent" shelf
        items = _items_where(conn, "substr(saved_at, 1, 7) = ?", (row["m"],))
        candidates.append(_shelf(
            "month", _month_title(row["m"]),
            f"{row['n']} {_plural(row['n'], 'save')} that month", items,
            href=f"/month/{row['m']}",
        ))

    # A category you made yourself. Of all the shelves this is the one that is
    # yours rather than inferred: you did the curating when you saved it.
    for name, n in db.collection_counts(conn, resolved_only=True)[:6]:
        if n < 2:
            continue
        entries = db.rows_to_dicts(conn.execute(
            f"SELECT i.* FROM items i JOIN collections c ON c.item_id = i.id"
            f" WHERE i.{RESOLVED} AND c.name = ?"
            f" ORDER BY i.saved_at DESC, i.id DESC LIMIT 8", (name,)
        ).fetchall())
        candidates.append(_shelf(
            "collection", name, f"Your category · {n} {_plural(n, 'save')}", entries,
            href=f"/collection/{quote(name)}",
        ))

    # Someone you keep coming back to.
    creators = conn.execute(
        f"SELECT coalesce(creator_handle, creator_name) AS k, count(*) AS n FROM items"
        f" WHERE {RESOLVED} AND coalesce(creator_handle, creator_name) IS NOT NULL GROUP BY k HAVING count(*) >= 2"
        f" ORDER BY n DESC LIMIT 6"
    ).fetchall()
    for row in creators:
        items = _items_where(
            conn, "coalesce(creator_handle, creator_name) = ?", (row["k"],)
        )
        if items:
            candidates.append(_shelf(
                "creator", _creator_label(items[0]),
                f"You have saved {row['n']} from them", items,
                href=f"/creator/{row['k']}",
            ))

    # The same time a year ago: what you were paying attention to the last
    # time the weather was like this. Six weeks either side, so it is a
    # season rather than a date, without splitting a winter at New Year.
    then = now - timedelta(days=365)
    lastyear = db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE {RESOLVED} AND saved_at >= ? AND saved_at < ?"
        f" ORDER BY saved_at DESC LIMIT 8",
        ((then - timedelta(days=42)).isoformat(), (then + timedelta(days=42)).isoformat()),
    ).fetchall())
    if len(lastyear) >= 3:
        candidates.append(_shelf(
            "last_year", "This time last year",
            f"Around {MONTH_NAMES[then.month - 1]} {then.year}: what you were keeping a year ago",
            lastyear, href=f"/month/{then.strftime('%Y-%m')}",
        ))

    # Things you have not looked at in a long time. This is the shelf that
    # justifies the whole exercise -- it is the only one that surfaces
    # something you were not already thinking about.
    old_cutoff = _cutoff(120, now)
    old = db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE {RESOLVED} AND saved_at < ?"
        f" ORDER BY random() LIMIT 8", (old_cutoff,)
    ).fetchall())
    if len(old) >= 3:
        candidates.append(_shelf(
            "rediscover", "Throwbacks",
            "Saved a while ago, and easy to forget", old,
        ))

    # Items with no note. A museum piece without a placard.
    unlabelled = _items_where(conn, "note IS NULL OR trim(note) = ''", ())
    if len(unlabelled) >= 4:
        candidates.append(_shelf(
            "unlabelled", "Missing a note",
            "No note yet -- a line now saves you guessing later", unlabelled,
            href="/unlabelled",
        ))

    rng.shuffle(candidates)
    # One shelf per kind, so the page never shows three themed rooms in a row.
    seen_kinds: set[str] = set()
    for shelf in candidates:
        if len(out) >= max_shelves:
            break
        if shelf["kind"] in seen_kinds:
            continue
        seen_kinds.add(shelf["kind"])
        out.append(shelf)

    return out


# --- hooks: the corridors between shelves --------------------------------------
#
# Each hook answers "what else?" from a different direction -- the date, the
# subject, the person, the season -- so that wherever you are in the library
# there is always a next thing to open.

def _ago(years: int) -> str:
    return "1 year ago" if years == 1 else f"{years} years ago"


def _count_word(n: int) -> str:
    return f"{n} {_plural(n, 'save')}"


def hook_badge(item: dict, now: Optional[datetime] = None) -> Optional[str]:
    """ "On this day" for a save made on today's date in an earlier year."""
    now = now or datetime.now(timezone.utc)
    saved = item.get("saved_at") or ""
    if saved[5:10] == now.strftime("%m-%d") and saved[:4] < now.strftime("%Y"):
        return "On this day"
    return None


def on_this_day(conn: sqlite3.Connection, now: Optional[datetime] = None,
                per_year: int = 8, week: Optional[bool] = None) -> Optional[dict]:
    """Saves made on today's date in earlier years, newest year first.

    A quiet date widens to the week around it rather than showing an empty
    diary; a date with nothing even then shows nothing at all. ``week`` set
    to True or False asks for the week or the day alone, whatever they hold.
    """
    from .explore import _day_clause, day_label  # explore imports nothing from here

    now = now or datetime.now(timezone.utc)
    day, year = now.strftime("%m-%d"), now.strftime("%Y")

    def fetch(week: bool) -> list[dict]:
        clause, params = _day_clause(day, week)
        return db.rows_to_dicts(conn.execute(
            f"SELECT i.* FROM items i WHERE i.{RESOLVED} AND {clause}"
            f" AND substr(i.saved_at, 1, 4) < ? ORDER BY i.saved_at DESC, i.id DESC",
            (*params, year)).fetchall())

    if week is not None:
        found, widened = fetch(week), week
    else:
        widened = False
        found = fetch(False)
        if len(found) < 2:
            wider = fetch(True)
            if len(wider) > len(found):
                found, widened = wider, True
    if not found:
        return None
    years: dict[str, list[dict]] = {}
    for item in found:
        years.setdefault(item["saved_at"][:4], []).append(item)
    return {
        "day": day,
        "label": day_label(day),
        "month": MONTH_NAMES[now.month - 1][:3],
        "date": str(now.day),
        "count": len(found),
        "widened": widened,
        "headline": (f"{_count_word(len(found))} from this week"
                     if widened else _count_word(len(found)))
                    + (f", across {len(years)} years" if len(years) > 1 else ""),
        "years": [(y, _ago(int(year) - int(y)), entries[:per_year])
                  for y, entries in years.items()],
        "href": f"/search?{urlencode({'day': day, 'week': 1} if widened else {'day': day})}",
    }


def _covers(entries: list[dict], n: int = 3) -> list[dict]:
    """The newest, then others by different creators, so a door looks like its room."""
    chosen: list[dict] = []
    seen: set = set()
    for item in entries:
        key = _creator_key(item)
        if key not in seen:
            chosen.append(item)
            seen.add(key)
        if len(chosen) == n:
            return chosen
    for item in entries:
        if item not in chosen:
            chosen.append(item)
        if len(chosen) == n:
            break
    return chosen


# ---- Browse: every topic and every creator, at a glance ----------------------

#: Who made a save: its handle (a bare "@" is no handle), else its creator's
#: name; NULL when Faves doesn't know.
CREATOR_KEY = "coalesce(nullif(nullif(creator_handle, '@'), ''), nullif(creator_name, ''))"

#: Saves that have no topic yet.
NO_TOPIC = f"{RESOLVED} AND json_array_length(coalesce(nullif(themes, ''), '[]')) = 0"


def topic_counts(conn: sqlite3.Connection) -> list[dict]:
    """Every topic with a save in it, biggest first: Browse's grid."""
    rows = conn.execute(
        f"SELECT j.value AS theme, count(*) AS n FROM items, json_each(items.themes) j"
        f" WHERE {RESOLVED} GROUP BY j.value ORDER BY n DESC, j.value").fetchall()
    return [{"theme": r["theme"], "count": int(r["n"]), "href": "/search?" + urlencode({"theme": r["theme"]})}
            for r in rows]


def creator_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        f"SELECT count(DISTINCT {CREATOR_KEY}) FROM items WHERE {RESOLVED}").fetchone()[0])


def no_creator(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Saves Faves knows everything about but who made them, newest first."""
    return conn.execute(f"SELECT * FROM items WHERE {RESOLVED} AND {CREATOR_KEY} IS NULL"
                        " ORDER BY saved_at DESC, id DESC").fetchall()


def _letter(sort_key: str) -> str:
    first = sort_key[:1]
    return first if "a" <= first <= "z" else "#"


def creator_index(conn: sqlite3.Connection) -> list[dict]:
    """Everyone you've saved from, one entry each: name, handle, how many
    saves, the latest, and where it sorts from A to Z (by handle, which is
    plain letters where a display name can be all emoji)."""
    from zlib import crc32
    rows = conn.execute(
        f"SELECT {CREATOR_KEY} AS k, max(creator_name) AS name, max(nullif(creator_handle, '@')) AS handle,"
        f" count(*) AS n, max(saved_at) AS latest, max(platform) AS platform"
        f" FROM items WHERE {RESOLVED} AND {CREATOR_KEY} IS NOT NULL GROUP BY {CREATOR_KEY}").fetchall()
    tones = ("sky", "mint", "butter", "peach", "pink", "lilac")
    pictures = avatars.known(conn)
    out = []
    for r in rows:
        name, handle = (r["name"] or "").strip() or None, r["handle"] or None
        sort_key = (handle or name or "").lstrip("@").strip().lower()
        picture = avatars.key(handle)
        out.append({
            "picture": f"/avatar/{quote(picture, safe='')}" if picture in pictures else None,
            "key": r["k"], "name": name or handle, "handle": handle if name else None,
            "count": int(r["n"]), "latest": r["latest"] or "",
            "platform": platform_label(r["platform"]) if r["platform"] else "",
            "tone": tones[crc32(r["k"].encode()) % len(tones)],
            "href": f"/creator/{quote(r['k'], safe='')}",
            "sort_key": sort_key, "letter": _letter(sort_key),
        })
    return out


def room_count(conn: sqlite3.Connection) -> int:
    """How many topics :func:`rooms` would list, without building them."""
    return int(conn.execute(
        f"SELECT count(*) FROM (SELECT j.value FROM items, json_each(items.themes) j"
        f" WHERE {RESOLVED} GROUP BY j.value HAVING count(*) >= 2) t").fetchone()[0])


def rooms(conn: sqlite3.Connection, limit: Optional[int] = None,
          now: Optional[datetime] = None) -> list[dict]:
    """Every theme as a room: its count, three covers and one true thing about it."""
    now = now or datetime.now(timezone.utc)
    month_ago = _cutoff(30, now)
    rows = conn.execute(
        f"SELECT j.value AS theme, count(*) AS n FROM items, json_each(items.themes) j"
        f" WHERE {RESOLVED} GROUP BY theme HAVING count(*) >= 2 ORDER BY n DESC, theme"
        + (" LIMIT ?" if limit else ""), (limit,) if limit else ()).fetchall()
    out = []
    for row in rows:
        entries = db.rows_to_dicts(conn.execute(
            f"SELECT * FROM items WHERE {RESOLVED} AND EXISTS"
            f" (SELECT 1 FROM json_each(items.themes) WHERE value = ?)"
            f" ORDER BY saved_at DESC, id DESC LIMIT 24", (row["theme"],)).fetchall())
        fresh = sum(1 for i in entries if i["saved_at"] >= month_ago)
        creators = Counter(_creator_label(i) for i in entries if _creator_key(i))
        top = creators.most_common(1)
        first = conn.execute(
            f"SELECT min(saved_at) FROM items WHERE {RESOLVED} AND EXISTS"
            f" (SELECT 1 FROM json_each(items.themes) WHERE value = ?)",
            (row["theme"],)).fetchone()[0] or ""
        if fresh:
            fact = f"{fresh} new this month"
        elif top and top[0][1] >= 3 and top[0][1] * 5 >= len(entries) * 2:
            fact = f"Most from {top[0][0]}"
        else:
            fact = f"Since {first[:4]}"
        out.append({
            "theme": row["theme"], "count": row["n"], "fact": fact,
            "covers": _covers(entries),
            "href": f"/search?{urlencode({'theme': row['theme']})}",
        })
    return out


def threads(conn: sqlite3.Connection, item: dict, limit: int = 5) -> list[dict]:
    """The ways out of one save: its rooms, its creator, its date, its season, its hashtags.

    Each thread leads to at least one other save (two for the broad ones --
    a room or a season with a single neighbour is a dead end dressed up).
    """
    from .explore import SEASONS, day_label

    out: list[dict] = []
    me = item.get("id")

    def others(clause: str, params: tuple) -> tuple[int, list[dict]]:
        n = conn.execute(f"SELECT count(*) FROM items i WHERE i.{RESOLVED} AND i.id != ? AND {clause}",
                         (me, *params)).fetchone()[0]
        covers = db.rows_to_dicts(conn.execute(
            f"SELECT i.* FROM items i WHERE i.{RESOLVED} AND i.id != ? AND {clause}"
            f" ORDER BY i.saved_at DESC LIMIT 3", (me, *params)).fetchall())
        return int(n), covers

    def add(label, sub, href, n, covers, minimum):
        if n >= minimum:
            out.append({"label": label, "sub": sub, "href": href, "covers": covers})

    for theme in (item.get("themes") or [])[:2]:
        n, covers = others("EXISTS (SELECT 1 FROM json_each(i.themes) WHERE value = ?)", (theme,))
        add(theme, f"Topic · {_count_word(n)}", f"/search?{urlencode({'theme': theme})}", n, covers, 2)

    key = _creator_key(item)
    if key:
        n, covers = others("coalesce(i.creator_handle, i.creator_name) = ?", (key,))
        add(_creator_label(item), f"Creator · {_count_word(n)} more", f"/creator/{quote(key)}",
            n, covers, 1)

    saved = item.get("saved_at") or ""
    if len(saved) >= 10:
        day = saved[5:10]
        n, covers = others("substr(i.saved_at, 6, 5) = ? AND substr(i.saved_at, 1, 4) != ?",
                           (day, saved[:4]))
        add(f"Saved on {day_label(day)}", f"On this day · {_count_word(n)} in other years",
            f"/search?{urlencode({'day': day})}", n, covers, 1)

        season = next((k for k, (_, months) in SEASONS.items() if saved[5:7] in months), None)
        if season:
            n, covers = others("substr(i.saved_at, 1, 4) = ? AND substr(i.saved_at, 6, 2) IN (?, ?, ?)",
                               (saved[:4], *SEASONS[season][1]))
            add(f"{SEASONS[season][0]} {saved[:4]}", f"Season · {_count_word(n)}",
                f"/search?{urlencode({'season': season, 'year': saved[:4]})}", n, covers, 2)

    tag_counts = []
    for tag in dict.fromkeys(item.get("tags") or []):
        n, covers = others("EXISTS (SELECT 1 FROM json_each(i.tags) WHERE value = ?)", (tag,))
        if n >= 2:
            tag_counts.append((n, tag, covers))
    for n, tag, covers in sorted(tag_counts, key=lambda t: -t[0])[:2]:
        add(f"#{tag}", f"Hashtag · {_count_word(n)}", f"/search?{urlencode({'tag': tag})}", n, covers, 2)

    return out[:limit]


def same_room(conn: sqlite3.Connection, item: dict, limit: int = 8) -> tuple[str, list[dict]]:
    """More from the item's first room, or its creator when it has no room."""
    themes = item.get("themes") or []
    if themes:
        entries = db.rows_to_dicts(conn.execute(
            f"SELECT * FROM items WHERE {RESOLVED} AND id != ? AND EXISTS"
            f" (SELECT 1 FROM json_each(items.themes) WHERE value = ?)"
            f" ORDER BY saved_at DESC LIMIT ?", (item["id"], themes[0], limit)).fetchall())
        if entries:
            return themes[0], entries
    return "", []


# --- more hooks: the season, a wander, the year, the week -----------------------

def _season_of(month: str) -> str:
    from .explore import SEASONS
    return next(k for k, (_, months) in SEASONS.items() if month in months)


def season_room(conn: sqlite3.Connection, now: Optional[datetime] = None,
                per_room: int = 8) -> Optional[dict]:
    """The current season as a room: everything saved in this season, any year.

    A room that changes with the calendar -- in October it is every autumn
    you have kept things through. Drawn afresh each day, newest first.
    """
    from .explore import SEASONS
    from .looks import SEASON_LOOK

    now = now or datetime.now(timezone.utc)
    season = _season_of(now.strftime("%m"))
    months = SEASONS[season][1]
    clause = "substr(saved_at, 6, 2) IN (?, ?, ?)"
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM items WHERE {RESOLVED} AND {clause}", months).fetchall()]
    if len(ids) < 3:
        return None
    rng = random.Random(f"season:{now.date().isoformat()}")
    picked = rng.sample(ids, min(per_room, len(ids)))
    entries = db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE id IN ({', '.join('?' * len(picked))})"
        f" ORDER BY saved_at DESC", picked).fetchall())
    years = conn.execute(
        f"SELECT substr(saved_at, 1, 4) AS y, count(*) AS n FROM items WHERE {RESOLVED}"
        f" AND {clause} GROUP BY y ORDER BY y DESC", months).fetchall()
    name = SEASONS[season][0]
    tone, icon, emoji = SEASON_LOOK[season]
    plural = {"Autumn": "autumns", "Winter": "winters", "Spring": "springs", "Summer": "summers"}[name]
    return {
        "season": season, "name": name, "label": f"{name} in your library",
        "tone": tone, "icon": icon, "emoji": emoji, "count": len(ids),
        "sub": f"{_count_word(len(ids))} across {len(years)} "
               + (name.lower() if len(years) == 1 else plural),
        "years": [(r["y"], r["n"]) for r in years],
        "entries": entries, "covers": _covers(entries),
        "href": f"/search?{urlencode({'season': season})}",
    }


def wander_next(conn: sqlite3.Connection, item: dict, trail: list[int],
                rng: Optional[random.Random] = None) -> tuple[Optional[dict], str]:
    """Where to wander next from a save: along one of its threads, somewhere new.

    A thread (its room, its creator, its date in other years, its season, a
    shared hashtag) is picked at random, then a save along it that is not this
    one and not in the recent trail. If every thread is walked out, anywhere
    at all -- a wander never dead-ends.
    """
    from .explore import SEASONS, day_label

    rng = rng or random.Random()
    avoid = {item.get("id"), *trail}
    saved = item.get("saved_at") or ""
    threads_: list[tuple[str, str, tuple]] = []
    for theme in item.get("themes") or []:
        threads_.append((f"same topic: {theme}",
                         "EXISTS (SELECT 1 FROM json_each(i.themes) WHERE value = ?)", (theme,)))
    key = _creator_key(item)
    if key:
        threads_.append((f"also by {_creator_label(item)}",
                         "coalesce(i.creator_handle, i.creator_name) = ?", (key,)))
    if len(saved) >= 10:
        threads_.append((f"also saved on {day_label(saved[5:10])}",
                         "substr(i.saved_at, 6, 5) = ?", (saved[5:10],)))
        season = _season_of(saved[5:7])
        threads_.append((f"also from {SEASONS[season][0].lower()} {saved[:4]}",
                         "substr(i.saved_at, 1, 4) = ? AND substr(i.saved_at, 6, 2) IN (?, ?, ?)",
                         (saved[:4], *SEASONS[season][1])))
    for tag in (item.get("tags") or [])[:6]:
        threads_.append((f"#{tag}", "EXISTS (SELECT 1 FROM json_each(i.tags) WHERE value = ?)", (tag,)))
    rng.shuffle(threads_)

    def pick(clause: str, params: tuple) -> Optional[dict]:
        ids = [r[0] for r in conn.execute(
            f"SELECT i.id FROM items i WHERE i.{RESOLVED} AND {clause} LIMIT 300", params
        ).fetchall() if r[0] not in avoid]
        if not ids:
            return None
        row = db.get_item(conn, rng.choice(ids))
        return db.rows_to_dicts([row])[0] if row else None

    for via, clause, params in threads_:
        found = pick(clause, params)
        if found:
            return found, via
    found = pick("1 = 1", ())
    return (found, "a surprise") if found else (None, "")


def week_digest(conn: sqlite3.Connection, now: Optional[datetime] = None) -> Optional[dict]:
    """This week against last week, the room it leaned towards, and one old save
    worth another look (the same one all week)."""
    now = now or datetime.now(timezone.utc)
    start, prev_start = _cutoff(7, now), _cutoff(14, now)
    week = db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE {RESOLVED} AND saved_at >= ? ORDER BY saved_at DESC",
        (start,)).fetchall())
    before = conn.execute(
        f"SELECT count(*) FROM items WHERE {RESOLVED} AND saved_at >= ? AND saved_at < ?",
        (prev_start, start)).fetchone()[0]
    old_ids = [r[0] for r in conn.execute(
        f"SELECT id FROM items WHERE {RESOLVED} AND saved_at < ? ORDER BY id",
        (_cutoff(120, now),)).fetchall()]
    iso = now.isocalendar()
    revisit = None
    if old_ids:
        row = db.get_item(conn, random.Random(f"week:{iso[0]}-{iso[1]}").choice(old_ids))
        revisit = db.rows_to_dicts([row])[0] if row else None
    if not week and not revisit:
        return None

    n = len(week)
    if not n:
        prose = "A quiet week so far"
    elif n > before:
        prose = f"{_count_word(n)} this week, up from {before} the week before"
    elif n < before:
        prose = f"{_count_word(n)} this week, down from {before} the week before"
    else:
        prose = f"{_count_word(n)} this week, the same as the week before"
    top = theme_counts(week, min_items=2, limit=1)
    earlier = {r[0] for r in conn.execute(
        "SELECT DISTINCT coalesce(creator_handle, creator_name) FROM items WHERE saved_at < ?",
        (start,)).fetchall()}
    new_creators = list(dict.fromkeys(
        _creator_label(i) for i in week if _creator_key(i) and _creator_key(i) not in earlier))[:3]
    if top:
        prose += f", mostly {top[0][0].lower()}"
    prose += "."
    if new_creators:
        prose += f" New to the library: {_join(new_creators)}."
    return {"count": n, "before": before, "prose": prose,
            "room": top[0] if top else None, "new_creators": new_creators,
            "entries": week[:8], "revisit": revisit}


def year_review(conn: sqlite3.Connection, year: str, now: Optional[datetime] = None) -> Optional[dict]:
    """A year of saves, told in a few numbers: the Wrapped-style page."""
    now = now or datetime.now(timezone.utc)
    items = db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE {RESOLVED} AND substr(saved_at, 1, 4) = ?"
        f" ORDER BY saved_at, id", (year,)).fetchall())
    if not items:
        return None
    this_year = year == now.strftime("%Y")
    # Last year up to the same date, so a year in progress is compared fairly.
    until = f"{int(year) - 1}-{now.strftime('%m-%d')}T99" if this_year else f"{int(year) - 1}-12-31T99"
    last = conn.execute(
        f"SELECT count(*) FROM items WHERE {RESOLVED} AND substr(saved_at, 1, 4) = ? AND saved_at <= ?",
        (str(int(year) - 1), until)).fetchone()[0]

    rooms_ = []
    for theme, n in theme_counts(items, min_items=1, limit=3):
        inside = [i for i in reversed(items) if theme in (i.get("themes") or [])]
        rooms_.append({"theme": theme, "count": n, "covers": _covers(inside),
                       "href": f"/search?{urlencode({'theme': theme, 'year': year})}", "fact": ""})
    creators = Counter(_creator_key(i) for i in items if _creator_key(i))
    top_creators = []
    for key, n in creators.most_common(3):
        latest = next(i for i in reversed(items) if _creator_key(i) == key)
        top_creators.append({"name": _creator_label(latest), "count": n, "item": latest,
                             "href": f"/creator/{quote(key)}"})
    months = Counter(i["saved_at"][5:7] for i in items)
    busiest_m, busiest_n = months.most_common(1)[0]
    days = sorted({i["saved_at"][:10] for i in items})
    longest = run = 1
    for a, b in zip(days, days[1:]):
        gap = (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days
        run = run + 1 if gap == 1 else 1
        longest = max(longest, run)
    weekdays = Counter(datetime.fromisoformat(i["saved_at"][:10]).strftime("%A") for i in items)
    platforms = Counter(platform_label(i["platform"]) for i in items)
    other_years = [r[0] for r in conn.execute(
        f"SELECT DISTINCT substr(saved_at, 1, 4) FROM items WHERE {RESOLVED} ORDER BY 1 DESC").fetchall()
        if r[0] != year]
    return {
        "year": year, "this_year": this_year, "total": len(items), "last": last,
        "rooms": rooms_, "creators": top_creators,
        "busiest": {"month": MONTH_NAMES[int(busiest_m) - 1], "count": busiest_n,
                    "href": f"/month/{year}-{busiest_m}"},
        "first": items[0], "latest": items[-1],
        "streak": longest, "days": len(days),
        "weekday": weekdays.most_common(1)[0],
        "platforms": platforms.most_common(),
        "notes": sum(1 for i in items if (i.get("note") or "").strip()),
        "other_years": other_years,
    }
