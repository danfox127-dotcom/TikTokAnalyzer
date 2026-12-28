"""What the public records say about a website's domain.

Five registries, all free, none needing a key. Only the domain name is sent.

- **DNS TXT records**: the notes a domain's owner adds to prove it to other
  services (Google, Stripe, Zoom...), and ``_atproto``, which names the Bluesky
  account the domain vouches for.
- **RDAP**, the official successor to WHOIS: when the domain was registered,
  when it runs out, and with whom.
- **Certificate Transparency** (crt.sh): browsers only trust certificates that
  are logged in public, so the log lists the subdomains a site has had.
- **The Wayback Machine**: when a page was first and last saved, for the home
  page and for profiles a website links to that no longer exist.

Each answers when it can. crt.sh in particular is often slow or down, so nothing
waits for it, and a brand report falls back to the last good answer. Every part
says whether it was ``checked``: "couldn't ask" is never shown as "nothing there".
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import AsyncIterator, Awaitable, Callable, Optional
from urllib.parse import urlparse

import httpx

from . import mailcheck, pagedata, store
from .manifest import USER_AGENT
from .profile import iso

logger = logging.getLogger(__name__)

RDAP = "https://rdap.org/domain/"
CRTSH = "https://crt.sh/"
CDX = "https://web.archive.org/cdx/search/cdx"
BSKY = "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile"

RDAP_TIMEOUT = 6.0
CDX_TIMEOUT = 5.0
CRTSH_TIMEOUT = 25.0          # it runs alongside everything else
CRTSH_MAX_BYTES = 30_000_000
CRTSH_FRESH = 24 * 3600       # a brand's list isn't asked for twice in a day
MAX_SUBDOMAINS = 50
MAX_RECOVERED = 5

NEW_DOMAIN_DAYS = 180
EXPIRES_SOON_DAYS = 60

DOMAIN_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9_](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$", re.I)

#: Addresses many unrelated sites live under. Their records are the host's.
SHARED_HOSTS = ("myshopify.com", "github.io", "gitlab.io", "wixsite.com", "squarespace.com", "wordpress.com",
                "blogspot.com", "substack.com", "tumblr.com", "medium.com", "webflow.io", "carrd.co", "weebly.com",
                "vercel.app", "netlify.app", "pages.dev", "herokuapp.com", "notion.site", "bandcamp.com",
                "bigcartel.com", "godaddysites.com", "firebaseapp.com", "web.app", "linktr.ee")

#: How a TXT record starts -> the service it proves the domain to.
SERVICES = (
    ("google-site-verification", "Google Search Console"), ("apple-domain-verification", "Apple"),
    ("stripe-verification", "Stripe"), ("shopify-verification", "Shopify"),
    ("hubspot-developer-verification", "HubSpot"), ("hubspot-domain-verification", "HubSpot"),
    ("atlassian-domain-verification", "Atlassian"), ("facebook-domain-verification", "Meta (Facebook)"),
    ("keybase-site-verification", "Keybase"), ("docusign", "DocuSign"),
    ("notion-domain-verification", "Notion"), ("notion_verify", "Notion"), ("slack-domain-verification", "Slack"),
    ("ms=", "Microsoft 365"), ("zoom_verify_", "Zoom"), ("zoom-domain-verification", "Zoom"),
    ("adobe-idp-site-verification", "Adobe"), ("adobe-sign-verification", "Adobe Sign"),
    ("canva-site-verification", "Canva"), ("figma-domain-verification", "Figma"),
    ("miro-verification", "Miro"), ("asana-domain-verification", "Asana"), ("airtable-verification", "Airtable"),
    ("dropbox-domain-verification", "Dropbox"), ("box-domain-verification", "Box"),
    ("onetrust-domain-verification", "OneTrust"), ("pinterest-site-verification", "Pinterest"),
    ("p:domain_verify", "Pinterest"), ("tiktok-developers-site-verification", "TikTok for Developers"),
    ("tiktok-domain-verification", "TikTok"), ("linkedin-domain-verification", "LinkedIn"),
    ("yandex-verification", "Yandex"), ("baidu-site-verification", "Baidu"), ("have-i-been-pwned-verification", "Have I Been Pwned"),
    ("openai-domain-verification", "OpenAI"), ("anthropic-domain-verification", "Anthropic"),
    ("1password-site-verification", "1Password"), ("lastpass-verification-code", "LastPass"),
    ("cisco-ci-domain-verification", "Cisco"), ("citrix-verification-code", "Citrix"),
    ("webexdomainverification", "Webex"), ("teamviewer-sso-verification", "TeamViewer"),
    ("mongodb-site-verification", "MongoDB"), ("detectify-verification", "Detectify"),
    ("klaviyo-site-verification", "Klaviyo"), ("mailru-verification", "Mail.ru"), ("ahrefs-site-verification", "Ahrefs"),
    ("brevo-code", "Brevo"), ("sendinblue-code", "Brevo"), ("loom-site-verification", "Loom"),
    ("status-page-domain-verification", "Statuspage"), ("globalsign-domain-verification", "GlobalSign"),
    ("smartsheet-site-validation", "Smartsheet"), ("docker-verification", "Docker"),
)


def shared_host(domain: str) -> Optional[str]:
    """``brand.myshopify.com`` -> ``myshopify.com``."""
    return next((h for h in SHARED_HOSTS if domain.endswith("." + h)), None)


def _day(value) -> Optional[str]:
    when = iso(value)
    return when[:10] if when else None


def days_between(start: str, end: datetime) -> int:
    """Whole days from an ISO day to a moment."""
    return (end - datetime.fromisoformat(start[:10]).replace(tzinfo=timezone.utc)).days


# --------------------------------------------------------------------- DNS --

def services(txt: list[str]) -> list[dict]:
    """The services a domain's TXT records name. The codes themselves aren't kept."""
    found: dict[str, dict] = {}
    for record in txt:
        text = record.strip().strip('"').lower()
        for start, name in SERVICES:
            if text.startswith(start):
                found.setdefault(name, {"name": name, "source": f"DNS TXT record “{start.rstrip('=_')}”"})
                break
    return sorted(found.values(), key=lambda s: s["name"].casefold())


async def bluesky(domain: str, client: httpx.AsyncClient) -> Optional[dict]:
    """The Bluesky account the domain's owner put in its ``_atproto`` record.

    ``proven`` only when it holds both ways: the domain names the account, and
    the account uses the domain as its name."""
    txt = await mailcheck.records(client, "_atproto." + domain, "TXT")
    did = next((t.strip()[4:] for t in txt or [] if re.match(r"did=did:[a-z]+:[\w.:%-]+$", t.strip())), None)
    if not did:
        return None
    out = {"did": did, "handle": None, "display_name": None, "url": f"https://bsky.app/profile/{did}",
           "proven": False, "source": f"DNS TXT record _atproto.{domain}"}
    resp = await client.get(BSKY, params={"actor": did}, timeout=RDAP_TIMEOUT, headers={"User-Agent": USER_AGENT})
    if resp.status_code == 200:
        data = resp.json()
        handle = str(data.get("handle") or "").lower()
        if handle and handle != "handle.invalid":
            out.update(handle=handle, display_name=data.get("displayName") or None,
                       url=f"https://bsky.app/profile/{handle}", proven=handle == domain.lower())
    return out


async def dns(domain: str, client: httpx.AsyncClient) -> dict:
    txt, sky = await asyncio.gather(mailcheck.records(client, domain, "TXT"), bluesky(domain, client),
                                    return_exceptions=True)
    ok = isinstance(txt, list)
    return {"checked": ok, "services": services(txt) if ok else [],
            "bluesky": sky if isinstance(sky, dict) else None,
            "error": None if ok else "Couldn't read this domain's DNS records just now."}


# -------------------------------------------------------------------- RDAP --

def parse_rdap(data: dict, now: datetime) -> dict:
    events = {e.get("eventAction"): _day(e.get("eventDate")) for e in data.get("events") or [] if isinstance(e, dict)}
    registrar = None
    for entity in data.get("entities") or []:
        if "registrar" in (entity.get("roles") or []):
            card = (entity.get("vcardArray") or [None, []])[1]
            registrar = next((row[3] for row in card if len(row) > 3 and row[0] == "fn" and row[3]), None)
    registered = events.get("registration")
    return {"registered_at": registered, "updated_at": events.get("last changed"),
            "expires_at": events.get("expiration"), "registrar": registrar,
            "nameservers": sorted({str(n.get("ldhName") or "").lower().rstrip(".")
                                   for n in data.get("nameservers") or [] if n.get("ldhName")}),
            "age_days": days_between(registered, now) if registered else None}


async def registration(domain: str, client: httpx.AsyncClient, now: Optional[datetime] = None) -> dict:
    """When the domain was registered. A subdomain isn't registered itself, so its
    parent is asked; ``domain`` says which one answered."""
    out = {"checked": False, "domain": domain, "source": "RDAP, the public domain registry", "error": None}
    host = shared_host(domain)
    if host:
        return out | {"error": f"This address belongs to {host}, so its registration says nothing about this site."}
    labels = domain.split(".")
    for i in range(max(1, len(labels) - 1)):
        name = ".".join(labels[i:])
        resp = await client.get(RDAP + name, timeout=RDAP_TIMEOUT, follow_redirects=True,
                                headers={"User-Agent": USER_AGENT, "Accept": "application/rdap+json"})
        if resp.status_code == 200:
            now = now or datetime.now(timezone.utc)
            facts = out | parse_rdap(resp.json(), now) | {"checked": True, "domain": name}
            return facts | {"warnings": warnings({"registration": facts}, now)}
        if resp.status_code not in (400, 404):
            return out | {"error": f"The domain registry answered {resp.status_code}."}
    return out | {"error": "The public registry has no record for this kind of domain."}


# ------------------------------------------------------------ certificates --

def parse_certificates(text: str, domain: str) -> dict:
    """crt.sh's list, as subdomains: newest certificate first. Heavy for a big site."""
    newest: dict[str, str] = {}
    first = None
    suffix = "." + domain.lower()
    for cert in json.loads(text):
        day = str(cert.get("not_before") or "")[:10]
        if day and (first is None or day < first):
            first = day
        for name in str(cert.get("name_value") or "").lower().split("\n"):
            name = name.strip().removeprefix("*.")
            # Certificates for email carry people's addresses: not ours to list.
            if "@" in name or not name.endswith(suffix) or not DOMAIN_RE.match(name):
                continue
            newest[name] = max(day, newest.get(name, ""))
    names = sorted(newest.items(), key=lambda kv: kv[0])
    names.sort(key=lambda kv: kv[1], reverse=True)
    return {"names": [{"name": n, "last_certificate": d or None} for n, d in names[:MAX_SUBDOMAINS]],
            "total": len(names), "first_certificate": first,
            "every": sorted(newest)}  # for the Watchlist: a renewal can move an old name into the newest 50


