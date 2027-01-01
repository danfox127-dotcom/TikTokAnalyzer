"""What a found account's public profile says about itself.

Public details only. Footprint never signs in and never works around a login
wall: when a platform shows a profile only to signed-in visitors, the profile
is marked *hidden by the platform* and left at that.

Three ways in, in order:

1. **Open public endpoints** a few platforms run for anyone -- GitHub, GitLab,
   Bluesky, Mastodon, Reddit, Keybase, Hacker News, YouTube's feeds -- and the
   data TikTok embeds in its own page.
   These give the richest fields, including a self-reported location and the
   times of recent public posts (which :mod:`footprint.timezone` turns into a
   time-zone hint).
2. **The page's own markup** (:mod:`footprint.pagedata`): structured data and
   the profile many sites embed, when they are about this account.
3. **OpenGraph tags**, the preview data almost every page serves to chat
   apps: a name, a description and a picture. Read with the same parser Faves
   uses (:func:`favorites.resolve.parse_meta`).

Every field records where it came from, so a verdict built on it can say so.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional
from urllib.parse import quote, unquote, urlparse

import httpx

from favorites.resolve import parse_meta

from . import config, gpg, pagedata
from .manifest import ALIASES, USER_AGENT, agent_for

logger = logging.getLogger(__name__)

TIMEOUT = 8.0
HN_ITEMS = 30        # a Hacker News user's latest posts and comments to date
MAX_TOPICS = 10

# Mastodon servers share one API. These are the large ones the site lists know.
MASTODON = {"mastodon.social", "mastodon.online", "mstdn.social", "mas.to", "fosstodon.org",
            "hachyderm.io", "infosec.exchange", "techhub.social", "mastodon.world",
            "mastodon.cloud", "mstdn.io", "mastodon.xyz"}

LOGIN_WALL = re.compile(r"/(accounts/)?(login|signin|sign_in|auth)\b", re.I)

# Links in a bio: full addresses; bare ones with a path (brand.coffee/shop);
# and bare domains on common endings (marisol.kitchen would be missed, but
# "e.g." and "i.e." aren't taken for links).
URL_RE = re.compile(
    r"(?:https?://[^\s<>\"'()]+)"
    r"|(?:(?<![@\w.-])(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,24}/[^\s<>\"'()]*)"
    r"|(?:(?<![@\w.-])(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\."
    r"(?:com|net|org|io|co|ee|me|app|dev|ly|link|bio|page|xyz|uk|us|ca|de|fr|au|tv|gg|fm|so|ai|"
    r"studio|shop|store|blog|social)\b(?![.@\w]))",
    re.I,
)


def account_key(site: str, username: str) -> str:
    """One account: a site *and* a username, since a person can have two on one site."""
    name = username.casefold().lstrip("@")
    if site == "bsky.app":  # "orla" and "orla.bsky.social" are the same account
        name = name.removesuffix(".bsky.social")
    return f"{site}/{name}"


@dataclass
class Profile:
    site: str
    name: str
    username: str
    url: str
    display_name: Optional[str] = None
    bio: Optional[str] = None
    avatar_url: Optional[str] = None
    links: list[str] = field(default_factory=list)
    location: Optional[str] = None
    created_at: Optional[str] = None
    last_active: Optional[str] = None
    post_times: list[str] = field(default_factory=list)  # ISO 8601, UTC
    sources: dict[str, str] = field(default_factory=dict)
    hidden: bool = False
    note: Optional[str] = None
    # The page a "found" pointed to turned out not to be a profile:
    # and this is why.
    doubt: Optional[str] = None
    external_ids: dict[str, str] = field(default_factory=dict)  # {"tiktok_id": "123"}
    verified_proofs: list[dict] = field(default_factory=list)   # {type, target, url, source}
    topics: list[str] = field(default_factory=list)             # languages, subreddits, video words
    orgs: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)             # published by the owner
    schema_meta: dict[str, str] = field(default_factory=dict)   # job_title, alumni_of, repositories
    # Filled in by footprint.match.fingerprint
    photo_hash: Optional[str] = None
    photo_thumb: Optional[str] = None
    photo_hashes: dict[str, str] = field(default_factory=dict)  # dhash, phash, crop

    @property
    def key(self) -> str:
        return account_key(self.site, self.username)

    def to_dict(self) -> dict:
        return asdict(self) | {"key": self.key}

    def for_a_person(self) -> dict:
        """What a search for a person sends to the page, and so to its downloads:
        everything but the times of their posts, which add up to their daily hours."""
        out = self.to_dict()
        del out["post_times"]
        return out

    def set(self, key: str, value, source: str) -> None:
        """Fill a field if it is still empty, remembering where the value came from."""
        if value in (None, "", []) or getattr(self, key) not in (None, "", []):
            return
        setattr(self, key, value)
        self.sources[key] = source

    def add_links(self, links, source: str) -> None:
        for link in links:
            link = _clean_link(link)
            if link and link not in self.links:
                self.links.append(link)
                self.sources.setdefault("links", source)

    def add(self, key: str, values, source: str, limit: int = MAX_TOPICS) -> None:
        """Add to a list field (topics, orgs, emails), without repeats."""
        have = getattr(self, key)
        for value in values:
            if value and value not in have and len(have) < limit:
                have.append(value)
                self.sources.setdefault(key, source)
                if key == "emails":  # each address says where its owner put it
                    self.sources[f"email {value}"] = source

    def add_ids(self, ids: dict, source: str) -> None:
        for key, value in ids.items():
            if value and key not in self.external_ids:
                self.external_ids[key] = str(value)
                self.sources.setdefault("external_ids", source)

    def prove(self, kind: str, url: str, source: str) -> None:
        """A link to another account that somebody checked, not just typed."""
        proof = dict(type=kind, target=target_of(url), url=url, source=source)
        if proof["target"] and proof not in self.verified_proofs:
            self.verified_proofs.append(proof)
            self.sources.setdefault("verified_proofs", source)


# ---------------------------------------------------------------- helpers --

def target_of(url: str) -> str:
    """An address as ``host/path``, one spelling per account."""
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = (parsed.hostname or "").removeprefix("www.")
    return (ALIASES.get(host, host) + parsed.path.rstrip("/")).lower()


EMAIL_RE = re.compile(r"(?<![\w.+-])[a-z0-9][\w.+-]*@(?:[a-z0-9-]+\.)+[a-z]{2,}(?![\w@])", re.I)


def emails_in(text: Optional[str]) -> list[str]:
    """Addresses written out in a bio. ``name@server`` with a leading @ is a
    Mastodon name, not an address."""
    return [m.group(0).lower() for m in EMAIL_RE.finditer(text or "") if not
            (text or "")[:m.start()].endswith("@")]


TITLE_STOPWORDS = set("""about after again best every first from have here how into just make more most new
official part this that the then they video videos vlog what when where which with without your you
and are for our out its was why who will live episode shorts short trailer""".split())


def title_words(titles: list[str]) -> list[str]:
    """Words that turn up in at least two titles, the most common first."""
    counts = Counter(w for t in titles for w in set(re.findall(r"[^\W\d_]{4,}", t.casefold()))
                     if w not in TITLE_STOPWORDS)
    return [w for w, n in counts.most_common() if n >= 2]



def _clean_link(link: Optional[str]) -> Optional[str]:
    if not link:
        return None
    link = link.strip().rstrip(".,;:!)")
    if not link:
        return None
    if not re.match(r"^https?://", link, re.I):
        link = "https://" + link
    return link


def links_in(text: Optional[str]) -> list[str]:
    return [m.group(0) for m in URL_RE.finditer(text or "")]


def strip_html(text: Optional[str]) -> Optional[str]:
    if not text:
        return text
    text = re.sub(r"<br\s*/?>|</p>\s*<p>", "\n", text, flags=re.I)
    return html_lib.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def hrefs(text: Optional[str]) -> list[str]:
    return [html_lib.unescape(h) for h in re.findall(r'href="([^"]+)"', text or "")]


def iso(value) -> Optional[str]:
    """Any timestamp (ISO text or Unix seconds) as ISO 8601 in UTC."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def clean_title(title: Optional[str], site_name: str, username: str) -> Optional[str]:
    """``Marisol Cooks (@marisol.cooks) • Instagram photos and videos`` -> ``Marisol Cooks``."""
    if not title:
        return None
    t = html_lib.unescape(title).strip()
    t = re.sub(r"^Profile:\s+", "", t)  # Hacker News
    t = re.split(r"\s+(?:\||•|·|–|—|-)\s+", t)[0]
    t = re.sub(r"\s*\((?:@)?" + re.escape(username) + r"\)\s*", " ", t, flags=re.I)
    t = re.sub(r"\s*\(@[^)]*\)\s*", " ", t).strip(" @")
    if not t or t.lower() in {site_name.lower(), "x", "profile", "user", "login", "log in"}:
        return None
    return t


