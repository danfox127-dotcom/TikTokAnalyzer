"""The web app: one capture endpoint and a handful of pages to browse.

Capture is a single ``POST /save`` that takes a URL and an optional note. That
is the whole contract an iOS Shortcut or an Android share target needs, which
is what keeps the friction near zero -- there is no app to open, no field to
fill in, and no folder to choose.

Everything is server-rendered. There is no build step, no bundler and no
JavaScript framework, because the entire point is that this keeps working in
three years when you have forgotten it exists.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import socket
import threading
import time
import io
import zipfile
from collections import Counter
from contextlib import asynccontextmanager
import os
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.exception_handlers import http_exception_handler
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import (backfill, blurb, cloud, db, explore, google_sync, lengths, looks, museum,
               tagging, thumbnails, transcript, watch)
from . import avatars, backup, counts, dashboard, inbox, known, labels, platforms, profiles, rescue, rewind
from . import follows, sessions, shortcuts
from . import themes as theme_vocabulary
from .resolve import URL_RE, Resolved, browsable_url, canonical_form, detect_platform, extract_url, platform_label, resolve

logger = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent

@asynccontextmanager
async def lifespan(_: FastAPI):
    if cloud.active():
        # In the cloud there's no folder to watch and nothing to keep running
        # between requests: Faves on the Mac does that (see cloud.py).
        yield
        return
    # Say which library file this server is reading. Without it, a second
    # library file -- one an import quietly created somewhere else -- is
    # invisible: the page loads fine, it just never shows what was imported.
    # uvicorn's own logger, because it is the one uvicorn prints.
    conn, where = db.connect_announced()
    conn.close()
    logging.getLogger("uvicorn.error").info(where)
    task = asyncio.create_task(_keep_in_sync())
    try:
        yield
    finally:
        task.cancel()


#: How often the watched folder is looked at, and YouTube is synced.
SCAN_EVERY = 60
YOUTUBE_EVERY = 24 * 3600
#: How often the Mac checks the shortcuts it signed for the cloud copy.
SHORTCUTS_EVERY = 3600


#: One look in the watched folder at a time: "Look now" pressed during the
#: minute's look would otherwise import the same export twice.
_SCANNING = threading.Lock()


def _scan_now() -> list:
    folders = watch.folders_from_env()
    watch.STATUS.folders = [str(f) for f in folders]
    if not folders:
        return []
    with _SCANNING:
        conn = db.connect()
        try:
            found = watch.scan(conn, folders)
        finally:
            conn.close()
    watch.STATUS.last_scan = db.now_iso()
    watch.STATUS.found = (found + watch.STATUS.found)[:8]
    return found


def _shared_waiting() -> bool:
    """Is a save shared from the phone still waiting for its title and picture?

    The cloud copy keeps what you share even when the platform won't talk to
    it; the Mac, with its own address, looks those up again.
    """
    conn = db.connect()
    try:
        return conn.execute(
            f"SELECT 1 FROM items WHERE source = 'share' AND {db.MISSING}"
            " AND resolve_attempts < ? LIMIT 1", (backfill.MAX_ATTEMPTS,)).fetchone() is not None
    finally:
        conn.close()


def _prepare_for_the_cloud() -> int:
    """Sign the ready-made shortcuts for the cloud copy and leave them there.

    Only a Mac can sign a shortcut, but a new or restored phone may be set up
    nowhere near it. Re-signed only when the address, the password or the
    shortcuts themselves changed. Returns how many it signed.
    """
    password = os.environ.get("FAVORITES_TOKEN")
    if not (db.on_postgres() and password and shortcuts.can_sign()):
        return 0
    address, made = cloud.address(), 0
    conn = db.connect()
    try:
        for slug, name in SHORTCUT_SLUGS.items():
            fp = shortcuts.fingerprint(name, address, password)
            have = shortcuts.stored(conn, slug)
            if have and have[1] == fp:
                continue
            shortcuts.store(conn, slug, shortcuts.signed(name, address, password), fp, db.now_iso())
            made += 1
    finally:
        conn.close()
    return made


#: When Faves on the Mac last checked in with the cloud copy.
MAC_SEEN = "mac_seen"


def _mark_the_mac_seen() -> None:
    """Leave the time in the cloud copy, so its Connections page can say when
    the Mac last checked in. A library on the Mac itself needs no such note."""
    if not db.on_postgres():
        return
    conn = db.connect()
    try:
        now = db.now_iso()
        db.set_meta(conn, MAC_SEEN, now)
        # Whether the Mac can see the phone's inbox, so a failed save only
        # promises the inbox when something is really reading it.
        db.set_meta(conn, INBOX_READ, now if inbox.STATUS.found else None)
    finally:
        conn.close()


#: When Faves on the Mac last found the phone's inbox file (unset: it can't).
INBOX_READ = "inbox_read"


def _inbox_is_read(conn: sqlite3.Connection, now: Optional[datetime] = None) -> bool:
    """Is something reading the phone's inbox file: this Mac, or -- for the
    cloud copy -- Faves on the Mac within the last day?"""
    if not db.on_postgres():
        return bool(inbox.STATUS.found)
    seen = db.get_meta(conn, INBOX_READ)
    if not seen:
        return False
    try:
        when = datetime.fromisoformat(seen.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - when < timedelta(days=1)


def _save_failed_words() -> str:
    """What a phone hears when a save fails on Faves' side: the inbox only
    if something is reading it, else what to do instead."""
    try:
        conn = db.connect()
        try:
            read = _inbox_is_read(conn)
        finally:
            conn.close()
    except Exception:  # the library itself may be what failed
        read = False
    if read:
        return "Faves couldn't save it just now. It's in your inbox, and Faves will add it from there."
    return ("Faves couldn't save it just now. Try sharing it again in a minute, "
            "or paste the link on Faves' Keep page.")


async def _look_up_likes() -> int:
    """A few liked TikToks looked up for Rewind's creators and topics."""
    conn = db.connect()
    try:
        return await rewind.look_up_likes(conn)
    finally:
        conn.close()


async def _finish_recent() -> None:
    """The newest saves' lengths and words, wherever they were saved from:
    the phone's shortcut never opens a page that could ask for them."""
    if not finishing_on():
        return
    conn = db.connect()
    try:
        await finish_recent(conn)
    finally:
        conn.close()


async def _read_labels() -> None:
    """A few older saves' TikTok and YouTube labels, read in the background
    until the library has caught up (see favorites.labels)."""
    if not finishing_on():
        return
    conn = db.connect()
    try:
        await labels.run(conn)
    finally:
        conn.close()


async def _read_pictures() -> None:
    """A few creators' pictures, read in the background until every
    creator you've saved a TikTok from has one (see favorites.avatars)."""
    if not finishing_on():
        return
    conn = db.connect()
    try:
        await avatars.run(conn)
    finally:
        conn.close()


async def _fill_in(limit: int = 50) -> None:
    """Titles and pictures for what just arrived: a first batch, straight away."""
    conn = db.connect()
    try:
        await backfill.run(conn, limit, quiet=True)
    finally:
        conn.close()


async def _sync_youtube() -> Optional[dict]:
    if not google_sync.configured():
        return None  # not set up: no need to open the library to find that out
    conn = db.connect()
    try:
        if not google_sync.connected(conn):
            return None
        return await google_sync.sync(conn)
    finally:
        conn.close()


async def _read_inbox() -> int:
    """Save the links the phone's inbox holds that never reached Faves."""
    log = logging.getLogger("uvicorn.error")
    text = await run_in_threadpool(inbox.read)
    inbox.STATUS.last_read = db.now_iso()
    if not text:
        return 0
    conn = db.connect()
    rescued = 0
    try:
        for line in inbox.pending(conn, text):
            if not inbox.already_saved(conn, line.link):
                try:
                    await capture(line.link, line.note, conn, saved_at=line.saved_at)
                except HTTPException as exc:  # not a link anything can be made of
                    log.warning("inbox: couldn't save %s (%s)", line.link, exc.detail)
                else:
                    rescued += 1
                    inbox.STATUS.recent = ([line.link] + inbox.STATUS.recent)[:8]
            inbox.mark(conn, line)
    finally:
        conn.close()
    if rescued:
        inbox.STATUS.rescued += rescued
        log.info("inbox: saved %s link(s) shared while Faves was away", rescued)
    return rescued


async def _keep_in_sync() -> None:
    """The museum's one background job: watch the folder, sync YouTube daily.

    Both are off until switched on (FAVORITES_WATCH; Google connected), so a
    plain run -- and every test -- does nothing here but sleep.
    """
    log = logging.getLogger("uvicorn.error")
    last_youtube = last_shortcuts = 0.0
    first_pass = True
    while True:
        try:
            found = await run_in_threadpool(_scan_now)
            added = sum(f.added for f in found)
            await _read_inbox()
            if time.monotonic() - last_youtube > YOUTUBE_EVERY or not last_youtube:
                result = await _sync_youtube()
                last_youtube = time.monotonic()
                added += (result or {}).get("added", 0)
            if added:
                log.info("%s new saves arrived; filling in the first 50", added)
                await _fill_in()
            elif not first_pass and db.on_postgres() and await run_in_threadpool(_shared_waiting):
                # From the second minute on: a start opens the library for
                # nothing it hasn't been asked to do.
                await _fill_in(limit=10)
            if not first_pass and (not last_shortcuts or time.monotonic() - last_shortcuts > SHORTCUTS_EVERY):
                last_shortcuts = time.monotonic()
                try:
                    if await run_in_threadpool(_prepare_for_the_cloud):
                        log.info("signed the phone shortcuts for the cloud copy")
                except shortcuts.CannotSign as exc:
                    log.warning("couldn't sign the phone shortcuts for the cloud copy: %s", exc)
            if not first_pass:
                await run_in_threadpool(_mark_the_mac_seen)
                if backup.due():
                    made = await run_in_threadpool(backup.make, None, lambda _: None)
                    log.info("backed up the library to %s", made)
                await _finish_recent()
                await _read_labels()
                await _read_pictures()
                await _look_up_likes()
        except asyncio.CancelledError:
            raise
        except Exception:  # never let one bad export stop the watching
            log.exception("keeping in sync failed; trying again in a minute")
        first_pass = False
        await asyncio.sleep(SCAN_EVERY)


