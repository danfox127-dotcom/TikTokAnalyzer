"""Podcasts that belong to, or mention, whoever a search is about.

Apple's podcast directory is free to search and needs no key. It matches loosely: a
search for one person brings back shows by others with a similar name, unofficial
copies, and shows that only had them as a guest. So a name alone never counts. Each
show's own public feed is opened and read for something that is really theirs: their
website, one of their accounts, or their @name.

For a person:

- ``host``: the show is by someone with their name or username, *and* its feed links to
  one of their accounts or websites. Anybody can write a link, so it is "probably"
- ``mentioned``: somebody else's show, whose feed links to them or names their @name
- ``name``: exactly the same name, with nothing to back it up

For a brand: ``ours`` (the feed is on the brand's own website, which nobody else can do),
``likely`` (published under the brand's name, with a description that links to it),
``name`` (published under the name, with nothing to back it up) and ``about`` (somebody
else's show with the brand in its title or a link to it).

Apple is sent the names and usernames to look for, nothing else. A search for a person
keeps nothing; a brand's shows are saved with its report.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Optional

import httpx

from . import domain_intel, pagefetch
from .manifest import HONEST_AGENT
from .match import compare_names, fold, link_host
from .profile import Profile, iso, strip_html, target_of

logger = logging.getLogger(__name__)

API = "https://itunes.apple.com/search"
SOURCE = "Apple Podcasts"
TIMEOUT = 8.0
BUDGET = 25.0        # seconds for the whole step
MAX_TERMS = 4        # Apple allows about 20 searches a minute
MAX_FEEDS = 12
MAX_BRAND_FEEDS = 40
CONCURRENCY = 8
MAX_EPISODES = 3
MAX_TAGS = 20_000   # how far into a feed or an episode to look for its title and author

ROLES = {"host": "Probably their show", "mentioned": "Mentions them", "name": "Same name only",
         "ours": "Yours", "likely": "Probably yours", "about": "Somebody else's"}
_ORDER = {r: i for i, r in enumerate(("host", "ours", "likely", "mentioned", "name", "about"))}

_ITEM = re.compile(r"<item[\s>].*?(?:</item>|$)", re.I | re.S)


@dataclass
class Show:
    title: str
    author: str
    url: str                    # its page on Apple Podcasts
    feed: str = ""
    latest: Optional[str] = None    # day of the newest episode
    episodes: Optional[int] = None
    role: str = ""
    why: list[str] = field(default_factory=list)
    found_in: list[dict] = field(default_factory=list)   # episodes: {title, url, at}
    read: bool = False          # could its feed be opened?

    def to_dict(self) -> dict:
        return dict(title=self.title, author=self.author, url=self.url, feed=self.feed, latest=self.latest,
                    episodes=self.episodes, role=self.role, label=ROLES.get(self.role, ""), why=self.why,
                    found_in=self.found_in, read=self.read, source=SOURCE)


async def _search(term: str, client: httpx.AsyncClient, limit: int) -> list[Show]:
    resp = await client.get(API, timeout=TIMEOUT, headers={"User-Agent": HONEST_AGENT}, params={
        "term": term, "entity": "podcast", "limit": limit, "country": "US"})
    for cookie in [k for k in client.cookies.jar if k.domain.endswith("apple.com")]:
        client.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)  # nothing ties one search to the next
    resp.raise_for_status()
    shows = []
    for r in resp.json().get("results") or []:
        if not isinstance(r, dict) or not r.get("collectionName") or not r.get("feedUrl"):
            continue
        shows.append(Show(title=str(r["collectionName"]), author=str(r.get("artistName") or ""),
                          url=url if (url := str(r.get("collectionViewUrl") or "")).startswith("https://") else "", feed=str(r["feedUrl"]),
                          latest=(iso(r.get("releaseDate")) or "")[:10] or None, episodes=r.get("trackCount")))
    return shows


async def _all(terms: list[str], client: httpx.AsyncClient, limit: int) -> tuple[list[Show], list[str]]:
    """Every show the terms bring up, once each; and the terms Apple answered."""
    answers = await asyncio.gather(*(_search(t, client, limit) for t in terms), return_exceptions=True)
    shows: dict[str, Show] = {}
    answered = []
    for term, got in zip(terms, answers):
        if isinstance(got, BaseException):
            if not isinstance(got, (httpx.HTTPError, ValueError, AttributeError, TypeError)):
                raise got
            logger.debug("podcast search failed: %s", type(got).__name__)
            continue
        answered.append(term)
        for show in got:
            shows.setdefault(re.sub(r"^https?://", "", show.feed), show)
    return list(shows.values()), answered


# ------------------------------------------------------------ reading a feed --

def _tag(xml: str, name: str) -> str:
    m = re.search(rf"<{name}(?:\s[^>]*)?>(.*?)</{name}>", xml[:MAX_TAGS], re.I | re.S)
    text = re.sub(r"^\s*<!\[CDATA\[|\]\]>\s*$", "", m.group(1)) if m else ""
    return html_lib.unescape(text).strip()


def split(feed: str) -> tuple[str, list[str]]:
    """A feed as its part about the show, and its episodes."""
    start = re.search(r"<item[\s>]", feed, re.I)
    return (feed[:start.start()] if start else feed), _ITEM.findall(feed)


def _episode(item: str) -> dict:
    link = _tag(item, "link")
    try:
        at = parsedate_to_datetime(_tag(item, "pubDate")).date().isoformat()
    except (ValueError, TypeError, IndexError, OverflowError):
        at = None
    return dict(title=(strip_html(_tag(item, "title")) or "Untitled")[:160],
                url=link if re.match(r"https?://", link) else None, at=at)


def _finds(target: str, text: str) -> bool:
    """Is this address in the text, as a whole? ``x.com/ana`` isn't in ``x.com/anabel``
    or ``netflix.com/ana``."""
    return re.search(r"(?<![\w.-])(?:www\.)?" + re.escape(target) + r"(?![\w-]|\.\w)", text) is not None


# ------------------------------------------------------------------ a person --

@dataclass
class Person:
    """What is known to be theirs, from the accounts a search tied together."""
    username: str
    names: list[str] = field(default_factory=list)
    handles: list[str] = field(default_factory=list)
    accounts: dict[str, str] = field(default_factory=dict)   # address -> what to call it
    websites: dict[str, str] = field(default_factory=dict)

    def terms(self) -> list[str]:
        """What to ask Apple: the names first, they find the most."""
        seen, out = set(), []
        for t in [*self.names[:2], self.username, *self.handles, *self.names[2:]]:
            key = fold(t)
            if len(key) >= 3 and key not in seen:
                seen.add(key)
                out.append(t)
        return out[:MAX_TERMS]


def person(username: str, them: list[Profile], name: str, platforms) -> Person:
    """``them`` are the accounts taken to be the person's; ``name`` what the searcher
    typed; ``platforms`` the sites whose addresses are accounts, not websites."""
    who = Person(username.casefold(), [name] if name else [])
    for p in them:
        address = target_of(p.url)
        who.accounts[address] = p.name
        if address.startswith("x.com/"):  # plenty of show notes still say twitter.com
            who.accounts["twitter." + address[2:]] = p.name
        handle = p.username.casefold()
        if handle != who.username and "/" not in handle and "." not in handle:
            who.handles.append(handle)
        if p.display_name and fold(p.display_name) != fold(p.username):
            who.names.append(p.display_name)
        for link in p.links:
            host = link_host(link)
            if host and host not in platforms and not domain_intel.shared_host(host):
                who.websites.setdefault(target_of(link), p.name)
    who.names, who.handles = list(dict.fromkeys(who.names)), list(dict.fromkeys(who.handles))
    return who


def _own_site(address: str, who: Person) -> bool:
    """Does a website carry their name? A link to an employer or a shop doesn't make a
    show that mentions that place a show about them."""
    host = fold(address.split("/")[0]).replace(" ", "")
    words = [who.username, *who.handles] + [w for n in who.names for w in fold(n).split()[-1:]]
    return any(len(w) >= 4 and fold(w).replace(" ", "") in host for w in words)


def _evidence(text: str, who: Person, *, strict: bool) -> Optional[str]:
    """The first thing in some feed text that is theirs, in words."""
    text = text.casefold()
    for address, name in who.accounts.items():
        if _finds(address, text):
            return f"links to their {name}"
    for address, name in who.websites.items():
        if (not strict or _own_site(address, who)) and _finds(address, text):
            return f"links to {address}, which is on their {name}"
    # Somebody else can have the same @name on another platform, so their name has to be there too.
    full = [n for n in map(fold, who.names) if " " in n]
    for handle in [who.username, *who.handles]:
        if len(handle) >= 4 and re.search(r"(?<![\w.@/])@" + re.escape(handle) + r"(?![\w-]|\.\w)", text):
            said = f" {fold(text)} "
            if any(f" {n} " in said for n in full):
                return f"names @{handle} and their name"
    return None


def _same_name(show: Show, header: str, who: Person) -> tuple[Optional[str], bool]:
    """Who the show says it is by, if that could be them; and is it exactly their name
    or username? "Ana R." could be Ana Ruiz, but isn't exactly."""
    near = None
    said = [show.author, _tag(header, "itunes:author"), _tag(_tag(header, "itunes:owner"), "itunes:name")]
    for text in dict.fromkeys(t for t in said if t):
        if fold(text).replace(" ", "") in {fold(h).replace(" ", "") for h in (who.username, *who.handles)}:
            return text, True
        # Each of several hosts, and "Ana Ruiz: author and coach".
        people = [f"{fold(t)} " for t in re.split(r"[,&/|;]| and | with ", text)]
        for name in (n for n in who.names if " " in fold(n)):
            if any(p.startswith(f"{fold(name)} ") for p in people):
                return text, True
            if compare_names(Profile("", "", "-", "", display_name=name),
                             Profile("", "", "-", "", display_name=text)) in ("same", "agree"):
                near = near or text
    return near, False


