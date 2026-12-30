"""One step beyond the name that was searched: follow the links people publish.

A search for one username can't find the same person under another one. Their
own pages usually can: a link-in-bio page or a personal site lists every
account they want found. This module reads those pages, checks the accounts
they name, and draws how it all connects.

**One step only.** Links are followed from the accounts the search found.
Accounts found that way are read, but their links aren't followed.

**Whose page is it?** A bio also links to employers, friends and newspapers.
Following those would put strangers' accounts in the results, so a page's links
count only as far as the page is shown to be theirs:

- a **link-in-bio page** (Linktree and the like) that a profile links to: every
  account on it;
- a site **named after them** (``marisol.kitchen`` for @marisol.cooks): what it
  marks as its owner (``rel="me"``, ``sameAs``), and an ordinary link when it's
  the only account linked on that platform;
- a site that only **links back** to them (a team page): what it marks
  ``rel="me"``, and accounts whose name resembles theirs;
- anything else: nothing. The page is listed, with the reason.

The accounts it finds are scored by :mod:`footprint.match` like any other. What the
pages say (:meth:`Pivot.listings`) and prove counts towards that score.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import AsyncIterator, Iterable, Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx

from . import check, domain_intel, match, pagedata, pagefetch, store, tiers
from .brand import NOT_PROFILES, _LinkReader, _same_as, profile_from_link
from .manifest import PLACEHOLDER, Site, site_key
from .profile import Profile, account_key, emails_in, iso, target_of
from .profile import fetch as fetch_profile

logger = logging.getLogger(__name__)

MAX_PIVOT_PAGES = 10
MAX_ROUND2_CHECKS = 15
CHECK_TIMEOUT = 8.0
#: Everything here together. Search results are already on the page by now.
BUDGET = 25.0

#: Pages made to list one person's accounts.
LINK_PAGES = {
    "linktr.ee": "Linktree", "beacons.ai": "Beacons", "carrd.co": "Carrd", "bio.link": "Bio Link",
    "lnk.bio": "Lnk.Bio", "campsite.bio": "Campsite", "stan.store": "Stan", "solo.to": "Solo",
    "linkin.bio": "Linkin.bio", "allmylinks.com": "AllMyLinks", "about.me": "about.me",
}

#: Single-word addresses that belong to the platform itself.
NOT_ACCOUNTS = {"trends", "mail", "posts", "feed", "jobs", "show", "blog", "pricing", "features", "discover",
                "following", "followers", "settings", "download", "contact", "legal", "careers", "press"}

#: How strong each kind of connection is, for drawing. Not the score.
WEIGHT = {"keybase_proof": 95, "rel_me_bidirectional": 95, "external_id_match": 95, "atproto_dns": 95, "direct_link": 40,
          "hub_transitive": 35, "photo_match": 25, "contradiction": 20, "handle_reuse": 5}


def _squash(text: Optional[str]) -> str:
    return match.fold(text).replace(" ", "")


def _resembles(a: str, b: str) -> bool:
    """One name inside the other: at least four letters, and half of the longer
    one, so "john" isn't found in "johnsonnews"."""
    a, b = sorted((_squash(a), _squash(b)), key=len)
    return len(a) >= 4 and a in b and 2 * len(a) >= len(b)


def link_page(url: str) -> Optional[str]:
    """The link-in-bio service this address is a page on, or None."""
    host = match.link_host(url)
    for hub in LINK_PAGES:
        if host == hub and urlparse(url).path.strip("/"):
            return hub
        if host.endswith("." + hub):  # marisol.carrd.co
            return hub
    return None


# ------------------------------------------------------------------- a page --

@dataclass
class Page:
    """An outside page some of the accounts link to."""

    url: str
    hub: Optional[str] = None
    linked_from: list[Profile] = field(default_factory=list)
    title: Optional[str] = None
    error: Optional[str] = None
    whose: str = ""          # hub | named | links_back | unknown
    note: str = ""
    rel_me: list[str] = field(default_factory=list)
    same_as: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    feeds: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    post_times: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return "page:" + match.link_key(self.url)

    @property
    def label(self) -> str:
        return LINK_PAGES[self.hub] if self.hub else match.link_host(self.url)

    def to_node(self) -> dict:
        return dict(id=self.key, kind="page", label=self.label, url=self.url, title=self.title, hop=0,
                    link_page=bool(self.hub), theirs=self.whose in ("hub", "named", "links_back"),
                    note=self.error or self.note, emails=self.emails)


