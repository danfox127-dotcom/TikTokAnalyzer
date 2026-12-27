"""What a profile page's own markup says about the person it is about.

Two optional readers, both working on a page already downloaded:

- **Structured data** (JSON-LD and microdata, read by ``extruct``). A page often
  describes the *platform* too, or lists other people, so only the page's main
  subject counts: see :func:`subject`.
- **socid-extractor**, which knows how some 150 sites embed a profile.

Neither makes a request. Without the packages both return nothing.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)

#: One worker for everything heavy (reading markup, fingerprinting photos). Python
#: runs one thread at a time, so several would only starve the results streaming in.
_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="footprint-details")


async def off_the_loop(work, *args):
    return await asyncio.get_running_loop().run_in_executor(_WORKER, work, *args)


def off_the_loop_later(work) -> None:
    """The same, without waiting for it."""
    _WORKER.submit(work)


def warm_up() -> None:
    """Load the heavy packages before the first search needs them: seconds, the
    first time ever. Missing ones are fine."""
    for name in ("extruct", "socid_extractor", "imagehash"):
        try:
            importlib.import_module(name)
        except ImportError:
            logger.debug("%s isn't installed", name)

MAX_PAGE = 3_000_000
#: Keys that number the account itself, not a photo, a company or the visitor.
ACCOUNT_ID = re.compile(r"^(?:[a-z]+_)?(?:uid|pk|user_?id|account_id|channel_id|id)$|^sec_uid$|^orcid$")
NOT_THE_ACCOUNT = re.compile(r"^(?:your|viewer|image|photo|picture|post|video|phone|provider|company|"
                             r"organization|google|facebook_pixel|fake)_")


# --------------------------------------------------------- structured data --

def _nodes(value: Any) -> Iterator[dict]:
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from _nodes(v)
    elif isinstance(value, list):
        for v in value:
            yield from _nodes(v)


def _types(node: dict) -> set[str]:
    t = node.get("@type") or ()
    return {str(x).rsplit("/", 1)[-1] for x in (t if isinstance(t, list) else [t])}


def _names_account(node: dict, username: str) -> bool:
    """Does this node say it is about ``username``?"""
    want = username.casefold().lstrip("@")
    for key in ("alternateName", "identifier", "url", "@id", "additionalName"):
        for value in _texts(node.get(key)):
            v = unquote(value).casefold().rstrip("/")
            if want in {v.lstrip("@"), v.split("@")[0], v.rsplit("/", 1)[-1].lstrip("@")}:
                return True
    return False


def subject(nodes: list[dict], username: str) -> Optional[dict]:
    """The Person or Organization the page is about, or None if it isn't clear.

    Either the page says so (a ``ProfilePage``'s ``mainEntity``), or the node
    names the account. A lone Organization is usually the platform.
    """
    everything = list(_nodes(nodes))
    for node in everything:
        if "ProfilePage" in _types(node):
            main = node.get("mainEntity") or node.get("about")
            main = main[0] if isinstance(main, list) and main else main
            if isinstance(main, dict) and _types(main) & {"Person", "Organization"}:
                return main
    for node in everything:
        if _types(node) & {"Person", "Organization"} and _names_account(node, username):
            return node
    return None


def _texts(value: Any) -> list[str]:
    """The readable text in a schema.org value: a string, or a thing's name."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        return _texts(value.get("name") or value.get("url") or value.get("contentUrl") or value.get("value"))
    if isinstance(value, list):
        return [t for v in value for t in _texts(v)]
    return []


def _address(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        address = value.get("address", value)
        if isinstance(address, dict):
            parts = [t for k in ("addressLocality", "addressRegion", "addressCountry")
                     for t in _texts(address.get(k))]
            if parts:
                return ", ".join(parts)
            return next(iter(_texts(value.get("name"))), None)
        value = address
    return next(iter(_texts(value)), None)


def structured(page: str, url: str, username: str) -> dict:
    """The main subject's details: display_name, bio, avatar_url, location,
    links, orgs, emails and meta (job title, schools). Empty when unknown."""
    try:
        import extruct
    except ImportError:
        return {}
    try:
        # OpenGraph is read elsewhere, by the parser Faves shares.
        found = extruct.extract(page[:MAX_PAGE], base_url=url, syntaxes=["json-ld", "microdata"],
                                uniform=True, errors="ignore")
    except Exception as exc:  # broken markup: the page just tells us less
        logger.debug("structured data unreadable on %s: %s", url, exc)
        return {}
    node = subject(found.get("json-ld", []) + found.get("microdata", []), username)
    if node is None:
        return {}

    def first(key: str) -> Optional[str]:
        # Microdata fills an empty name with the page's address.
        return next((t for t in _texts(node.get(key)) if key == "image" or not t.startswith("http")), None)

    emails = [e.removeprefix("mailto:").lower() for e in _texts(node.get("email"))]
    meta = {name: ", ".join(_texts(node.get(key))[:3]) for name, key in
            (("job_title", "jobTitle"), ("alumni_of", "alumniOf"))}
    return dict(
        display_name=first("name"), bio=first("description"), avatar_url=first("image"),
        location=_address(node.get("homeLocation") or node.get("location") or node.get("address")),
        links=[u for u in _texts(node.get("sameAs")) if u.startswith("http")],
        orgs=[o for key in ("worksFor", "affiliation") for o in _texts(node.get(key))
              if not o.startswith("http")][:5],
        emails=[e for e in emails if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e)],
        meta={k: v for k, v in meta.items() if v},
    )


# --------------------------------------------------------- socid-extractor --

def _socid():
    """socid-extractor's reader, with its one hidden request taken out: for
    My.Mail.ru pages it would send the username to a third-party address."""
    from socid_extractor import extract

    sys.modules["socid_extractor.schemes"].get_mymail_uid = lambda username: None
    return extract


def known_site(page: str, url: str, username: str) -> dict:
    """What socid-extractor reads: display_name, bio, avatar_url, location,
    created_at, links and ids. Email addresses, phone numbers and birthdays that
    a page carries without showing them are left alone."""
    try:
        extract = _socid()
    except ImportError:
        return {}
    try:
        found = extract(page[:MAX_PAGE])
    except Exception as exc:
        logger.debug("socid-extractor failed on %s: %s", url, exc)
        return {}
    said = str(found.get("username") or "").casefold().lstrip("@")
    if said and said.split("@")[0] != username.casefold().lstrip("@").split("@")[0]:
        return {}  # it read somebody else on the page
    host = (urlparse(url).hostname or "").removeprefix("www.")
    ids = {}
    for key, value in found.items():
        if ACCOUNT_ID.match(key) and not NOT_THE_ACCOUNT.match(key) and value:
            ids[key if "_" in key and key != "sec_uid" or key == "orcid" else f"{host} {key}"] = str(value)
    links = re.findall(r"https?://[^\s'\",\]]+", f"{found.get('links', '')} {found.get('website', '')}")
    return dict(display_name=found.get("fullname") or found.get("full_name"),
                bio=found.get("bio") or found.get("about"), avatar_url=found.get("image"),
                location=found.get("location"), created_at=found.get("created_at"), links=links, ids=ids)
