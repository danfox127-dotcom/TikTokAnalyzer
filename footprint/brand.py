"""The brand consistency report: where the brand is, whether it's really the
brand, and whether it looks like one brand everywhere.

Search engines and AI assistants piece together who an organisation is from
the profiles that agree with each other and with its website -- most directly
from the ``sameAs`` list in the website's structured data. This report checks
that picture from the outside:

1. **The website is the source of truth.** Profiles it links to (in the page,
   in ``rel="me"`` links, or in its JSON-LD ``sameAs``) are *confirmed ours*.
   So is a profile that links back to the website.
2. **Every other account with the brand's handle** is scored against the
   confirmed ones with :mod:`footprint.match`: *probably ours*, *possibly ours
   -- check*, or *taken by someone else* (a squatter or an impersonator).
3. **Where it's free**, the handle can still be claimed.
4. **Consistency** across the brand's own profiles: names, photos, links back,
   locations, handles, dormant accounts, and the gaps between what the website
   lists and what exists.
5. **The domain's public records** (:mod:`footprint.domain_intel`): its age and
   expiry, the services and Bluesky account it vouches for, its subdomains, and
   a saved copy of profiles the website links to that are gone.
6. **A ready-to-paste JSON-LD block** with the ``sameAs`` list.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import AsyncIterator, Optional
from urllib.parse import unquote, urljoin, urlparse

import httpx

from . import breaches as breach_check
from . import check, domain_intel, mailcheck, match, phone, podcasts, store, techstack, tiers, watchlist, wikidata
from .manifest import PLACEHOLDER, USER_AGENT, Site, site_key
from .profile import Profile, account_key
from .profile import fetch as fetch_profile
from .timezone import hint as time_hint

logger = logging.getLogger(__name__)

DORMANT_AFTER = timedelta(days=180)
DORMANT_SHOW_DAYS = 365     # podcasts take longer breaks than social accounts
MAX_SHOWS = 5               # podcasts named in one finding
ESTABLISHED_DAYS = 730      # the brand's own accounts, on average, for a new one to stand out

# First path segments that are never a username.
NOT_PROFILES = {"share", "sharer", "intent", "hashtag", "watch", "explore", "search", "home",
                "login", "signup", "sign_in", "sign_up", "p", "reel", "status", "tag", "tags", "privacy", "terms",
                "about", "help", "embed", "plugins", "dialog", "groups", "events", "invite", "r",
                "playlist", "shorts", "profile.php"}
# ...and ones that come just before it: bsky.app/profile/mozilla.org.
BEFORE_NAME = {"profile", "in", "user", "users", "u", "c"}
# Pages that aren't at the address the username checks ask about. They keep
# their first part (company/mozilla), so they are never mistaken for a person
# or channel of the same name.
OWN_KIND = {"company", "school", "showcase", "channel"}


# ------------------------------------------------------------------ website --

class _LinkReader(HTMLParser):
    """Outbound links, ``rel="me"`` links and JSON-LD blocks from a page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.rel_me: list[str] = []
        self.jsonld: list[str] = []
        self.feeds: list[str] = []  # the page's own RSS or Atom feeds
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_jsonld = False
        self._in_title = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        rel = a.get("rel", "").lower().split()
        if tag in ("a", "link") and a.get("href"):
            if "me" in rel:
                self.rel_me.append(a["href"])
            if tag == "a":
                self.links.append(a["href"])
            elif "alternate" in rel and re.search(r"application/(?:rss|atom)\+xml", a.get("type", ""), re.I):
                self.feeds.append(a["href"])
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_jsonld, self._buf = True, []
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"]
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "script" and self._in_jsonld:
            self.jsonld.append("".join(self._buf))
            self._in_jsonld = False
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_jsonld:
            self._buf.append(data)
        elif self._in_title and len(self.title) < 300:
            self.title += data


def _same_as(node, out: list[str]) -> None:
    if isinstance(node, dict):
        value = node.get("sameAs")
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, list):
            out.extend(v for v in value if isinstance(v, str))
        for v in node.values():
            _same_as(v, out)
    elif isinstance(node, list):
        for v in node:
            _same_as(v, out)


def _pattern(template: str) -> Optional[re.Pattern]:
    """A site's profile address as a regex capturing the username."""
    t = template.split("?")[0].split("#")[0].rstrip("/")
    t = re.sub(r"^https?://", "", t, flags=re.I)
    t = re.sub(r"^(www\.|m\.)", "", t, flags=re.I)
    if PLACEHOLDER not in t:
        return None
    escaped = re.escape(t).replace(re.escape(PLACEHOLDER), r"([^/?#]+)")
    return re.compile("^" + escaped + "$", re.I)


