"""Stats: everything Faves knows about what you save and how you watch, on
one page you can dig into.

Two controls drive the page: *when* (all time, a year, or a month) and
*which app* (everything, TikTok or Instagram). Every number is a way in --
to the saves behind it, or to a narrower range -- and every control is a
plain link, so Back undoes a pick and any view can be bookmarked.

It brings together what was spread over four pages: your year of saves
(:func:`museum.year_review`'s numbers, for any range), your TikTok months
(:mod:`rewind`), and what TikTok's file says about you (:mod:`known`). The
apps are kept side by side rather than blended: a save is a save wherever it
came from, but watching history comes from each app's own export, and each
covers its own stretch of time -- which the page says plainly, so an empty
chart is never a mystery.
"""

from __future__ import annotations

import calendar
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from . import avatars, follows, known, rewind
from .museum import CREATOR_KEY, MONTH_NAMES
from .resolve import platform_label

SOURCES = {"all": "Everything", "tiktok": "TikTok", "instagram": "Instagram"}

#: An app's history older than this asks for a fresh export.
STALE_AFTER = timedelta(days=90)

#: The fewest saves a range needs before a finding about it is worth saying.
ENOUGH = 10

TONES = ("sky", "mint", "butter", "peach", "pink", "lilac")


@dataclass(frozen=True)
class Range:
    """All time, a year (``2025``) or a month (``2025-11``)."""

    kind: str
    key: str = ""

    @property
    def label(self) -> str:
        if self.kind == "month":
            return f"{MONTH_NAMES[int(self.key[5:]) - 1]} {self.key[:4]}"
        return self.key or "All time"

    @property
    def year(self) -> Optional[int]:
        return int(self.key[:4]) if self.key else None

    def bounds(self) -> tuple[Optional[str], Optional[str]]:
        """Where ``saved_at`` starts and stops, as text it compares against."""
        if self.kind == "year":
            return self.key, str(int(self.key) + 1)
        if self.kind == "month":
            y, m = int(self.key[:4]), int(self.key[5:])
            return self.key, f"{y + (m == 12):04d}-{m % 12 + 1:02d}"
        return None, None

    def local(self, tz) -> tuple[datetime, datetime]:
        """The range's start and end in your own time zone, for activity."""
        if self.kind == "year":
            y = int(self.key)
            return datetime(y, 1, 1, tzinfo=tz), datetime(y + 1, 1, 1, tzinfo=tz)
        if self.kind == "month":
            return rewind._bounds(self.key, tz)
        return datetime(1970, 1, 1, tzinfo=tz), datetime(2200, 1, 1, tzinfo=tz)

    def previous(self) -> Optional["Range"]:
        if self.kind == "year":
            return Range("year", str(int(self.key) - 1))
        if self.kind == "month":
            y, m = int(self.key[:4]), int(self.key[5:])
            return Range("month", f"{y - (m == 1):04d}-{(m - 2) % 12 + 1:02d}")
        return None


def parse_range(raw: str, now: Optional[datetime] = None) -> Range:
    """``""``/``all``, ``YYYY`` or ``YYYY-MM``; anything else, or anything
    in the future, is all time."""
    now = now or datetime.now(timezone.utc)
    raw = (raw or "").strip()
    try:
        if len(raw) == 4 and raw.isdigit() and 1990 <= int(raw) <= now.year:
            return Range("year", raw)
        if len(raw) == 7 and raw[4] == "-" and raw[:4].isdigit() and raw[5:].isdigit():
            y, m = int(raw[:4]), int(raw[5:])
            if 1 <= m <= 12 and 1990 <= y and (y, m) <= (now.year, now.month):
                return Range("month", raw)
    except ValueError:
        pass
    return Range("all")


def href(rng: Range, source: str, **more) -> str:
    """This page, for another range or app."""
    params = {"range": rng.key, "source": "" if source == "all" else source, **more}
    params = {k: v for k, v in params.items() if v}
    return "/stats" + ("?" + urlencode(params) if params else "")


def _where(rng: Range, source: str) -> tuple[str, list]:
    """The saves in a range, from an app, that Faves knows everything about."""
    clauses, params = ["resolve_status = 'ok'"], []
    lo, hi = rng.bounds()
    if lo:
        clauses += ["saved_at >= ?", "saved_at < ?"]
        params += [lo, hi]
    if source in ("tiktok", "instagram"):
        clauses.append("platform = ?")
        params.append(source)
    return " AND ".join(clauses), params


