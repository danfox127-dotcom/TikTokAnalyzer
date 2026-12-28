"""Usernames the same person might also use, checked on the big platforms.

Trying other spellings mostly finds other people, so an account only counts
here when something on it ties it to the person: a score of 30 or more against
one of their accounts, or a fit with what the searcher already knows.
"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Optional

import httpx

from . import check, match, people, profile
from .manifest import Site

CONCURRENCY = 24
BUDGET = 25.0     # seconds for the whole step
TIMEOUT = 6.0


async def find(username: str, anchors: list[profile.Profile], clues: people.Clues, sites: dict[str, Site],
               client: httpx.AsyncClient, conn: Optional[sqlite3.Connection], known: set[str]) -> dict:
    """``{"tried": [names], "found": n, "accounts": [{key, name, url, score, why}]}``.

    ``anchors`` are the accounts taken to be the person's; ``known`` the keys
    already on the page.
    """
    names = ([clues.name] if clues.name else []) + [p.display_name for p in anchors if p.display_name]
    tried = people.similar(username, names[:3])
    gate = asyncio.Semaphore(CONCURRENCY)
    kept: list[dict] = []
    found = 0

    async def one(name: str, planned: check.Planned) -> None:
        nonlocal found
        site = planned.site
        if profile.account_key(site.key, name) in known:
            return
        async with gate:
            result = await check.check_twice(site, planned.probe, name, client, min(TIMEOUT, planned.timeout))
            if result.status != "found":
                return
            p = await profile.fetch(site.key, site.name, name, result.url, client)
            if p.doubt:
                return
            await match.fingerprint(p, client)
        found += 1
        best = max((match.score(a, p) for a in anchors), key=lambda s: s.score, default=None)
        level, why = people.fits(p, clues) if clues else (0, [])
        points = best.score if best else 0
        if level < 0 or (points < match.POSSIBLY and level < 2):
            return
        kept.append(dict(key=p.key, site=p.site, name=p.name, username=p.username, url=p.url,
                         display_name=p.display_name, score=points,
                         why=why + (best.reasons if best and points >= match.POSSIBLY else [])))

    jobs = [asyncio.create_task(one(name, planned)) for name in tried
            for planned in check.plan(name, sites, conn, big_only=True) if not planned.skip]
    if jobs:
        _, late = await asyncio.wait(jobs, timeout=BUDGET)
        for job in late:
            job.cancel()
    return dict(tried=tried, found=found, accounts=sorted(kept, key=lambda a: -a["score"]))