async def _crtsh(domain: str, client: httpx.AsyncClient) -> dict:
    async with client.stream("GET", CRTSH, params={"q": f"%.{domain}", "output": "json"}, timeout=CRTSH_TIMEOUT,
                             headers={"User-Agent": USER_AGENT}) as resp:
        if resp.status_code != 200:
            raise ValueError(f"crt.sh answered {resp.status_code}")
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > CRTSH_MAX_BYTES:
                raise ValueError("the list is too long to read")
    return await pagedata.off_the_loop(parse_certificates, body.decode("utf-8", "replace"), domain)


async def subdomains(domain: str, client: httpx.AsyncClient, conn: Optional[sqlite3.Connection] = None,
                     pause: float = 1.5) -> dict:
    """Subdomains seen in public certificates. With ``conn`` (brand reports only)
    a good answer is kept, and used when crt.sh doesn't answer."""
    out = {"checked": False, "names": [], "total": 0, "first_certificate": None, "saved_at": None,
           "source": "Certificate Transparency logs (crt.sh)", "error": None}
    if shared_host(domain):
        return out | {"error": f"This address belongs to {shared_host(domain)}, so it has no certificates of its own."}
    kept = store.load_domain_facts(conn, domain, "subdomains") if conn is not None else None
    if kept and time.time() - kept[1] < CRTSH_FRESH:
        return out | kept[0] | {"checked": True}

    async def ask() -> dict:
        try:
            return await _crtsh(domain, client)
        except (httpx.HTTPError, ValueError):
            await asyncio.sleep(pause)  # it often answers the second time
            return await _crtsh(domain, client)

    try:
        found = await asyncio.wait_for(ask(), CRTSH_TIMEOUT)
    except (asyncio.TimeoutError, httpx.HTTPError, ValueError) as exc:
        logger.debug("crt.sh failed for %s: %s", domain, exc)
        if kept:
            day = datetime.fromtimestamp(kept[1], timezone.utc).date().isoformat()
            return out | kept[0] | {"checked": True, "saved_at": day}
        return out | {"error": "The certificate log (crt.sh) didn't answer in time. It often doesn't; try again later."}
    if conn is not None:
        store.save_domain_facts(conn, domain, "subdomains", found)
    return out | found | {"checked": True}