async def _get_json(client: httpx.AsyncClient, url: str, _headers: Optional[dict] = None, **params):
    resp = await client.get(url, params=params or None, timeout=TIMEOUT, follow_redirects=True,
                            headers=_headers or {"User-Agent": USER_AGENT, "Accept": "application/json"})
    if resp.status_code != 200:
        return None
    return resp.json()


# ------------------------------------------------------- open endpoints --

async def _github(p: Profile, client: httpx.AsyncClient) -> None:
    src = "GitHub's public API"
    base = f"https://api.github.com/users/{quote(p.username)}"
    headers = config.github_headers()
    data = await _get_json(client, base, headers)
    if isinstance(data, dict):
        p.set("display_name", data.get("name"), src)
        p.set("bio", data.get("bio"), src)
        p.set("avatar_url", data.get("avatar_url"), src)
        p.set("location", data.get("location"), src)
        p.set("created_at", iso(data.get("created_at")), src)
        p.add_links([data.get("blog")] + links_in(data.get("bio")), src)
        p.add("emails", [(data.get("email") or "").lower()] + emails_in(data.get("bio")), "their GitHub profile")
        if data.get("company"):
            p.add("orgs", [c.lstrip("@") for c in re.split(r"[,\s]+(?=@)", data["company"].strip())], src)
        if data.get("id"):
            p.add_ids({"github_uid": data["id"]}, src)
        if data.get("twitter_username"):
            p.add_links([f"https://x.com/{data['twitter_username']}"], src)

    async def socials() -> None:
        found = await _get_json(client, base + "/social_accounts", headers)
        if isinstance(found, list):
            p.add_links([s.get("url") for s in found if isinstance(s, dict)], src)

    async def events() -> None:
        found = await _get_json(client, base + "/events/public", headers, per_page=100)
        if isinstance(found, list):
            p.post_times = [t for t in (iso(e.get("created_at")) for e in found) if t]

    async def repos() -> None:
        found = await _get_json(client, base + "/repos", headers, sort="updated", per_page=30)
        if not isinstance(found, list) or not found:
            return
        own = [r for r in found if not r.get("fork")]
        languages = Counter(r["language"] for r in own if r.get("language"))
        tags = Counter(t for r in own for t in r.get("topics") or [])
        p.add("topics", [n for n, _ in languages.most_common(4)] + [n for n, _ in tags.most_common(6)], src)
        p.schema_meta["repositories"] = f"{len(own)} of the latest {len(found)} are their own, not copies"
        p.sources["repositories"] = src

    async def orgs() -> None:
        found = await _get_json(client, base + "/orgs", headers)
        if isinstance(found, list):
            p.add("orgs", [o.get("login") for o in found if isinstance(o, dict)], src)

    async def key() -> None:
        # Not the API: no token goes here.
        resp = await client.get(f"https://github.com/{quote(p.username)}.gpg", timeout=TIMEOUT,
                                follow_redirects=True, headers={"User-Agent": USER_AGENT})
        if resp.status_code == 200:
            p.add("emails", gpg.emails(resp.text), "their public PGP key on GitHub")

    # One that fails leaves the others alone.
    for result in await asyncio.gather(socials(), events(), repos(), orgs(), key(), return_exceptions=True):
        if isinstance(result, Exception):
            logger.debug("part of GitHub failed for %s: %s", p.url, result)