def _read(page: Page, text: str) -> None:
    """Fill in what the page links to. Heavy for a big page: run off the loop."""
    reader = _LinkReader()
    reader.feed(text)
    page.title = " ".join((reader.meta.get("og:title") or reader.title).split())[:120] or None

    def absolute(links: Iterable[str]) -> list[str]:
        out = []
        for link in links:
            try:
                out.append(urljoin(page.url, link.strip()))
            except ValueError:
                continue
        return list(dict.fromkeys(out))

    marked: list[str] = []
    for block in reader.jsonld:
        try:
            _same_as(json.loads(block), marked)
        except (ValueError, RecursionError):
            continue
    page.rel_me, page.same_as = absolute(reader.rel_me), absolute(marked)
    page.links, page.feeds = absolute(reader.links), absolute(reader.feeds)
    page.emails = list(dict.fromkeys(
        e for link in page.links if link.lower().startswith("mailto:")
        for e in emails_in(unquote(link[7:].split("?")[0]))))[:3]


def _judge_owner(page: Page, profiles: list[Profile]) -> None:
    """Is this page the person's own? See the top of this file."""
    if page.hub:
        page.whose, page.note = "hub", "A page made to list one person's accounts"
        return
    host = match.link_host(page.url)
    names = {_squash(host), _squash(host.rsplit(".", 1)[0]), _squash(host.split(".")[0])}
    for p in page.linked_from:
        if any(_resembles(n, known) for n in names for known in (p.username.split("@")[0], p.display_name or "")):
            page.whose, page.note = "named", "The address carries their name"
            return
    everything = page.rel_me + page.same_as + page.links
    if any(match.points_to(link, p) for p in page.linked_from for link in everything):
        page.whose, page.note = "links_back", "Links back to them, but may be about more than one person"
        return
    page.whose, page.note = "unknown", "Nothing shows this page is theirs, so its links weren't followed"


# -------------------------------------------------------- accounts it names --

@dataclass
class Lead:
    """An account somebody's page or profile names."""

    site: str
    username: str
    url: str
    from_site: str          # who named it, for people: "Linktree", "GitHub"
    via_url: str
    how: str                # rel=me | sameAs | link | dns

    @property
    def key(self) -> str:
        return account_key(self.site, self.username)

    @property
    def discovered_via(self) -> dict:
        return dict(from_site=self.from_site, via_url=self.via_url, how=self.how, hop=1)


def _account(url: str, sites: dict[str, Site], include_nsfw: bool) -> Optional[tuple[str, str]]:
    """``(site, username)`` when a link leads to an account's own page on a known
    site. A post, a video or a project isn't one: anybody links to those."""
    try:
        link = urlparse(url)
        known = sites.get(site_key(url))
        shape = urlparse(known.profile_url if known else "")
        asks = next((k for k, v in parse_qs(shape.query).items() if PLACEHOLDER in v[0]), None)
        if asks:  # news.ycombinator.com/user?id=name
            name = parse_qs(link.query).get(asks, [""])[0]
            if link.path.rstrip("/") != shape.path.rstrip("/") or not re.fullmatch(r"[\w.-]+", name):
                return None
            return None if known.nsfw and not include_nsfw else (known.key, name)
        found = profile_from_link(url, sites)
    except ValueError:
        return None
    if not found:
        return None
    site, name = found[0], unquote(found[1]).lstrip("@").strip()
    if not name or re.search(r"[\s?#@]", name) or name.casefold() in NOT_PROFILES | NOT_ACCOUNTS:
        return None
    path = [unquote(part).lstrip("@") for part in link.path.split("/") if part]
    if path and path[-1].casefold() != name.rsplit("/", 1)[-1].casefold():
        return None  # there is more after the name
    if sites[site].nsfw and not include_nsfw:
        return None
    return site, name