def _search(rng: Range, source: str, **more) -> str:
    """The saves behind a number, in Search: a year and an app go along."""
    params = {**more}
    if rng.year:
        params["year"] = rng.year
    if source in ("tiktok", "instagram"):
        params["platform"] = source
    return "/search" + ("?" + urlencode(params) if params else "")


def _streak(days: list[str]) -> int:
    longest = run = 1 if days else 0
    for a, b in zip(days, days[1:]):
        run = run + 1 if (date.fromisoformat(b) - date.fromisoformat(a)).days == 1 else 1
        longest = max(longest, run)
    return longest


def saves(conn: sqlite3.Connection, rng: Range, source: str, now: Optional[datetime] = None) -> dict:
    """Your library in a range: how many, over time and by app, the topics
    and creators, and a few facts -- busiest stretch, days, streak."""
    now = now or datetime.now(timezone.utc)
    where, params = _where(rng, source)
    total = conn.execute(f"SELECT count(*) FROM items WHERE {where}", params).fetchone()[0]
    creators = conn.execute(f"SELECT count(DISTINCT {CREATOR_KEY}) FROM items WHERE {where}", params).fetchone()[0]

    # The same stretch before, up to the same day if this one isn't over.
    before = rng.previous()
    prev = None
    if before:
        pw, pp = _where(before, source)
        lo, hi = rng.bounds()
        if lo <= now.strftime("%Y-%m-%d") < hi:
            # A year or month in progress: last time up to the same point.
            cut = (f"{int(before.key[:4])}-{now.strftime('%m-%d')}T99" if rng.kind == "year"
                   else f"{before.key}-{now.strftime('%d')}T99")
            pw += " AND saved_at <= ?"
            pp = [*pp, cut]
        prev = {"label": before.label, "count": conn.execute(f"SELECT count(*) FROM items WHERE {pw}", pp).fetchone()[0],
                "partial": lo <= now.strftime("%Y-%m-%d") < hi}

    # Over time, stacked by app: years, a year's months, or a month's days.
    width = {"all": 4, "year": 7, "month": 10}[rng.kind]
    stacks: dict[str, Counter] = {}
    for r in conn.execute(f"SELECT substr(saved_at, 1, {width}) AS k, platform AS p, count(*) AS n"
                          f" FROM items WHERE {where} GROUP BY k, p", params).fetchall():
        if r["k"]:
            stacks.setdefault(r["k"], Counter())[r["p"] or "web"] += int(r["n"])
    series = _series(rng, stacks, source, now)

    apps = Counter()
    for c in stacks.values():
        apps.update(c)
    topics = [{"name": r["t"], "count": int(r["n"]), "share": round(100 * int(r["n"]) / total) if total else 0,
               "href": _search(rng, source, theme=r["t"])}
              for r in conn.execute(
                  f"SELECT j.value AS t, count(*) AS n FROM items, json_each(items.themes) j WHERE {where}"
                  f" GROUP BY j.value ORDER BY n DESC, j.value LIMIT 8", params).fetchall()]
    topic_total = conn.execute(
        f"SELECT count(DISTINCT j.value) FROM items, json_each(items.themes) j WHERE {where}", params).fetchone()[0]

    pictures = avatars.known(conn)
    from zlib import crc32
    people = []
    for r in conn.execute(
            f"SELECT {CREATOR_KEY} AS k, max(creator_name) AS name, max(nullif(creator_handle, '@')) AS handle,"
            f" count(*) AS n FROM items WHERE {where} AND {CREATOR_KEY} IS NOT NULL"
            f" GROUP BY {CREATOR_KEY} ORDER BY n DESC, k LIMIT 6", params).fetchall():
        name, handle = (r["name"] or "").strip() or None, r["handle"] or None
        picture = avatars.key(handle)
        people.append({"name": name or handle, "handle": handle if name else None, "count": int(r["n"]),
                       "picture": f"/avatar/{quote(picture, safe='')}" if picture in pictures else None,
                       "tone": TONES[crc32(r["k"].encode()) % len(TONES)],
                       "href": f"/creator/{quote(r['k'], safe='')}"})

    days = [r[0] for r in conn.execute(
        f"SELECT DISTINCT substr(saved_at, 1, 10) FROM items WHERE {where} ORDER BY 1", params).fetchall() if r[0]]
    weekdays = Counter()
    for r in conn.execute(f"SELECT substr(saved_at, 1, 10) AS d, count(*) AS n FROM items WHERE {where}"
                          f" GROUP BY d", params).fetchall():
        try:
            weekdays[date.fromisoformat(r["d"]).strftime("%A")] += int(r["n"])
        except (TypeError, ValueError):
            continue
    busiest = max(series, key=lambda s: s["total"]) if series and total else None
    return {
        "total": total, "creators": creators, "topic_total": topic_total, "prev": prev,
        "change": round(100 * (total - prev["count"]) / prev["count"]) if prev and prev["count"] else None,
        "series": series, "most": max((s["total"] for s in series), default=0) or 1,
        "apps": [{"platform": p, "label": platform_label(p), "count": n, "share": round(100 * n / total, 1)}
                 for p, n in sorted(apps.items(), key=lambda kv: (-kv[1], kv[0]))] if total else [],
        "topics": topics, "people": people,
        "busiest": busiest, "days": len(days), "streak": _streak(days),
        "weekday": weekdays.most_common(1)[0] if weekdays else None,
        "notes": conn.execute(f"SELECT count(*) FROM items WHERE {where} AND note IS NOT NULL AND note <> ''",
                              params).fetchone()[0],
        "no_topic": conn.execute(
            f"SELECT count(*) FROM items WHERE {where} AND json_array_length(coalesce(nullif(themes, ''), '[]')) = 0",
            params).fetchone()[0],
        "waiting": conn.execute("SELECT count(*) FROM items WHERE resolve_status <> 'ok'").fetchone()[0],
        "href": ("/month/" + rng.key) if rng.kind == "month" else _search(rng, source),
    }