async def _gitlab(p: Profile, client: httpx.AsyncClient) -> None:
    src = "GitLab's public API"
    found = await _get_json(client, "https://gitlab.com/api/v4/users", username=p.username)
    if not (isinstance(found, list) and found):
        return
    data = await _get_json(client, f"https://gitlab.com/api/v4/users/{found[0]['id']}") or found[0]
    p.set("display_name", data.get("name"), src)
    p.set("bio", data.get("bio"), src)
    p.set("avatar_url", data.get("avatar_url"), src)
    p.set("location", data.get("location"), src)
    p.set("created_at", iso(data.get("created_at")), src)
    p.add_links([data.get("website_url")] + links_in(data.get("bio")), src)


async def _bluesky(p: Profile, client: httpx.AsyncClient) -> None:
    src = "Bluesky's public API"
    actor = urlparse(p.url).path.rstrip("/").split("/")[-1] or p.username
    base = "https://public.api.bsky.app/xrpc"
    data = await _get_json(client, f"{base}/app.bsky.actor.getProfile", actor=actor)
    if not isinstance(data, dict):
        return
    p.set("display_name", data.get("displayName"), src)
    p.set("bio", data.get("description"), src)
    p.set("avatar_url", data.get("avatar"), src)
    p.set("created_at", iso(data.get("createdAt")), src)
    p.add_links(links_in(data.get("description")), src)
    p.add("emails", emails_in(data.get("description")), "their Bluesky bio")
    if data.get("did"):
        p.add_ids({"bluesky_did": data["did"]}, src)
    feed = await _get_json(client, f"{base}/app.bsky.feed.getAuthorFeed", actor=actor, limit=100,
                           filter="posts_no_replies")
    if isinstance(feed, dict):
        times = [iso(((item.get("post") or {}).get("record") or {}).get("createdAt"))
                 for item in feed.get("feed", []) if not item.get("reason")]
        p.post_times = [t for t in times if t]


