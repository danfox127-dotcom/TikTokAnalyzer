"""Which accounts does Wikidata list for a brand? (Free, public, no key.)

Wikidata is the open database behind Wikipedia's fact boxes, and one of the places
search engines and AI assistants look up who an organisation is. Many entries name the
organisation's accounts, so it can catch a platform giving a wrong answer and
accounts under another handle.

Anyone can edit it, so it only ever counts as *probably*, and an entry is used only
when its official website is the brand's own: a matching name isn't enough.

Wikimedia asks automated tools to say how to reach whoever runs them, so this is off
until ``FOOTPRINT_CONTACT`` is set (:mod:`footprint.config`).
"""

from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urlparse

import httpx

from . import config
from .match import link_host

logger = logging.getLogger(__name__)

API = "https://www.wikidata.org/w/api.php"
TIMEOUT = 6.0
MAX_ACCOUNTS = 12

WEBSITE, FOUNDED = "P856", "P571"
# Wikidata's property for each platform: (site, how its value becomes a username, the address)
ACCOUNTS = {
    "P2002": ("x.com", "{}", "https://x.com/{}"),
    "P2003": ("instagram.com", "{}", "https://www.instagram.com/{}/"),
    "P2013": ("facebook.com", "{}", "https://www.facebook.com/{}"),
    "P11892": ("threads.com", "{}", "https://www.threads.com/@{}"),
    "P12361": ("bsky.app", "{}", "https://bsky.app/profile/{}"),
    "P11245": ("youtube.com", "{}", "https://www.youtube.com/@{}"),
    "P7085": ("tiktok.com", "{}", "https://www.tiktok.com/@{}"),
    "P4264": ("linkedin.com", "company/{}", "https://www.linkedin.com/company/{}"),
    "P2037": ("github.com", "{}", "https://github.com/{}"),
    "P3836": ("pinterest.com", "{}", "https://www.pinterest.com/{}/"),
    "P3040": ("soundcloud.com", "{}", "https://soundcloud.com/{}"),
    "P5797": ("twitch.tv", "{}", "https://www.twitch.tv/{}"),
    "P3789": ("t.me", "{}", "https://t.me/{}"),
}


def _values(entity: dict, prop: str) -> list:
    """A property's current values: not withdrawn, and not ended."""
    out = []
    for claim in (entity.get("claims") or {}).get(prop) or []:
        if claim.get("rank") == "deprecated" or "P582" in (claim.get("qualifiers") or {}):
            continue
        value = ((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if value is not None:
            out.append(value)
    return out


def _is_theirs(entity: dict, domain: str) -> bool:
    """Is the entry's official website this domain's front page? A page further in
    (``site.edu/college``) belongs to a part of the organisation."""
    return any(isinstance(url, str) and link_host(url) == domain and urlparse(url).path.strip("/") == ""
               for url in _values(entity, WEBSITE))


def accounts(entity: dict) -> list[dict]:
    out, seen = [], set()
    for prop, (site, name, address) in ACCOUNTS.items():
        for value in _values(entity, prop):
            value = str(value).strip().lstrip("@")
            if not re.fullmatch(r"[\w.\-]{1,100}", value) or (site == "facebook.com" and value.isdigit()):
                continue
            username = name.format(value)
            if site == "bsky.app":
                username = username.removesuffix(".bsky.social")
            if (site, username.casefold()) in seen:
                continue
            seen.add((site, username.casefold()))
            out.append(dict(site=site, username=username, url=address.format(value)))
    return out[:MAX_ACCOUNTS]


def read(entity: dict) -> dict:
    founded = next((m.group(1) for v in _values(entity, FOUNDED) if isinstance(v, dict)
                    and (m := re.match(r"\+(\d{4})", v.get("time") or ""))), None)
    return dict(
        checked=True, id=entity["id"], url=f"https://www.wikidata.org/wiki/{entity['id']}",
        label=((entity.get("labels") or {}).get("en") or {}).get("value"),
        description=((entity.get("descriptions") or {}).get("en") or {}).get("value"),
        aliases=[a["value"] for a in (entity.get("aliases") or {}).get("en") or []][:12],
        founded=founded, accounts=accounts(entity), error=None)


async def find(name: str, domain: str, client: httpx.AsyncClient) -> dict:
    """The Wikidata entry whose official website is ``domain``, if there is one.

    ``checked`` says whether Wikidata answered; ``id`` is None when it has no such entry.
    """
    nothing = dict(id=None, accounts=[], error=None)
    agent = config.wikimedia_agent()
    if not agent or not domain:
        return nothing | dict(checked=False, error="Off: no contact address is set for Wikimedia.")

    async def ask(**params) -> dict:
        resp = await client.get(API, params=params | {"format": "json"}, timeout=TIMEOUT,
                                headers={"User-Agent": agent, "Accept": "application/json"})
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise ValueError(str(data["error"].get("code")))
        return data

    terms = list(dict.fromkeys(t for t in (name.strip(), domain, domain.split(".")[0]) if t))
    try:
        for term in terms:
            hits = (await ask(action="wbsearchentities", search=term, language="en", type="item",
                              limit=10)).get("search") or []
            if not hits:
                continue
            found = await ask(action="wbgetentities", ids="|".join(h["id"] for h in hits), languages="en",
                              props="labels|descriptions|aliases|claims")
            for entity in (found.get("entities") or {}).values():
                if _is_theirs(entity, domain):
                    return read(entity)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.debug("wikidata failed: %s", type(exc).__name__)
        return nothing | dict(checked=False, error="Wikidata didn't answer.")
    return nothing | dict(checked=True)


def lists(facts: Optional[dict], site: str, username: str) -> Optional[dict]:
    """The account as Wikidata lists it, or None."""
    return next((a for a in (facts or {}).get("accounts") or []
                 if a["site"] == site and a["username"].casefold() == username.casefold()), None)