def _series(rng: Range, stacks: dict[str, Counter], source: str, now: datetime) -> list[dict]:
    """Every year from the first, every month of a year, every day of a
    month -- the empty ones too, so the gaps show."""
    keys: list[tuple[str, str, str]] = []           # key, label, link
    if rng.kind == "all":
        if not stacks:
            return []
        for y in range(int(min(stacks)), max(int(max(stacks)), int(min(stacks))) + 1):
            keys.append((str(y), str(y), href(Range("year", str(y)), source)))
    elif rng.kind == "year":
        y = int(rng.key)
        last = now.month if y == now.year else 12
        for m in range(1, last + 1):
            k = f"{y}-{m:02d}"
            keys.append((k, MONTH_NAMES[m - 1][:3], href(Range("month", k), source)))
    else:
        y, m = int(rng.key[:4]), int(rng.key[5:])
        last = calendar.monthrange(y, m)[1]
        if (y, m) == (now.year, now.month):
            last = now.day
        for d in range(1, last + 1):
            k = f"{rng.key}-{d:02d}"
            keys.append((k, str(d), f"/browse/when?date={k}"))
    out = []
    for k, label, link in keys:
        apps = stacks.get(k, Counter())
        out.append({"key": k, "label": label, "href": link, "total": sum(apps.values()),
                    "apps": [(p, n) for p, n in sorted(apps.items(), key=lambda kv: kv[0] != "tiktok")]})
    return out


def tiktok(conn: sqlite3.Connection, rng: Range, tz, now: Optional[datetime] = None) -> dict:
    """Your TikTok history in a range: every month at a glance, then the
    range in full. Empty, with what the export does cover, when it holds
    nothing for this range; None before any export."""
    now = now or datetime.now(timezone.utc)
    tz = tz or timezone.utc
    found = rewind.months(conn, tz)
    if not found:
        return {"none": True}
    trend = rewind.trend(conn, tz)
    shown = [t for t in trend if rng.kind != "year" or t["key"].startswith(rng.key)]
    if rng.kind == "month":
        m = rewind.month(conn, rng.key, tz, now=now, creators=10, topics=None, searches=20)
    else:
        start, end = rng.local(tz)
        m = rewind.span(conn, start, end, tz, name=rng.label)
    covers = {"first": found[-1], "last": found[0],
              "label": f"{rewind.month_name(found[-1])} {found[-1][:4]} to {rewind.month_name(found[0])} {found[0][:4]}"}
    measures = ("opened", "liked", "saved", "searched", "hours")
    most = {k: max([t[k] for t in (shown or trend)] + [1]) for k in measures}
    if not m:
        return {"empty": True, "covers": covers, "trend": trend, "shown": shown or trend, "most": most}
    changes = {}
    if rng.kind == "month":
        by_key = {t["key"]: t for t in trend}
        here, before = by_key.get(rng.key, {}), by_key.get(m["prev"])
        for measure in ("opened", "liked", "saved", "searched"):
            changes[measure] = (round(100 * (here.get(measure, 0) - before[measure]) / before[measure])
                                if before and before[measure] else None)
    return {"m": m, "trend": trend, "shown": shown or trend, "covers": covers, "changes": changes,
            "most": most, "month": rng.kind == "month"}