async def _mastodon(p: Profile, client: httpx.AsyncClient, host: Optional[str] = None) -> None:
    host = host or urlparse(p.url).hostname
    src = f"{host}'s public API"
    data = await _get_json(client, f"https://{host}/api/v1/accounts/lookup", acct=p.username)
    if not isinstance(data, dict):
        return
    p.set("display_name", data.get("display_name"), src)
    p.set("bio", strip_html(data.get("note")), src)
    p.set("avatar_url", data.get("avatar"), src)
    p.set("created_at", iso(data.get("created_at")), src)
    p.add_links(hrefs(data.get("note")), src)
    p.add("emails", emails_in(strip_html(data.get("note"))), f"their bio on {host}")
    for f in data.get("fields") or []:
        value = f.get("value") or ""
        if f.get("verified_at"):  # the server saw that page link back here
            for link in hrefs(value)[:1]:
                p.prove("rel_me", link, f"{host} checked that this page links back")
        p.add_links(hrefs(value), src)
        if re.search(r"location|based|where|city|lives", f.get("name") or "", re.I):
            p.set("location", strip_html(value), src)
    statuses = await _get_json(client, f"https://{host}/api/v1/accounts/{data.get('id')}/statuses",
                               limit=40)
    if isinstance(statuses, list):
        p.post_times = [t for t in (iso(s.get("created_at")) for s in statuses) if t]