def judge(show: Show, feed: Optional[str], who: Person) -> Show:
    """Work out what a show has to do with a person, from its own feed."""
    header, items = split(feed or "")
    by, exactly = _same_name(show, header, who)
    proof = _evidence(feed or "", who, strict=False) if by else None
    if by and (exactly or proof):
        show.role = "host" if proof else "name"
        show.why.append(f"By “{by}”")
        if proof:
            show.why.append(f"Its feed {proof}")
        elif feed is None:
            show.why.append("Its feed couldn't be opened, so nothing backs this up")
        else:
            show.why.append("Nothing in its feed links to their accounts or website")
        return show
    for item in items:
        why = _evidence(item, who, strict=True)
        if why:
            if not show.found_in:
                show.why.append(f"An episode's notes {'link' + why[5:] if why.startswith('links') else 'name' + why[5:]}")
            if len(show.found_in) < MAX_EPISODES:
                show.found_in.append(_episode(item))
    if show.found_in or (why := _evidence(header, who, strict=True)):
        show.role = "mentioned"
        if not show.found_in:
            show.why.append(f"The show's description {why}")
    return show


async def _open(shows: list[Show], web: httpx.AsyncClient, use, stop_at: float) -> None:
    """Open each show's feed and hand it to ``use(show, text or None)``."""
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(show: Show) -> None:
        async with gate:
            page = await pagefetch.get(show.feed, web, ("xml", "rss", "text/plain"))
        show.read = not page.error
        try:
            await asyncio.to_thread(use, show, None if page.error else page.text)
        except Exception as exc:  # one odd feed mustn't cost the others
            logger.debug("couldn't make sense of a feed: %s", type(exc).__name__)
            show.read, show.role = False, ""

    tasks = [asyncio.create_task(one(s)) for s in shows]
    if tasks:
        _, late = await asyncio.wait(tasks, timeout=max(1.0, stop_at - time.monotonic()))
        for task in late:
            task.cancel()
        for task in tasks:
            if task not in late:
                task.result()
        for show, task in zip(shows, tasks):
            if task in late:
                use(show, None)