def instagram(conn: sqlite3.Connection, rng: Range, tz) -> dict:
    """What Faves has from Instagram: your saves, and -- once its download
    is read -- your likes, month by month."""
    lo, hi = (_utc(t) for t in rng.local(tz or timezone.utc))
    likes = conn.execute("SELECT count(*) FROM activity WHERE platform = 'instagram' AND kind = 'like'"
                         " AND at >= ? AND at < ?", (lo, hi)).fetchone()[0]
    years = [(r["y"], int(r["n"])) for r in conn.execute(
        "SELECT substr(saved_at, 1, 4) AS y, count(*) AS n FROM items WHERE resolve_status = 'ok'"
        " AND platform = 'instagram' GROUP BY y ORDER BY y").fetchall() if r["y"]]
    months = [(r["m"], int(r["n"])) for r in conn.execute(
        "SELECT substr(at, 1, 7) AS m, count(*) AS n FROM activity WHERE platform = 'instagram' AND kind = 'like'"
        " AND at >= ? AND at < ? GROUP BY m ORDER BY m", (lo, hi)).fetchall()]
    any_history = conn.execute("SELECT 1 FROM activity WHERE platform = 'instagram' LIMIT 1").fetchone()
    comment_likes = conn.execute("SELECT count(*) FROM activity WHERE platform = 'instagram'"
                                 " AND kind = 'comment_like' AND at >= ? AND at < ?", (lo, hi)).fetchone()[0]
    # Whose posts, and what about: from what the download said of each liked post.
    liked = ("FROM activity a JOIN videos v ON v.platform = 'instagram' AND v.external_id = a.ref"
             " WHERE a.platform = 'instagram' AND a.kind = 'like' AND a.at >= ? AND a.at < ?")
    accounts = [{"name": r["name"] or r["handle"], "handle": r["handle"], "count": int(r["n"]), "was": None}
                for r in conn.execute(
                    f"SELECT v.creator_handle AS handle, max(v.creator_name) AS name, count(*) AS n {liked}"
                    " AND v.creator_handle IS NOT NULL GROUP BY v.creator_handle ORDER BY n DESC, handle LIMIT 8",
                    (lo, hi)).fetchall()]
    firsts: Counter = Counter()
    for r in conn.execute(f"SELECT v.themes AS themes {liked}", (lo, hi)).fetchall():
        found = rewind._themes(r["themes"])
        firsts[found[0] if found else ""] += 1
    described = sum(firsts.values())
    topics = [{"name": t, "count": n, "share": round(100 * n / described)}
              for t, n in firsts.most_common() if t][:6]
    return {"years": years, "years_most": max([n for _, n in years] + [1]),
            "likes": likes, "months": months, "months_most": max([n for _, n in months] + [1]),
            "comment_likes": comment_likes, "accounts": accounts, "topics": topics, "described": described,
            "history": bool(any_history)}


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def coverage(conn: sqlite3.Connection, rng: Range, now: Optional[datetime] = None) -> dict:
    """What's in here: one line per source, on one timeline from your first
    save to today, each saying what it covers and whether it's gone stale."""
    now = now or datetime.now(timezone.utc)

    def span(sql: str) -> tuple[Optional[str], Optional[str]]:
        row = conn.execute(sql).fetchone()
        return (row[0], row[1]) if row and row[0] else (None, None)

    saves_from, saves_to = span("SELECT min(saved_at), max(saved_at) FROM items WHERE resolve_status = 'ok'")
    ig_from, ig_to = span("SELECT min(saved_at), max(saved_at) FROM items WHERE resolve_status = 'ok'"
                          " AND platform = 'instagram'")
    tt_from, tt_to = span("SELECT min(at), max(at) FROM activity WHERE platform = 'tiktok'")
    igh_from, igh_to = span("SELECT min(at), max(at) FROM activity WHERE platform = 'instagram'")
    if not saves_from:
        return {"lines": [], "ticks": []}
    start = int(saves_from[:4])
    end_year = now.year + 1
    years = max(end_year - start, 1)

    def pos(iso: str) -> float:
        d = datetime.fromisoformat(iso[:10])
        return 100 * (d.year - start + (d.timetuple().tm_yday - 1) / 366) / years

    def line(label, lo, hi, app, missing=""):
        if not lo:
            return {"label": label, "missing": missing, "app": app}
        left, right = pos(lo), pos(hi)
        stale = (now - datetime.fromisoformat(hi[:19]).replace(tzinfo=timezone.utc)) > STALE_AFTER if app != "saves" else False
        return {"label": label, "app": app, "left": round(left, 1), "width": round(max(right - left, 1.5), 1),
                "from": _month_label(lo), "to": _month_label(hi), "stale": stale,
                "age": _age(now, hi) if stale else ""}

    lines = [line("Your saves", saves_from, now.strftime("%Y-%m-%d"), "saves"),
             line("Instagram saves", ig_from, ig_to, "instagram"),
             line("TikTok history", tt_from, tt_to, "tiktok", missing="needs a TikTok export"),
             line("Instagram history", igh_from, igh_to, "instagram", missing="not in Faves yet")]
    lines[0]["to"] = "now"
    if not ig_from:
        lines.pop(1)
    lo, hi = rng.bounds()
    mark = None
    if lo:
        a, b = pos(lo + ("-01-01" if len(lo) == 4 else "-01")), pos(hi + ("-01-01" if len(hi) == 4 else "-01"))
        mark = {"left": round(a, 1), "width": round(max(b - a, 0.8), 1)}
    step = max(1, round(years / 4))
    return {"lines": lines, "mark": mark,
            "ticks": [(y, round(100 * (y - start) / years, 1)) for y in range(start, end_year, step)]}