async def _reddit(p: Profile, client: httpx.AsyncClient) -> None:
    src = "Reddit's public JSON"
    about = await _get_json(client, f"https://www.reddit.com/user/{quote(p.username)}/about.json")
    data = (about or {}).get("data") if isinstance(about, dict) else None
    if not isinstance(data, dict):
        return
    sub = data.get("subreddit") or {}
    p.set("display_name", sub.get("title"), src)
    p.set("bio", sub.get("public_description"), src)
    p.set("avatar_url", html_lib.unescape(data.get("snoovatar_img") or data.get("icon_img") or "")
          .split("?")[0] or None, src)
    p.set("created_at", iso(data.get("created_utc")), src)
    p.add_links(links_in(sub.get("public_description")), src)
    times = []
    subreddits: Counter = Counter()
    for kind in ("submitted", "comments"):
        listing = await _get_json(client, f"https://www.reddit.com/user/{quote(p.username)}/{kind}.json",
                                  limit=100)
        for child in ((listing or {}).get("data") or {}).get("children", []) if isinstance(listing, dict) else []:
            post = child.get("data") or {}
            times.append(iso(post.get("created_utc")))
            if post.get("subreddit") and not post["subreddit"].startswith("u_"):
                subreddits[post["subreddit"]] += 1
    p.post_times = [t for t in times if t]
    p.add("topics", [f"r/{name}" for name, _ in subreddits.most_common(MAX_TOPICS)], src)
    p.add("emails", emails_in(sub.get("public_description")), "their Reddit bio")


async def _keybase(p: Profile, client: httpx.AsyncClient) -> None:
    """Keybase checks that whoever holds the key also controls each account."""
    src = "Keybase's public API"
    data = await _get_json(client, "https://keybase.io/_/api/1.0/user/lookup.json", usernames=p.username)
    them = (data or {}).get("them") if isinstance(data, dict) else None
    user = them[0] if them else None
    if not isinstance(user, dict):
        return
    about = user.get("profile") or {}
    p.set("display_name", about.get("full_name"), src)
    p.set("bio", about.get("bio"), src)
    p.set("location", about.get("location"), src)
    p.set("avatar_url", ((user.get("pictures") or {}).get("primary") or {}).get("url"), src)
    p.set("created_at", iso((user.get("basics") or {}).get("ctime")), src)
    p.add_links(links_in(about.get("bio")), src)
    p.add("emails", emails_in(about.get("bio")), "their Keybase bio")
    for proof in (user.get("proofs_summary") or {}).get("all") or []:
        url = proof.get("service_url") or ""
        if proof.get("state") == 1 and re.match(r"^https?://", url):  # 1: still checks out
            p.prove("keybase", url, f"Keybase proof ({proof.get('proof_type')}: {proof.get('nametag')})")
            p.add_links([url], src)


async def _hackernews(p: Profile, client: httpx.AsyncClient) -> None:
    src = "Hacker News' public API"
    base = "https://hacker-news.firebaseio.com/v0"
    data = await _get_json(client, f"{base}/user/{quote(p.username)}.json")
    if not isinstance(data, dict):
        return
    about = data.get("about")
    p.set("bio", strip_html(about), src)
    p.set("created_at", iso(data.get("created")), src)
    p.add_links([h for h in hrefs(about) if h.startswith("http")] + links_in(strip_html(about)), src)
    p.add("emails", [h[7:].split("?")[0].lower() for h in hrefs(about) if h.startswith("mailto:")]
          + emails_in(strip_html(about)), "their Hacker News profile")
    items = await asyncio.gather(*(_get_json(client, f"{base}/item/{int(i)}.json")
                                   for i in (data.get("submitted") or [])[:HN_ITEMS]), return_exceptions=True)
    p.post_times = [t for t in (iso(i.get("time")) for i in items if isinstance(i, dict)) if t]


CHANNEL_ID = re.compile(r'"externalId":"(UC[\w-]{22})"|<meta itemprop="(?:channelId|identifier)" content="(UC[\w-]{22})"')


CHANNEL_LINK = re.compile(r'youtube\.com/redirect\?event=channel_header[^"]*?(?:\\u0026|&amp;|&)q=([^"&\\]+)')


