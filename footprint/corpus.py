"""What an account has written in public, read into memory and nowhere else.

A bio is a dozen words. To compare how two accounts write, or what they link to,
takes their posts. This module collects recent ones from places that show them to
anyone, without signing in or sending a token:

- **Bluesky**: the public feed, without reposts
- **Mastodon** and its relatives: public posts, without boosts
- **Hacker News**: the latest comments and stories
- **GitHub**: commit messages, issues and pull requests they opened, comments, and the
  READMEs of their own projects. (GitHub took the text of commits and pull requests out
  of its events feed in 2025, so those two come from its public search.)
- **Reddit**: public comments, when Reddit answers. It mostly refuses anyone signed out,
  and a refusal is taken as one
- **YouTube, blogs and personal sites**: the feed they publish

**Nothing is kept.** No part of this is saved, cached or logged: this module has no way
to reach the database, and a corpus prints as a count, not as its text.

**Only their own words.** Reposts, quoted text, code, and lines that repeat from one post
to the next are left out. So is a shared blog, unless its feed says which posts are theirs.

**Gently.** A few requests at a time, a limit for each site, and a site that refuses isn't
asked again. Somebody who asked Bluesky not to show their posts to signed-out visitors is
left alone. Everything left out is named in ``notes``.

Each sample carries the address it came from, and so does every link and mention in it.
Nothing here feeds the same-person score: see ``tests/eval_footprint_depth.py``.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Iterable, Optional
from urllib.parse import quote, urlencode, urljoin, urlsplit

import httpx

from . import match, pagefetch, stylometry
from .brand import _LinkReader
from .manifest import HONEST_AGENT
from .pagedata import off_the_loop
from .profile import MASTODON, Profile, account_key, iso

BUDGET = 20.0               # seconds for one account; what has arrived by then is kept
AT_ONCE = 4                 # requests to one site at a time
REQUESTS = {"api.github.com": 16, "hacker-news.firebaseio.com": 100}   # for one search
MAX_REQUESTS = 30           # the same, for every other site

MAX_SAMPLES = 150
MAX_CHARS = 20_000          # of one post
MAX_MARKUP = 200_000        # of one post, before its tags are taken off
BLUESKY_POSTS = 50
MASTODON_POSTS = 40
HN_ITEMS = 30
REDDIT_COMMENTS = 50
GITHUB_ITEMS = 30
READMES = 3
FEED_ENTRIES = 30
REPEATED_LINE = 25          # characters: a longer line that comes back is a footer

#: Where a platform keeps an account's feed. Other sites say so on the page itself.
FEEDS = {
    "substack.com": "https://{}.substack.com/feed", "medium.com": "https://medium.com/feed/@{}",
    "wordpress.com": "https://{}.wordpress.com/feed/", "tumblr.com": "https://{}.tumblr.com/rss",
    "blogspot.com": "https://{}.blogspot.com/feeds/posts/default?alt=rss", "dev.to": "https://dev.to/feed/{}",
}


@dataclass(frozen=True)
class Sample:
    """One piece of writing and where it is."""

    text: str = field(repr=False)
    source: str                       # "Bluesky's public API"
    url: str                          # the post itself
    kind: str = "post"                # post | comment | commit | issue | readme | article | video
    at: Optional[str] = None          # ISO 8601, UTC
    urls: tuple[str, ...] = field(default=(), repr=False)
    mentions: tuple[str, ...] = field(default=(), repr=False)   # accounts, as site/username


@dataclass
class AccountCorpus:
    account_key: str
    samples: list[Sample] = field(default_factory=list, repr=False)
    notes: list[str] = field(default_factory=list)   # what couldn't be read, or was left out
    fetched_at: str = field(default_factory=lambda: datetime.now(timezone.utc).replace(microsecond=0).isoformat())
    _lines: set[str] = field(default_factory=set, repr=False)

    @property
    def texts(self) -> list[str]:
        return [s.text for s in self.samples]

    @property
    def word_count(self) -> int:
        """Counted the way :mod:`footprint.stylometry` counts."""
        return stylometry.extract_profile(self.texts).word_count

    @property
    def outbound_urls(self) -> dict[str, list[str]]:
        """Every address they linked to, each with the posts that link there."""
        return self._where("urls")

    @property
    def mentions(self) -> dict[str, list[str]]:
        """Every account they named or answered, each with the posts that do."""
        return self._where("mentions")

    def _where(self, what: str) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for s in self.samples:
            for value in getattr(s, what):
                out.setdefault(value, []).append(s.url)
        return out

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def add(self, text: str, source: str, url: str, *, kind: str = "post", at: Any = None,
            urls: Iterable[str] = (), mentions: Iterable[str] = ()) -> None:
        """Keep one piece of writing, without the lines they have already used."""
        if len(self.samples) >= MAX_SAMPLES:
            return
        lines = []
        for line in text[:MAX_CHARS].splitlines():
            line = " ".join(line.split())
            if len(line) >= REPEATED_LINE:
                if line.casefold() in self._lines:
                    continue
                self._lines.add(line.casefold())
            if line:
                lines.append(line)
        home = self.account_key.split("/")[0]
        out = dict.fromkeys(u for u in urls if re.match(r"https?://[^/\s]+\.", u, re.I) and match.link_host(u) != home)
        named = dict.fromkeys(m for m in mentions if m != self.account_key)
        if lines or out or named:
            self.samples.append(Sample("\n".join(lines), source, url, kind, _when(at), tuple(out), tuple(named)))


# ---------------------------------------------------------- down to the words --

_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.I)


def _urls(text: str) -> list[str]:
    return [u.rstrip(".,;:!?*_`") for u in _URL.findall(text)]


class _Words(HTMLParser):
    """The text of some HTML, and its links. Not what is quoted, and not code."""

    SKIP = {"blockquote", "pre", "code", "script", "style", "table", "figure"}
    BREAK = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.links: list[str] = []
        self._in: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._in.append(tag)
        if tag in self.BREAK:
            self.out.append("\n")
        if tag == "a" and not self._in:
            attrs = dict(attrs)
            if not re.search(r"\b(?:mention|hashtag)\b", attrs.get("class") or ""):
                self.links.append((attrs.get("href") or "").strip())

    def handle_startendtag(self, tag, attrs):
        if tag in self.BREAK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self._in:
            while self._in.pop() != tag:
                pass

    def handle_data(self, data):
        if not self._in:
            self.out.append(data)


def _from_html(markup: Any) -> tuple[str, list[str]]:
    reader = _Words()
    # A last tag lets go of the text before it. close() would too, but takes minutes over
    # a page of half-open tags, and these pages are strangers'.
    reader.feed(str(markup or "")[:MAX_MARKUP] + "<br>")
    # "> " starts a quotation on Hacker News and in many comments.
    lines = [line for line in "".join(reader.out).splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines), reader.links


def _from_markdown(text: Any) -> tuple[str, list[str]]:
    """GitHub's and Reddit's comments. Quotations, code, tables and badges go."""
    text = str(text or "")[:MAX_CHARS].replace("\r", "")
    lines, fenced = [], False
    for line in text.splitlines():
        bare = line.strip()
        if bare.startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and not bare.startswith((">", "|", "- [ ]", "- [x]")) and not line.startswith(("    ", "\t")):
            lines.append(re.sub(r"^#+\s*", "", line))
    text = re.sub(r"<!--.*?(?:-->|$)", " ", "\n".join(lines), flags=re.S)
    text = re.sub(r"!\[[^\[\]]*\]\([^()]*\)", " ", text)
    links = _urls(text)
    text = re.sub(r"`[^`\n]*`", " ", text)
    text = re.sub(r"\[([^\[\]]*)\]\([^()]*\)", r"\1", text)
    return re.sub(r"</?[a-zA-Z][^<>]*>", " ", text), links


def _when(value: Any) -> Optional[str]:
    """Any date a feed or an API gives, as ISO 8601 in UTC."""
    if (found := iso(value)) or not isinstance(value, str):
        return found
    try:
        return iso(parsedate_to_datetime(value).isoformat())
    except (ValueError, TypeError, IndexError, OverflowError):
        return None


# --------------------------------------------------------------------- feeds --

def _tag(xml: str, *names: str) -> str:
    """What is inside the first of these tags that has something in it."""
    for name in names:
        m = re.search(rf"<{name}(?:\s[^<>]*)?>", xml, re.I)
        end = xml.find(f"</{name}>", m.end()) if m and not m.group(0).endswith("/>") else -1
        if end < 0:
            continue
        inside = xml[m.end():end].strip()
        if inside.startswith("<![CDATA["):
            return inside[9:].removesuffix("]]>").strip()
        if inside:
            return inside if re.search(r"type=[\"']xhtml", m.group(0)) else html.unescape(inside)
    return ""


def _entries(feed: str) -> list[dict]:
    out = []
    for raw in re.split(r"<(?:item|entry)(?=[\s>])", feed, flags=re.I)[1:FEED_ENTRIES + 1]:
        link = re.search(r"<link\b[^<>]*\bhref=[\"']([^\"']+)", raw, re.I)
        author = re.sub(r"<[^<>]*>", " ", _tag(raw, "name", "dc:creator", "author"))
        out.append(dict(body=_tag(raw, "content:encoded", "content", "media:description", "description", "summary"),
                        url=_tag(raw, "link") or (html.unescape(link.group(1)) if link else ""),
                        author=" ".join(author.split()), at=_tag(raw, "pubDate", "published", "updated", "dc:date")))
    return out


def _theirs(entries: list[dict], names: Iterable[str]) -> tuple[list[dict], Optional[str]]:
    """The entries one person wrote. A feed with several authors needs a name to go by."""
    authors = {match.fold(e["author"]) for e in entries if e["author"]}
    known = {match.fold(n) for n in names if n}
    if not authors:
        return entries, "The feed doesn't say who wrote each post" if entries else None
    if len(authors) == 1 and (not known or authors & known or " " not in min(authors)):
        return entries, None    # one author: them, or a signature like "admin"
    mine = [e for e in entries if match.fold(e["author"]) in known]
    return mine, f"{len(entries) - len(mine)} posts by other people on a shared blog were left out"


def feed_on(page: str, url: str) -> Optional[str]:
    """The feed a page says it has, leaving out feeds of other people's comments."""
    reader = _LinkReader()
    reader.feed(page)
    for link in reader.feeds:
        try:
            address = urljoin(url, link.strip())
        except ValueError:
            continue
        if "comments" not in urlsplit(address).path.casefold():
            return address
    return None