def _bare(url: str) -> str:
    u = re.sub(r"^https?://", "", url.strip(), flags=re.I).split("?")[0].split("#")[0].rstrip("/")
    return re.sub(r"^(www\.|m\.|mobile\.)", "", u, flags=re.I)


def profile_from_link(link: str, sites: dict[str, Site]) -> Optional[tuple[str, str]]:
    """``https://instagram.com/brand/`` -> ``("instagram.com", "brand")``, for known sites."""
    if not re.match(r"^https?://", link or "", re.I):
        return None
    key = site_key(link)
    # name.substack.com belongs to substack.com: try the parent domains too.
    while key not in sites and key.count(".") >= 2:
        key = key.split(".", 1)[1]
    site = sites.get(key)
    if site is None:
        return None
    bare = _bare(link)
    host, _, path = bare.partition("/")
    canonical = key + ("/" + path if path else "")
    pattern = _pattern(site.profile_url)
    for candidate in (bare, canonical):
        if pattern and (m := pattern.match(candidate)):
            return key, m.group(1).lstrip("@")
    # The site's own address shape didn't match (an alias, an older format):
    # fall back to the first part of the path, or the username's subdomain.
    parts = [p for p in path.split("/") if p]
    first = parts[0].lower() if parts else ""
    if first in BEFORE_NAME | OWN_KIND:
        if len(parts) < 2 or parts[1].lstrip("@").lower() in NOT_PROFILES:  # gitlab.com/users/sign_in
            return None
        return key, f"{first}/{parts[1]}" if first in OWN_KIND else parts[1].lstrip("@")
    if parts and parts[0].lstrip("@").lower() not in NOT_PROFILES:
        return key, parts[0].lstrip("@")
    sub = host.split(".")[0].lower()
    if host.count(".") >= 2 and sub not in ("www", "m", "mobile", "open", "en"):
        return key, sub
    return None


@dataclass
class Website:
    url: str
    domain: str
    name: Optional[str] = None
    description: Optional[str] = None
    profiles: list[dict] = field(default_factory=list)   # {site, username, url, how}
    phones: list[str] = field(default_factory=list)     # numbers in tel: links, as written
    error: Optional[str] = None
    # The home page as it arrived, for working out what it's built with.
    page: str = field(default="", repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    cookies: list[str] = field(default_factory=list, repr=False)

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if k not in ("page", "headers", "cookies")}

    def links_to(self, site: str, username: str) -> Optional[dict]:
        for p in self.profiles:
            if p["site"] == site and p["username"].casefold() == username.casefold():
                return p
        return None


def domain_of(url: str) -> str:
    return match.link_host(url if re.match(r"^https?://", url, re.I) else "https://" + url)


def parse_website(page: str, url: str, sites: dict[str, Site]) -> Website:
    reader = _LinkReader()
    reader.feed(page[:2_000_000])
    site = Website(url=url, domain=domain_of(url))
    site.name = (reader.meta.get("og:site_name") or reader.meta.get("og:title")
                 or reader.title.strip() or None)
    site.description = reader.meta.get("og:description") or reader.meta.get("description")
    same_as: list[str] = []
    for block in reader.jsonld:
        try:
            _same_as(json.loads(block), same_as)
        except ValueError:
            continue
    seen = set()
    for how, links in (("sameAs", same_as), ("rel=me", reader.rel_me), ("link", reader.links)):
        for link in links:
            absolute = urljoin(url, link.strip())
            found = profile_from_link(absolute, sites)
            if not found or found in seen:
                continue
            seen.add(found)
            site.profiles.append(dict(site=found[0], username=found[1], url=absolute, how=how))
    for link in reader.links:
        if link.strip().lower().startswith("tel:"):
            number = unquote(link.strip()[4:]).strip()
            if number and number not in site.phones:
                site.phones.append(number)
    return site