async def _youtube_feed(p: Profile, page: str, client: httpx.AsyncClient) -> None:
    """A channel's own feed: when its latest videos went up, and their titles."""
    m = CHANNEL_ID.search(page)
    if not m:
        return
    src = "the channel's public feed"
    channel = m.group(1) or m.group(2)
    p.add_ids({"youtube_channel_id": channel}, "the channel's page")
    p.add_links([unquote(u) for u in CHANNEL_LINK.findall(page)], "the channel's header")
    resp = await client.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": channel},
                            timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": USER_AGENT})
    if resp.status_code != 200:
        return
    entries = resp.text.split("<entry>")
    since = re.search(r"<published>([^<]+)</published>", entries[0])
    p.set("created_at", iso(since.group(1)) if since else None, src)
    times, titles = [], []
    for entry in entries[1:]:
        when, title = re.search(r"<published>([^<]+)</published>", entry), re.search(r"<title>([^<]*)</title>", entry)
        times.append(iso(when.group(1)) if when else None)
        titles.append(html_lib.unescape(title.group(1)) if title else "")
    p.post_times = [t for t in times if t]
    p.add("topics", title_words(titles), "words in their latest video titles")


FEDIVERSE = re.compile(r'<meta[^>]+content="(?:Mastodon|Pleroma|Akkoma|GoToSocial|Pixelfed)\b[^>]*name="generator"'
                       r'|<meta[^>]+name="generator"[^>]+content="(?:Mastodon|Pleroma|Akkoma|GoToSocial|Pixelfed)\b'
                       r"""|<script[^>]+id=["']initial-state["']""", re.I)

TIKTOK_DATA = re.compile(
    r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S)


def tiktok_user(page: str) -> Optional[dict]:
    """The user record TikTok embeds in its own profile page, if it is there."""
    m = TIKTOK_DATA.search(page)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        info = data["__DEFAULT_SCOPE__"]["webapp.user-detail"]["userInfo"]
        return info.get("user") or None
    except (ValueError, KeyError, TypeError):
        return None


EXTRACTORS: dict[str, Callable[[Profile, httpx.AsyncClient], Awaitable[None]]] = {
    "github.com": _github,
    "gitlab.com": _gitlab,
    "bsky.app": _bluesky,
    "reddit.com": _reddit,
    "keybase.io": _keybase,
    "news.ycombinator.com": _hackernews,
    **{host: _mastodon for host in MASTODON},
}


# ------------------------------------------------------------ the page --

#: Titles of pages that stand where a profile should be.
WALL_TITLE = re.compile(
    r"^\W*(?:just a moment|security (?:verification|check)|verifying (?:your browser|you are human)|"
    r"verify you are human|attention required|access denied|checking your browser|are you a (?:robot|human)|"
    r"robot check|captcha|human verification|one moment, please|ddos-guard)\b", re.I)
GONE_TITLE = re.compile(
    r"^\W*(?:error|oops|404|not found)\b|(?:::|[|\u2013\u2014-])\s*(?:error|404|not found)\W*$|"
    r"\b(?:page|user|profile|account|member|channel) (?:was |is |could )?not (?:be )?found\b|"
    r"\b(?:page|user|profile|account) (?:does not|doesn['\u2019]t) exist\b|\b404 (?:error|not found)\b|\berror 404\b", re.I)


def not_a_profile(p: Profile, status: int, final: str, title: str) -> Optional[str]:
    """Why the page at a profile's address isn't one, or None. A 404 alone doesn't
    settle it: some sites send one with every page and draw the profile afterwards."""
    title = html_lib.unescape(title or "").strip()
    name = p.username.casefold()
    if status == 410:
        return "The profile address says the page is gone (410)"
    if GONE_TITLE.search(title) and name not in title.casefold():
        return f"The profile address shows an error page (“{title[:60]}”)"
    asked, got = urlparse(p.url), urlparse(final)
    if asked.path.strip("/") and not got.path.strip("/") and name not in final.casefold():
        return "The profile address leads to the site's front page"
    return None