app = FastAPI(title="Faves", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.globals["platform_label"] = platform_label
# canonical_url identifies an item; it is not necessarily a link that opens.
templates.env.globals["browsable_url"] = browsable_url
templates.env.globals["embed"] = platforms.embed


def clock(seconds) -> str:
    """A video's length the way video sites print it: 0:26, 4:05, 1:28:55."""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


templates.env.filters["clock"] = clock
templates.env.globals["hook_badge"] = museum.hook_badge
templates.env.globals["look"] = looks.look
templates.env.globals["season_look"] = looks.SEASON_LOOK
templates.env.globals["tones"] = looks.TONES
templates.env.globals["shape"] = looks.shape


def initials(name) -> str:
    """Two letters for a picture that failed to load: "Marisol Cooks" -> "MC".
    Emoji and other marks in a name are passed over: "🐾Husky Pups" -> "HP"."""
    words = str(name or "").lstrip("@").replace(".", " ").replace("_", " ").split()
    firsts = [next((c for c in w if c.isalnum()), "") for w in words]
    return "".join(f for f in firsts if f)[:2].upper() or "?"


templates.env.filters["initials"] = initials
templates.env.globals["headline"] = blurb.headline
templates.env.globals["blurb"] = blurb.blurb
templates.env.globals["detail"] = blurb.detail
templates.env.globals["clean_caption"] = blurb.clean_caption
templates.env.filters["upto"] = blurb.trim
templates.env.globals["theme_names"] = list(theme_vocabulary.THEMES)
templates.env.globals["in_the_cloud"] = cloud.active
templates.env.globals["month_name"] = rewind.month_name
templates.env.filters["month_year"] = known.when
templates.env.filters["day"] = known.day


#: Where a phone or a browser extension sends what it saves.
SAVE_PATHS = ("/save", "/collections.json", "/share-target")


def log_save(request: Request, message: str) -> None:
    """One line in the cloud's log about a share: what happened to it, so a
    share that never arrives can be traced. Never the password, never the link
    itself -- its website at most."""
    if cloud.active(request):
        print(f"faves: {message}", flush=True)


def _from_this_mac(request: Request) -> bool:
    """A request made on the machine Faves runs on (not through a proxy)."""
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1") and "x-forwarded-for" not in request.headers


def needs_password(request: Request) -> bool:
    """Whether this request must carry the Faves password to see anything.

    Always in the cloud. On the Mac, whenever a password is set: Faves then
    listens on the wi-fi so a phone can save to it, and with the library in
    the cloud that is the whole library, open to anyone on the same network.
    Only the Mac itself goes straight in.
    """
    if cloud.active(request):
        return True
    return bool(os.environ.get("FAVORITES_TOKEN")) and not _from_this_mac(request)


@app.middleware("http")
async def sign_in_first(request: Request, call_next):
    """Nothing shows until this browser has the Faves password: in the cloud,
    and on the Mac for anything but the Mac itself.

    Fails closed: in the cloud, with a setting missing, every page says which
    one, rather than opening up.
    """
    if not needs_password(request) or cloud.is_open(request.url.path):
        return await call_next(request)
    if cloud.active(request) and cloud.missing():
        return templates.TemplateResponse(request, "signin.html", {
            "missing": [(name, cloud.NEEDS[name]) for name in cloud.missing()], "chrome": "bare",
        }, status_code=503)
    if await run_in_threadpool(unlocked, request):
        return await call_next(request)
    if request.url.path in SAVE_PATHS:
        how = _how_supplied(request)
        log_save(request, f"{request.url.path[1:]} refused: "
                          + ("no password" if how == "nothing" else f"wrong password (sent as {how})"))
    if "text/html" in request.headers.get("accept", ""):
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/signin?" + urlencode({"next": here}), status_code=303)
    if request.url.path == "/save":
        return JSONResponse({"detail": "Sign in to Faves first.", "said": SAVE_REFUSED[401]},
                            status_code=401)
    return JSONResponse({"detail": "Sign in to Faves first."}, status_code=401)


def get_db(request: Request):
    """One connection per request.

    SQLite connections are not safe to share across threads, and FastAPI runs
    sync endpoints in a threadpool. Opening per request sidesteps the problem
    entirely; against a local file it costs microseconds.
    """
    conn = db.connect()
    try:
        counts.page_opened(conn, request)
        yield conn
    finally:
        conn.close()


def require_token(request: Request) -> None:
    """Optional shared-secret gate.

    Unset by default, which is right for something running on your own laptop.
    Set ``FAVORITES_TOKEN`` before putting this on a public address, or the
    save endpoint is an open write to your library.
    """
    if not unlocked(request):
        raise HTTPException(status_code=401, detail="bad or missing token")


#: Set on a browser once you type the password, so that browser -- and
#: Android's share sheet -- needs no header. It holds a sign-in, never the
#: password itself (see favorites.sessions).
KEY_COOKIE = "favorites_key"


def unlocked(request: Request) -> bool:
    """True when this request may save: no password set, or it carries it --
    as a Bearer header (the shortcuts, the extension), or a browser's sign-in."""
    expected = os.environ.get("FAVORITES_TOKEN")
    if not expected:
        return True
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return secrets.compare_digest(header[7:], expected)
    return sessions.valid(request.cookies.get(KEY_COOKIE) or "", expected)


def _how_supplied(request: Request) -> str:
    """How a request carried its password, for the log -- not what it was."""
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return "an Authorization header"
    if header:
        return "an Authorization header without 'Bearer '"
    if request.query_params.get("token"):
        return "?token=, which Faves no longer accepts"
    if request.cookies.get(KEY_COOKIE):
        return "a signed-in browser"
    return "nothing"


#: How long a save waits for the quick lookup (the video's name, who made it,
#: where its picture is) before keeping the bare link and finishing it later.
QUICK = 6.0
#: ...and for the picture itself, fetched while its link is fresh.
PICTURE = 4.0


def _bare(shared: str) -> Resolved:
    """The link alone, for a lookup too slow to wait for."""
    url = extract_url(shared) or (shared or "").strip()
    platform = detect_platform(url)
    canonical, external_id = canonical_form(url, platform) if url else ("", None)
    return Resolved(canonical_url=canonical, shared_url=url, platform=platform,
                    external_id=external_id, resolve_status="pending",
                    resolve_error="slow to answer: finished after the save")


def _seconds(since: float) -> float:
    return round(time.monotonic() - since, 2)


async def capture(
    shared: str, note: Optional[str], conn: sqlite3.Connection,
    collection: Optional[str] = None, saved_at: Optional[str] = None,
) -> dict:
    """Resolve a shared link and shelve it. Never raises on a bad link.

    Only the quick part happens here, within a few seconds: the name, who
    made it and its picture. Its length and a YouTube video's words come
    afterwards (see ``finish``), so a phone isn't kept waiting for them.

    ``collection`` files it under a category in the same motion -- YouTube's
    "save to playlist" and TikTok's "add to collection", without a second step.
    Leaving it out is "just save".
    """
    took: dict[str, float] = {}
    async with httpx.AsyncClient() as client:
        started = time.monotonic()
        try:
            item = await asyncio.wait_for(resolve(shared, client), QUICK)
        except asyncio.TimeoutError:
            item = _bare(shared)
        took["lookup"] = _seconds(started)
        # Fetched now, while the link is fresh -- a TikTok thumbnail link is
        # dead within a day or two, and the picture with it.
        image = None
        if item.thumbnail_url:
            started = time.monotonic()
            try:
                image = await asyncio.wait_for(thumbnails.fetch(item.thumbnail_url, client), PICTURE)
            except asyncio.TimeoutError:
                image = None
            took["picture"] = _seconds(started)

    if not item.canonical_url:
        raise HTTPException(status_code=400, detail=item.resolve_error or "no URL found")

    started = time.monotonic()
    before = await run_in_threadpool(
        lambda: conn.execute("SELECT * FROM items WHERE canonical_url = ?", (item.canonical_url,)).fetchone())
    if before is not None and item.resolve_status != "ok" and before["resolve_status"] == "ok":
        # Kept before, and this lookup came back empty-handed: what the earlier
        # one learned stays. Only a new note or category is news.
        payload = {k: before[k] for k in db.WRITABLE if k in before.keys()}
        item = dataclasses.replace(item, title=before["title"], description=before["description"],
                                   platform=before["platform"], resolve_status="ok", thumbnail_url=None)
    else:
        payload = dataclasses.asdict(item)
        payload["resolved_at"] = db.now_iso()
    # Words already found stay found: this save doesn't look for them.
    text = before["transcript"] if before is not None else None
    payload["note"] = (note or "").strip() or None
    payload["transcript"] = text
    if saved_at:
        # When it was really shared (the phone's inbox), not when it arrived.
        payload["saved_at"] = saved_at
    payload["tags"], payload["terms"] = tagging.enrich(
        title=item.title, description=item.description,
        note=payload["note"] or (before["note"] if before is not None else None), transcript=text,
    )

    item_id, created = await run_in_threadpool(db.upsert_item, conn, payload)
    if image:
        await run_in_threadpool(thumbnails.store, conn, item_id, image, item.thumbnail_url)
    filed = None
    if isinstance(collection, str) and collection.strip():
        filed = await run_in_threadpool(db.file_under, conn, item_id, collection, db.now_iso())
    took["keep"] = _seconds(started)
    return {
        "id": item_id,
        "created": created,
        "title": item.title,
        "platform": item.platform,
        "canonical_url": item.canonical_url,
        "resolve_status": item.resolve_status,
        "has_transcript": bool(text),
        "collection": filed,
        "took": took,
    }


# ---- finishing a save after it was kept --------------------------------------

#: Saves this recent are finished off after the fact. Older ones belong to
#: the big lookups, so nothing is asked of TikTok again and again.
FRESH = timedelta(days=2)
#: Tries per save while Faves runs: a video whose page never says how long it
#: is isn't asked about every minute.
TRIES = 2
_tried: Counter = Counter()


def finishing_on() -> bool:
    """Off only in tests that don't ask for it (FAVES_FINISH_LATER=0): they
    have no internet to finish with."""
    return os.environ.get("FAVES_FINISH_LATER", "1") != "0"


def _fresh(saved_at) -> bool:
    try:
        when = datetime.fromisoformat(str(saved_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when < FRESH


def lacks(conn: sqlite3.Connection, row) -> list[str]:
    """What a recent save is still waiting for, in the order it's fetched:
    "details", "picture", "length", "words". Empty for anything older than
    ``FRESH``, or already tried ``TRIES`` times."""
    if row is None or not _fresh(row["saved_at"]) or _tried[row["id"]] >= TRIES:
        return []
    if row["resolve_status"] == "pending":
        return ["details"]
    if row["resolve_status"] != "ok":
        return []
    wanted = []
    if row["thumbnail_url"] and thumbnails.get(conn, row["id"]) is None:
        wanted.append("picture")
    if row["duration"] is None and row["platform"] in lengths.readable_platforms():
        wanted.append("length")
    if not row["transcript"] and row["platform"] in transcript.SUPPORTED and row["external_id"]:
        wanted.append("words")
    return wanted


async def finish(conn: sqlite3.Connection, item_id: int) -> dict:
    """Fill in what a save still lacks. Returns {"id", "filled": [...]}:
    the id can change, when a short link turns out to be a video already kept."""
    row = db.get_item(conn, item_id)
    wanted = lacks(conn, row)
    filled: list[str] = []
    if not wanted:
        return {"id": item_id, "filled": filled}
    _tried[item_id] += 1
    item = dict(row)
    async with httpx.AsyncClient() as client:
        if "details" in wanted:
            resolved = await resolve(item["shared_url"] or item["canonical_url"], client)
            image = None
            if resolved.resolve_status == "ok" and resolved.thumbnail_url:
                image = await thumbnails.fetch(resolved.thumbnail_url, client)
            if not await run_in_threadpool(backfill._write_back, conn, item, resolved, False, image):
                return {"id": item_id, "filled": filled}
            filled.append("details")
            moved = conn.execute("SELECT id FROM items WHERE canonical_url = ?",
                                 (resolved.canonical_url,)).fetchone()
            item_id = int(moved["id"]) if moved is not None else item_id
            row = db.get_item(conn, item_id)
            if row is None:
                return {"id": item_id, "filled": filled}
            item = dict(row)
            wanted = [w for w in ("length", "words") if w in lacks(conn, row)]
        if "picture" in wanted:
            image = await thumbnails.fetch(item["thumbnail_url"], client)
            if image:
                await run_in_threadpool(thumbnails.store, conn, item_id, image, item["thumbnail_url"])
                filled.append("picture")
        if "length" in wanted:
            # One visit: its length, and the platform's own labels for it.
            seconds, found, _ = await lengths.page_facts(item, client)
            if seconds:
                conn.execute("UPDATE items SET duration = ? WHERE id = ?", (seconds, item_id))
                conn.commit()
                filled.append("length")
            if found is not None and item.get("labels") is None:
                await run_in_threadpool(labels.store, conn, item_id, found)
                filled.append("labels")
    if "words" in wanted:
        text = await run_in_threadpool(transcript.fetch, item["platform"], item["external_id"])
        if text:
            tags, terms = tagging.enrich(title=item["title"], description=item["description"],
                                         note=item["note"], transcript=text)
            conn.execute("UPDATE items SET transcript = ?, tags = ?, terms = ? WHERE id = ?",
                         (text, json.dumps(tags, ensure_ascii=False),
                          json.dumps(terms, ensure_ascii=False), item_id))
            db.index_item(conn, item_id)
            conn.commit()
            filled.append("words")
    return {"id": item_id, "filled": filled}


def unfinished(conn: sqlite3.Connection, limit: int = 5) -> list[int]:
    """The newest saves still waiting for something, newest first."""
    since = (datetime.now(timezone.utc) - FRESH).isoformat()
    rows = conn.execute("SELECT * FROM items WHERE saved_at >= ? ORDER BY saved_at DESC, id DESC LIMIT 40",
                        (since,)).fetchall()
    return [r["id"] for r in rows if lacks(conn, r)][:limit]


async def finish_recent(conn: sqlite3.Connection, limit: int = 5) -> list[dict]:
    """Finish the newest unfinished saves, one at a time."""
    done = []
    for item_id in await run_in_threadpool(unfinished, conn, limit):
        result = await finish(conn, item_id)
        if result["filled"]:
            done.append(result)
    return done


async def finish_later(item_id: int) -> None:
    """After the phone has heard back: what the save left for later. Its own
    connection -- the save's is closed by now."""
    if not finishing_on():
        return
    conn = db.connect()
    try:
        await finish(conn, item_id)
    except Exception:  # a save is kept either way; this was only the extras
        logging.getLogger("uvicorn.error").exception("couldn't finish save #%s", item_id)
    finally:
        conn.close()


def _took(result: dict) -> str:
    took = result.get("took") or {}
    if not took:
        return ""
    return f" in {sum(took.values()):.1f}s (" + ", ".join(f"{k} {v:.1f}s" for k, v in took.items()) + ")"


@app.post("/save")
async def save(
    request: Request,
    background: BackgroundTasks,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_token),
):
    """Capture a link.

    Accepts JSON or a form post, and takes the URL under any of ``url``,
    ``text`` or ``title`` -- share sheets are inconsistent about which field
    carries the link, and several send it inside a sentence.
    """
    data: dict = {}
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            data = await request.json()
        except Exception:
            data = {}
    if not data:
        form = await request.form()
        data = {k: v for k, v in form.items()}
    if not data:
        data = dict(request.query_params)
    # Shortcuts keeps whatever capitals you typed: "URL", "Note" and "url",
    # "note" mean the same thing here.
    data = {str(k).strip().lower(): v for k, v in data.items()}

    shared = ""
    for key in ("url", "text", "link", "title", "shared"):
        value = (data.get(key) or "").strip() if isinstance(data.get(key), str) else ""
        if value and extract_url(value):
            shared = value
            break
    if not shared:
        log_save(request, "save refused: no link in the request (fields: "
                          + (", ".join(sorted(data)) or "none") + ")")
        raise HTTPException(status_code=400, detail=(
            "Nothing to keep: no link came with this. Share a link to the shortcut "
            "(pressing ▶︎ in the Shortcuts editor sends nothing)."))

    if str(request.query_params.get("auto") or data.get("auto") or "").lower() in ("1", "true", "yes"):
        kept = await run_in_threadpool(_auto_save_check, conn, extract_url(shared))
        if kept is not None:
            log_save(request, f"auto-save: {kept['why']}")
            if kept.get("already"):
                kept["said"] = said(conn, kept["id"], False)
            return JSONResponse(kept, status_code=200)

    log_save(request, f"save received ({urlparse(extract_url(shared)).hostname or 'a link'})")
    try:
        result = await capture(shared, data.get("note"), conn, data.get("collection"))
    except HTTPException as exc:
        log_save(request, f"save failed: {exc.detail}")
        raise
    looked_up = result.get("resolve_status") or "?"
    if looked_up != "ok" and cloud.active(request):
        row = db.get_item(conn, result["id"])
        looked_up += f": {(row['resolve_error'] or '')[:120]}" if row is not None else ""
    log_save(request, f"saved #{result['id']} {result.get('platform') or ''} {looked_up}"
                      f" ({'new' if result['created'] else 'already saved'}){_took(result)}")
    result["said"] = said(conn, result["id"], result["created"])
    _finish_after(request, background, result["id"])
    return JSONResponse(result, status_code=201 if result["created"] else 200)


def _finish_after(request: Request, background: BackgroundTasks, item_id: int) -> None:
    """On the Mac, the rest of a save is fetched straight after it answers.
    The cloud stops working once it has answered, so there a save is finished
    when you next open it or Today, or by the Mac within a minute."""
    if not cloud.active(request):
        background.add_task(finish_later, item_id)


def said(conn: sqlite3.Connection, item_id: int, created: bool) -> str:
    """What a save says back, in words a phone notification can show: what
    was kept, or that it was already here -- since when, and your note."""
    row = db.get_item(conn, item_id)
    if row is None:
        return "Saved ✓"
    name = blurb.headline(dict(row)) or ""
    name = name if len(name) <= 70 else name[:69].rstrip() + "…"
    if created:
        return f"Saved ✓ {name}".strip()
    words = f"Already in Faves since {known.day(row['saved_at'])}"
    if row["note"]:
        words += f". Your note: “{blurb.trim(row['note'], 80)}”"
    return words


#: What a phone hears when /save turns a link away, by status.
SAVE_REFUSED = {
    401: "Faves didn't accept the password. Set this phone up again from Faves.",
}


@app.exception_handler(StarletteHTTPException)
async def _save_refused(request: Request, exc: StarletteHTTPException):
    """A refused save still answers with ``said``, so the phone's notification
    tells the truth instead of a cheerful "Saved"."""
    if request.url.path != "/save":
        return await http_exception_handler(request, exc)
    words = SAVE_REFUSED.get(exc.status_code) if exc.status_code != 400 else str(exc.detail)
    if not words:
        words = await run_in_threadpool(_save_failed_words)
    return JSONResponse({"detail": exc.detail, "said": words},
                        status_code=exc.status_code, headers=getattr(exc, "headers", None))


#: What the automatic shortcut may keep: it sends every link on the clipboard.
AUTO_SAVE_PLATFORMS = ("tiktok", "instagram", "youtube")


def _auto_save_check(conn: sqlite3.Connection, url: str) -> Optional[dict]:
    """Why a link from the automatic shortcut needs no saving, or None to save it.

    The shortcut runs every time you leave TikTok, Instagram or YouTube, with
    whatever is on the clipboard: mostly a link already kept, sometimes not a
    video at all. Neither is looked up -- that would be a page view on the
    platform for nothing -- and a non-video link is not even named in the log.
    """
    platform = detect_platform(url)
    if platform not in AUTO_SAVE_PLATFORMS:
        return {"created": False, "skipped": True, "why": "skipped a link that isn't a video"}
    canonical, _ = canonical_form(url, platform)
    row = conn.execute("SELECT id FROM items WHERE shared_url = ? OR canonical_url = ? LIMIT 1",
                       (url, canonical)).fetchone()
    if row is not None:
        return {"id": row["id"], "created": False, "already": True,
                "why": f"#{row['id']} already kept"}
    return None


@app.get("/collections.json")
def collections_json(
    conn: sqlite3.Connection = Depends(get_db), _: None = Depends(require_token),
):
    """Your categories, largest first, as plain names.

    Plain names because this feeds an iOS Shortcut's "Choose from List", which
    shows a list of strings as-is and a list of objects as nothing useful.
    """
    return [name for name, _ in db.collection_counts(conn)]


@app.get("/share-target")
async def share_target(
    request: Request,
    background: BackgroundTasks,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_token),
    url: str = Query(""),
    text: str = Query(""),
    title: str = Query(""),
):
    """Android's Web Share Target lands here, then bounces to the saved item.

    It has to be a GET that redirects: the browser opens this as a navigation,
    so returning JSON would leave the person staring at raw text.
    """
    shared = next((v for v in (url, text, title) if v and extract_url(v)), "")
    if not shared:
        return RedirectResponse("/?error=no-url", status_code=303)
    try:
        result = await capture(shared, None, conn)
    except HTTPException:
        return RedirectResponse("/?error=save-failed", status_code=303)
    _finish_after(request, background, result["id"])
    return RedirectResponse(f"/item/{result['id']}?saved={1 if result['created'] else 2}", status_code=303)


@app.get("/", response_class=HTMLResponse)
def home(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Today: search, the two big doors, what's new and one pick for the day.
    Everything else the front page used to hold lives in Browse."""
    now = datetime.now(timezone.utc)
    return templates.TemplateResponse(request, "museum.html", {
        # "Recently saved", then one shelf drawn by the date: the same all day,
        # a different one tomorrow.
        "shelves": museum.shelves(conn, now=now, max_shelves=2),
        "on_this_day": museum.on_this_day(conn, now=now),
        "season": museum.season_room(conn, now=now),
        "year_now": now.strftime("%Y"),
        "total": db.count(conn),
        # A freshly backfilled library is mostly dated URLs. Without saying so,
        # an empty-looking front page over a four-figure item count reads as a
        # bug rather than as work still in progress.
        "pending": museum.pending_count(conn),
        "finishing": finishing_on() and bool(unfinished(conn, limit=1)),
        "reminders": watch.reminders(conn),
        "rewind": rewind.latest(conn, rewind.zone(db.get_meta(conn, rewind.TZ_KEY))),
    })


def _browse_counts(conn: sqlite3.Connection, topics: Optional[int] = None) -> dict:
    """The line under Browse's heading: saves, topics, creators."""
    return {"total": db.count(conn),
            "topic_total": topics if topics is not None else len(museum.topic_counts(conn)),
            "creator_total": museum.creator_count(conn), "q": ""}


@app.get("/browse", response_class=HTMLResponse)
def browse_page(request: Request, sort: str = Query("", max_length=8),
                conn: sqlite3.Connection = Depends(get_db)):
    """Every topic on one screen, each with its icon, its colour and how many
    saves it holds -- and the saves with none yet, one tap from a topic."""
    topics = museum.topic_counts(conn)
    if sort == "az":
        topics.sort(key=lambda t: t["theme"].lower())
    return templates.TemplateResponse(request, "browse.html", {
        "tab": "topics", "topics": topics, "sort": "az" if sort == "az" else "",
        "no_topic": conn.execute(f"SELECT count(*) FROM items WHERE {museum.NO_TOPIC}").fetchone()[0],
        "year_now": datetime.now(timezone.utc).strftime("%Y"),
        **_browse_counts(conn, len(topics)),
    })


#: Regulars shown before "Show all".
REGULARS_SHOWN = 24


@app.get("/browse/creators", response_class=HTMLResponse)
def browse_creators(request: Request, sort: str = Query("", max_length=8),
                    who: str = Query("", max_length=80), q: str = Query("", max_length=80),
                    letter: str = Query("", max_length=1),
                    all: int = Query(0), conn: sqlite3.Connection = Depends(get_db)):
    """Everyone you've saved from: the ones you return to as faces, the rest
    from A to Z, a letter at a time. ``who`` finds anyone by name or handle
    (``q`` is the old name for it: Browse's own search box is ``q`` now)."""
    everyone = museum.creator_index(conn)
    who = who or q
    words = who.strip().lower()
    if words:
        everyone = [c for c in everyone if words in (c["name"] or "").lower()
                    or words.lstrip("@") in (c["handle"] or c["key"]).lower()]
    regulars = [c for c in everyone if c["count"] >= 2]
    if sort == "az":
        regulars.sort(key=lambda c: c["sort_key"])
    else:
        regulars.sort(key=lambda c: (c["count"], c["latest"]), reverse=True)   # most, then latest
    others = sorted((c for c in everyone if c["count"] == 1), key=lambda c: c["sort_key"])
    letters = sorted({c["letter"] for c in others}, key=lambda x: (x == "#", x))
    letter = letter.lower() if letter.lower() in letters else (letters[0] if letters else "")
    return templates.TemplateResponse(request, "browse_creators.html", {
        "tab": "creators", "sort": "az" if sort == "az" else "", "words": who.strip(),
        "regulars": regulars if (all or words) else regulars[:REGULARS_SHOWN],
        "regular_total": len(regulars),
        "others": others[:200] if words else [c for c in others if c["letter"] == letter],
        "other_total": len(others), "letters": letters, "letter": letter,
        "no_creator": conn.execute(
            f"SELECT count(*) FROM items WHERE {museum.RESOLVED} AND {museum.CREATOR_KEY} IS NULL").fetchone()[0],
        **_browse_counts(conn),
    })


@app.get("/browse/creators/missing", response_class=HTMLResponse)
def browse_no_creator(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Saves that don't say who made them: open one to add its creator."""
    items = db.rows_to_dicts(museum.no_creator(conn))
    return templates.TemplateResponse(request, "list.html", {
        "heading": "Saves missing a creator",
        "subheading": "Open one and add who made it -- Faves won't overwrite what you write.",
        "items": items, "q": "", "total": db.count(conn),
    })


#: The "years ago" shortcuts on the When tab.
YEARS_AGO = (1, 2, 3, 5, 10)


def _in_year(day: date, year: int) -> date:
    """The same date in another year; 29 February becomes the 28th."""
    try:
        return day.replace(year=year)
    except ValueError:
        return day.replace(year=year, day=28)


def _long_date(day: date) -> str:
    return f"{day.day} {museum.MONTH_NAMES[day.month - 1]} {day.year}"


@app.get("/browse/when", response_class=HTMLResponse)
def browse_when(request: Request, on: str = Query("", alias="date", max_length=10),
                span: str = Query("", max_length=4), conn: sqlite3.Connection = Depends(get_db)):
    """Your saves by when. Today in other years, or any date you pick -- a
    year ago, five years ago -- that day alone or the week around it; then
    every year at a glance, the last twelve months, the week and the season."""
    now = datetime.now(timezone.utc)
    today = now.date()
    try:
        picked = date.fromisoformat(on) if on else None
    except ValueError:
        picked = None
    if picked and (picked >= today or picked.year < 1990):
        picked = None
    week = {"day": False, "week": True}.get(span)        # None: whichever has something

    def here(**params) -> str:
        params = {k: v for k, v in params.items() if v}
        return "/browse/when" + ("?" + urlencode(params) if params else "")

    shown = picked or today
    day_view = otd = None
    if picked:
        wide = bool(week)
        items, found = museum.day_saves(conn, picked, wide)
        if week is None and not found:
            wide = True
            items, found = museum.day_saves(conn, picked, True)
        query = {"day": picked.strftime("%m-%d"), "year": picked.year, **({"week": 1} if wide else {})}
        day_view = {
            "label": _long_date(picked), "saves": items, "count": found, "week": wide,
            "href": "/search?" + urlencode(query),
            "others": [(y, n, here(date=_in_year(picked, int(y)).isoformat(), span=span))
                       for y, n in museum.day_years(conn, picked.strftime("%m-%d"), wide)
                       if y != str(picked.year) and _in_year(picked, int(y)) < today],
        }
    else:
        otd = museum.on_this_day(conn, now=now, week=week)
        wide = otd["widened"] if otd else bool(week)
    on_param = picked.isoformat() if picked else ""
    return templates.TemplateResponse(request, "browse_when.html", {
        "tab": "when",
        "picked": picked, "shown": shown, "today": today.isoformat(),
        "month_short": museum.MONTH_NAMES[shown.month - 1][:3], "day_view": day_view, "on_this_day": otd,
        "wide": wide,
        "spans": {"day": here(date=on_param, span="day"), "week": here(date=on_param, span="week")},
        "agos": [("Every year", here(span=span), not picked)] + [
            (f"{n} {'year' if n == 1 else 'years'} ago", here(date=_in_year(today, today.year - n).isoformat(), span=span),
             picked == _in_year(today, today.year - n)) for n in YEARS_AGO],
        "years": museum.year_counts(conn),
        # The first shelf is "Recently saved", which Today already shows.
        "shelves": museum.shelves(conn, now=now, max_shelves=5)[1:],
        "season": museum.season_room(conn, now=now),
        "week_digest": museum.week_digest(conn, now=now),
        "months": museum.months(conn),
        "year_now": now.strftime("%Y"),
        "digest": museum.digest(conn, days=30, now=now),
        **_browse_counts(conn),
    })


@app.get("/browse/from", response_class=HTMLResponse)
def browse_from(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Where your saves came from -- TikTok, Instagram, YouTube, the web --
    and how long they run."""
    return templates.TemplateResponse(request, "browse_from.html", {
        "tab": "from", "platforms": museum.platform_counts(conn),
        "lengths": museum.length_counts(conn), "formats": museum.format_counts(conn),
        **_browse_counts(conn),
    })


@app.get("/search", response_class=HTMLResponse)
def search_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Search and filter the whole library. With nothing chosen, it is everything."""
    f = explore.Filters.from_params(request.query_params)
    items, found = explore.results(conn, f)
    facets = explore.facets(conn, f)
    total = db.count(conn)
    noun = ("result", "results") if (f.q or f.narrowing()) else ("save", "saves")
    elsewhere, saved_on = [], []
    if f.creator:
        saved_on = [r[0] for r in conn.execute(
            "SELECT platform FROM items WHERE lower(coalesce(creator_handle, creator_name)) = lower(?)"
            " GROUP BY platform ORDER BY count(*) DESC, platform", (f.creator,))]
        elsewhere = profiles.links(f.creator, saved_on)
    return templates.TemplateResponse(request, "explore.html", {
        "heading": explore.describe(f, facets),
        "subheading": f"{found} {noun[0] if found == 1 else noun[1]}"
                      + (f" of {total}" if f.narrowing() or f.q else ""),
        "items": items,
        "found": found,
        "filters": f,
        "facets": facets,
        "groups": explore.groups(f, facets),
        "chips": explore.chips(f, facets),
        "pull": explore.pull(f, facets, items) if items else [],
        "elsewhere": elsewhere,
        "saved_on": [profiles.PROFILES[p][0] for p in saved_on if p in profiles.PROFILES],
        "tab": "",
        "sorts": explore.SORTS,
        "q": f.q,
        "total": total,
        "has_next": f.page * explore.PAGE_SIZE < found,
    })


@app.get("/topics", response_class=HTMLResponse)
def rooms_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Every topic, biggest first."""
    found = museum.rooms(conn)
    undefined = conn.execute(
        f"SELECT count(*) FROM items WHERE {museum.RESOLVED}"
        " AND json_array_length(coalesce(nullif(themes, ''), '[]')) = 0").fetchone()[0]
    return templates.TemplateResponse(request, "rooms.html", {
        "rooms": found, "undefined": undefined, "q": "", "total": db.count(conn),
        "season": museum.season_room(conn),
    })


@app.get("/topics/changes", response_class=HTMLResponse)
def topic_changes(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """What the latest change to the topic rules did: every save it moved."""
    rows = conn.execute(
        "SELECT i.*, c.was, c.became, c.at AS changed_at FROM theme_changes c"
        " JOIN items i ON i.id = c.item_id WHERE i.resolve_status = 'ok'"
        " ORDER BY i.saved_at DESC, i.id DESC").fetchall()
    changes = [{"item": item, "was": db.loads_list(r["was"]), "became": db.loads_list(r["became"])}
               for r, item in zip(rows, db.rows_to_dicts(rows))]
    return templates.TemplateResponse(request, "topic_changes.html", {
        "found": [c for c in changes if not c["was"]],
        "lost": [c for c in changes if c["was"] and not c["became"]],
        "moved_on": [c for c in changes if c["was"] and c["became"]],
        "moved_total": len(changes), "at": rows[0]["changed_at"] if rows else None,
        "q": "", "total": db.count(conn),
    })


@app.get("/topics/sort", response_class=HTMLResponse)
def tidy_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Sort things out: teach the hashtags it doesn't know, settle its guesses."""
    report = theme_vocabulary.report(conn, top=24)
    ids = {i for t, _ in report["unrecognised_hashtags"] for i in report["examples"][t][:3]}
    hunch_ids, hunch_count = db.hunches(conn, limit=12)
    ids |= set(hunch_ids)
    by_id = {i["id"]: i for i in db.rows_to_dicts(conn.execute(
        f"SELECT * FROM items WHERE id IN ({','.join('?' * len(ids)) or 'NULL'})",
        tuple(ids)).fetchall())}
    unknown = []
    for tag, n in report["unrecognised_hashtags"]:
        # The rooms its saves are already in are the likeliest answers.
        near = Counter(t for i in report["examples"][tag] for t in (by_id.get(i) or {}).get("themes", []))
        unknown.append({"tag": tag, "count": n,
                        "saves": [by_id[i] for i in report["examples"][tag][:3] if i in by_id],
                        "likely": [t for t, _ in near.most_common(3)]})
    undefined = report["items"] - report["themed"]
    return templates.TemplateResponse(request, "tidy.html", {
        "unknown": unknown, "hunches": [by_id[i] for i in hunch_ids if i in by_id],
        "hunch_count": hunch_count, "undefined": undefined,
        "taught": db.taught_count(conn), "q": "", "total": db.count(conn),
        "changed": conn.execute("SELECT count(*) FROM theme_changes c JOIN items i ON i.id = c.item_id"
                                " WHERE i.resolve_status = 'ok'").fetchone()[0],
        "labels_read": labels.counts(conn),
    })


# The old names (rooms, placards) still lead somewhere, for bookmarks and
# Shortcuts made before the rename.
OLD_PAGES = {"/rooms": "/topics", "/rooms/tidy": "/topics/sort", "/placards": "/notes",
             # Years and Dates became one tab, When.
             "/browse/dates": "/browse/when", "/browse/years": "/browse/when"}


def _moved(new: str):
    def go(request: Request):
        q = request.url.query
        return RedirectResponse(new + (f"?{q}" if q else ""), status_code=301)
    return go


for _old, _new in OLD_PAGES.items():
    app.add_api_route(_old, _moved(_new), methods=["GET"], include_in_schema=False)


@app.post("/topics/teach")
@app.post("/rooms/teach", include_in_schema=False)
def teach(tag: str = Form(""), theme: str = Form(""), conn: sqlite3.Connection = Depends(get_db)):
    """Teach a hashtag its topic -- or that it is no subject at all."""
    db.teach_tag(conn, tag, theme or None)
    return RedirectResponse("/topics/sort#hashtags", status_code=303)


def _back(to: str, fallback: str) -> str:
    """Only ever redirect within the app. (A browser reads "/\\x" as "//x", and
    ignores tabs and line breaks, so "/<tab>/x" is "//x" too.)"""
    if any(c < " " for c in to):
        return fallback
    return to if to.startswith("/") and not to.startswith(("//", "/\\")) else fallback


def _wants_json(request: Request) -> bool:
    """The page saved this in place (museum.js) rather than by posting a form."""
    return request.headers.get("accept", "").startswith("application/json")


def _topics_reply(conn: sqlite3.Connection, item_id: int) -> JSONResponse:
    themes = db.rows_to_dicts([db.get_item(conn, item_id)])[0].get("themes") or []
    return JSONResponse({"themes": themes,
                         "labels": [f"{looks.look(t)[2]} {t}" for t in themes]})


@app.post("/item/{item_id}/rooms")
def choose_rooms(
    request: Request,
    item_id: int, room: list[str] = Form([]), whole_creator: int = Form(0),
    reset: int = Form(0), confirm: int = Form(0), next: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Put a save in the topics you chose (and, if asked, all its creator's saves)."""
    if db.get_item(conn, item_id) is None:
        raise HTTPException(status_code=404, detail="no such item")
    if reset:
        db.reset_rooms(conn, item_id)
    else:
        db.set_rooms(conn, item_id, room, whole_creator=bool(whole_creator), confirm=bool(confirm))
    if _wants_json(request):
        return _topics_reply(conn, item_id)
    return RedirectResponse(_back(next, f"/item/{item_id}"), status_code=303)


@app.post("/item/{item_id}/details")
def edit_save_details(
    request: Request, item_id: int,
    title: Optional[str] = Form(None), creator_name: Optional[str] = Form(None),
    creator_handle: Optional[str] = Form(None), undo: int = Form(0),
    conn: sqlite3.Connection = Depends(get_db),
):
    """A save's title and creator in your own words -- or, with ``undo``, the
    platform's back. A detail not sent is left as it is."""
    if db.get_item(conn, item_id) is None:
        raise HTTPException(status_code=404, detail="no such item")
    changed = db.undo_edits(conn, item_id) if undo else db.edit_details(
        conn, item_id, title=title, creator_name=creator_name, creator_handle=creator_handle)
    if _wants_json(request):
        item = db.get_item(conn, item_id)
        return JSONResponse({"changed": changed, **{f: item[f] for f in db.EDITABLE}})
    return RedirectResponse(f"/item/{item_id}", status_code=303)


@app.get("/surprise")
def surprise(conn: sqlite3.Connection = Depends(get_db)):
    """One save at random -- the museum's "show me something"."""
    row = conn.execute(
        f"SELECT id FROM items WHERE {museum.RESOLVED} ORDER BY random() LIMIT 1").fetchone()
    return RedirectResponse(f"/item/{row['id']}?surprise=1" if row else "/", status_code=303)


# ---- Shuffle: swipe through saves, one screen each ---------------------------

def _deck_view(request: Request) -> tuple[explore.Filters, str, Optional[int]]:
    """A feed's saves (the same filters as /search), its order, and its seed."""
    q = request.query_params
    order = q.get("order", "shuffle")
    return (explore.Filters.from_params(q),
            order if order in explore.DECK_ORDERS else "shuffle",
            explore.deck_seed(q.get("seed")))


def _deck_href(f: explore.Filters, order: str, seed: Optional[int], path: str = "/shuffle") -> str:
    params = dict(f.narrowing())
    if f.q:
        params["q"] = f.q
    if order != "shuffle":
        params["order"] = order
    elif seed:
        params["seed"] = str(seed)
    return path + (f"?{urlencode(params)}" if params else "")


def _an_id(raw) -> Optional[int]:
    raw = str(raw or "").strip()
    return int(raw) if raw.isdigit() and len(raw) < 12 else None


def _topic_order(conn: sqlite3.Connection) -> list[str]:
    """Every topic, the ones holding the most saves first: the likeliest
    answers are the ones already in reach."""
    counts = dict(conn.execute(
        "SELECT j.value, count(*) FROM items i, json_each(coalesce(nullif(i.themes, ''), '[]')) j"
        " GROUP BY j.value").fetchall())
    return sorted(theme_vocabulary.THEMES, key=lambda t: -counts.get(t, 0))


def _deck_title(f: explore.Filters, order: str) -> str:
    if f.theme.lower() == theme_vocabulary.UNDEFINED.lower():
        return "Without a topic"
    if not f.narrowing() and not f.q:
        return "Shuffle" if order == "shuffle" else "Everything"
    if set(f.narrowing()) == {"theme"} and not f.q:
        return f"{looks.look(f.theme)[2]} {f.theme}"
    return explore.describe(f, [])


@app.get("/shuffle", response_class=HTMLResponse)
def shuffle(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Saves one screen at a time, flicked through like a reel: dealt at
    random, or a list's own saves in its order. The untagged ones come with
    the topics to tap, so giving each a topic is one tap and a flick."""
    f, order, seed = _deck_view(request)
    if order == "shuffle" and seed is None:
        fresh = secrets.randbelow(explore.DECK_PRIME - 1) + 1
        return RedirectResponse(_deck_href(f, order, fresh), status_code=303)
    at, after = _an_id(request.query_params.get("at")), _an_id(request.query_params.get("after"))
    items, total, more = explore.deck(conn, f, order=order, seed=seed or 1, at=at, after=after)
    if not items and (at or after) and total:
        # Past the end -- the last of the untagged ones just got its topic, say.
        at = after = None
        items, total, more = explore.deck(conn, f, order=order, seed=seed or 1)
    earlier = bool(items) and bool(at or after) and bool(
        explore.deck(conn, f, order=order, seed=seed or 1, before=items[0]["id"], n=1)[0])
    here = _deck_href(f, order, seed)
    return templates.TemplateResponse(request, "shuffle.html", {
        "items": items, "total": total, "more": more, "earlier": earlier,
        "title": _deck_title(f, order), "order": order,
        "tagging": f.theme.lower() == theme_vocabulary.UNDEFINED.lower(),
        "deck_here": here, "cards_href": _deck_href(f, order, seed, path="/shuffle/cards"),
        "again_href": _deck_href(f, "shuffle", None),
        "list_href": f.href(sort=order if order != "shuffle" else None),
        "topics": _topic_order(conn), "nav": "shuffle", "q": "",
    })


@app.get("/shuffle/cards", response_class=HTMLResponse)
def shuffle_cards(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """The next (or, scrolling back up, the previous) few cards of a feed."""
    f, order, seed = _deck_view(request)
    after, before = _an_id(request.query_params.get("after")), _an_id(request.query_params.get("before"))
    items, total, more = explore.deck(conn, f, order=order, seed=seed or 1, after=after, before=before)
    resp = templates.TemplateResponse(request, "deck_cards.html", {
        "items": items, "total": total, "end": not more and not before,
        "tagging": f.theme.lower() == theme_vocabulary.UNDEFINED.lower(),
        "deck_here": _deck_href(f, order, seed), "again_href": _deck_href(f, "shuffle", None),
        "list_href": f.href(sort=order if order != "shuffle" else None),
        "topics": _topic_order(conn),
    })
    resp.headers["X-Deck-More"] = "1" if more else "0"
    resp.headers["X-Deck-Total"] = str(total)
    return resp


# ---- watching a list: any page's videos as a feed ----------------------------

#: Most videos one watch feed holds: a page of search results and then some.
WATCH_MOST = 200


def _watch_ids(raw: str) -> list[int]:
    """The feed's videos, in the page's order, each once."""
    ids = [int(x) for x in str(raw or "").split(",") if x.strip().isdigit() and len(x.strip()) < 12]
    return list(dict.fromkeys(ids))[:WATCH_MOST]


def _watch_batch(conn: sqlite3.Connection, ids: list[int], start: int, stop: int) -> list[dict]:
    wanted = ids[max(start, 0):max(stop, 0)]
    if not wanted:
        return []
    rows = conn.execute(f"SELECT * FROM items WHERE id IN ({', '.join('?' * len(wanted))})",
                        tuple(wanted)).fetchall()
    by_id = {r["id"]: r for r in rows}
    return db.rows_to_dicts([by_id[i] for i in wanted if i in by_id])


def _watch_href(ids: list[int], back: str, path: str = "/watch") -> str:
    return path + "?" + urlencode({"ids": ",".join(map(str, ids)), "from": back})


@app.get("/watch", response_class=HTMLResponse)
def watch_list(request: Request, ids: str = Query("", max_length=3000), at: str = Query(""),
               after: str = Query(""),
               back: str = Query("/", alias="from", max_length=400),
               conn: sqlite3.Connection = Depends(get_db)):
    """The videos of whatever page you were on -- Today's shelf, a search, a
    topic -- full screen, one at a time, starting from the one you tapped.
    Flick up for the next, as in Shuffle."""
    order = _watch_ids(ids)
    back = _back(back, "/")
    first, past = _an_id(at), _an_id(after)
    # "after" is the page with no script's "Keep going": the batch past that one.
    i = order.index(first) if first in order else order.index(past) + 1 if past in order else 0
    items = _watch_batch(conn, order, i, i + explore.DECK_BATCH)
    more = i + explore.DECK_BATCH < len(order)
    here = _watch_href(order, back)
    return templates.TemplateResponse(request, "shuffle.html", {
        "items": items, "total": len(order), "more": more, "earlier": i > 0,
        "title": "Watching", "order": "watch", "tagging": False, "watching": True,
        "deck_here": here, "cards_href": _watch_href(order, back, "/watch/cards"),
        "again_href": "/shuffle", "list_href": back, "back_to": back,
        "topics": _topic_order(conn), "nav": "", "q": "",
    })


@app.get("/watch/cards", response_class=HTMLResponse)
def watch_cards(request: Request, ids: str = Query("", max_length=3000),
                back: str = Query("/", alias="from", max_length=400),
                after: str = Query(""), before: str = Query(""),
                conn: sqlite3.Connection = Depends(get_db)):
    """The next (or, flicking back up, the previous) few of a watch feed."""
    order = _watch_ids(ids)
    back = _back(back, "/")
    n = explore.DECK_BATCH
    a, b = _an_id(after), _an_id(before)
    if b in order:
        start, stop = max(order.index(b) - n, 0), order.index(b)
        more = start > 0
    else:
        start = order.index(a) + 1 if a in order else 0
        stop = start + n
        more = stop < len(order)
    items = _watch_batch(conn, order, start, stop)
    resp = templates.TemplateResponse(request, "deck_cards.html", {
        "items": items, "total": len(order), "end": not more and not b, "watching": True,
        "tagging": False, "deck_here": _watch_href(order, back),
        "again_href": "/shuffle", "list_href": back, "topics": _topic_order(conn),
    })
    resp.headers["X-Deck-More"] = "1" if more else "0"
    resp.headers["X-Deck-Total"] = str(len(order))
    return resp


@app.get("/more", response_class=HTMLResponse)
def more_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Everything that isn't a tab -- on a phone this opens as a sheet instead."""
    return templates.TemplateResponse(request, "more.html", {
        "nav": "more", "q": "", "total": db.count(conn),
    })


# ---- keeping a link from the phone -------------------------------------------

#: Most links one paste keeps: each is looked up in turn, and a cloud request
#: has a minute or so.
BATCH = 10


def _ids(raw: str) -> list[int]:
    return [int(x) for x in raw.split(",") if x.isdigit()][:BATCH]


@app.get("/keep", response_class=HTMLResponse)
def keep_page(request: Request, error: str = "", kept: str = "", had: str = "", failed: int = 0,
              left: int = 0, conn: sqlite3.Connection = Depends(get_db)):
    """Paste a link -- or several -- and keep it: the way in that needs no Shortcut."""
    def rows(ids):
        got = [db.get_item(conn, i) for i in ids]
        return db.rows_to_dicts([r for r in got if r is not None])
    batch = {"kept": rows(_ids(kept)), "had": rows(_ids(had)), "failed": failed, "left": left} \
        if (kept or had or failed) else None
    return templates.TemplateResponse(request, "keep.html", {
        "locked": not unlocked(request), "error": error, "batch": batch, "batch_size": BATCH,
        "has_password": bool(os.environ.get("FAVORITES_TOKEN")),
        "remembered": bool(request.cookies.get(KEY_COOKIE)),
        "q": "", "total": db.count(conn), "nav": "keep",
    })


@app.post("/keep")
async def keep_link(request: Request, background: BackgroundTasks, url: str = Form(""), note: str = Form(""),
                    conn: sqlite3.Connection = Depends(get_db)):
    if not unlocked(request):
        return RedirectResponse("/keep", status_code=303)
    shared = url.strip()
    if not extract_url(shared):
        return RedirectResponse("/keep?error=no-link", status_code=303)
    links = list(dict.fromkeys(m.rstrip(".,;:!?)") for m in URL_RE.findall(shared)))
    if len(links) > 1:
        # Several pasted at once (a list from Notes, say): each kept in turn,
        # then one page saying how it went.
        kept, had, failed = [], [], 0
        for link in links[:BATCH]:
            try:
                result = await capture(link, note.strip() or None, conn)
            except HTTPException:
                failed += 1
                continue
            (kept if result["created"] else had).append(str(result["id"]))
            _finish_after(request, background, result["id"])
        return RedirectResponse("/keep?" + urlencode({
            "kept": ",".join(kept), "had": ",".join(had), "failed": failed,
            "left": max(0, len(links) - BATCH)}), status_code=303)
    try:
        result = await capture(shared, note.strip() or None, conn)
    except HTTPException:
        return RedirectResponse("/keep?error=failed", status_code=303)
    _finish_after(request, background, result["id"])
    return RedirectResponse(f"/item/{result['id']}?saved={1 if result['created'] else 2}", status_code=303)


@app.post("/item/{item_id}/finish")
async def finish_one(item_id: int, conn: sqlite3.Connection = Depends(get_db)):
    """A save's page asks for what the save left for later: its length, a
    YouTube video's words, or all of it after a slow lookup. Says what came,
    so the page redraws only when there's something new."""
    if not finishing_on():
        return {"id": item_id, "filled": []}
    return await finish(conn, item_id)


@app.post("/saves/finish")
async def finish_some(conn: sqlite3.Connection = Depends(get_db)):
    """Today asks for the newest saves to be finished: the cloud's way of
    catching up on what the phone saved, without the Mac."""
    if not finishing_on():
        return {"finished": 0}
    return {"finished": len(await finish_recent(conn, limit=3))}


@app.get("/signin", response_class=HTMLResponse)
def signin(request: Request, next: str = "/", error: str = ""):
    """The front door, in the cloud or on the Mac's wi-fi: the Faves password,
    once per browser."""
    if not needs_password(request):
        return RedirectResponse("/keep", status_code=303)
    missing = [(name, cloud.NEEDS[name]) for name in cloud.missing()] if cloud.active(request) else []
    return templates.TemplateResponse(request, "signin.html", {
        "missing": missing, "next": _back(next, "/"), "error": error, "chrome": "bare",
    }, status_code=503 if missing else 200)


@app.post("/unlock")
def unlock(request: Request, password: str = Form(""), next: str = Form("/keep")):
    """Sign this browser in for a year, so it can see and save.

    The cookie holds a sign-in made from the password, never the password: a
    copied cookie can be cancelled (Sign out everywhere) without changing the
    password every shortcut carries.
    """
    expected = os.environ.get("FAVORITES_TOKEN") or ""
    front_door = needs_password(request)
    if not expected or not secrets.compare_digest(password.strip(), expected):
        if front_door:
            return RedirectResponse("/signin?" + urlencode({"next": _back(next, "/"), "error": "password"}),
                                    status_code=303)
        return RedirectResponse("/keep?error=password", status_code=303)
    resp = RedirectResponse(_back(next, "/" if front_door else "/keep"), status_code=303)
    resp.set_cookie(KEY_COOKIE, sessions.new(expected), max_age=sessions.LASTS, httponly=True,
                    samesite="lax", secure=request.url.scheme == "https" or cloud.active(request))
    return resp


@app.post("/lock")
def lock(request: Request):
    """Sign this browser out."""
    resp = RedirectResponse("/signin" if needs_password(request) else "/keep", status_code=303)
    resp.delete_cookie(KEY_COOKIE)
    return resp


@app.post("/signout-everywhere")
def signout_everywhere(request: Request):
    """Cancel every browser's sign-in, this one too. The shortcuts and the
    extension carry the password itself, so they go on saving."""
    sessions.cancel_all()
    resp = RedirectResponse("/signin" if needs_password(request) else "/sync?done=signed-out", status_code=303)
    resp.delete_cookie(KEY_COOKIE)
    return resp


def _trail(raw: str) -> list[int]:
    """The saves a wander has just passed through, newest last, at most eight.
    Anything that is not a plain id is dropped rather than obeyed."""
    ids = [int(x) for x in raw.split(",") if x.strip().isdigit()]
    return ids[-WANDER_TRAIL:]


WANDER_TRAIL = 8


@app.get("/wander")
def wander_start(conn: sqlite3.Connection = Depends(get_db)):
    """Start a wander from any save."""
    row = conn.execute(
        f"SELECT id FROM items WHERE {museum.RESOLVED} ORDER BY random() LIMIT 1").fetchone()
    return RedirectResponse(f"/item/{row['id']}?via=a+surprise" if row else "/", status_code=303)


@app.get("/wander/{item_id}")
def wander(item_id: int, trail: str = Query("", max_length=200),
           conn: sqlite3.Connection = Depends(get_db)):
    """Follow one of this save's threads somewhere you have not just been."""
    row = db.get_item(conn, item_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such item")
    path = _trail(trail) + [item_id]
    nxt, via = museum.wander_next(conn, db.rows_to_dicts([row])[0], path)
    if nxt is None:
        return RedirectResponse(f"/item/{item_id}", status_code=303)
    query = urlencode({"trail": ",".join(map(str, path[-WANDER_TRAIL:])), "via": via})
    return RedirectResponse(f"/item/{nxt['id']}?{query}", status_code=303)


@app.get("/year", include_in_schema=False)
def year_now():
    """Your year of saves is a range of the Stats page now."""
    return RedirectResponse("/stats?range=" + datetime.now(timezone.utc).strftime("%Y"), status_code=301)


@app.get("/year/{year}", include_in_schema=False)
def year_page(year: str):
    if not (year.isdigit() and len(year) == 4):
        raise HTTPException(status_code=404, detail="no such year")
    return RedirectResponse(f"/stats?range={year}", status_code=301)


def _rewind_zone(request: Request, conn: sqlite3.Connection):
    """The time zone Rewind's clock is told in: the one the page reports
    (kept for next time), else the last one it reported, else UTC."""
    asked = rewind.zone(request.query_params.get("tz"))
    if asked:
        if db.get_meta(conn, rewind.TZ_KEY) != asked.key:
            db.set_meta(conn, rewind.TZ_KEY, asked.key)
        return asked
    return rewind.zone(db.get_meta(conn, rewind.TZ_KEY))


def _latest_month(request: Request, conn: sqlite3.Connection, base: str, template: str):
    """The latest month on a page of months (Rewind, stats), or how to get one."""
    zone = _rewind_zone(request, conn)
    found = rewind.months(conn, zone)
    if found:
        tz = request.query_params.get("tz")
        return RedirectResponse(f"{base}/{found[0]}" + (f"?{urlencode({'tz': tz})}" if tz else ""), 303)
    return templates.TemplateResponse(request, template, {
        "m": None, "months": [], "q": "", "total": db.count(conn)})


def _a_month(request: Request, conn: sqlite3.Connection, key: str, base: str, **lists):
    """``(m, found, tz)`` for one month, or a redirect to your latest one."""
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", key):
        raise HTTPException(status_code=404)
    tz = _rewind_zone(request, conn)
    found = rewind.months(conn, tz)
    m = rewind.month(conn, key, tz, **lists)
    if m is None:
        if found and request.query_params.get("tz"):
            # The page has just said where you are, and in your time zone
            # this month is empty (the last hours of a month in UTC can be
            # the next one's first): your latest month instead.
            return RedirectResponse(f"{base}/{found[0]}", 303)
        raise HTTPException(status_code=404)
    return m, found, tz


@app.get("/rewind", response_class=HTMLResponse)
def rewind_latest(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """The latest month's Rewind, or how to get one."""
    return _latest_month(request, conn, "/rewind", "rewind.html")


@app.get("/rewind/{key}", response_class=HTMLResponse)
def rewind_month(request: Request, key: str, conn: sqlite3.Connection = Depends(get_db)):
    """One month on TikTok, as story cards."""
    got = _a_month(request, conn, key, "/rewind")
    if isinstance(got, Response):
        return got
    m, found, tz = got
    return templates.TemplateResponse(request, "rewind.html", {
        "m": m, "months": found, "zone_known": tz is not None,
        "earlier": next((k for k in found if k < key), None),
        "later": next((k for k in reversed(found) if k > key), None),
        "q": "", "total": db.count(conn)})


@app.get("/stats", response_class=HTMLResponse)
def stats_page(request: Request, span: str = Query("", alias="range", max_length=40),
               source: str = Query("all", max_length=40), conn: sqlite3.Connection = Depends(get_db)):
    """Stats: what you save, how you watch and what the apps keep about you,
    for all time, a year or a month, from every app or one."""
    tz = _rewind_zone(request, conn)
    now = datetime.now(timezone.utc)
    rng = dashboard.parse_range(span, now)
    source = source if source in dashboard.SOURCES else "all"
    lib = dashboard.saves(conn, rng, source, now)
    tt = dashboard.tiktok(conn, rng, tz, now) if source != "instagram" else {}
    years = museum.year_counts(conn)
    return templates.TemplateResponse(request, "stats.html", {
        "rng": rng, "source": source, "source_label": dashboard.SOURCES[source],
        "options": dashboard.range_options(conn, rng, source, tz, now),
        "cover": dashboard.coverage(conn, rng, now),
        "lib": lib, "tt": tt, "ig": dashboard.instagram(conn, rng, tz) if source != "tiktok" else {},
        "findings": dashboard.findings(rng, source, lib, tt, years),
        "knows": dashboard.knows(conn), "zone_known": tz is not None, "tz_key": getattr(tz, "key", "UTC"),
        "source_q": "" if source == "all" else "&source=" + source,
        "q": "", "total": db.count(conn),
    })


@app.get("/stats/{key}", include_in_schema=False)
def stats_month(request: Request, key: str):
    """A month of TikTok, now a range of the Stats page."""
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", key):
        raise HTTPException(status_code=404)
    params = {"range": key, "source": "tiktok", **({"tz": request.query_params["tz"]} if "tz" in request.query_params else {})}
    return RedirectResponse("/stats?" + urlencode(params), status_code=301)


@app.get("/known", include_in_schema=False)
def known_page():
    """What TikTok knows lives on the Stats page now."""
    return RedirectResponse("/stats?source=tiktok#known", status_code=301)


@app.get("/suggest.json")
def suggest(q: str = Query("", max_length=200), conn: sqlite3.Connection = Depends(get_db)):
    """What the search box offers as you type: saves, rooms and hashtags, creators, dates.

    Every group is a way into the full search, so a word becomes a filter in
    one tap. Three of each at most -- this is a doorway, not the results.
    """
    q = q.strip()
    if len(q) < 2:
        return JSONResponse({"q": q, "groups": []})
    like = f"%{q}%"
    groups = []

    saves = explore.results(conn, explore.Filters(q=q, sort="relevance"))[0][:3]
    if saves:
        groups.append({"title": "Saves", "rows": [{
            "kind": "item", "label": i.get("title") or browsable_url(i),
            "sub": " · ".join(x for x in (i.get("creator_name") or i.get("creator_handle"),
                                           platform_label(i["platform"])) if x),
            "href": f"/item/{i['id']}",
            "thumb": f"/thumb/{i['id']}" if i.get("thumbnail_url") else None,
        } for i in saves]})

    rooms = conn.execute(
        "SELECT j.value AS v, count(*) AS n FROM items, json_each(items.themes) j"
        " WHERE j.value LIKE ? GROUP BY v ORDER BY n DESC LIMIT 2", (like,)).fetchall()
    tags = conn.execute(
        "SELECT j.value AS v, count(*) AS n FROM items, json_each(items.tags) j"
        " WHERE j.value LIKE ? GROUP BY v HAVING count(*) >= 2 ORDER BY n DESC LIMIT 2",
        (f"%{q.lstrip('#').lower()}%",)).fetchall()
    rows = [{"kind": "room", "label": r["v"], "sub": f"Topic · {r['n']} saves",
             "href": "/search?" + urlencode({"theme": r["v"]})} for r in rooms]
    rows += [{"kind": "tag", "label": "#" + r["v"], "sub": f"Hashtag · {r['n']} saves",
              "href": "/search?" + urlencode({"tag": r["v"]})} for r in tags]
    if rows:
        groups.append({"title": "Topics & hashtags", "rows": rows[:3]})

    creators = conn.execute(
        "SELECT coalesce(creator_handle, creator_name) AS k,"
        " max(coalesce(creator_name, creator_handle)) AS label, count(*) AS n FROM items"
        " WHERE (creator_name LIKE ? OR creator_handle LIKE ?) AND coalesce(creator_handle, creator_name) IS NOT NULL"
        " GROUP BY k ORDER BY n DESC LIMIT 2", (like, like)).fetchall()
    rows = [{"kind": "creator", "label": r["label"], "initials": initials(r["label"]),
             "sub": f"Creator · you have saved {r['n']}",
             "href": "/search?" + urlencode({"creator": r["k"]})} for r in creators]
    day = explore.today_key()
    n = explore.results(conn, explore.Filters(q=q, day=day))[1]
    if n:
        rows.append({"kind": "date", "label": f"“{q}” saved on this day",
                     "sub": f"{explore.day_label(day)} · {n} {'save' if n == 1 else 'saves'}",
                     "href": "/search?" + urlencode({"q": q, "day": day})})
    if rows:
        groups.append({"title": "Creators & dates", "rows": rows[:3]})

    total = explore.results(conn, explore.Filters(q=q))[1]
    return JSONResponse({"q": q, "total": total, "groups": groups,
                         "href": "/search?" + urlencode({"q": q})})


@app.get("/all")
def all_items(page: int = Query(1, ge=1)):
    """Everything, newest first -- the search page with nothing chosen."""
    return RedirectResponse("/search" + (f"?page={page}" if page > 1 else ""), status_code=307)


@app.get("/month/{key}", response_class=HTMLResponse)
def month(request: Request, key: str, conn: sqlite3.Connection = Depends(get_db)):
    items = db.rows_to_dicts(conn.execute(
        "SELECT * FROM items WHERE substr(saved_at, 1, 7) = ? ORDER BY saved_at DESC", (key,)
    ).fetchall())
    return templates.TemplateResponse(request, "list.html", {
        "heading": museum._month_title(key),
        "subheading": f"{len(items)} {'save' if len(items) == 1 else 'saves'}",
        "items": items, "q": "", "total": db.count(conn),
    })


@app.get("/creator/{key:path}", response_class=HTMLResponse)
def creator(request: Request, key: str, conn: sqlite3.Connection = Depends(get_db)):
    items = db.rows_to_dicts(conn.execute(
        "SELECT * FROM items WHERE coalesce(creator_handle, creator_name) = ?"
        " ORDER BY saved_at DESC", (key,)
    ).fetchall())
    sub = f"{len(items)} {'save' if len(items) == 1 else 'saves'}"
    if any(i["platform"] == "instagram" for i in items):
        followed = follows.since(conn, key)
        if followed:
            sub += f" · you've followed them on Instagram since {known.when(followed)}"
        elif followed == "":
            sub += " · you follow them on Instagram"
    return templates.TemplateResponse(request, "list.html", {
        "heading": items[0]["creator_name"] or key if items else key,
        "subheading": sub, "items": items, "q": "", "total": db.count(conn),
    })


@app.get("/follows", response_class=HTMLResponse)
def follows_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Who you follow on Instagram, set beside what you save and like."""
    return templates.TemplateResponse(request, "follows.html", {
        "f": follows.summary(conn, limit=400), "q": "", "total": db.count(conn), "nav": "stats",
    })


@app.get("/collection/{name:path}", response_class=HTMLResponse)
def collection(request: Request, name: str, conn: sqlite3.Connection = Depends(get_db)):
    items = db.rows_to_dicts(db.in_collection(conn, name))
    if not items:
        raise HTTPException(status_code=404, detail="no such collection")
    shown = next((c for c in db.collections_for(conn, items[0]["id"])
                  if c.lower() == name.lower()), name)
    return templates.TemplateResponse(request, "list.html", {
        "heading": shown,
        "subheading": f"{len(items)} {'save' if len(items) == 1 else 'saves'} you filed here",
        "items": items, "q": "", "total": db.count(conn),
    })


@app.get("/unlabelled", response_class=HTMLResponse)
def unlabelled(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    items = db.rows_to_dicts(conn.execute(
        "SELECT * FROM items WHERE note IS NULL OR trim(note) = ''"
        " ORDER BY saved_at DESC LIMIT 200"
    ).fetchall())
    return templates.TemplateResponse(request, "list.html", {
        "heading": "Missing a note",
        "subheading": "A line about why you kept it is worth more later than it costs now",
        "items": items, "q": "", "total": db.count(conn),
    })


# An item with no extracted terms has a caption of pure emoji and hashtags --
# nothing a person could search for. Those are the ones worth a placard first:
# they are the only items in the library with no findable text at all.
NO_PROSE = "(terms = '[]' OR terms IS NULL)"


def _placard_clause(everything: bool) -> str:
    unlabelled = "(note IS NULL OR trim(note) = '')"
    base = f"resolve_status = 'ok' AND {unlabelled}"
    return base if everything else f"{base} AND {NO_PROSE}"


@app.get("/notes", response_class=HTMLResponse)
def placards(
    request: Request,
    after: int = Query(0),
    all: int = Query(0),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Write a line about one item, then the next.

    One at a time rather than a grid: the point is to get through them, and a
    wall of thumbnails invites deciding which to do rather than doing them.
    """
    clause = _placard_clause(bool(all))
    row = conn.execute(
        f"SELECT * FROM items WHERE {clause} AND id > ? ORDER BY id LIMIT 1", (after,)
    ).fetchone()

    remaining = conn.execute(
        f"SELECT count(*) AS n FROM items WHERE {clause}").fetchone()["n"]
    written = conn.execute(
        "SELECT count(*) AS n FROM items WHERE note IS NOT NULL AND trim(note) != ''"
    ).fetchone()["n"]

    return templates.TemplateResponse(request, "placard.html", {
        "item": db.rows_to_dicts([row])[0] if row else None,
        "remaining": remaining,
        "written": written,
        "after": after,
        "everything": bool(all),
        "q": "", "total": db.count(conn),
    })


@app.post("/notes/{item_id}")
@app.post("/placards/{item_id}", include_in_schema=False)
def write_placard(
    item_id: int,
    note: str = Form(""),
    all: int = Form(0),
    conn: sqlite3.Connection = Depends(get_db),
):
    if db.get_item(conn, item_id) is None:
        raise HTTPException(status_code=404, detail="no such item")
    if note.strip():
        db.set_note(conn, item_id, note.strip())
    # Advance past this item either way, so a skip does not loop on it.
    suffix = "&all=1" if all else ""
    return RedirectResponse(f"/notes?after={item_id}{suffix}", status_code=303)


@app.get("/item/{item_id}", response_class=HTMLResponse)
def item_page(
    request: Request, item_id: int, saved: int = Query(0),
    trail: str = Query("", max_length=200), via: str = Query("", max_length=120),
    rooms: int = Query(0), surprise: int = Query(0), edit: int = Query(0),
    conn: sqlite3.Connection = Depends(get_db),
):
    row = db.get_item(conn, item_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such item")
    item = db.rows_to_dicts([row])[0]
    related = db.rows_to_dicts(conn.execute(
        "SELECT * FROM items WHERE coalesce(creator_handle, creator_name) = ?"
        " AND id != ? ORDER BY saved_at DESC LIMIT 6",
        (item.get("creator_handle") or item.get("creator_name"), item_id),
    ).fetchall())
    room, room_items = museum.same_room(conn, item)
    return templates.TemplateResponse(request, "item.html", {
        "item": item, "related": related, "just_saved": saved,
        # Still waiting for its length or words: the page asks for them.
        "finishing": finishing_on() and bool(lacks(conn, row)),
        "reasons": db.room_reasons(conn, item_id), "rooms_open": bool(rooms),
        "surprise": bool(surprise), "editing": bool(edit),
        # The platform's version of what you changed: you can go back to it.
        "edited": db.edits_of(item.get("edited")),
        "hand_filed": conn.execute("SELECT 1 FROM theme_rules WHERE kind = 'item' AND key = ?",
                                   (str(item_id),)).fetchone() is not None,
        "threads": museum.threads(conn, item),
        "room": room, "room_items": room_items,
        # Arrived by wandering: where from, and the way on.
        "via": via.strip(),
        "wander_href": f"/wander/{item_id}" + (f"?{urlencode({'trail': trail})}" if _trail(trail) else ""),
        "collections": db.collections_for(conn, item_id),
        "all_collections": [n for n, _ in db.collection_counts(conn)],
        "q": "", "total": db.count(conn),
    })


@app.post("/item/{item_id}/file")
def file_item(
    item_id: int, name: str = Form(""), conn: sqlite3.Connection = Depends(get_db)
):
    """File something you "just saved" under a category after the fact."""
    if db.get_item(conn, item_id) is None:
        raise HTTPException(status_code=404, detail="no such item")
    db.file_under(conn, item_id, name, db.now_iso())
    return RedirectResponse(f"/item/{item_id}", status_code=303)


@app.post("/item/{item_id}/unfile")
def unfile_item(
    item_id: int, name: str = Form(""), conn: sqlite3.Connection = Depends(get_db)
):
    if db.get_item(conn, item_id) is None:
        raise HTTPException(status_code=404, detail="no such item")
    db.unfile(conn, item_id, name)
    return RedirectResponse(f"/item/{item_id}", status_code=303)


@app.post("/item/{item_id}/note")
def update_note(
    request: Request, item_id: int, note: str = Form(""), conn: sqlite3.Connection = Depends(get_db)
):
    if db.get_item(conn, item_id) is None:
        raise HTTPException(status_code=404, detail="no such item")
    db.set_note(conn, item_id, note.strip())
    if _wants_json(request):
        return JSONResponse({"note": note.strip()})
    return RedirectResponse(f"/item/{item_id}", status_code=303)


# --- Missing details: the saves Faves couldn't identify, checked by you ----

# --- Rescue: the saves you forgot to make ---------------------------------

@app.get("/rescue", response_class=HTMLResponse)
def rescue_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Videos your export says you valued -- shared, came back to, stayed on --
    that aren't in Faves, one screen at a time: keep it, pass, or flick on."""
    found = rescue.candidates(conn, None)
    return templates.TemplateResponse(request, "rescue.html", {
        "items": found[:rescue.LIMIT], "total": len(found), "nav": "stats", "q": "",
    })


def _a_video(ref: str) -> str:
    if not (ref.isdigit() and len(ref) < 30):
        raise HTTPException(status_code=404, detail="no such video")
    return ref


@app.post("/rescue/{ref}/keep")
async def rescue_keep(request: Request, ref: str, conn: sqlite3.Connection = Depends(get_db)):
    """Keep it: looked up and saved like any link you share."""
    try:
        result = await capture(rescue.share_link(_a_video(ref)), None, conn)
    except HTTPException:
        if _wants_json(request):
            return JSONResponse({"said": "Couldn't keep that one just now."}, status_code=502)
        return RedirectResponse("/rescue", status_code=303)
    if _wants_json(request):
        return JSONResponse({"id": result["id"], "said": said(conn, result["id"], result["created"])})
    return RedirectResponse(f"/item/{result['id']}?saved=1", status_code=303)


@app.post("/rescue/{ref}/skip")
def rescue_skip(request: Request, ref: str, conn: sqlite3.Connection = Depends(get_db)):
    """Pass on it: Rescue won't ask about it again."""
    rescue.skip(conn, _a_video(ref))
    if _wants_json(request):
        return JSONResponse({"skipped": True})
    return RedirectResponse("/rescue", status_code=303)


@app.get("/missing", response_class=HTMLResponse)
def missing_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Every save Faves couldn't identify, one screen at a time: play it to
    see if it's still there, then name it or mark it gone."""
    items = db.rows_to_dicts(db.missing(conn))
    at = _an_id(request.query_params.get("at"))
    start = next((n for n, i in enumerate(items) if i["id"] == at), 0)
    return templates.TemplateResponse(request, "missing.html", {
        "items": items[start:], "total": len(items),
        "gone": conn.execute("SELECT count(*) FROM items WHERE resolve_status = ?", (db.GONE,)).fetchone()[0],
        "nav": "more", "q": "",
    })


@app.get("/missing/gone", response_class=HTMLResponse)
def gone_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """The saves you marked gone: kept, out of the way, and undoable."""
    return templates.TemplateResponse(request, "missing_gone.html", {
        "items": db.rows_to_dicts(db.gone(conn)), "nav": "more", "q": "", "total": db.count(conn),
    })


def _a_missing_save(conn: sqlite3.Connection, item_id: int):
    item = db.get_item(conn, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="no such item")
    return item


@app.post("/item/{item_id}/name")
def name_save(request: Request, item_id: int, title: str = Form(""), creator: str = Form(""),
              conn: sqlite3.Connection = Depends(get_db)):
    """You know what it is: give it a title (and who made it, if you like)."""
    item = _a_missing_save(conn, item_id)
    title, creator = title.strip()[:300], creator.strip()[:120]
    if not title:
        raise HTTPException(status_code=400, detail="a title, please")
    tags, terms = tagging.enrich(title=title, description=None, note=item["note"], transcript=None)
    db.name_item(conn, item_id, title, creator, tags, terms)
    if _wants_json(request):
        themes = db.rows_to_dicts([db.get_item(conn, item_id)])[0].get("themes") or []
        return JSONResponse({"title": title, "themes": themes,
                             "labels": [f"{looks.look(t)[2]} {t}" for t in themes]})
    return RedirectResponse("/missing", status_code=303)


@app.post("/item/{item_id}/gone")
def gone_save(request: Request, item_id: int, back: int = Form(0), conn: sqlite3.Connection = Depends(get_db)):
    """You checked and it's gone -- or, with ``back``, it isn't after all."""
    _a_missing_save(conn, item_id)
    db.mark_gone(conn, item_id, gone=not back)
    if _wants_json(request):
        return JSONResponse({"gone": not back})
    return RedirectResponse("/missing/gone" if back else "/missing", status_code=303)


@app.get("/avatar/{handle:path}")
def avatar(handle: str, conn: sqlite3.Connection = Depends(get_db)):
    """A creator's own picture, if Faves has kept one."""
    row = avatars.get(conn, handle)
    if row is None:
        raise HTTPException(status_code=404, detail="no picture")
    return Response(bytes(row["data"]), media_type=row["content_type"] or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/thumb/{item_id}")
def thumb(item_id: int, conn: sqlite3.Connection = Depends(get_db)):
    """The kept picture, or the platform's link if none has been kept yet."""
    row = thumbnails.get(conn, item_id)
    if row is not None:
        return Response(row["data"], media_type=row["content_type"], headers={
            "Cache-Control": "private, max-age=86400",
            # Belt and braces: only raster types are ever stored, but nothing
            # served from here should be able to run as a page.
            "Content-Security-Policy": "default-src 'none'",
            "X-Content-Type-Options": "nosniff",
        })
    item = db.get_item(conn, item_id)
    if item is not None and item["thumbnail_url"]:
        return RedirectResponse(item["thumbnail_url"], status_code=302)
    raise HTTPException(status_code=404, detail="no thumbnail")


# ---- keeping it in sync ------------------------------------------------------

def _on_this_mac(request: Request) -> bool:
    """True for a request from the machine the museum runs on.

    Things that should only happen at the Mac itself -- showing the password,
    signing in to Google -- check this. A phone on the wi-fi is not the Mac.
    """
    return not cloud.active(request) and _from_this_mac(request)


def _wifi_address() -> Optional[str]:
    """This machine's address on the local network, if it has one."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent; this just picks the route
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def _tailscale_address() -> Optional[str]:
    """This machine's Tailscale address (100.64.0.0/10), if Tailscale is on.

    The same no-packet trick as above, aimed at Tailscale's own resolver: the
    route to it goes out through Tailscale, so the address picked is ours there.
    Never runs the tailscale command, which can hang when it is not signed in.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("100.100.100.100", 53))
            ip = s.getsockname()[0]
    except OSError:
        return None
    first, second = (int(x) for x in ip.split(".")[:2])
    return ip if first == 100 and 64 <= second <= 127 else None


@app.get("/sync", response_class=HTMLResponse)
def sync_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Keep it in sync: exports, the watched folder, YouTube, your phone."""
    now = datetime.now(timezone.utc)
    last = watch.last_imports(conn)
    exports = []
    for platform in ("tiktok", "instagram", "youtube"):
        at = last.get(platform)
        exports.append({"platform": platform, "name": watch.NAMES[platform],
                        "days": watch._days_since(at["at"], now) if at else None,
                        "due": bool(at) and watch._days_since(at["at"], now) > watch.DUE_DAYS})
    recent = conn.execute("SELECT filename, platform, imported_at, added, detail FROM imports"
                          " ORDER BY imported_at DESC LIMIT 6").fetchall()
    port = request.url.port or 8000
    token = os.environ.get("FAVORITES_TOKEN")
    in_cloud = cloud.active(request)
    cloud_address = _cloud_address(request)
    wifi = _wifi_address() if token and not in_cloud else None
    tailscale = _tailscale_address() if token and not cloud_address else None
    return templates.TemplateResponse(request, "sync.html", {
        "exports": exports, "recent": [dict(r) | {"detail": json.loads(r["detail"] or "{}")} for r in recent],
        "folders": [str(f) for f in watch.folders_from_env()], "status": watch.STATUS,
        "google": {"configured": google_sync.configured(), "connected": google_sync.connected(conn),
                   "last": google_sync.last_sync(conn)},
        "on_mac": _on_this_mac(request), "token": token,
        "always_on": (Path.home() / "Library" / "LaunchAgents" / "app.faves.plist").exists(),
        "anywhere": cloud_address or (f"http://{tailscale}:{port}" if tailscale else None),
        "cloud": in_cloud, "address_is_cloud": bool(cloud_address),
        "at_home": f"http://{wifi}:{port}" if wifi else None,
        "flash": request.query_params.get("done", ""),
        "can_sign": shortcuts.can_sign(), "unlocked": unlocked(request),
        "shortcut_links": SHORTCUT_SLUGS, "inbox": inbox.STATUS, "inbox_path": str(inbox.path()),
        "inbox_read": _inbox_is_read(conn),
        "q": "", "total": db.count(conn),
        "missing": museum.pending_count(conn), "lookup": lookup_status(),
        "gone": conn.execute("SELECT count(*) FROM items WHERE resolve_status = ?", (db.GONE,)).fetchone()[0],
        "shortcut_ready": _shortcuts_ready(request, conn),
    })


#: The ready-made shortcuts, by the address they download from.
SHORTCUT_SLUGS = {"save-to-faves": "Save to Faves", "save-copied-link": "Save copied link",
                  "auto-save-copied-link": "Auto-save copied link"}


def _shortcut_settings(request: Request) -> tuple[str, Optional[str]]:
    """The address and password a shortcut made for this request carries.

    The cloud copy always offers its main address, never the one a page was
    opened on: that is what the Mac signed for, and a preview's address goes
    away.
    """
    address = cloud.address() if cloud.active(request) else _phone_address(request)
    return address, os.environ.get("FAVORITES_TOKEN") or None


def _shortcuts_ready(request: Request, conn: sqlite3.Connection) -> dict[str, bool]:
    """Which shortcuts this device can install right now, by slug."""
    if not unlocked(request):
        return dict.fromkeys(SHORTCUT_SLUGS, False)
    if not cloud.active(request):
        return dict.fromkeys(SHORTCUT_SLUGS, shortcuts.can_sign())
    address, password = _shortcut_settings(request)
    ready = {}
    for slug, name in SHORTCUT_SLUGS.items():
        have = shortcuts.stored(conn, slug)
        ready[slug] = bool(have) and have[1] == shortcuts.fingerprint(name, address, password)
    return ready


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """A new or restored phone, working in a minute: signed in, the Home
    Screen icon, and the shortcuts -- with no Mac nearby."""
    last = conn.execute(
        "SELECT id, title, canonical_url, saved_at FROM items WHERE source = 'share'"
        " ORDER BY saved_at DESC, id DESC LIMIT 1").fetchone()
    return templates.TemplateResponse(request, "setup.html", {
        "ready": _shortcuts_ready(request, conn), "signed_in": unlocked(request),
        "has_password": bool(os.environ.get("FAVORITES_TOKEN")),
        "cloud": cloud.active(request), "on_mac": _on_this_mac(request),
        "last_share": dict(last) if last else None,
        "q": "", "total": db.count(conn), "nav": "setup",
    })


def _ago(iso: Optional[str], now: datetime) -> str:
    """``2026-11-11T09:00:00+00:00`` -> "4 minutes ago", "yesterday", "12 days ago"."""
    try:
        then = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "a while ago"
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    seconds = max(0, int((now - then).total_seconds()))
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} minutes ago"
    if seconds < 2 * 3600:
        return "an hour ago"
    if seconds < 86400:
        return f"{seconds // 3600} hours ago"
    days = seconds // 86400
    return "yesterday" if days == 1 else f"{days} days ago"


#: A Mac that hasn't checked in for this long is worth a word.
MAC_QUIET_AFTER = timedelta(days=2)


def _connections(request: Request, conn: sqlite3.Connection, now: datetime) -> list[tuple[str, list[dict]]]:
    """Everything that feeds the library, one row each: a status in words,
    and a button only where something needs you.

    A row's ``state`` is "ok", "need" (something for you to do) or "idle"
    (nothing wrong, nothing set up either).
    """
    def row(key, name, state, status, href, action=None):
        return {"key": key, "name": name, "state": state, "status": status, "href": href, "action": action}

    last_share = conn.execute(
        "SELECT saved_at FROM items WHERE source = 'share' ORDER BY saved_at DESC LIMIT 1").fetchone()
    phone = (row("phone", "This phone", "ok", f"Last save from a phone {_ago(last_share[0], now)}", "/setup")
             if last_share else
             row("phone", "This phone", "need", "Nothing saved from a phone yet", "/setup", ("Set it up", "/setup")))

    if cloud.active(request):
        seen = db.get_meta(conn, MAC_SEEN)
        if not seen:
            mac = row("mac", "Your Mac", "need", "Hasn't checked in yet: open Faves there (start.command)", "/sync#folder")
        else:
            try:
                then = datetime.fromisoformat(seen.replace("Z", "+00:00"))
                quiet = now - (then if then.tzinfo else then.replace(tzinfo=timezone.utc)) > MAC_QUIET_AFTER
            except ValueError:
                quiet = True
            mac = (row("mac", "Your Mac", "need", f"Last checked in {_ago(seen, now)}: open Faves there to catch up", "/sync#folder")
                   if quiet else row("mac", "Your Mac", "ok", f"Checked in {_ago(seen, now)}", "/sync#folder"))
    elif db.on_postgres():
        mac = row("mac", "This Mac", "ok", "Keeping the cloud copy filled in", "/sync#folder")
    else:
        mac = row("mac", "Your Mac", "ok", "Your library lives here", "/sync#folder")

    last = watch.last_imports(conn)
    google = google_sync.connected(conn)
    apps = []
    for platform in ("tiktok", "instagram", "youtube"):
        name = watch.NAMES[platform]
        if platform == "youtube" and google:
            synced = google_sync.last_sync(conn) or {}
            when = f": last {_ago(synced['at'], now)}" if synced.get("at") else ""
            apps.append(row(platform, name, "ok", f"Playlists sync every day{when}", "/sync#youtube"))
            continue
        at = last.get(platform)
        if not at:
            apps.append(row(platform, name, "idle", "No export added yet", "/sync#exports", ("How", "/sync#exports")))
            continue
        days = watch._days_since(at["at"], now)
        when = "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago"
        if days > watch.DUE_DAYS:
            apps.append(row(platform, name, "need", f"Last export {when}: time for a new one", "/sync#exports",
                            ("Get one", "/sync#exports")))
        else:
            apps.append(row(platform, name, "ok", f"Export added {when}", "/sync#exports"))

    total, missing = db.count(conn), museum.pending_count(conn)
    if not total:
        details = row("details", "Titles and pictures", "idle", "Nothing saved yet", "/sync#details")
    elif not missing:
        details = row("details", "Titles and pictures", "ok", f"All {total} found", "/sync#details")
    else:
        details = row("details", "Titles and pictures", "idle",
                      f"{total - missing} found · {missing} missing (deleted or private videos stay that way)",
                      "/sync#details", ("Look", "/sync#details"))
    library = row("library", "Your library", "ok",
                  "In your own cloud database" if db.on_postgres() else "On this Mac, in one file", "/sync")
    return [("", [phone, mac]), ("Your apps", apps), ("Behind the scenes", [details, library])]


@app.get("/connections", response_class=HTMLResponse)
def connections_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Connections: your phone, your Mac, your exports and the rest, one row
    each, with a button only where something needs you. Keep it in sync
    (/sync) holds the details and the how-tos."""
    groups = _connections(request, conn, datetime.now(timezone.utc))
    return templates.TemplateResponse(request, "connections.html", {
        "groups": groups, "needs": sum(r["state"] == "need" for _, rows in groups for r in rows),
        "q": "", "total": db.count(conn), "nav": "connections",
    })


@app.get("/counts", response_class=HTMLResponse)
def counts_page(request: Request, days: int = 28, conn: sqlite3.Connection = Depends(get_db)):
    """Which pages you open, and how often: the private count (favorites.counts)."""
    days = days if days in (7, 28, 90) else 28
    rows, first, active = counts.since(conn, days)
    return templates.TemplateResponse(request, "counts.html", {
        "rows": rows, "first": first, "active": active, "days": days,
        "q": "", "total": db.count(conn), "nav": "connections",
    })


def _cloud_address(request: Request) -> Optional[str]:
    """The cloud copy's address, once the library is in the cloud: what a phone
    should use from anywhere, Mac awake or not. None while it's on the Mac."""
    if cloud.active(request):
        return f"https://{request.url.hostname}"
    if db.on_postgres():
        return cloud.address()
    return None


def _phone_address(request: Request) -> str:
    """The address a phone should use for Faves: the cloud's once the library
    is there, else Tailscale's when it is on (it works anywhere), else the one
    this request came in on, else the wi-fi one."""
    in_the_cloud = _cloud_address(request)
    if in_the_cloud:
        return in_the_cloud
    port = request.url.port or 8000
    tailscale = _tailscale_address()
    if tailscale:
        return f"http://{tailscale}:{port}"
    host = request.url.hostname or ""
    if host not in ("localhost", "127.0.0.1", "::1", ""):
        return f"{request.url.scheme}://{host}:{port}"
    wifi = _wifi_address()
    return f"http://{wifi}:{port}" if wifi else f"http://localhost:{port}"


@app.get("/shortcuts/{slug}.shortcut")
async def shortcut_file(slug: str, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """A ready-made shortcut for the phone, with the address and password in it.

    Only for a device that is unlocked (signed in, or the Keep page remembers
    the password), because the file carries the password. The Mac signs one
    on the spot; the cloud copy offers the one the Mac left in the library.
    """
    name = SHORTCUT_SLUGS.get(slug)
    if name is None:
        raise HTTPException(status_code=404, detail="no such shortcut")
    if not unlocked(request):
        raise HTTPException(status_code=401, detail="Unlock this phone on the Keep page first.")
    address, password = _shortcut_settings(request)
    if cloud.active(request):
        have = await run_in_threadpool(shortcuts.stored, conn, slug)
        if not have or have[1] != shortcuts.fingerprint(name, address, password):
            return Response("Faves on your Mac prepares this shortcut. Open Faves there "
                            "(double-click start.command), leave it a minute, then try again.",
                            status_code=503, media_type="text/plain; charset=utf-8")
        data = have[0]
    else:
        try:
            data = await run_in_threadpool(shortcuts.signed, name, address, password)
        except shortcuts.CannotSign as exc:
            return Response(f"{exc}\n\nThe Keep it in sync page has the steps to build it yourself.",
                            status_code=503, media_type="text/plain; charset=utf-8")
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}.shortcut"'})


@app.post("/sync/scan")
async def sync_scan():
    """Look in the watched folder now, instead of waiting a minute."""
    found = await run_in_threadpool(_scan_now)
    if any(f.added for f in found):
        asyncio.create_task(_fill_in())
    return RedirectResponse("/sync?done=scanned#folder", status_code=303)


@app.post("/sync/snooze")
def sync_snooze(platform: str = Form(""), next: str = Form("/"),
                conn: sqlite3.Connection = Depends(get_db)):
    watch.snooze(conn, platform)
    return RedirectResponse(_back(next, "/"), status_code=303)


def _mac_only(request: Request) -> None:
    if not _on_this_mac(request):
        raise HTTPException(status_code=403, detail="do this on the Mac Faves runs on")


#: "Look them up again" on this Mac: whether it is running, how far it has
#: got (``done`` of ``total``, ``found`` so far), and how the last one went.
LOOKUP: dict = {"running": False, "last": None, "done": 0, "total": 0, "found": 0, "started": None}


def _lookup_begun() -> None:
    LOOKUP.update(running=True, done=0, total=0, found=0, started=time.monotonic())


def _lookup_progress(done: int, total: int, found: int) -> None:
    LOOKUP.update(done=done, total=total, found=found)


def _time_left(seconds: Optional[int]) -> str:
    if seconds is None:
        return ""
    if seconds < 60:
        return "under a minute left"
    minutes = round(seconds / 60)
    return f"about {minutes} minute{'' if minutes == 1 else 's'} left"


def lookup_status() -> dict:
    """What the "Look them up again" bar shows: how far it has got, in words
    and as a share, and roughly how long is left from the pace so far."""
    running, last = LOOKUP.get("running", False), LOOKUP.get("last")
    done, total, found = LOOKUP.get("done", 0), LOOKUP.get("total", 0), LOOKUP.get("found", 0)
    left = None
    if running and total and done >= 3 and LOOKUP.get("started") is not None:
        left = round((time.monotonic() - LOOKUP["started"]) / done * (total - done))
    if running and not total:
        words = "Looking them up now…"
    elif running:
        words = " · ".join(filter(None, [f"Checked {done} of {total}", f"found {found}", _time_left(left)]))
    elif last:
        words = f"Done: found {last['resolved']} of {last['attempted']}."
    else:
        words = ""
    return {"running": running, "done": done, "total": total, "found": found, "left_seconds": left,
            "percent": round(100 * done / total) if total else 0, "words": words, "last": last,
            "last_ago": _ago(last["at"], datetime.now(timezone.utc)) if last else ""}


def _look_again() -> None:
    """Give every save still missing its details another try.

    One that failed three times is otherwise never asked about again -- right
    for a deleted video, wrong when the failure was the platform changing what
    it shares, as TikTok's oEmbed did.
    """
    conn = db.connect()
    try:
        conn.execute(f"UPDATE items SET resolve_attempts = 0 WHERE {db.MISSING}")
        conn.commit()
    finally:
        conn.close()


async def _look_up_again() -> None:
    _lookup_begun()
    try:
        conn = db.connect()
        try:
            result = await backfill.run(conn, None, quiet=True, progress=_lookup_progress)
        finally:
            conn.close()
        LOOKUP["last"] = {**result, "at": db.now_iso()}
    finally:
        LOOKUP["running"] = False


@app.post("/sync/lookup")
async def sync_lookup(request: Request):
    """Look up the saves still missing a title once more, in the background.

    The Mac's job: a few hundred lookups outlast a cloud request's minute.
    """
    _mac_only(request)
    if not LOOKUP["running"]:
        await run_in_threadpool(_look_again)
        _lookup_begun()  # before the task starts, so a second press waits
        asyncio.create_task(_look_up_again())
    return RedirectResponse("/sync?done=looking#details", status_code=303)


@app.get("/sync/lookup/status")
def sync_lookup_status():
    """How far "Look them up again" has got, for the page's progress bar."""
    return JSONResponse(lookup_status())


@app.post("/sync/youtube/connect")
def youtube_connect(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    _mac_only(request)
    if not google_sync.configured():
        return RedirectResponse("/sync#youtube", status_code=303)
    port = request.url.port or 8000
    return RedirectResponse(
        google_sync.start(conn, f"http://localhost:{port}/sync/youtube/callback"), status_code=303)


@app.get("/sync/youtube/callback")
async def youtube_callback(request: Request, code: str = "", state: str = "", error: str = "",
                           conn: sqlite3.Connection = Depends(get_db)):
    _mac_only(request)
    if error or not code:
        return RedirectResponse("/sync?done=youtube-cancelled#youtube", status_code=303)
    try:
        await google_sync.finish(conn, code, state)
        result = await google_sync.sync(conn)
    except (PermissionError, httpx.HTTPError, google_sync.NotConnected):
        return RedirectResponse("/sync?done=youtube-failed#youtube", status_code=303)
    if result["added"]:
        asyncio.create_task(_fill_in())
    return RedirectResponse("/sync?done=youtube-connected#youtube", status_code=303)


@app.post("/sync/youtube/now")
async def youtube_now(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    _mac_only(request)
    try:
        result = await google_sync.sync(conn)
    except (httpx.HTTPError, google_sync.NotConnected):
        return RedirectResponse("/sync?done=youtube-failed#youtube", status_code=303)
    if result["added"]:
        asyncio.create_task(_fill_in())
    return RedirectResponse("/sync?done=youtube-synced#youtube", status_code=303)


@app.post("/sync/youtube/disconnect")
async def youtube_disconnect(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    _mac_only(request)
    await google_sync.disconnect(conn)
    return RedirectResponse("/sync?done=youtube-disconnected#youtube", status_code=303)


@app.get("/healthz")
def healthz(request: Request):
    if cloud.active(request):
        # Open to anyone, so it says whether the cloud copy is set up -- and
        # nothing about the library itself.
        return {"ok": not cloud.missing(), "cloud": True, "missing": cloud.missing(),
                "version": os.environ.get("VERCEL_GIT_COMMIT_SHA") or None}
    conn = db.connect()
    try:
        items = db.count(conn)
    finally:
        conn.close()
    return {
        "ok": True,
        "items": items,
        "transcripts_enabled": transcript.available(),
        # The code this server started with (start.command sets it), so a
        # double-click can tell a running Faves is behind an update.
        "version": os.environ.get("FAVES_VERSION") or None,
    }


@app.get("/extension.zip")
def extension_zip():
    """The Chrome extension, zipped, so any computer can install it from here.

    It carries no secrets: the address and password are typed into it once
    it is installed. Unzipped, it is one folder, ``faves-extension``.
    """
    folder = HERE / "extension"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(folder.rglob("*")):
            if f.is_file() and not f.name.startswith("."):
                z.write(f, "faves-extension/" + f.relative_to(folder).as_posix())
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": "attachment; filename=faves-extension.zip"})


@app.get("/manifest.webmanifest")
def manifest():
    """Declares the app as an Android share target.

    Once the page is installed to the home screen, this is what puts it in the
    system share sheet -- the Android half of the capture story, with no store
    listing and no native build.
    """
    return JSONResponse({
        "name": "Faves",
        "short_name": "Faves",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#eee8fc",
        "theme_color": "#eee8fc",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            {"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"},
        ],
        "share_target": {
            "action": "/share-target",
            "method": "GET",
            "params": {"title": "title", "text": "text", "url": "url"},
        },
    }, media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    """A service worker exists only because installability requires one."""
    return Response("self.addEventListener('fetch', () => {});\n",
                    media_type="application/javascript")