# ----------------------------------------------------------------- Wayback --

def parse_captures(rows: list) -> list[str]:
    """The timestamps of saved copies, oldest first."""
    return sorted(str(r[0]) for r in rows[1:] if r and re.fullmatch(r"\d{14}", str(r[0])))


async def archived(url: str, client: httpx.AsyncClient) -> dict:
    """When the Wayback Machine saved a working copy of a page. One copy a month is
    counted, so ``months`` is how many months have one."""
    out = {"checked": False, "url": url, "first_seen": None, "last_seen": None, "months": 0,
           "archive_url": None, "source": "The Wayback Machine (archive.org)"}
    parsed = urlparse(url)
    asked = [url]
    if (parsed.hostname or "").removeprefix("www.") == "x.com":  # saved under its old name until 2023
        asked.append(f"https://twitter.com{parsed.path}")

    async def ask(address: str) -> list[tuple[str, str]]:
        resp = await client.get(CDX, timeout=CDX_TIMEOUT, headers={"User-Agent": USER_AGENT}, params={
            "url": address, "output": "json", "fl": "timestamp,statuscode", "filter": "statuscode:200",
            "collapse": "timestamp:6", "limit": 1000})  # a month each: 100 would cut off the latest years
        resp.raise_for_status()
        return [(stamp, address) for stamp in parse_captures(resp.json() if resp.text.strip() else [])]

    answers = await asyncio.gather(*(ask(a) for a in asked), return_exceptions=True)
    if all(isinstance(a, Exception) for a in answers):
        return out
    copies = sorted(c for a in answers if not isinstance(a, Exception) for c in a)
    out["checked"] = True
    if copies:
        day = lambda s: f"{s[:4]}-{s[4:6]}-{s[6:8]}"  # noqa: E731
        stamp, address = copies[-1]
        out.update(first_seen=day(copies[0][0]), last_seen=day(stamp), months=len({s[:6] for s, _ in copies}),
                   archive_url=f"https://web.archive.org/web/{stamp}/{address}")
    return out