async def _page(p: Profile, client: httpx.AsyncClient) -> None:
    """OpenGraph tags from the profile page itself (and TikTok's embedded data)."""
    resp = await client.get(p.url, timeout=TIMEOUT, follow_redirects=True,
                            headers={"User-Agent": agent_for(p.url), "Accept-Language": "en-US,en;q=0.9"})
    final = str(resp.url)
    html = "html" in resp.headers.get("content-type", "html")
    meta, title = parse_meta(resp.text) if html else ({}, None)
    if WALL_TITLE.search(title or ""):  # says nothing about the account, for or against
        return
    doubt = not_a_profile(p, resp.status_code, final, title or meta.get("og:title") or "")
    if doubt:  # nothing on such a page is about them
        if not (p.display_name or p.bio or p.avatar_url or p.created_at):
            p.doubt = doubt
        return
    if resp.status_code in (401, 403) or LOGIN_WALL.search(urlparse(final).path):
        if not (p.display_name or p.bio or p.avatar_url):
            p.hidden = True
            p.note = "The platform only shows this profile to signed-in visitors"
        return
    if resp.status_code >= 400 or not html:
        return
    page = resp.text
    if p.site == "tiktok.com":
        user = tiktok_user(page)
        if user:
            src = "TikTok's page data"
            p.set("display_name", user.get("nickname"), src)
            p.set("bio", user.get("signature"), src)
            p.set("avatar_url", user.get("avatarLarger") or user.get("avatarMedium"), src)
            p.set("created_at", iso(user.get("createTime")), src)
            p.add_links([(user.get("bioLink") or {}).get("link")] + links_in(user.get("signature")), src)
            p.add("emails", emails_in(user.get("signature")), "their TikTok bio")
            p.add_ids({"tiktok_id": user.get("id")}, src)
    elif p.site == "youtube.com":
        await _youtube_feed(p, page, client)
    elif p.site not in EXTRACTORS and FEDIVERSE.search(page):
        # Any Mastodon-style server, asked at the address that served the page.
        await _mastodon(p, client, urlparse(final).hostname)
    await _markup(p, page, final)
    src = "the profile page's preview tags"
    p.set("display_name", clean_title(meta.get("og:title") or meta.get("twitter:title") or title,
                                      p.name, p.username), src)
    bio = meta.get("og:description") or meta.get("twitter:description") or meta.get("description")
    p.set("bio", html_lib.unescape(bio) if bio else None, src)
    p.set("avatar_url", meta.get("og:image") or meta.get("twitter:image"), src)
    p.add_links(links_in(bio), src)


async def _markup(p: Profile, page: str, url: str) -> None:
    """The page's structured data, then what socid-extractor knows of the site.
    Off the event loop: a big page takes a moment, and results are streaming."""
    src = "the profile page's structured data"
    found = await pagedata.off_the_loop(pagedata.structured, page, url, p.username)
    for key in ("display_name", "bio", "avatar_url", "location"):
        p.set(key, found.get(key), src)
    p.add_links(found.get("links", []), src)
    p.add("orgs", found.get("orgs", []), src)
    p.add("emails", found.get("emails", []), src)
    for key, value in found.get("meta", {}).items():
        p.schema_meta.setdefault(key, value)
        p.sources.setdefault(key, src)

    src = "socid-extractor (public page)"
    found = await pagedata.off_the_loop(pagedata.known_site, page, url, p.username)
    for key in ("display_name", "bio", "avatar_url", "location"):
        p.set(key, found.get(key), src)
    p.set("created_at", iso(found.get("created_at")), src)
    if p.site != "youtube.com":  # there it lists every video's links too, sponsors and all
        p.add_links(found.get("links", []), src)
    p.add_ids(found.get("ids", {}), src)


async def fetch(site: str, name: str, username: str, url: str, client: httpx.AsyncClient) -> Profile:
    """Everything public we can learn about one found account."""
    p = Profile(site=site, name=name, username=username, url=url)
    extractor = EXTRACTORS.get(site)
    for step in ([extractor] if extractor else []) + [_page]:
        try:
            await step(p, client)
        except Exception as exc:  # a profile is a bonus; a failure just means fewer details
            logger.debug("profile step %s failed for %s: %s", step.__name__, url, exc)
        if p.hidden:
            break
    if p.post_times:
        p.last_active = max(p.post_times)
        p.sources["post_times"] = f"{len(p.post_times)} public posts"
        p.sources["last_active"] = "its most recent public post"
    return p