async def read_website(url: str, sites: dict[str, Site], client: httpx.AsyncClient) -> Website:
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        resp = await client.get(url, timeout=15.0, follow_redirects=True,
                                headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
        if resp.status_code >= 400:
            return Website(url=url, domain=domain_of(url), error=f"The website answered {resp.status_code}")
        site = parse_website(resp.text, str(resp.url), sites)
        site.page, site.headers = resp.text, dict(resp.headers)
        site.cookies = [c.name for c in resp.cookies.jar]
        return site
    except httpx.HTTPError as exc:
        return Website(url=url, domain=domain_of(url), error=f"Couldn't open the website ({type(exc).__name__})")


# ------------------------------------------------------------------- report --

HOW_WORDS = {"sameAs": "Listed in your website's sameAs", "rel=me": "Linked from your website (rel=me)",
             "link": "Linked from your website",
             "dns": "Your domain's own DNS record names this account"}

# What a row says when there is no account to show, in plain words. The exact
# evidence stays alongside as ``detail``.
PLAIN = {
    ("free", "confirmed"): "No account with this handle (both signs agree)",
    ("free", "likely"): "No account with this handle (this site has only one sign to check)",
    ("not_allowed", ""): "This platform doesn't allow handles like this one",
}

ROW_WORDS = {
    "confirmed": "Confirmed ours", "probably": "Probably ours", "possibly": "Possibly ours — check",
    "taken": "Taken — no link to the brand", "free": "Free to claim", "dead_link":
    "Website links to a profile that doesn't exist", "unknown": "Couldn't check",
    "not_allowed": "Handle not allowed here",
}


def _website_profile(website: Website, brand_name: str) -> Profile:
    """The website itself, as a profile the others can be compared with."""
    return Profile(site=website.domain, name="your website", username=website.domain,
                   url=website.url, display_name=brand_name or website.name,
                   bio=website.description, links=[website.url])


def _links_back(p: Profile, domain: str) -> bool:
    """Does the profile link to the website -- or at least name it in its bio?"""
    if any(match.link_host(l) == domain or match.link_host(l).endswith("." + domain) for l in p.links):
        return True
    return bool(domain and p.bio and re.search(r"(?<![\w.-])" + re.escape(domain) + r"\b", p.bio, re.I))


def _days_since(iso_time: Optional[str], now: datetime) -> Optional[int]:
    if not iso_time:
        return None
    try:
        return (now - datetime.fromisoformat(iso_time)).days
    except ValueError:
        return None


def build(brand_name: str, handles: list[str], website: Website, results: list[dict],
          profiles: dict[tuple[str, str], Profile], *, now: Optional[datetime] = None,
          mail: Optional[dict] = None, breaches: Optional[dict] = None,
          domain: Optional[dict] = None, archives: Optional[dict[str, dict]] = None,
          listed_on: Optional[dict] = None, sites: Optional[dict[str, Site]] = None,
          shows: Optional[dict] = None) -> dict:
    """Assemble the report from what the search found. Pure: no network.

    ``mail`` is :func:`footprint.mailcheck.check` for the website's domain;
    ``breaches`` is :func:`footprint.breaches.for_domain` for it; ``domain`` is
    what each registry in :mod:`footprint.domain_intel` said; ``archives`` is
    :func:`footprint.domain_intel.archived` for dead links, by address; ``listed_on``
    is the brand's Wikidata entry (:func:`footprint.wikidata.find`); ``sites`` is for
    reading the links on the brand's own profiles; ``shows`` is
    :func:`footprint.podcasts.for_brand`.
    """
    now = now or datetime.now(timezone.utc)
    primary = handles[0] if handles else ""
    me = _website_profile(website, brand_name)
    facts = match.Context(now=now)

    # 1. What is confirmed ours.
    rows: list[dict] = []
    confirmed: list[Profile] = []
    for (site, username), p in profiles.items():
        linked = website.links_to(site, username)
        if linked or _links_back(p, website.domain):
            confirmed.append(p)

    # Accounts somebody else names as the brand's: its own confirmed profiles, and Wikidata.
    named: dict[tuple[str, str], list[dict]] = {}

    def vouch(site: str, username: str, how: str, sure: bool) -> None:
        says = named.setdefault((site, username.casefold()), [])
        if how not in [s["how"] for s in says]:
            says.append(dict(how=how, sure=sure))

    def rated(says: list[dict]) -> str:
        return "probably" if any(s["sure"] for s in says) else "possibly"

    for p in confirmed:
        for link in p.links:
            if sites and (to := profile_from_link(link, sites)) and to[0] != p.site:
                # Anyone can link to the brand's website. Only a profile the website links to
                # as well can speak for it.
                vouch(*to, f"Linked from your {p.name} profile", bool(website.links_to(p.site, p.username)))
    for a in (listed_on or {}).get("accounts") or []:
        vouch(a["site"], a["username"], "Listed as an official account on Wikidata", True)
    conflicts: list[dict] = []

    # 2. Rate everything that was found.
    by_site: dict[str, list[dict]] = {}
    for r in results:
        by_site.setdefault(r["site"], []).append(r)
    ours: list[Profile] = []
    for site, site_results in sorted(by_site.items(), key=lambda kv: (tiers.rank(kv[0]), kv[0])):
        found = [r for r in site_results if r["status"] == "found"]
        for r in found:
            p = profiles.get((site, r["username"]))
            linked = website.links_to(site, r["username"])
            evidence: list[str] = []
            named_only = False   # nothing on the account itself ties it to the brand
            if linked:
                status = "confirmed"
                evidence.append(HOW_WORDS[linked["how"]])
            elif p is not None and _links_back(p, website.domain):
                status = "confirmed"
                evidence.append(f"Links back to {website.domain}")
            else:
                best = match.Pair(site, "")
                for other in confirmed + [me]:
                    if p is None or other is p:
                        continue
                    pair = match.score(p, other, facts)
                    if pair.score > best.score:
                        best = pair
                status = {"confirmed": "confirmed", "very_likely": "probably", "possibly": "possibly"}.get(best.band, "taken")
                evidence.extend(best.reasons)
                if says := named.get((site, r["username"].casefold())):
                    named_only = status not in ("confirmed", "probably")
                    if named_only:
                        status = rated(says)
                    linked_already = any("links to their" in e for e in best.reasons)
                    evidence.extend(s["how"] for s in says
                                    if not (linked_already and s["how"].startswith("Linked from")))
                if p is not None and p.hidden:
                    evidence.append(p.note or "Details hidden by the platform")
            if p is not None and status in ("confirmed", "probably") and not named_only:
                ours.append(p)
            rows.append(dict(site=site, name=r["name"], username=r["username"], url=r["url"],
                             status=status, label=ROW_WORDS[status], confidence=r.get("confidence", ""),
                             evidence=evidence, reason=r.get("reason", ""), big=r.get("big", False),
                             named_only=named_only, profile=p.to_dict() if p else None))
        # Profiles the website lists here that the check didn't find.
        found_names = {r["username"].casefold() for r in found}
        listed = False
        for w in website.profiles:
            if w["site"] != site or w["username"].casefold() in found_names:
                continue
            r = next((r for r in site_results if r["username"].casefold() == w["username"].casefold()), None)
            if r is None:
                continue
            listed = True
            if r["status"] == "not_found":
                status, evidence = "dead_link", [HOW_WORDS[w["how"]]]
            else:
                # The website says it's ours; the platform just wouldn't say.
                status = "confirmed"
                evidence = [HOW_WORDS[w["how"]],
                            f"Couldn't check the platform itself: {r.get('reason', '')}"]
            rows.append(dict(site=site, name=r["name"], username=r["username"], url=w["url"],
                             status=status, label=ROW_WORDS[status], confidence=r.get("confidence", ""),
                             evidence=evidence, reason=r.get("reason", ""), big=r.get("big", False),
                             profile=None,
                             archive=(archives or {}).get(w["url"]) if status == "dead_link" else None))
        # ...and ones its other profiles or Wikidata name, which the check didn't find.
        for r in site_results:
            says = named.get((site, r["username"].casefold()))
            if not says or r["status"] == "found" or website.links_to(site, r["username"]):
                continue
            listed = True
            evidence = [s["how"] for s in says]
            if r["status"] == "not_found":
                status = "unknown"
                evidence.append("The platform said there's no such account, so one of them is wrong")
                conflicts.append(dict(name=r["name"], username=r["username"], url=r["url"],
                                      how=evidence[0]))
            else:
                status = rated(says)
                evidence.append(f"Couldn't check the platform itself: {r.get('reason', '')}")
            rows.append(dict(site=site, name=r["name"], username=r["username"], url=r["url"],
                             status=status, label=ROW_WORDS[status], confidence="", evidence=evidence, named_only=True,
                             reason=r.get("reason", ""), big=r.get("big", False), profile=None))
        if found or listed:
            continue
        main = next((r for r in site_results if r["username"] == primary), site_results[0])
        status = {"not_found": "free", "cant_exist": "not_allowed"}.get(main["status"], "unknown")
        confidence = main.get("confidence", "")
        rows.append(dict(site=site, name=main["name"], username=main["username"], url=main["url"],
                         status=status, label=ROW_WORDS[status], confidence=confidence, evidence=[],
                         reason=PLAIN.get((status, confidence), main.get("reason", "")),
                         detail=main.get("reason", ""), big=main.get("big", False), profile=None))

    _flag_impersonators(rows, now)
    phones = [phone.facts(n) for n in website.phones[:5]]
    findings = consistency(website, rows, ours, now, mail=mail, phones=phones, breaches=breaches,
                           domain=domain, listed_on=listed_on, conflicts=conflicts, shows=shows)
    posting = time_hint([t for p in ours for t in p.post_times], [p.name for p in ours if p.post_times])
    same_as = [r["url"] for r in rows if r["status"] in ("confirmed", "probably") and not r.get("named_only")]
    return dict(
        brand=dict(name=brand_name, website=website.url, domain=website.domain, handles=handles),
        website=website.to_dict(), rows=rows, findings=findings, posting=posting.to_dict(),
        checked={"missing": [account_key(r["site"], r["username"]) for r in results if r["status"] == "not_found"],
                 "unknown": [account_key(r["site"], r["username"]) for r in results
                             if r["status"] not in ("found", "not_found")]},
        same_as=same_as, jsonld=jsonld(brand_name, website.url, same_as),
        counts={s: sum(1 for r in rows if r["status"] == s) for s in ROW_WORDS},
        mail=mail, phones=phones, breaches=breaches, domain=domain or {}, wikidata=listed_on,
        podcasts=shows,
    )


def _flag_impersonators(rows: list[dict], now: datetime) -> None:
    """A weeks-old account with the brand's handle and no tie to it, when the
    brand's own have been around for years."""
    def age(row: dict) -> Optional[int]:
        return _days_since((row.get("profile") or {}).get("created_at"), now)

    ages = [a for r in rows if r["status"] == "confirmed" and (a := age(r)) is not None]
    if not ages or sum(ages) / len(ages) <= ESTABLISHED_DAYS:
        return
    for r in rows:
        days = age(r)
        if (r["status"] in ("taken", "possibly") or r.get("named_only")) and days is not None and days < match.NEW_ACCOUNT.days:
            r["impersonator_risk"] = "high"
            r["evidence"].append(f"Possible impersonator: made {days} days ago, while your confirmed accounts are "
                                 f"{sum(ages) / len(ages) / 365:.0f} years old on average")


def consistency(website: Website, rows: list[dict], ours: list[Profile], now: datetime, *,
                mail: Optional[dict] = None, phones: Optional[list[dict]] = None,
                breaches: Optional[dict] = None, domain: Optional[dict] = None,
                listed_on: Optional[dict] = None, conflicts: Optional[list[dict]] = None,
                shows: Optional[dict] = None) -> list[dict]:
    """What a reader should fix, in plain words. Each finding: level, title, detail."""
    out: list[dict] = []

    def add(level: str, title: str, detail: str = "") -> None:
        out.append(dict(level=level, title=title, detail=detail))

    if website.error:
        add("warn", "Couldn't read the website", website.error)
    elif all(p["how"] == "dns" for p in website.profiles):
        add("warn", f"{website.domain} doesn't link to any social profiles",
            "Search engines and AI assistants use those links (and the sameAs list) to tie "
            "your accounts to you. The JSON-LD block below is a starting point.")

    for w in domain_intel.warnings(domain or {}, now):
        add("warn", w["title"], w["detail"])
    sky = ((domain or {}).get("dns") or {}).get("bluesky")
    if sky and sky["proven"]:
        add("good", f"Your domain proves your Bluesky account, @{sky['handle']}", sky["source"])

    # A forged "From" line impersonates a brand without any account at all.
    verdict = (mail or {}).get("verdict")
    if verdict == "protected":
        add("good", f"Email from @{mail['domain']} can't easily be faked", mail["summary"])
    elif verdict in ("partly", "watching", "open"):
        title = {"partly": "Fake email from @{d} is only partly blocked",
                 "watching": "Fake email from @{d} is still delivered",
                 "open": "Anyone can send email that looks like it's from @{d}"}[verdict]
        add("warn", title.format(d=mail["domain"]), f"{mail['summary']} Fix: {mail['advice']}")

    # A breach of the brand's own site is what people find when they search it.
    if breaches and breaches.get("checked"):
        found = breaches.get("breaches") or []
        d = breaches["domain"]
        if found:
            add("warn", f"{d} has had {len(found)} known data breach{'es' if len(found) != 1 else ''}",
                "; ".join(breach_check.describe(b) for b in found[:5])
                + f". {breach_check.CREDIT}.")
        else:
            add("good", f"No known data breaches of {d}", f"{breach_check.CREDIT}.")

    for number in phones or []:
        if not number.get("valid"):
            add("warn", f"Your website lists a phone number that isn't valid: {number['input']}",
                number.get("summary", ""))

    names: dict[str, list[str]] = {}
    for p in ours:
        if p.display_name:
            sites_named = names.setdefault(match.fold(p.display_name), [])
            if p.name not in sites_named:
                sites_named.append(p.name)
    shown = {match.fold(p.display_name): p.display_name for p in ours if p.display_name}
    if len(names) == 1:
        add("good", f"Same name everywhere: “{next(iter(shown.values()))}”")
    elif len(names) > 1:
        add("warn", "Your profiles use different names",
            "; ".join(f"“{shown[k]}” on {', '.join(v)}" for k, v in names.items()))

    no_link = [p.name for p in ours if not _links_back(p, website.domain)]
    if ours and not no_link:
        add("good", f"Every profile links back to {website.domain}")
    elif no_link:
        add("warn", f"Not linking back to {website.domain}", ", ".join(no_link))

    with_photo = [p for p in ours if p.photo_hash]
    if len(with_photo) >= 2:
        groups: list[list[Profile]] = []
        for p in with_photo:
            for g in groups:
                if match.same_photo(g[0], p):
                    g.append(p)
                    break
            else:
                groups.append([p])
        if len(groups) == 1:
            add("good", "The same profile photo everywhere")
        else:
            add("warn", f"{len(groups)} different profile photos",
                "; ".join(" + ".join(p.name for p in g) for g in groups))

    places = {}
    for p in ours:
        if p.location:
            places.setdefault(match.fold(p.location), []).append(f"{p.location} ({p.name})")
    if len(places) > 1:
        add("warn", "Profiles give different locations", "; ".join(v[0] for v in places.values()))
    elif len(places) == 1:
        add("good", f"One location: {next(iter(places.values()))[0].split(' (')[0]}")

    handles: dict[str, list[str]] = {}
    for r in rows:
        if r["status"] in ("confirmed", "probably"):
            on = handles.setdefault(r["username"].casefold(), [])
            if r["name"] not in on:
                on.append(r["name"])
    if len(handles) > 1:
        add("info", "Different handles on different platforms",
            "; ".join(f"@{h} on {', '.join(v)}" for h, v in handles.items()))

    for p in ours:
        days = _days_since(p.last_active, now)
        if days is not None and days >= DORMANT_AFTER.days:
            add("warn", f"{p.name} looks dormant", f"Last public post {days} days ago")

    for c in conflicts or []:
        add("warn", f"{c['name']}: two sources disagree about @{c['username']}",
            f"{c['how']}, but {c['name']} said it doesn't exist. Open it to see: {c['url']}")
    missing = [r["name"] for r in rows if r["status"] == "probably" and not r.get("named_only")]
    # Nothing on these accounts themselves shows it. Nor can anyone say what a page
    # that couldn't be read leaves out.
    look = [r["name"] for r in rows if r.get("named_only") and r["status"] != "unknown"]
    if website.error:
        look, missing = missing + look, []
    if look:
        add("info", "These may be yours: worth a look", ", ".join(look))
    if missing:
        add("warn", "Probably yours, but not on your website",
            f"Link these from {website.domain} and add them to sameAs: {', '.join(missing)}")
    for r in rows:
        if r["status"] == "dead_link":
            add("warn", f"Your website links to a {r['name']} profile that doesn't exist",
                r["url"] + _last_copy(r.get("archive")))
    risky = [f"{r['name']} (@{r['username']})" for r in rows if r.get("impersonator_risk")]
    if risky:
        add("warn", "A new account may be impersonating you", ", ".join(risky) + ": made in the last three months, "
            "with your handle and no link to you. Look at it, and report it to the platform if it's a fake.")
    taken = [f"{r['name']} (@{r['username']})" for r in rows if r["status"] == "taken" and r["big"]]
    if taken:
        add("warn", "Your handle is taken by accounts with no link to you",
            "Possible squatters or impersonators: " + ", ".join(taken))
    free = [r["name"] for r in rows if r["status"] == "free" and r["big"]]
    if free:
        add("info", "Free to claim", ", ".join(free))
    if listed_on and listed_on.get("checked"):
        known, there = {s for s, *_ in wikidata.ACCOUNTS.values()}, {a["site"] for a in listed_on["accounts"]}
        absent = [f"{r['name']} (@{r['username']})" for r in rows
                  if r["status"] == "confirmed" and r["site"] in known - there]
        if not listed_on["id"]:
            add("info", "Footprint found no Wikidata entry for your website",
                "Search engines and AI assistants use Wikidata to work out who an organisation is. It only takes "
                "organisations that independent sources have written about.")
        elif absent:
            add("info", "Not on your Wikidata entry", f"{', '.join(absent)}. Your entry: {listed_on['url']}")
    if shows and shows.get("checked"):
        _podcast_findings(shows["shows"], website.domain, now, add)
    return out


def _podcast_findings(shows: list[dict], domain: str, now: datetime, add) -> None:
    def listed(some: list[dict]) -> str:
        more = f" and {len(some) - MAX_SHOWS} more" if len(some) > MAX_SHOWS else ""
        return ", ".join(f"“{s['title']}”" for s in some[:MAX_SHOWS]) + more

    loose = [s for s in shows if s["role"] == "name" and s["read"]]
    if loose:
        add("info", f"{len(loose)} podcast{'s carry' if len(loose) != 1 else ' carries'} your name without linking to {domain}",
            f"{listed(loose)}. If they're yours, add your website to each show's description. If not, they're using your name.")
    mine = [s for s in shows if s["role"] in ("ours", "likely") and s["latest"]]
    year_ago = (now - timedelta(days=DORMANT_SHOW_DAYS)).date().isoformat()
    quiet = [s for s in mine if s["latest"] < year_ago]
    if quiet:
        add("info", f"{len(quiet)} of your {len(mine)} podcasts on Apple Podcasts {'have' if len(quiet) != 1 else 'has'} "
                    "had no new episode in over a year" if len(mine) != 1 else
            "Your podcast has had no new episode in over a year", f"{listed(quiet)}. People searching still find them.")


def _last_copy(archive: Optional[dict]) -> str:
    if not archive or not archive.get("archive_url"):
        return ""
    return f". The Wayback Machine last saved it on {archive['last_seen']}: {archive['archive_url']}"


def jsonld(name: str, url: str, same_as: list[str]) -> str:
    block = {"@context": "https://schema.org", "@type": "Organization", "name": name or None,
             "url": url, "sameAs": same_as}
    block = {k: v for k, v in block.items() if v not in (None, "")}
    # Addresses can come from other people's pages, and nothing in one may end the script.
    text = json.dumps(block, indent=2).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return '<script type="application/ld+json">\n' + text + "\n</script>"


# ---------------------------------------------------------------------- run --

def new_id() -> str:
    return secrets.token_urlsafe(8)


async def run(brand_name: str, handles: list[str], website_url: str, sites: dict[str, Site],
              client: httpx.AsyncClient, conn=None, *, big_only: bool = True,
              web: Optional[httpx.AsyncClient] = None) -> AsyncIterator[tuple[str, dict]]:
    """The whole report, as a stream of ``(event, data)`` for the page to show live.

    Events: ``website``, ``mail``, ``breaches``, ``result``, ``details``, and ``domain``
    as each registry answers (``part`` says which); then ``report`` (saved, with
    its ``id``); always ``done`` last. The certificate log can be very slow, so the
    report doesn't wait for it: its ``domain`` event may come after, and the saved
    report is then updated. For a brand on the Watchlist, ``changes`` comes just
    before ``done``: only then is everything in. ``web`` opens podcast feeds
    (:func:`footprint.pagefetch.client`); without it, podcasts aren't looked for.
    """
    handles = [h.strip().lstrip("@") for h in handles if h.strip().lstrip("@")]
    website = await read_website(website_url, sites, client)
    yield "website", website.to_dict()

    queue: asyncio.Queue = asyncio.Queue()
    domain: dict[str, dict] = {}

    async def tell(part: str, facts: dict) -> None:
        domain[part] = facts
        await queue.put(("domain", {"part": part} | facts))

    async def built_with() -> None:
        try:
            facts = await techstack.check(website, client)
        except Exception as exc:  # a bonus: never the report's problem
            logger.debug("tech stack failed: %s", exc)
            facts = {"checked": False, "technologies": [], "error": "Couldn't work out what the site is built with."}
        await tell("technology", facts)

    registries = domain_intel.start(website.domain, client, tell, conn=conn)
    registries["technology"] = asyncio.create_task(built_with())
    lookup = asyncio.create_task(wikidata.find(brand_name, website.domain, client))
    shows = asyncio.create_task(podcasts.for_brand(
        brand_name or website.name, website.domain, client, web,
        own=website.domain not in sites and website.domain not in domain_intel.SHARED_HOSTS)) if web else None
    background = [*registries.values(), lookup] + ([shows] if shows else [])
    try:
        async for event in _report(brand_name, handles, website, sites, client, conn, big_only,
                                   queue, domain, registries, background, lookup, shows):
            yield event
    finally:
        for task in background:
            task.cancel()


async def _report(brand_name: str, handles: list[str], website: Website, sites: dict[str, Site],
                  client: httpx.AsyncClient, conn, big_only: bool, queue: asyncio.Queue, domain: dict[str, dict],
                  registries: dict[str, asyncio.Task], background: list[asyncio.Task],
                  lookup: asyncio.Task, shows: Optional[asyncio.Task]) -> AsyncIterator[tuple[str, dict]]:
    """The rest of :func:`run`, once the registries have been asked. Tasks started
    here join ``background``, which the caller cancels at the end."""
    mail = (await mailcheck.check(website.domain, client)).to_dict()
    yield "mail", mail
    known_breaches = await breach_check.for_domain(website.domain, client)
    yield "breaches", known_breaches

    results: list[dict] = []
    profiles: dict[tuple[str, str], Profile] = {}
    pending: list[asyncio.Task] = []
    archives: dict[str, dict] = {}

    async def saved_copy(url: str) -> None:
        archives[url] = await domain_intel.archived(url, client)

    async def details(r: dict) -> None:
        p = await fetch_profile(r["site"], r["name"], r["username"], r["url"], client)
        await match.fingerprint(p, client)
        profiles[(r["site"], r["username"])] = p
        await queue.put(("details", p.to_dict()))

    def take(result: check.Result, username: str) -> dict:
        r = result.to_dict() | {"username": username}
        results.append(r)
        if r["status"] == "found":
            later(details(r))
        elif r["status"] == "not_found" and (gone := website.links_to(r["site"], username)):
            if gone["url"] not in archives and len(archives) < domain_intel.MAX_RECOVERED:
                archives[gone["url"]] = {}
                later(saved_copy(gone["url"]))
        return r

    def later(work) -> None:
        pending.append(asyncio.create_task(work))
        background.append(pending[-1])

    for handle in handles:
        async for result in check.search(handle, sites, client, conn=conn, big_only=big_only):
            yield "result", take(result, handle)
            while not queue.empty():
                yield queue.get_nowait()

    # The Bluesky account the domain's own DNS names counts like one the site links to.
    if "dns" in registries:
        await asyncio.wait([registries["dns"]])
    sky = (domain.get("dns") or {}).get("bluesky") or {}
    if sky.get("handle"):
        account = sky["handle"].removesuffix(".bsky.social")
        if not website.links_to("bsky.app", account):
            website.profiles.append(dict(site="bsky.app", username=account, url=sky["url"], how="dns"))

    # Profiles the website or Wikidata names under another handle, or on smaller sites.
    listed_on = await lookup
    asked = {(r["site"], r["username"].casefold()) for r in results}
    health = store.health(conn) if conn is not None else {}
    for linked in website.profiles + listed_on["accounts"]:
        if (linked["site"], linked["username"].casefold()) in asked or linked["site"] not in sites:
            continue
        asked.add((linked["site"], linked["username"].casefold()))
        site = sites[linked["site"]]
        probe, why = check.choose_probe(site, health.get(site.key))
        if probe is None:
            continue
        if "/" in linked["username"]:  # a company page or a channel: no recipe asks about those
            result = check.Result(site=site.key, name=site.name, url=linked["url"], status="unclear",
                                  confidence="", reason="Footprint can't check this kind of page",
                                  big=tiers.is_big(site.key), category=site.category)
            yield "result", take(result, linked["username"])
            continue
        result = await check.check_twice(site, probe, linked["username"], client)
        yield "result", take(result, linked["username"])

    waiting = set(pending) | {task for part, task in registries.items() if part != "subdomains"}
    deadline = time.monotonic() + 30
    while waiting and (left := deadline - time.monotonic()) > 0:
        _, waiting = await asyncio.wait(waiting, timeout=left, return_when=asyncio.FIRST_COMPLETED)
        while not queue.empty():
            yield queue.get_nowait()
    for task in waiting:
        task.cancel()

    report = build(brand_name, handles, website, results, profiles, mail=mail,
                   breaches=known_breaches, domain=dict(domain), archives=archives,
                   listed_on=listed_on, sites=sites, shows=await shows if shows else None)
    report["id"] = new_id()
    report["created_at"] = store.now_iso()
    report["scope"] = "big" if big_only else "all"
    report["tracked"] = bool(conn is not None and store.watched(conn, website.domain))
    if conn is not None:
        store.save_report(conn, report["id"], report)
    yield "report", report

    if "subdomains" in registries and "subdomains" not in report["domain"]:
        await asyncio.wait([registries["subdomains"]])
        while not queue.empty():
            yield queue.get_nowait()
        report["domain"] = dict(domain)
        if conn is not None:
            store.save_report(conn, report["id"], report)
    if conn is not None and (changes := watchlist.after_report(conn, report)):
        report["changes"] = changes  # in the saved report too, so a download has them
        store.save_report(conn, report["id"], report)
        yield "changes", changes
    yield "done", {}
