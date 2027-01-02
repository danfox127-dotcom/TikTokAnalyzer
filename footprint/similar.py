"""Other usernames the same person might use, checked on the big platforms.

:mod:`footprint.aliases` says which names to try. Trying names mostly finds other
people, so an account only counts when something on it ties it to the person:

- under a name **they are known to use**: a score of 30 or more against one of their
  accounts, or a fit with what the searcher already knows;
- under a **guessed** name: that, *and* something harder to share by chance. Their
  account links to it, both use the same page or the same whole photo, it is proven, or it links to
  them and the rest makes it very likely. Without that it is a ``maybe``, shown apart.

A clue never outweighs a different name: such an account is at most a ``maybe``, with
the difference shown. A university's or a government's front page ties nobody together.

**One step further.** An account that is very likely theirs, by a link from them, a page
shown to be their own or a proof, is then treated as one of theirs, once. Everything
found is compared with it too, and up to three accounts it links to are checked. Only
when one of those is very likely the same person is its name tried elsewhere.

Nothing is kept, and accounts that couldn't be tied to anyone are only counted.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Optional

import httpx

from . import aliases, check, match, people, pivot, profile
from .aliases import Alias
from .manifest import Site

CONCURRENCY = 40
PER_SITE = 3
BUDGET = 40.0        # seconds for the first round
STEP_BUDGET = 12.0   # and for the step further
TIMEOUT = 6.0
MAX_STEP = 3
GIVE_UP = 4          # answers in a row that were no answer: leave that site alone


@dataclass
class Tie:
    """The best there is between an account and the person."""
    score: int = 0
    firm: bool = False      # more than a likeness: a link, page, photo or proof
    inbound: bool = False   # the only link is from the new account, which anyone can write
    leads: bool = False     # firm enough to look one step further from
    clash: bool = False     # two different full names
    reasons: tuple[str, ...] = ()
    account: str = ""       # which of the person's accounts this is about


def _institution(url_key: str) -> bool:
    """A front page thousands of people link to: columbia.edu, ox.ac.uk, nasa.gov."""
    return bool(re.search(r"\.(?:edu|gov|mil|ac|int)(?:\.[a-z]{2})?$", url_key.partition("/")[0]))


def _shared_page(a: profile.Profile, p: profile.Profile, context: match.Context, own: set[str]) -> tuple[bool, bool]:
    """Do they share a page that could be one person's, and is it shown to be theirs?
    ``own`` are the pages :mod:`footprint.pivot` read and found to be the person's."""
    page = match._pages(a, p, context)
    if not page or page[0] < 35:
        return False, False
    shared = {k for k in match.distinctive_links(a) & match.distinctive_links(p) if match._own_page(k)}
    if not shared:
        return True, True      # one of their own pages lists the other account
    return any(k in own or not _institution(k) for k in shared), bool(shared & own)


def tie(anchors: list[profile.Profile], p: profile.Profile, context: match.Context, own: set[str] = frozenset()) -> Tie:
    best: Optional[Tie] = None
    for a in anchors:
        pair = match.score(a, p, context)
        page, theirs = _shared_page(a, p, context, own)
        out = any(match.points_to(link, p) for link in a.links)
        back = any(match.points_to(link, a) for link in p.links)
        photo = match.same_photo(a, p)
        if photo == match.CROPPED:  # the loosest comparison, and here it is made with many people of the same name
            photo = None
        proven = pair.score >= match.CONFIRMED
        solid = bool(out or page or photo or proven)
        inbound = back and not solid
        firm = pair.score >= match.POSSIBLY and (solid or (inbound and pair.score >= match.VERY_LIKELY))
        reasons = list(pair.reasons)
        if inbound:
            reasons.append("Only this account says so: nothing of theirs links back to it")
        this = Tie(pair.score, firm, inbound, firm and pair.score >= match.VERY_LIKELY and bool(out or theirs or proven),
                   any(c.startswith("Different names") for c in pair.conflicts), tuple(reasons),
                   f"{a.name} @{a.username}")
        if best is None or (this.firm, this.score) > (best.firm, best.score):
            best = this
    return best or Tie()