# --------------------------------------------------------------------- run --

def start(domain: str, client: httpx.AsyncClient, tell: Callable[[str, dict], Awaitable[None]], *,
          conn: Optional[sqlite3.Connection] = None) -> dict[str, asyncio.Task]:
    """Ask every registry at once: one task each, and ``tell(part, facts)`` as each
    answers. A registry that fails is told as not checked, never raised. Nothing
    is asked about something that isn't a public domain name."""
    try:
        domain = domain.strip().lower().rstrip(".").encode("idna").decode()
    except UnicodeError:
        return {}
    if not DOMAIN_RE.match(domain):
        return {}

    async def part(name: str, work: Awaitable[dict], limit: float) -> None:
        try:
            facts = await asyncio.wait_for(work, limit)
        except Exception as exc:
            logger.debug("%s failed for %s: %s", name, domain, exc)
            facts = {"checked": False, "error": "It didn't answer just now."}
        await tell(name, facts)

    return {name: asyncio.create_task(part(name, work, limit)) for name, work, limit in (
        ("dns", dns(domain, client), 10), ("registration", registration(domain, client), 10),
        ("archive", archived(f"https://{domain}/", client), 8),
        ("subdomains", subdomains(domain, client, conn), CRTSH_TIMEOUT + 2))}


async def alongside(events: AsyncIterator[tuple[str, dict]], domain: str,
                    client: httpx.AsyncClient) -> AsyncIterator[tuple[str, dict]]:
    """Another stream's events, with a ``domain`` event mixed in as each registry
    answers. ``done`` is held back until both have finished. Nothing is kept."""
    queue: asyncio.Queue = asyncio.Queue()

    async def tell(part: str, facts: dict) -> None:
        await queue.put(("domain", {"part": part} | facts))

    async def pump() -> None:
        async for event in events:
            await queue.put(event)

    main = asyncio.create_task(pump())
    tasks = [main, *start(domain, client, tell).values()]
    everything = asyncio.gather(*tasks)
    everything.add_done_callback(lambda _: queue.put_nowait(None))
    last = None
    try:
        while (event := await queue.get()) is not None:
            if event[0] == "done":
                last = event
            else:
                yield event
        await everything  # a failure in the other stream is still a failure
        if last:
            yield last
    finally:
        for t in tasks:
            t.cancel()


def warnings(facts: dict, now: datetime) -> list[dict]:
    """What in the records deserves a warning: ``code``, ``title``, ``detail``."""
    out = []
    reg = facts.get("registration") or {}
    if not reg.get("checked"):
        return out
    name = reg.get("domain") or "This domain"
    if reg.get("registered_at") and (age := days_between(reg["registered_at"], now)) < NEW_DOMAIN_DAYS:
        out.append(dict(code="new_domain", title=f"{name} was registered only {age} days ago",
                        detail="New domains are trusted less by inboxes and search engines, and are a common sign "
                               "of a copycat site if this one isn't yours."))
    if reg.get("expires_at"):
        left = -days_between(reg["expires_at"], now)
        if left < EXPIRES_SOON_DAYS:
            when = f"runs out in {left} days" if left > 0 else "has passed its expiry date"
            out.append(dict(code="expires_soon", title=f"The registration of {name} {when}",
                            detail=f"It expires on {reg['expires_at']}. Many renew by themselves; check that yours "
                                   f"does. A lapsed domain can be bought by anyone."))
    return out
