"""The web app: a search page whose results fill in live, a lookup for email
addresses and phone numbers, a brand report, and the daily health check's
findings.

Run it with ``footprint/start.command`` (double-click on a Mac) or::

    uvicorn footprint.app:app --port 8010

It listens on this computer only. Results stream to the page as Server-Sent
Events: one ``result`` per site as it answers, ``details`` as public profiles
are read, then ``match`` and ``timezone`` once everything is in. After that
Footprint follows the links people published (:mod:`footprint.pivot`):
``pivot_start``, ``pivot_result``, ``pivot_details``, ``match`` and ``timezone``
again if they changed, and ``graph``.

A brand report ends with ``changes`` when its website is on the Watchlist.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import (brand, casefile, check, health, lookup, manifest, match, pagedata, pagefetch, people, pivot, podcasts, registries, semantic, similar,
               store, tiers, watchlist)
from . import phone as phone_mod
from . import profile as profile_mod
from .timezone import hint as time_hint

logger = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(HERE / "templates"))

DETAILS_WAIT = 25.0
BULK_LIMIT = 25      # usernames in one bulk search
BULK_AT_ONCE = 3


class NoSearchesInTheLog(logging.Filter):
    """The server prints each address it is asked for. After the ``?`` come the names,
    emails and phone numbers being looked up, so that part is left out."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(a.split("?", 1)[0] + "?…" if isinstance(a, str) and a.startswith("/") and "?" in a
                                else a for a in record.args)
        return True


class NoMessagesInCrashes(logging.Filter):
    """The server's own crash report, cut down the way :func:`_log_crash` does."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.exc_info, tuple) and record.exc_info[1] is not None:
            record.msg, record.args = _crash(record.getMessage().strip(), record.exc_info[1]), ()
            record.exc_info = record.exc_text = None
        return True


QUIET_LOG = NoSearchesInTheLog()
QUIET_CRASHES = NoMessagesInCrashes()


def _crash(what: str, exc: BaseException) -> str:
    """Where it broke and the kind of error, not its message: that can quote the name
    or email being looked up. The page still shows the message."""
    return f"{what}: {type(exc).__name__}\n" + "".join(traceback.format_tb(exc.__traceback__))


def _log_crash(what: str, exc: BaseException) -> None:
    logger.error("%s", _crash(what, exc))


def _background_crash(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    """A background step that failed with nobody waiting for it. Python would print
    the whole error, message included."""
    exc = context.get("exception")
    if exc is not None:
        _log_crash("background step failed", exc)
    else:
        logger.error("background step: %s", context.get("message"))


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def _slug(report: dict) -> str:
    """A report's name for a file."""
    name = report["brand"]["name"] or report["brand"]["domain"]
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "brand"