def _month_label(iso: str) -> str:
    return f"{MONTH_NAMES[int(iso[5:7]) - 1][:3]} {iso[:4]}"


def _age(now: datetime, iso: str) -> str:
    months = (now.year - int(iso[:4])) * 12 + now.month - int(iso[5:7])
    return f"{months} months old" if months >= 2 else "a month old"


def findings(rng: Range, source: str, lib: dict, tt: dict, years: Optional[dict] = None) -> list[dict]:
    """A few things worth knowing, worked out from the numbers. Each needs
    enough data behind it to say, and says nothing otherwise."""
    out: list[dict] = []

    def say(text, link, icon, tone):
        out.append({"text": text, "href": link, "icon": icon, "tone": tone})

    series = lib["series"]
    # The app you saved from shifting between years.
    if source == "all" and years:
        ys = [y for y in years["years"] if y["count"] >= ENOUGH]
        best = None
        for a, b in zip(ys[1:], ys):                     # newest first: a is the year before b
            if int(b["year"]) - int(a["year"]) != 1:
                continue
            if rng.kind != "all" and b["year"] != rng.key:
                continue
            share_a = {x["platform"]: x["share"] for x in a["apps"]}
            share_b = {x["platform"]: x["share"] for x in b["apps"]}
            for app in ("instagram", "tiktok"):
                swing = share_b.get(app, 0) - share_a.get(app, 0)
                if abs(swing) >= 20 and (not best or abs(swing) > abs(best[0])):
                    best = (swing, app, a, share_a.get(app, 0), b, share_b.get(app, 0))
        if best:
            swing, app, a, was, b, now_ = best
            say(f"{platform_label(app)} was {round(was)}% of your {a['year']} saves, then {round(now_)}% in {b['year']}.",
                href(Range("year", b["year"]), "all"), "swap", "peach")
    # The busiest stretch.
    busiest = lib.get("busiest")
    if busiest and busiest["total"] >= 5 and len(series) > 1:
        if rng.kind == "all":
            say(f"Your busiest year: {busiest['label']}, with {busiest['total']:,} saves.", busiest["href"], "star", "lilac")
        elif rng.kind == "year":
            say(f"{MONTH_NAMES[int(busiest['key'][5:]) - 1]} was your busiest month of {rng.key}: {busiest['total']} saves.",
                busiest["href"], "star", "lilac")
        else:
            say(f"Your busiest day: {busiest['label']} {rng.label}, with {busiest['total']} saves.",
                busiest["href"], "star", "lilac")
    # Up or down on the stretch before.
    prev, change = lib.get("prev"), lib.get("change")
    if prev and change is not None and lib["total"] >= ENOUGH and prev["count"] >= ENOUGH:
        than = f"{prev['label']} by this point" if prev.get("partial") else prev["label"]
        if change >= 90:
            say(f"About {round(lib['total'] / prev['count'], 1):g}× as many saves as {than}: {lib['total']:,}, up from {prev['count']:,}.",
                lib["href"], "trend", "mint")
        elif change >= 30:
            say(f"{change}% more saves than {than}.", lib["href"], "trend", "mint")
        elif change <= -30:
            say(f"Quieter than {than}: {lib['total']:,} saves, down from {prev['count']:,}.", lib["href"], "trend", "sky")
    # Topics: a race, or a clear lead.
    t = lib["topics"]
    if len(t) >= 2 and lib["total"] >= ENOUGH:
        a, b = t[0], t[1]
        if a["count"] - b["count"] <= max(2, a["count"] // 20):
            say(f"{a['name']} and {b['name']} are neck and neck: {a['count']} and {b['count']} saves.", a["href"], "star", "butter")
        elif a["share"] >= 15:
            say(f"{a['name']} leads: {a['share']}% of your saves{'' if rng.kind == 'all' else ' in ' + rng.label}.",
                a["href"], "star", "butter")
    # When you watch.
    m = tt.get("m") if tt else None
    if m and m.get("busiest") and m["opened"] >= 50:
        h = m["busiest"]["hour"]
        part = "late at night" if h < 5 else "in the morning" if h < 12 else "in the afternoon" if h < 17 else "in the evening"
        say(f"You watch TikTok most on {m['busiest']['day']}s, {part}.", "#tiktok", "clock", "sky")
    # A range with saves but no TikTok history: say why.
    if tt and tt.get("empty") and source != "instagram":
        say(f"No TikTok history for {rng.label}: your export covers {tt['covers']['label']}.", "#tiktok", "clock", "sky")
    return out[:4]


def knows(conn: sqlite3.Connection) -> dict:
    """What each app's own file says about you."""
    return {"tiktok": known.page(conn), "instagram": known.page(conn, "instagram"),
            "follows": follows.summary(conn, limit=0)}


def range_options(conn: sqlite3.Connection, rng: Range, source: str, tz, now: Optional[datetime] = None) -> dict:
    """The years worth offering, and -- with a year chosen -- its months."""
    now = now or datetime.now(timezone.utc)
    years = sorted({r[0] for r in conn.execute(
        "SELECT DISTINCT substr(saved_at, 1, 4) FROM items WHERE resolve_status = 'ok'").fetchall() if r[0]}
        | {k[:4] for k in rewind.months(conn, tz)}, reverse=True)
    counts = Counter({r["y"]: int(r["n"]) for r in conn.execute(
        "SELECT substr(saved_at, 1, 4) AS y, count(*) AS n FROM items WHERE resolve_status = 'ok' GROUP BY y").fetchall()})
    # Thin early years stay reachable from the chart, not the row of pills.
    shown = [y for y in years if counts[y] >= 5 or y >= str(now.year - 1)]
    options = [{"label": "All time", "href": href(Range("all"), source), "on": rng.kind == "all"}] + [
        {"label": y, "href": href(Range("year", y), source), "on": rng.year == int(y)} for y in shown]
    months = []
    if rng.year:
        y = rng.year
        have = {r[0] for r in conn.execute(
            "SELECT DISTINCT substr(saved_at, 1, 7) FROM items WHERE resolve_status = 'ok' AND substr(saved_at, 1, 4) = ?",
            (str(y),)).fetchall()} | set(rewind.months(conn, tz))
        for m in range(1, (now.month if y == now.year else 12) + 1):
            k = f"{y}-{m:02d}"
            months.append({"label": MONTH_NAMES[m - 1][:3], "href": href(Range("month", k), source),
                           "on": rng.key == k, "empty": k not in have})
    return {"years": options, "months": months,
            "sources": [{"key": k, "label": v, "href": href(rng, k), "on": k == source} for k, v in SOURCES.items()]}