# ----------------------------------------------------------------- collecting --

class _Refused(Exception):
    pass


class Harvester:
    """One search's reading. Make a new one for each: its limits count from zero."""

    def __init__(self, web: httpx.AsyncClient, closed: Optional[dict[str, str]] = None) -> None:
        """``web`` comes from :func:`footprint.pagefetch.client`, because people's own
        sites and servers are among the addresses. ``closed`` lets several share what has refused."""
        self.web = web
        self._gates: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(AT_ONCE))
        self._asked: dict[str, int] = defaultdict(int)
        self._closed: dict[str, str] = {} if closed is None else closed   # sites that refused, and how they put it

    async def _get(self, url: str, kinds: tuple[str, ...], **params) -> pagefetch.Page:
        if params:
            url += "?" + urlencode(params)
        host = urlsplit(url).hostname or ""
        async with self._gates[host]:
            if host in self._closed:
                raise _Refused(self._closed[host])
            if self._asked[host] >= REQUESTS.get(host, MAX_REQUESTS):
                raise _Refused(f"{host}: the limit for one search was reached")
            self._asked[host] += 1
            page = await pagefetch.get(url, self.web, kinds, agent=HONEST_AGENT)
            if page.error and ("refused" in page.error or "bot check" in page.error):
                self._closed[host] = f"{host}: {page.error[0].lower() + page.error[1:]}"
                raise _Refused(self._closed[host])
        return page

    async def _json(self, corpus: AccountCorpus, url: str, **params) -> Any:
        """The answer, or None with a note saying why there isn't one."""
        host = urlsplit(url).hostname
        try:
            page = await self._get(url, ("json",), **params)
        except _Refused as why:
            corpus.note(str(why))
            return None
        if page.error:
            corpus.note(f"{host}: {page.error[0].lower() + page.error[1:]}")
            return None
        try:
            return json.loads(page.text)
        except (ValueError, RecursionError):
            corpus.note(f"{host}: the answer couldn't be read")
            return None

    # -- one reader for each place

    async def _bluesky(self, p: Profile, c: AccountCorpus) -> None:
        actor = urlsplit(p.url).path.rstrip("/").split("/")[-1] or p.username
        data = await self._json(c, "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed",
                                actor=actor, limit=BLUESKY_POSTS, filter="posts_with_replies")
        for item in _dicts(data, "feed"):
            post, author = _dict(item.get("post")), _dict(_dict(item.get("post")).get("author"))
            if item.get("reason"):   # a repost, or a pinned post that comes again
                continue
            if any(x.get("val") == "!no-unauthenticated" for x in _dicts(author, "labels")):
                c.samples.clear()
                c.note("They asked Bluesky not to show their posts to signed-out visitors, so none were read")
                return
            record, handle = _dict(post.get("record")), author.get("handle") or actor
            raw, urls, named = str(record.get("text") or "").encode(), [], []
            for facet in sorted(_dicts(record, "facets"), key=lambda f: -_at(f, "byteStart")):
                start, end = (min(_at(facet, k), len(raw)) for k in ("byteStart", "byteEnd"))
                if end <= start:
                    continue
                for feature in _dicts(facet, "features"):
                    what = str(feature.get("$type"))
                    if what.endswith("#link"):
                        urls.append(str(feature.get("uri") or ""))
                    elif what.endswith("#mention"):
                        named.append(account_key("bsky.app", raw[start:end].decode(errors="ignore")))
                    else:
                        continue
                    raw = raw[:start] + b" " * (end - start) + raw[end:]
            embed = _dict(record.get("embed"))
            external = _dict(embed.get("external")) or _dict(_dict(embed.get("media")).get("external"))
            urls.append(str(external.get("uri") or ""))
            answered = _dict(_dict(_dict(item.get("reply")).get("parent")).get("author")).get("handle")
            if answered and answered != "handle.invalid":
                named.append(account_key("bsky.app", answered))
            c.add(raw.decode(errors="ignore"), "Bluesky's public API",
                  f"https://bsky.app/profile/{handle}/post/{str(post.get('uri')).rsplit('/', 1)[-1]}",
                  at=record.get("createdAt"), urls=urls, mentions=named)

    async def _mastodon(self, p: Profile, c: AccountCorpus) -> None:
        host = urlsplit(p.url).hostname
        who = await self._json(c, f"https://{host}/api/v1/accounts/lookup", acct=p.username)
        if not _dict(who).get("id"):
            return
        posts = await self._json(c, f"https://{host}/api/v1/accounts/{quote(str(who['id']), safe='')}/statuses",
                                 limit=MASTODON_POSTS, exclude_reblogs="true")
        for s in _dicts(posts):
            if s.get("reblog"):
                continue
            text, links = _from_html(s.get("content"))
            named = [account_key(host, str(m.get("acct"))) for m in _dicts(s, "mentions") if m.get("acct")]
            text = re.sub(r"(?<![\w@])@[\w.-]+(?:@[\w.-]+)?", " ", text) if named else text
            c.add(text, f"{host}'s public API", str(s.get("url") or p.url), at=s.get("created_at"),
                  urls=links + [str(_dict(s.get("card")).get("url") or "")], mentions=named)

    async def _hackernews(self, p: Profile, c: AccountCorpus) -> None:
        base = "https://hacker-news.firebaseio.com/v0"
        user = await self._json(c, f"{base}/user/{quote(p.username, safe='')}.json")
        ids = [i for i in _dict(user).get("submitted") or [] if isinstance(i, int)][:HN_ITEMS]
        for item in await asyncio.gather(*(self._json(c, f"{base}/item/{i}.json") for i in ids)):
            item = _dict(item)
            if item.get("deleted") or item.get("dead"):
                continue
            text, links = _from_html(item.get("text"))
            c.add(text, "Hacker News' public API", f"https://news.ycombinator.com/item?id={item.get('id')}",
                  kind="comment" if item.get("type") == "comment" else "post", at=item.get("time"),
                  urls=links + [str(item.get("url") or "")])

    async def _reddit(self, p: Profile, c: AccountCorpus) -> None:
        data = await self._json(c, f"https://www.reddit.com/user/{quote(p.username, safe='')}/comments.json",
                                limit=REDDIT_COMMENTS, raw_json=1)
        for child in _dicts(_dict(_dict(data).get("data")), "children"):
            post = _dict(child.get("data"))
            if post.get("distinguished") or post.get("body") in ("[deleted]", "[removed]"):
                continue
            text, links = _from_markdown(post.get("body"))
            c.add(text, "Reddit's public JSON", "https://www.reddit.com" + str(post.get("permalink") or ""),
                  kind="comment", at=post.get("created_utc"), urls=links,
                  mentions=[account_key("reddit.com", n) for n in re.findall(r"(?<![\w/])/?u/([\w-]{3,20})", text)])

    async def _github(self, p: Profile, c: AccountCorpus) -> None:
        if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", p.username):
            return
        api, me = "https://api.github.com", p.username.casefold()

        def add(body: Any, source: str, url: Any, kind: str, at: Any) -> None:
            text, links = _from_markdown(body)
            c.add(text, source, str(url or p.url), kind=kind, at=at, urls=links, mentions=[
                account_key("github.com", n) for n in re.findall(r"(?<![\w@/.])@([A-Za-z0-9-]{1,39})\b(?!/)", text)])

        async def commits() -> None:
            found = await self._json(c, f"{api}/search/commits", q=f"author:{p.username}", sort="author-date",
                                     per_page=GITHUB_ITEMS)
            for item in _dicts(found, "items"):
                message = str(_dict(item.get("commit")).get("message") or "")
                if len(item.get("parents") or []) > 1 or re.match(r"(?:Merge|Bump|Revert) ", message):
                    continue
                message = re.sub(r"(?im)^(?:[a-z]+(?:-[a-z]+)*-by|change-id|cc|fixes|closes|refs?):.*$", "", message)
                add(message, "GitHub's public search", item.get("html_url"), "commit",
                    _dict(_dict(item.get("commit")).get("author")).get("date"))

        async def opened() -> None:
            found = await self._json(c, f"{api}/search/issues", q=f"author:{p.username}", sort="created",
                                     per_page=GITHUB_ITEMS)
            for item in _dicts(found, "items"):
                add(item.get("body"), "GitHub's public search", item.get("html_url"), "issue", item.get("created_at"))

        async def comments() -> None:
            for event in _dicts(await self._json(c, f"{api}/users/{p.username}/events/public", per_page=100)):
                payload = _dict(event.get("payload"))
                said = _dict(payload.get("comment")) or _dict(payload.get("review"))
                if str(_dict(said.get("user")).get("login")).casefold() == me and not said.get("performed_via_github_app"):
                    add(said.get("body"), "GitHub's public events", said.get("html_url"), "comment", event.get("created_at"))

        async def readmes() -> None:
            repos = _dicts(await self._json(c, f"{api}/users/{p.username}/repos", sort="pushed", per_page=30))
            own = sorted((r for r in repos if not r.get("fork") and r.get("name")),
                         key=lambda r: -(r.get("stargazers_count") or 0))[:READMES]
            for repo in own:
                name = quote(str(repo["name"]), safe="")
                try:
                    page = await self._get(f"https://raw.githubusercontent.com/{p.username}/{name}/HEAD/README.md",
                                           ("text/plain",))
                except _Refused as why:
                    c.note(str(why))
                    return
                if not page.error:
                    add(page.text, "the project's README", repo.get("html_url"), "readme", None)

        await asyncio.gather(commits(), opened(), comments(), readmes())

    async def _feed(self, url: str, c: AccountCorpus, names: Iterable[str], kind: str = "article") -> None:
        host = urlsplit(url).hostname
        try:
            page = await self._get(url, ("xml", "rss", "atom", "text/plain"))
        except _Refused as why:
            c.note(str(why))
            return
        if page.error:
            c.note(f"{host}'s feed: {page.error[0].lower() + page.error[1:]}")
            return

        def read() -> None:
            mine, note = _theirs(_entries(page.text), names)
            if note:
                c.note(note)
            for e in mine:
                if kind == "video":
                    text, links = e["body"], _urls(e["body"])
                else:
                    text, links = _from_html(e["body"])
                c.add(text, f"{host}'s public feed", urljoin(page.url, e["url"]), kind=kind, at=e["at"],
                      urls=[urljoin(page.url, link) for link in links if not link.startswith(("#", "mailto:"))])

        await off_the_loop(read)

    # -- what to call

    async def account(self, p: Profile) -> AccountCorpus:
        """What this account has written lately. Never raises for a site's own faults."""
        c = AccountCorpus(p.key)
        names = (p.display_name or "", p.username)
        readers = {"bsky.app": self._bluesky, "news.ycombinator.com": self._hackernews,
                   "reddit.com": self._reddit, "github.com": self._github}
        host = urlsplit(p.url).hostname
        if p.hidden:
            c.note("The platform only shows this profile to signed-in visitors")
        elif p.site in readers:
            await self._within(readers[p.site](p, c), c)
        elif p.site in MASTODON or f"{host}'s public API" in p.sources.values():
            await self._within(self._mastodon(p, c), c)
        elif p.site == "youtube.com":
            if channel := p.external_ids.get("youtube_channel_id"):
                await self._within(self._feed("https://www.youtube.com/feeds/videos.xml?"
                                              + urlencode({"channel_id": channel}), c, names, "video"), c)
            else:
                c.note("The channel's number isn't known, and its feed needs it")
        elif p.site in FEEDS:
            await self._within(self._feed(FEEDS[p.site].format(quote(p.username.lstrip("@"), safe="")), c, names), c)
        else:
            c.note(f"Footprint doesn't know a public way to read posts on {p.name}")
        return c

    async def website(self, url: str, names: Iterable[str] = ()) -> AccountCorpus:
        """A blog or personal site, by the feed it offers. Only for a page already known to
        be theirs; ``names`` picks out their posts when several people write there."""
        c = AccountCorpus(match.link_key(url))

        async def read() -> None:
            try:
                page = await self._get(url, ("html",))
            except _Refused as why:
                c.note(str(why))
                return
            if page.error:
                c.note(f"{match.link_host(url)}: {page.error[0].lower() + page.error[1:]}")
            elif feed := await off_the_loop(feed_on, page.text, page.url):
                await self._feed(feed, c, names)
            else:
                c.note(f"{match.link_host(url)} doesn't offer a feed")

        await self._within(read(), c)
        return c

    async def _within(self, work, c: AccountCorpus) -> None:
        try:
            await asyncio.wait_for(work, BUDGET)
        except asyncio.TimeoutError:
            c.note(f"Stopped after {BUDGET:g} seconds, with what had arrived")
        except (TypeError, ValueError, AttributeError, KeyError) as exc:   # an answer in a shape nobody expected
            c.note(f"Part of the answer couldn't be read ({type(exc).__name__})")


# Other people's servers can answer with any shape at all.

def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any, key: Optional[str] = None) -> list[dict]:
    if key is not None:
        value = _dict(value).get(key)
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _at(facet: dict, key: str) -> int:
    value = _dict(facet.get("index")).get(key)
    return value if isinstance(value, int) and value >= 0 else 0