def _sorted(shows: list[Show]) -> list[dict]:
    kept = [s for s in shows if s.role]
    newest = sorted(kept, key=lambda s: s.latest or "", reverse=True)
    return [s.to_dict() for s in sorted(newest, key=lambda s: _ORDER[s.role])]


NO_ANSWER = "Apple's podcast search didn't answer."


async def for_person(who: Person, client: httpx.AsyncClient, web: httpx.AsyncClient) -> dict:
    """``{"checked", "tried": [terms], "looked_at": n, "shows": [...], "error"}``."""
    stop_at = time.monotonic() + BUDGET
    terms = who.terms()
    shows, answered = await _all(terms, client, 10)
    if terms and not answered:
        return dict(checked=False, tried=terms, looked_at=0, shows=[], error=NO_ANSWER)
    named = [s for s in shows if _same_name(s, "", who)[0]]
    chosen = (named + [s for s in shows if s not in named])[:MAX_FEEDS]
    await _open(chosen, web, lambda show, feed: judge(show, feed, who), stop_at)
    return dict(checked=True, tried=answered, looked_at=len(chosen), shows=_sorted(chosen), error=None)


# ------------------------------------------------------------------- a brand --

def judge_brand(show: Show, feed: Optional[str], name: str, domain: str) -> Show:
    """``domain`` is empty for a brand whose website is a page on somebody else's, like
    medium.com/brand: a feed or a link there says nothing about whose show it is."""
    header, _ = split(feed or "")
    host = link_host(show.feed) or ""
    want = f" {fold(name)} " if fold(name) else None
    if domain and (host == domain or host.endswith("." + domain)):
        show.role = "ours"
        show.why.append(f"Its feed is on {host}")
    elif feed and domain and re.search(r"(?<![\w-])" + re.escape(domain) + r"(?![\w-]|\.\w)", header.casefold()):
        show.role = "likely" if want and want in f" {fold(show.author)} " else "about"
        show.why.append(f"The show's description links to {domain}")
        if show.role == "likely":
            show.why.append(f"Published by “{show.author}”. Anybody could write both, so check")
        else:
            show.why.append(f"Published by “{show.author}”")
    elif want and want in f" {fold(show.author)} ":
        show.role = "name"
        show.why.append(f"Published by “{show.author}”, but " + (
            f"nothing in the show's description links to {domain or 'your website'}" if feed else "its feed couldn't be opened to check"))
    elif want and want in f" {fold(show.title)} ":
        show.role = "about"
        show.why.append(f"Published by “{show.author}”")
    return show


async def for_brand(name: str, domain: str, client: httpx.AsyncClient, web: httpx.AsyncClient, *,
                    own: bool = True) -> dict:
    """``own``: is the whole domain the brand's, rather than a page on a shared site?"""
    stop_at = time.monotonic() + BUDGET
    term = name.strip() or domain
    shows, answered = await _all([term], client, 50)
    if not answered:
        return dict(checked=False, tried=[term], looked_at=0, shows=[], error=NO_ANSWER)
    near = [s for s in shows if f" {fold(term)} " in f" {fold(s.author)} {fold(s.title)} " or (own and domain in s.feed)]
    chosen = near[:MAX_BRAND_FEEDS]
    await _open(chosen, web, lambda show, feed: judge_brand(show, feed, term, domain if own else ""), stop_at)
    return dict(checked=True, tried=[term], looked_at=len(chosen), shows=_sorted(chosen), error=None,
                more=len(shows) >= 50 or len(near) > len(chosen))