def create_app(*, sites: Optional[dict] = None, client: Optional[httpx.AsyncClient] = None,
               conn: Optional[sqlite3.Connection] = None, auto_health: bool = True) -> FastAPI:
    """The app. Tests pass their own site list, client and database."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Here, not in start.command, so it holds however Footprint is started.
        logging.getLogger("uvicorn.access").addFilter(QUIET_LOG)
        logging.getLogger("uvicorn.error").addFilter(QUIET_CRASHES)
        asyncio.get_running_loop().set_exception_handler(_background_crash)
        own_client = client is None
        st = app.state
        st.client = client or httpx.AsyncClient(
            limits=httpx.Limits(max_connections=check.CONCURRENCY + 20, max_keepalive_connections=20))
        st.web = client or pagefetch.client()  # for addresses found in people's bios
        st.conn = conn or store.connect()
        st.daily = health.Daily()
        st.auto_health = auto_health
        st.load_error = None
        if sites is not None:
            st.sites = sites
        else:
            try:
                st.sites = await manifest.load(st.client)
            except RuntimeError as exc:
                st.sites, st.load_error = {}, str(exc)
        if st.sites and auto_health:
            st.daily.start(st.sites, st.conn, st.client)
        if auto_health:  # the real app, not a test
            pagedata.off_the_loop_later(pagedata.warm_up)
        try:
            yield
        finally:
            if st.daily.task is not None and not st.daily.task.done():
                st.daily.task.cancel()
            if own_client:
                await st.client.aclose()
                await st.web.aclose()
            if conn is None:
                st.conn.close()

    app = FastAPI(title="Footprint", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    def status(request: Request) -> dict:
        st = request.app.state
        last = st.daily.last(st.conn)
        counts = last.get("counts") or {}
        working = sum(v for k, v in counts.items() if k in check.USABLE)
        set_aside = sum(v for k, v in counts.items() if k not in check.USABLE and k != "untested")
        return dict(sites=len(st.sites), big=sum(1 for k in st.sites if tiers.is_big(k)),
                    working=working, set_aside=set_aside, tested=working + set_aside,
                    last_run=last.get("last_run"), running=st.daily.progress.running,
                    progress=st.daily.progress.to_dict(), load_error=st.load_error)

    def maybe_health(request: Request) -> None:
        st = request.app.state
        if st.sites and st.auto_health:
            st.daily.start(st.sites, st.conn, st.client)

    # ------------------------------------------------------------- pages --

    @app.get("/healthz")
    async def healthz():
        """For start.command: is the server up yet?"""
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request, u: str = ""):
        if lookup.kind(u) in ("email", "phone"):
            return RedirectResponse("/lookup?" + urlencode({"q": u.strip()}), status_code=303)
        return templates.TemplateResponse(request, "search.html",
                                          dict(status=status(request), page="search", u=u))

    @app.get("/lookup", response_class=HTMLResponse)
    async def lookup_page(request: Request, q: str = ""):
        if lookup.kind(q) == "username":
            return RedirectResponse("/?" + urlencode({"u": q.strip().lstrip("@")}), status_code=303)
        return templates.TemplateResponse(request, "lookup.html", dict(
            status=status(request), page="lookup", q=q, region=phone_mod.default_region(),
            breach_check=lookup.BREACH_CHECK))

    @app.get("/brand", response_class=HTMLResponse)
    async def brand_page(request: Request, watch: str = ""):
        # ?watch= fills the form in from the Watchlist and starts the report.
        again = next((w for w in store.watches(request.app.state.conn) if w["id"] == watch), None)
        return templates.TemplateResponse(request, "brand.html", dict(status=status(request), page="brand",
                                                                      again=again))

    # --------------------------------------------------------- watchlist --

    def from_this_page(request: Request) -> None:
        """Another website open in the browser can send forms here too: refuse those."""
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "That request came from another website")

    @app.get("/watchlist", response_class=HTMLResponse)
    async def watchlist_page(request: Request):
        conn = request.app.state.conn
        rows = [w | {"looks": store.looks(conn, w["id"])} for w in store.watches(conn)]
        return templates.TemplateResponse(request, "watchlist.html", dict(
            status=status(request), page="watchlist", rows=rows))

    @app.post("/watchlist/track/{report_id}")
    async def track(request: Request, report_id: str):
        from_this_page(request)
        conn = request.app.state.conn
        report = store.load_report(conn, report_id)
        if report is None:
            raise HTTPException(404, "No such report")
        watch = watchlist.track(conn, report)
        if watch is None:
            raise HTTPException(409, "The website couldn't be read, so there is nothing to compare with later")
        return JSONResponse({"watch": watch})

    @app.post("/watchlist/{watch}/stop")
    async def stop_tracking(request: Request, watch: str):
        from_this_page(request)
        store.remove_watch(request.app.state.conn, watch)
        return RedirectResponse("/watchlist", status_code=303)

    @app.get("/health", response_class=HTMLResponse)
    async def health_page(request: Request, state: str = ""):
        st = request.app.state
        rows = []
        speeds = store.speeds(st.conn)
        h = store.health(st.conn)
        for site in sorted(st.sites.values(), key=lambda s: (tiers.rank(s.key), s.name.casefold())):
            if site.nsfw:
                continue  # not health-checked, and not listed on a page that may be on a work screen
            site_state, detail = health.site_state(site, h.get(site.key))
            probe, _ = check.choose_probe(site, h.get(site.key))
            checked = max((r["checked_at"] for r in (h.get(site.key) or {}).values()), default=None)
            sp = speeds.get(site.key)
            rows.append(dict(key=site.key, name=site.name, state=site_state, detail=detail,
                             recipe=probe.source if probe else "—", big=tiers.is_big(site.key),
                             two_sided=bool(probe and probe.two_sided), checked=checked,
                             typical_ms=sp.typical_ms if sp else None,
                             timeout=sp.timeout if sp else store.DEFAULT_TIMEOUT,
                             slow=bool(sp and sp.slow_lane), nsfw=site.nsfw))
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
        if state:
            rows = [r for r in rows if r["state"] == state]
        return templates.TemplateResponse(request, "health.html", dict(
            status=status(request), page="health", rows=rows, counts=counts, state=state,
            states=health.STATES))

    @app.post("/health/run")
    async def health_run(request: Request):
        st = request.app.state
        if st.sites:
            st.daily.start(st.sites, st.conn, st.client, force=True)
        return RedirectResponse("/health", status_code=303)

    @app.get("/health/progress")
    async def health_progress(request: Request):
        return JSONResponse(status(request))

    # ------------------------------------------------------------ search --

    @app.get("/search/stream")
    async def search_stream(request: Request, u: str = Query(..., min_length=1, max_length=100),
                            scope: str = "big", nsfw: int = 0, similar_names: int = 0, podcast_search: int = 0,
                            published: int = 0,
                            name: str = Query("", max_length=80), place: str = Query("", max_length=80),
                            other: str = Query("", max_length=200)):
        st = request.app.state
        username = u.strip().lstrip("@")
        if not username or re.search(r"[\s/?#]", username):
            raise HTTPException(400, "A username can't contain spaces, slashes, ? or #")
        maybe_health(request)
        big_only = scope != "all"
        planned = check.plan(username, st.sites, st.conn, big_only=big_only, include_nsfw=bool(nsfw))
        clues = people.Clues(name.strip(), place.strip(), other.strip())

        async def events() -> AsyncIterator[str]:
            queue: asyncio.Queue = asyncio.Queue()
            profiles: dict[str, profile_mod.Profile] = {}
            asked: dict[str, str] = {}
            counts: dict[str, int] = {}
            started = time.monotonic()

            async def details(r: check.Result) -> None:
                p = await profile_mod.fetch(r.site, r.name, username, r.url, st.client)
                if p.doubt:  # the page itself says there is no such account
                    counts["found"] -= 1
                    counts["unclear"] = counts.get("unclear", 0) + 1
                    await queue.put(("doubt", dict(site=r.site, name=r.name, reason=p.doubt)))
                    return
                await match.fingerprint(p, st.client)
                profiles[p.key] = p
                await queue.put(("details", p.for_a_person()))

            async def compare(found: list[profile_mod.Profile], pivoted: Optional[pivot.Pivot] = None,
                              meaning: Optional[dict] = None) -> dict:
                assessment = match.assess(found, match.Context(
                    pages=pivoted.listings() if pivoted else [], meaning=meaning or {}))
                await queue.put(("match", assessment))
                group = [p for p in found if p.key in set(assessment["main"])] or found
                times = [t for p in group for t in p.post_times]
                platforms = [p.name for p in group if p.post_times]
                if pivoted and (blog := pivoted.blog_times(p.key for p in group)):
                    times, platforms = times + blog, platforms + ["their own site"]
                await queue.put(("timezone", time_hint(times, platforms).for_a_person()))
                return assessment

            async def produce() -> None:
                tasks: list[asyncio.Task] = []
                try:
                    async for r in check.search(username, st.sites, st.client, conn=st.conn,
                                                big_only=big_only, include_nsfw=bool(nsfw)):
                        counts[r.status] = counts.get(r.status, 0) + 1
                        asked[profile_mod.account_key(r.site, username)] = r.status
                        await queue.put(("result", r.to_dict()))
                        if r.status == "found":
                            tasks.append(asyncio.create_task(details(r)))
                    searched = round(time.monotonic() - started, 1)
                    await queue.put(("searched", dict(seconds=searched, counts=counts)))
                    if tasks:
                        _, late = await asyncio.wait(tasks, timeout=DETAILS_WAIT)
                        for t in late:
                            t.cancel()
                    found = list(profiles.values())
                    await compare(found)
                    pivoted = pivot.Pivot(found, st.sites, st.client, web=st.web, conn=st.conn, asked=asked,
                                          name=username, include_nsfw=bool(nsfw))
                    async for event in pivoted.run():
                        await queue.put(event)
                    everyone = found + pivoted.profiles
                    assessment = await compare(everyone, pivoted)
                    meaning = await semantic.shared_meaning(
                        everyone, st.client, match.Context(pages=pivoted.listings()))
                    if meaning:
                        assessment = await compare(everyone, pivoted, meaning)
                    await queue.put(("graph", pivoted.graph(assessment["pairs"])))
                    sorted_out = people.sort(everyone, assessment, clues)
                    await queue.put(("people", sorted_out))
                    if podcast_search:
                        await queue.put(("podcasts_start", {}))
                        them = set(sorted_out["them"])
                        who = podcasts.person(username, [p for p in everyone if p.key in them], clues.name, st.sites)
                        await queue.put(("podcasts", await podcasts.for_person(who, st.client, st.web)))
                    if published:
                        await queue.put(("published_start", {}))
                        them, said = registries.one_person(sorted_out)
                        maker = registries.person(username, [p for p in everyone if p.key in them], clues.name,
                                                  st.sites, pivoted.pages)
                        maker.notes = said
                        await queue.put(("published", await registries.find(maker, st.client)))
                    if similar_names:
                        await queue.put(("similar_start", {}))

                        async def tell(done: int, of: int) -> None:
                            await queue.put(("similar_progress", dict(done=done, of=of)))
                        answered = {k for k, s in asked.items() if s in ("found", "not_found")} | {
                            k for k, r in pivoted.results.items() if r.status in ("found", "not_found")}
                        await queue.put(("similar", await similar.find(
                            username, similar.who(everyone, sorted_out), clues, st.sites, st.client, st.conn,
                            answered | {p.key for p in everyone}, pivoted=pivoted, tell=tell)))
                    await queue.put(("done", dict(seconds=round(time.monotonic() - started, 1),
                                                  searched=searched, counts=counts)))
                except Exception as exc:  # tell the page rather than hang it
                    _log_crash("search failed", exc)
                    await queue.put(("failed", dict(message=str(exc))))
                finally:
                    await queue.put(None)

            yield _sse("start", dict(username=username, total=len(planned), scope=scope,
                                     big=[dict(site=p.site.key, name=p.site.name)
                                          for p in planned if p.lane == "big"]))
            worker = asyncio.create_task(produce())
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    yield _sse(*item)
            finally:
                worker.cancel()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # -------------------------------------------------------------- bulk --

    @app.get("/bulk", response_class=HTMLResponse)
    async def bulk_page(request: Request):
        return templates.TemplateResponse(request, "bulk.html", dict(
            status=status(request), page="bulk", limit=BULK_LIMIT))

    @app.get("/bulk/stream")
    async def bulk_stream(request: Request, u: str = Query(..., min_length=1, max_length=4000)):
        """Many usernames on the big platforms, a few at a time. Only the yes/no
        check: no profiles are read, and nothing is kept."""
        st = request.app.state
        names = list(dict.fromkeys(n.lstrip("@") for n in re.split(r"[\s,;]+", u) if n.lstrip("@")))
        if not names or len(names) > BULK_LIMIT or any(re.search(r"[/?#]", n) or len(n) > 100 for n in names):
            raise HTTPException(400, f"Give 1 to {BULK_LIMIT} usernames, without slashes, ? or #")
        maybe_health(request)

        async def events() -> AsyncIterator[str]:
            queue: asyncio.Queue = asyncio.Queue()
            gate = asyncio.Semaphore(BULK_AT_ONCE)

            async def one(name: str) -> None:
                async with gate:
                    rows = [r async for r in check.search(name, st.sites, st.client, conn=st.conn, big_only=True)]
                rows.sort(key=lambda r: tiers.rank(r.site))
                await queue.put(("name", dict(
                    username=name, unclear=sum(r.status == "unclear" for r in rows),
                    free=sum(r.status == "not_found" for r in rows),
                    found=[dict(site=r.site, name=r.name, url=r.url, confidence=r.confidence)
                           for r in rows if r.status == "found"])))

            async def produce() -> None:
                results = await asyncio.gather(*(one(n) for n in names), return_exceptions=True)
                bad = next((r for r in results if isinstance(r, Exception)), None)
                if bad:
                    _log_crash("bulk search failed", bad)
                    await queue.put(("failed", dict(message=str(bad))))
                else:
                    await queue.put(("done", {}))
                await queue.put(None)

            yield _sse("start", dict(names=names))
            worker = asyncio.create_task(produce())
            try:
                while (item := await queue.get()) is not None:
                    yield _sse(*item)
            finally:
                worker.cancel()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------ lookup --

    @app.get("/lookup/stream")
    async def lookup_stream(request: Request, q: str = Query(..., min_length=1, max_length=200)):
        st = request.app.state
        if lookup.kind(q) not in ("email", "phone"):
            raise HTTPException(400, "Look up takes an email address or a phone number")

        async def events() -> AsyncIterator[str]:
            try:
                async for kind, data in lookup.run(q, st.sites, st.client, web=st.web, conn=st.conn):
                    yield _sse(kind, data)
            except Exception as exc:  # tell the page rather than hang it
                _log_crash("lookup failed", exc)
                yield _sse("failed", dict(message=str(exc)))

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------- brand --

    @app.get("/brand/stream")
    async def brand_stream(request: Request, name: str = "", site: str = Query(..., min_length=3),
                           handles: str = Query(..., min_length=1), scope: str = "big"):
        st = request.app.state
        maybe_health(request)
        handle_list = [h for h in re.split(r"[,\s]+", handles) if h.strip().lstrip("@")][:5]

        async def events() -> AsyncIterator[str]:
            try:
                async for kind, data in brand.run(name.strip(), handle_list, site.strip(), st.sites,
                                                  st.client, st.conn, big_only=scope != "all", web=st.web):
                    yield _sse(kind, data)
            except Exception as exc:
                _log_crash("brand report failed", exc)
                yield _sse("failed", dict(message=str(exc)))

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/brand/report/{report_id}.json")
    async def report_json(request: Request, report_id: str):
        data = store.load_report(request.app.state.conn, report_id)
        if data is None:
            raise HTTPException(404, "No such report")
        return JSONResponse(data)

    @app.get("/brand/report/{report_id}.md")
    async def report_case_file(request: Request, report_id: str):
        data = store.load_report(request.app.state.conn, report_id)
        if data is None:
            raise HTTPException(404, "No such report")
        return Response(casefile.build(data), media_type="text/markdown; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{_slug(data)}-case-file.md"'})

    @app.post("/brand/report/{report_id}/check")
    async def check_answer(request: Request, report_id: str):
        """What an AI said about the case file, checked against it. Nothing is kept."""
        from_this_page(request)
        data = store.load_report(request.app.state.conn, report_id)
        if data is None:
            raise HTTPException(404, "No such report")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > casefile.MAX_ANSWER:
                raise HTTPException(413, "That answer is too long to check")
        return JSONResponse(await asyncio.to_thread(casefile.check_answer, body.decode("utf-8", "replace"), data))

    @app.get("/brand/report/{report_id}", response_class=HTMLResponse)
    async def report_html(request: Request, report_id: str, download: int = 0,
                          same_as: Optional[list[str]] = Query(None)):
        data = store.load_report(request.app.state.conn, report_id)
        if data is None:
            raise HTTPException(404, "No such report")
        if same_as is not None:
            # Only addresses the report itself found can be chosen.
            allowed = {r["url"] for r in data["rows"]}
            data["same_as"] = [u for u in same_as if u in allowed]
            data["jsonld"] = brand.jsonld(data["brand"]["name"], data["brand"]["website"], data["same_as"])
        resp = templates.TemplateResponse(request, "report.html", dict(r=data))
        if download:
            resp.headers["Content-Disposition"] = f'attachment; filename="{_slug(data)}-report.html"'
        return resp

    return app


app = create_app()