def without_stock_photos(profiles: list[profile.Profile]) -> list[profile.Profile]:
    """Copies without the picture a site gives everybody: one address, or one
    fingerprint under three names. It would "match" on every account there."""
    urls, prints = defaultdict(set), defaultdict(set)
    for p in profiles:
        urls[p.site, p.avatar_url].add(p.username.casefold())
        prints[p.site, p.photo_hash].add(p.username.casefold())
    return [replace(p, photo_hash=None, photo_hashes={}, photo_thumb=None)
            if p.photo_hash and (len(urls[p.site, p.avatar_url]) > 1 or len(prints[p.site, p.photo_hash]) > 2) else p
            for p in profiles]


def who(everyone: list[profile.Profile], sorted_out: dict) -> list[profile.Profile]:
    """The accounts to compare with: the person's, or the only real profile there is."""
    keys = set(sorted_out["them"])
    if not keys and not sorted_out["clued"]:
        alone = [a["key"] for a in sorted_out["accounts"] if a["bucket"] == "alone"]
        keys = set(alone) if len(alone) == 1 else set()
    return [p for p in everyone if p.key in keys]


class _Round:
    """Names asked about, and the profiles behind the ones that exist."""

    def __init__(self, sites: dict[str, Site], client: httpx.AsyncClient, conn: Optional[sqlite3.Connection],
                 known: set[str], tell: Optional[Callable[[int, int], Awaitable[None]]]) -> None:
        self.sites, self.client, self.conn, self.known, self.tell = sites, client, conn, set(known), tell
        self.names: list[Alias] = []
        self.found: dict[str, tuple[Alias, profile.Profile]] = {}
        self.exist: Counter = Counter()
        self.unsure: Counter = Counter()      # no clear answer, or not asked in time
        self.refusals: Counter = Counter()
        self.gate = asyncio.Semaphore(CONCURRENCY)
        self.site_gates: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(PER_SITE))

    async def _one(self, alias: Alias, planned: check.Planned) -> None:
        site = planned.site
        self.unsure[alias.name] += 1          # until there is an answer
        async with self.site_gates[site.key], self.gate:
            if self.refusals[site.key] >= GIVE_UP:
                return
            result = await check.check_twice(site, planned.probe, alias.name, self.client, min(TIMEOUT, planned.timeout))
            if result.status not in ("found", "not_found"):
                self.refusals[site.key] += 1
                return
            self.refusals[site.key] = 0
            p = None
            if result.status == "found":
                p = await profile.fetch(site.key, site.name, alias.name, result.url, self.client)
                if not p.doubt:
                    await match.fingerprint(p, self.client)
        self.unsure[alias.name] -= 1
        if p and not p.doubt:
            self.exist[alias.name] += 1
            self.found[p.key] = (alias, p)

    async def ask(self, names: list[Alias], budget: float, only: Optional[dict[str, str]] = None) -> None:
        """``only``: ask about a name on this one site."""
        self.names += [a for a in names if a not in self.names]
        jobs: dict[asyncio.Task, str] = {}
        for alias in names:                   # likeliest first, in case time runs out
            for planned in check.plan(alias.name, self.sites, self.conn, big_only=True):
                key = profile.account_key(planned.site.key, alias.name)
                if only and planned.site.key != only[alias.name]:
                    continue
                if not planned.skip and key not in self.known:
                    self.known.add(key)
                    jobs[asyncio.create_task(self._one(alias, planned))] = alias.name
        left = Counter(jobs.values())
        pending, deadline, told = set(jobs), time.monotonic() + budget, 0
        try:
            while pending and (wait := deadline - time.monotonic()) > 0:
                done, pending = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                for job in done:
                    left[jobs[job]] -= 1
                    job.exception()           # one site's surprise is no reason to stop
                finished = sum(not left[a.name] for a in names)
                if self.tell and finished > told:
                    told = finished
                    await self.tell(finished, len(names))
        finally:
            for job in pending:
                job.cancel()