def leads_on(page: Page, profiles: list[Profile], sites: dict[str, Site], *,
             include_nsfw: bool = False) -> list[Lead]:
    """The accounts a page names that count as its owner's."""
    if page.whose not in ("hub", "named", "links_back"):
        return []
    known = [p.username for p in profiles] + [p.display_name for p in page.linked_from if p.display_name]
    marked = [("rel=me", u) for u in page.rel_me]
    if page.whose != "links_back":  # a company's sameAs is the company's
        marked += [("sameAs", u) for u in page.same_as]
    plain = [(u, a) for u in page.links if (a := _account(u, sites, include_nsfw))]
    per_site: dict[str, set[str]] = {}
    for _, (site, name) in plain:
        per_site.setdefault(site, set()).add(name.casefold())

    out: dict[str, Lead] = {}

    def add(how: str, url: str, account: Optional[tuple[str, str]]) -> None:
        if account is None:
            return
        site, name = account
        if page.hub and page.hub == site:
            return  # the link page's own menu
        if page.hub and _resembles(name, page.hub.split(".")[0]) and not any(_resembles(name, k) for k in known):
            return  # the link page's own accounts, in its footer
        lead = Lead(site, name, url, page.label, page.url, how)
        out.setdefault(lead.key, lead)

    for how, url in marked:
        add(how, url, _account(url, sites, include_nsfw))
    for url, (site, name) in plain:
        if (page.hub or any(_resembles(name, k) for k in known)
                or (page.whose == "named" and len(per_site[site]) == 1)):
            add("link", url, (site, name))
    return list(out.values())


# -------------------------------------------------------------------- feeds --

_ENTRY = re.compile(r"<(item|entry)\b.*?</\1>", re.S | re.I)
_WHEN = (re.compile(r"<pubDate[^>]*>\s*([^<]+?)\s*</pubDate>", re.I),
         re.compile(r"<published[^>]*>\s*([^<]+?)\s*</published>", re.I),
         re.compile(r"<updated[^>]*>\s*([^<]+?)\s*</updated>", re.I))


def feed_times(text: str) -> list[str]:
    """When a blog's posts went out. Many blogs publish only a date, which reads
    as midnight; those say nothing about the hour, so they are left out."""
    out = []
    for entry in _ENTRY.finditer(text):
        raw = next((m.group(1) for pattern in _WHEN if (m := pattern.search(entry.group(0)))), None)
        if raw is None or re.search(r"\b00:00(?::00)?\b", raw):
            continue
        try:
            when = iso(raw) or iso(parsedate_to_datetime(raw).isoformat())
        except (ValueError, TypeError, IndexError):
            continue
        if when:
            out.append(when)
    return out[:100]


# ---------------------------------------------------------------------- run --