async def find(username: str, anchors: list[profile.Profile], clues: people.Clues, sites: dict[str, Site],
               client: httpx.AsyncClient, conn: Optional[sqlite3.Connection], known: set[str], *,
               pivoted: Optional[pivot.Pivot] = None,
               tell: Optional[Callable[[int, int], Awaitable[None]]] = None) -> dict:
    """``{"tried": [{name, kind, why, found, tied, unsure}], "found": n, "accounts": [...],
    "maybe": [...], "note": ""}``. An account is ``{key, name, username, url, score, why, from,
    compared}``.

    ``anchors`` are the accounts taken to be the person's; ``known`` the keys of
    accounts already checked.
    """
    if not anchors and not clues:
        return dict(tried=[], found=0, accounts=[], maybe=[], note=(
            "Footprint couldn't tell which of these accounts are this person's, so there was nothing to compare other "
            "names with. Add something you know about them above and search again."))
    pages = pivoted.pages if pivoted else []
    context = match.Context(pages=pivoted.listings() if pivoted else [])
    mine = {a.key for a in anchors}
    own = {match.link_key(g.url) for g in pages if g.whose in ("hub", "named") and any(p.key in mine for p in g.linked_from)}
    theirs = aliases.known(username, anchors, clues, sites, pages, context)
    real = ([clues.name] if clues.name else []) + [p.display_name for p in anchors if p.display_name]
    made_up = aliases.guesses(username, real, [a.name for a in theirs], aliases.sites_named_after(pages, anchors))

    run = _Round(sites, client, conn, known, tell)
    await run.ask(theirs + made_up, BUDGET)

    tied: dict[str, dict] = {}
    maybe: dict[str, dict] = {}
    base = list(anchors)

    def row(alias: Alias, p: profile.Profile, best: Tie, why: list[str]) -> dict:
        return dict(key=p.key, site=p.site, name=p.name, username=p.username, url=p.url, display_name=p.display_name,
                    score=best.score, why=why, compared=best.account if best.score >= match.POSSIBLY else "",
                    **{"from": alias.why})

    def sift() -> tuple[list[profile.Profile], list[tuple[Alias, profile.Profile]]]:
        """The person's accounts and the finds, without stock photos."""
        finds = list(run.found.values())
        clean = without_stock_photos(base + [p for _, p in finds])
        return clean[:len(base)], [(alias, p) for (alias, _), p in zip(finds, clean[len(base):])]

    theirs_now, finds = sift()
    firm: list[profile.Profile] = []
    for alias, p in finds:
        best = tie(theirs_now, p, context, own)
        level, why = people.fits(p, clues) if clues else (0, [])
        fits_clue = level == 2 and not match.says_not(p)
        if level < 0 or (best.score < match.POSSIBLY and not fits_clue):
            continue
        by_link = fits_clue and people.links_to(p, clues)
        rescued = best.score < match.POSSIBLY     # only a clue speaks for it
        if rescued and best.clash and not by_link:
            continue                              # another name in the same town
        entry = row(alias, p, best, why + (list(best.reasons) if not rescued or best.clash else []))
        copycat = alias.addition and best.inbound
        if (alias.kind == "known" or best.firm or by_link) and not copycat and not (rescued and best.clash):
            tied[p.key] = entry
            if best.leads:
                firm.append(p)
        else:
            maybe[p.key] = entry

    if firm:  # one step further, once
        base = list(anchors) + firm

        def resift() -> None:
            now, finds = sift()
            for alias, p in finds:
                if p.key in tied or (clues and people.fits(p, clues)[0] < 0):
                    continue
                best = tie(now, p, context, own)
                if best.firm and not best.inbound and best.score >= match.VERY_LIKELY:
                    tied[p.key] = row(alias, p, best, list(best.reasons))
                    maybe.pop(p.key, None)

        tried = {a.name for a in run.names} | {username.casefold()}
        step: dict[str, Alias] = {}
        where: dict[str, str] = {}
        for p in firm:
            for link in p.links:
                account = pivot._account(link, sites, False)
                name = aliases.usable(account[1]) if account else None
                if name and name not in tried and name not in step and len(step) < MAX_STEP:
                    step[name], where[name] = Alias(name, "step", f"@{p.username} on {p.name} links to it"), account[0]
        run.tell = None
        # The linked account alone first: it may be a friend's, who is nobody's business.
        await run.ask(list(step.values()), STEP_BUDGET, where)
        resift()
        theirs_too = {a["username"].casefold() for a in tied.values()}
        await run.ask([a for a in step.values() if a.name in theirs_too], STEP_BUDGET)
        resift()

    per_name = Counter(a["username"].casefold() for a in tied.values())
    order = lambda rows: sorted(rows.values(), key=lambda a: -a["score"])  # noqa: E731
    return dict(tried=[dict(name=a.name, kind=a.kind, why=a.why, found=run.exist[a.name], tied=per_name[a.name],
                            unsure=run.unsure[a.name]) for a in run.names],
                found=len(run.found), accounts=order(tied), maybe=order(maybe), note="")