class Pivot:
    """One run. ``run()`` streams events; afterwards ``profiles`` holds the new
    accounts and ``graph()`` the whole picture."""

    def __init__(self, found: list[Profile], sites: dict[str, Site], client: httpx.AsyncClient, *,
                 web: httpx.AsyncClient, conn=None, asked: Optional[dict[str, str]] = None,
                 name: str = "", include_nsfw: bool = False) -> None:
        self.found = [p for p in found if not p.hidden]
        self.sites, self.client, self.web, self.conn = sites, client, web, conn
        #: Accounts already checked: key -> found, not_found, unclear...
        self.asked = dict(asked or {}) | {p.key: "found" for p in found}
        self.name, self.include_nsfw = name, include_nsfw
        self.pages: list[Page] = []
        self.leads: dict[str, Lead] = {}            # new accounts, first mention of each
        self.mentions: list[tuple[str, Lead]] = []  # (who named it, what it named)
        self.vouched: list[tuple[str, str, str]] = []  # (page, Bluesky account, the DNS record)
        self.results: dict[str, check.Result] = {}
        self.profiles: list[Profile] = []

    def blog_times(self, keys: Iterable[str]) -> list[str]:
        """Post dates from the personal sites these accounts link to."""
        keys = set(keys)
        return [t for g in self.pages if any(p.key in keys for p in g.linked_from) for t in g.post_times]

    # -- step 1: what to follow

    def _origins(self) -> list[Profile]:
        """Whose links to follow. When some accounts at least possibly belong
        together, only the largest such set: a stranger with the same name leads
        to more strangers. When none do, everyone's."""
        groups = match.groups(self.found, match.VERY_LIKELY)
        wider = match.groups(self.found, match.POSSIBLY)
        core = set(groups[0]) if groups and len(groups[0]) > 1 else set()
        if core:
            chosen = next(set(g) for g in wider if core <= set(g))
        else:
            chosen = set(wider[0]) if wider and len(wider[0]) > 1 else {p.key for p in self.found}
        return sorted((p for p in self.found if p.key in chosen),
                      key=lambda p: (p.key not in core, tiers.rank(p.site)))

    def _mention(self, source: str, lead: Lead) -> None:
        self.mentions.append((source, lead))
        if lead.key not in self.asked:
            self.leads.setdefault(lead.key, lead)

    def plan(self) -> None:
        """Sort the profiles' own links into accounts and pages to open."""
        pages: dict[str, Page] = {}
        for p in self._origins():
            if link_page(p.url):  # the search found their Linktree itself
                page = pages.setdefault(match.link_key(p.url), Page(p.url, link_page(p.url)))
                page.linked_from.append(p)
            for link in p.links:
                if not pagefetch.allowed(link) or match.points_to(link, p):
                    continue
                hub = link_page(link)
                if hub is None:
                    account = _account(link, self.sites, self.include_nsfw)
                    if account:
                        self._mention(p.key, Lead(*account, link, p.name, p.url, "link"))
                        continue
                    host = match.link_host(link)
                    if any(host == s or host.endswith("." + s) for s in self.sites):
                        continue  # a video or a post on a platform, not a person's page
                page = pages.setdefault(match.link_key(link), Page(link, hub))
                if p not in page.linked_from:
                    page.linked_from.append(p)
        ranked = sorted(pages.values(), key=lambda g: (not g.hub, -len(g.linked_from)))
        self.pages = ranked[:MAX_PIVOT_PAGES]

    # -- step 2: read the pages

    def take(self, page: Page, asked_for: str) -> None:
        """What a page that has been read says: whose it is, whom it names, what it proves."""
        _judge_owner(page, self.found)
        if page.whose in ("unknown", "links_back"):
            page.emails = []  # somebody's, but not shown to be theirs
        for lead in leads_on(page, self.found, self.sites, include_nsfw=self.include_nsfw):
            self._mention(page.key, lead)
        for p in page.linked_from:
            if any(match.points_to(link, p) for link in page.rel_me):
                p.prove("rel_me", asked_for, f"This profile links to {page.label}, and {page.label} "
                                             f"marks it as its owner's (rel=me)")

    def listings(self) -> list[match.Listing]:
        """The pages that are somebody's own, and the accounts each ties together,
        for the same-person score. A page that only links back may be a team's."""
        out = []
        for page in self.pages:
            names = {lead.key for source, lead in self.mentions if source == page.key}
            if page.whose in ("hub", "named") and names:
                out.append(match.Listing(page.label, page.url, {p.key for p in page.linked_from}, names))
        return out

    async def _open(self, page: Page, feeds_read: set[str]) -> None:
        got = await pagefetch.get(page.url, self.web)
        if got.error:
            page.error = got.error
            return
        asked_for, page.url = page.url, got.url
        page.hub = page.hub or link_page(got.url)  # a short link to a Linktree
        await pagedata.off_the_loop(_read, page, got.text)
        self.take(page, asked_for)
        host = match.link_host(page.url)
        if page.whose == "named" and page.feeds and host not in feeds_read:
            feeds_read.add(host)
            feed = await pagefetch.get(page.feeds[0], self.web, ("xml", "rss", "atom"))
            if not feed.error:
                page.post_times = await pagedata.off_the_loop(feed_times, feed.text)

        if page.whose == "named" and not domain_intel.shared_host(host) and "bsky.app" in self.sites:
            sky = await domain_intel.bluesky(host, self.client)
            if sky and sky["handle"]:
                lead = Lead("bsky.app", sky["handle"].removesuffix(".bsky.social"), sky["url"],
                            page.label, page.url, "dns")
                self._mention(page.key, lead)
                self.vouched.append((page.key, lead.key, sky["source"]))

    # -- step 3: check the new accounts

    async def _check(self, lead: Lead, health: dict, speeds: dict) -> check.Result:
        site = self.sites[lead.site]
        blank = dict(site=site.key, name=site.name, url=lead.url, status="unclear",
                     big=tiers.is_big(site.key), category=site.category)
        if "/" in lead.username:
            return check.Result(**blank, reason="Footprint can't check this kind of page")
        probe, why = check.choose_probe(site, health.get(site.key))
        if probe is None or not probe.accepts(lead.username):
            return check.Result(**blank, reason=why or "This site doesn't allow names like this one")
        limit = min(CHECK_TIMEOUT, speeds.get(site.key, store.Speed()).timeout)
        return await check.check_twice(site, probe, lead.username, self.client, limit)

    async def run(self) -> AsyncIterator[tuple[str, dict]]:
        """Events: ``pivot_start``, then ``pivot_result`` and ``pivot_details`` per
        new account. Nothing at all when there is nothing to follow."""
        self.plan()
        if not self.pages and not self.leads:
            return
        yield "pivot_start", dict(pages=[dict(label=g.label, url=g.url) for g in self.pages],
                                  accounts=len(self.leads))
        deadline = time.monotonic() + BUDGET

        async def safely(work) -> None:
            try:
                await work
            except Exception as exc:  # a bonus: a failure just means less to show
                logger.debug("following a link failed: %s", exc)

        async def finish(tasks: list[asyncio.Task]) -> None:
            try:
                if tasks:
                    await asyncio.wait(tasks, timeout=max(0.1, deadline - time.monotonic()))
            finally:
                for t in tasks:
                    t.cancel()

        feeds_read: set[str] = set()
        await finish([asyncio.create_task(safely(self._open(g, feeds_read))) for g in self.pages])
        for g in self.pages:
            if not g.whose and not g.error:
                g.error = "Ran out of time"

        # Accounts on their own pages first, then ones a single profile mentions.
        from_pages = {lead.key for source, lead in self.mentions if source.startswith("page:")}
        todo = sorted(self.leads.values(), key=lambda l: (l.key not in from_pages, tiers.rank(l.site)))
        self.leads = {lead.key: lead for lead in todo[:MAX_ROUND2_CHECKS]}
        health = store.health(self.conn) if self.conn is not None else {}
        speeds = store.speeds(self.conn) if self.conn is not None else {}
        queue: asyncio.Queue = asyncio.Queue()
        hosts: dict[str, asyncio.Semaphore] = {}

        async def one(lead: Lead) -> None:
            async with hosts.setdefault(lead.site, asyncio.Semaphore(check.PER_HOST)):
                r = await self._check(lead, health, speeds)
            self.results[lead.key] = r
            extra = dict(key=lead.key, username=lead.username, discovered_via=lead.discovered_via)
            await queue.put(("pivot_result", r.to_dict() | extra))
            if r.status != "found":
                return
            p = await fetch_profile(r.site, r.name, lead.username, r.url, self.client)
            if p.doubt:  # shown with the reason, but never compared or counted
                p.hidden, p.note = True, p.doubt
            else:
                await match.fingerprint(p, self.client)
                self.profiles.append(p)
            await queue.put(("pivot_details", p.for_a_person() | extra))

        async def all_of_them() -> None:
            try:
                await finish([asyncio.create_task(safely(one(lead))) for lead in self.leads.values()])
            finally:
                await queue.put(None)

        worker = asyncio.create_task(all_of_them())
        try:
            while (item := await queue.get()) is not None:
                yield item
        finally:
            worker.cancel()

    # -- the picture

    def graph(self, pairs: Iterable[dict] = ()) -> dict:
        """``{"nodes", "edges"}``. Every edge says why it is there. ``pairs`` is what
        :func:`footprint.match.assess` returned: accounts that otherwise look alike
        get an edge for what speaks against it."""
        nodes: dict[str, dict] = {}
        edges: dict[tuple, dict] = {}
        accounts = self.found + self.profiles
        by_target = {target_of(p.url): p.key for p in accounts}

        def node(key: str, **facts) -> None:
            nodes.setdefault(key, dict(id=key, **facts))

        def edge(source: str, target: str, kind: str, reason: str) -> None:
            if source != target and source in nodes and target in nodes:
                edges.setdefault((source, target, kind), dict(
                    source=source, target=target, kind=kind, weight=WEIGHT[kind], reason=reason))

        for p in accounts:
            lead = self.leads.get(p.key)
            node(p.key, kind="account", site=p.site, label=p.name, username=p.username, url=p.url,
                 hop=1 if lead else 0, status="found", discovered_via=lead.discovered_via if lead else None)
        for key, lead in self.leads.items():
            r = self.results.get(key)
            node(key, kind="account", site=lead.site, label=self.sites[lead.site].name, username=lead.username,
                 url=lead.url, hop=1, status=r.status if r else "unclear", discovered_via=lead.discovered_via)
        for _, lead in self.mentions:  # one the search asked about and didn't find, or couldn't tell
            if lead.key in self.asked:
                node(lead.key, kind="account", site=lead.site, label=self.sites[lead.site].name, hop=0,
                     username=lead.username, url=lead.url, status=self.asked[lead.key], discovered_via=None)
        for g in self.pages:
            nodes.setdefault(g.key, g.to_node())

        for g in self.pages:
            for p in g.linked_from:
                own = match.link_key(p.url) == match.link_key(g.url)
                edge(p.key, g.key, "direct_link", f"This is the {g.label} page the search found" if own
                     else f"{p.name} links to {g.label}")
                if any(match.points_to(link, p) for link in g.rel_me):
                    edge(p.key, g.key, "rel_me_bidirectional",
                         f"{p.name} links to {g.label}, which marks it as its owner's (rel=me)")
        for page_key, account, source in self.vouched:
            edge(page_key, account, "atproto_dns", f"{nodes[page_key]['label']} names this Bluesky account "
                                                    f"in its own records ({source})")
        vouched = {(page_key, account) for page_key, account, _ in self.vouched}
        for source, lead in self.mentions:
            if (source, lead.key) in vouched:
                continue
            who = nodes.get(source, {}).get("label", lead.from_site)
            kind = "hub_transitive" if nodes.get(source, {}).get("link_page") else "direct_link"
            edge(source, lead.key, kind, f"{who} {'lists' if kind == 'hub_transitive' else 'links to'} "
                                         f"{self.sites[lead.site].name} @{lead.username}")
        for p in accounts:
            for proof in p.verified_proofs:
                target = by_target.get(proof["target"]) or "page:" + proof["target"]
                kind = "keybase_proof" if proof["type"] == "keybase" else "rel_me_bidirectional"
                edge(p.key, target, kind, proof["source"])
        for i, a in enumerate(accounts):
            for b in accounts[i + 1:]:
                if match.same_photo(a, b):
                    edge(a.key, b.key, "photo_match", f"{a.name} and {b.name} use the same photo")
                same = [k for k, v in a.external_ids.items() if b.external_ids.get(k) == v]
                if same:
                    edge(a.key, b.key, "external_id_match",
                         f"{a.name} and {b.name} carry the same account number ({same[0]})")
        for pair in pairs:
            alike = sum(int(n) for r in pair["reasons"] for n in re.findall(r"\(\+(\d+)\)$", r))
            if pair["conflicts"] and alike >= 20:  # strangers who share nothing need no line
                edge(pair["a"], pair["b"], "contradiction",
                     f"{nodes.get(pair['a'], {}).get('label')} and {nodes.get(pair['b'], {}).get('label')}: "
                     + "; ".join(pair["conflicts"]))
        if self.name:
            root = "name:" + self.name.casefold()
            node(root, kind="name", label="@" + self.name, hop=0)
            for p in accounts:
                if _squash(p.username.removesuffix(".bsky.social")) == _squash(self.name):
                    edge(root, p.key, "handle_reuse", f"{p.name} uses this name")
        return dict(nodes=list(nodes.values()), edges=list(edges.values()))
