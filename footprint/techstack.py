"""What a website is built with, from the page that was already downloaded.

The signatures are the open `enthec/webappanalyzer
<https://github.com/enthec/webappanalyzer>`_ collection (GPL-3.0). They are
downloaded to ``~/.footprint/webappanalyzer`` and refreshed weekly, like the
site lists, and never copied into this repository.

No request is made to the website: only its home page, its ``<meta>`` tags,
script addresses, response headers and cookie names are looked at. Signs that
need a running browser are skipped, so some tools go unseen.

The matching runs in a **separate process with a time limit**. It is thousands of
other people's patterns run against somebody else's page, and one bad pairing
can take minutes; this way it can only cost its own answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import string
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterator, Optional

import httpx

from . import manifest

logger = logging.getLogger(__name__)

SOURCE = "https://raw.githubusercontent.com/enthec/webappanalyzer/main/src/"
FILES = ["categories.json"] + [f"technologies/{c}.json" for c in "_" + string.ascii_lowercase]
MATCH_TIMEOUT = 12.0
MAX_PAGE = 400_000
MIN_CONFIDENCE = 50


def folder() -> Path:
    path = manifest.home() / "webappanalyzer"
    path.mkdir(parents=True, exist_ok=True)
    return path


async def refresh(client: httpx.AsyncClient) -> bool:
    """Download the signatures if the copies are over a week old. True when there
    are any to use."""
    now, gate = time.time(), asyncio.Semaphore(6)

    async def one(name: str) -> None:
        async with gate:
            await manifest._refresh(client, SOURCE + name, folder() / name.replace("/", "-"), now)

    await asyncio.gather(*(one(name) for name in FILES))
    return (folder() / "categories.json").exists() and any(folder().glob("technologies-*.json"))


def load() -> tuple[dict, dict]:
    """``(technologies, categories)`` from the copies on disk."""
    technologies: dict = {}
    for path in sorted(folder().glob("technologies-*.json")):
        technologies.update(json.loads(path.read_text(encoding="utf-8")))
    categories = json.loads((folder() / "categories.json").read_text(encoding="utf-8"))
    return technologies, {str(k): v.get("name", "") for k, v in categories.items()}


# ---------------------------------------------------------------- matching --

class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, list[str]] = {}
        self.src: list[str] = []
        self.scripts: list[str] = []
        self._script = False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): v or "" for k, v in attrs}
        if tag == "meta" and (a.get("name") or a.get("property")):
            self.meta.setdefault((a.get("name") or a["property"]).lower(), []).append(a.get("content", "")[:1000])
        elif tag == "script":
            self._script = not a.get("src")
            if a.get("src"):
                self.src.append(a["src"][:2000])

    def handle_endtag(self, tag):
        if tag == "script":
            self._script = False

    def handle_data(self, data):
        if self._script and data.strip():
            self.scripts.append(data[:50_000])


def _list(value) -> list:
    return value if isinstance(value, list) else [] if value is None else [value]


def _matches(pattern, text: str) -> Optional[tuple[int, str]]:
    """``(confidence, version)`` when a signature matches. Written as
    ``regex\\;version:\\1\\;confidence:50``."""
    regex, *tags = str(pattern).split("\\;")
    try:
        m = re.search(regex, text, re.I)
    except (re.error, OverflowError, RecursionError):
        return None  # a few use JavaScript-only syntax
    if not m:
        return None
    facts = dict(t.split(":", 1) for t in tags if ":" in t)
    version = facts.get("version", "")
    if "?" in version:  # "\\1?new:old" picks a word, not a number
        version = ""
    version = re.sub(r"\\(\d)", lambda g: (m.group(int(g.group(1))) or "") if int(g.group(1)) <= (m.re.groups) else "",
                     version)
    confidence = facts.get("confidence", "100")
    return int(confidence) if confidence.isdigit() else 100, version if re.fullmatch(r"[\w.\-]{1,20}", version) else ""


def _short(text: str, limit: int = 70) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _signs(tech: dict, page: _Page, html: str, headers: dict, cookies: list[str], url: str) -> Iterator[tuple]:
    """Every sign that matches: ``(confidence, version, evidence)``."""
    for name, pattern in (tech.get("headers") or {}).items():
        if name.lower() in headers and (hit := _matches(pattern, headers[name.lower()])):
            yield *hit, f"the {name.lower()} header"
    for name in tech.get("cookies") or {}:
        wanted = re.compile(re.escape(name).replace(r"\*", ".*") + "$")
        if any(wanted.match(c) for c in cookies):
            yield 100, "", f"a cookie named {_short(name)}"
    for name, patterns in (tech.get("meta") or {}).items():
        for text in page.meta.get(name.lower(), []):
            for pattern in _list(patterns):
                if hit := _matches(pattern, text):
                    yield *hit, f"the page's “{name}” tag: {_short(text)}"
    for pattern in _list(tech.get("scriptSrc")):
        for src in page.src:
            if hit := _matches(pattern, src):
                yield *hit, f"a script from {_short(src)}"
                break
    for pattern in _list(tech.get("scripts")):
        for text in page.scripts:
            if hit := _matches(pattern, text):
                yield *hit, "code in the page"
                break
    for pattern in _list(tech.get("html")):
        if hit := _matches(pattern, html):
            yield *hit, "the page's code"
    for pattern in _list(tech.get("url")):
        if hit := _matches(pattern, url):
            yield *hit, "the page's address"


def detect(html: str, headers: dict[str, str], cookies: list[str], url: str,
           technologies: dict, categories: dict) -> list[dict]:
    """The tools a page shows signs of: name, categories, version and evidence."""
    page = _Page()
    html = html[:MAX_PAGE]
    page.feed(html)
    headers = {k.lower(): v[:2000] for k, v in headers.items()}
    found: dict[str, dict] = {}
    for name, tech in technologies.items():
        confidence, version, evidence = 0, "", ""
        for points, seen_version, why in _signs(tech, page, html, headers, cookies, url):
            confidence += points
            version, evidence = version or seen_version, evidence or why
        if confidence >= MIN_CONFIDENCE:
            found[name] = dict(version=version or None, evidence=evidence)

    # Some only count alongside another ("a WooCommerce theme" needs WooCommerce).
    def cats(name: str) -> set:
        return set(technologies.get(name, {}).get("cats") or [])

    for name in list(found):
        needs = [str(r).split("\\;")[0] for r in _list(technologies[name].get("requires"))]
        needs_cat = _list(technologies[name].get("requiresCategory"))
        have = {c for other in found if other != name for c in cats(other)}
        if (needs and not any(n in found for n in needs)) or (needs_cat and not have & set(needs_cat)):
            del found[name]
    queue = list(found)
    while queue:
        name = queue.pop()
        for implied in _list(technologies.get(name, {}).get("implies")):
            other, *tags = str(implied).split("\\;")
            sure = next((int(t[11:]) for t in tags if t.startswith("confidence:") and t[11:].isdigit()), 100)
            if other in technologies and other not in found and sure >= MIN_CONFIDENCE:
                found[other] = dict(version=None, evidence=f"comes with {name}")
                queue.append(other)
    return [dict(name=n, categories=[categories[str(c)] for c in technologies[n].get("cats") or [] if str(c) in categories],
                 **facts) for n, facts in sorted(found.items(), key=lambda kv: kv[0].casefold())]


async def of_page(html: str, headers: dict[str, str], cookies: list[str], url: str) -> dict:
    """:func:`detect`, in its own process. ``checked`` is False when it couldn't finish."""
    out = {"checked": False, "technologies": [], "source": "Signatures from webappanalyzer", "error": None}
    ask = json.dumps(dict(html=html[:MAX_PAGE], headers=headers, cookies=cookies, url=url)).encode()
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "footprint.techstack", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        cwd=str(Path(__file__).resolve().parent.parent))
    try:
        answer, _ = await asyncio.wait_for(child.communicate(ask), MATCH_TIMEOUT)
        if child.returncode != 0:
            raise ValueError("the check stopped early")
        return out | {"checked": True, "technologies": json.loads(answer)}
    except (asyncio.TimeoutError, ValueError) as exc:
        logger.debug("tech stack failed for %s: %s", url, exc)
        return out | {"error": "Couldn't work out what the site is built with."}
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def check(website, client: httpx.AsyncClient) -> dict:
    """What a downloaded home page (:class:`footprint.brand.Website`) is built with."""
    missing = {"checked": False, "technologies": [], "source": "Signatures from webappanalyzer"}
    if website.error or not website.page:
        return missing | {"error": "The website couldn't be read."}
    if not await refresh(client):
        return missing | {"error": "The list of signatures couldn't be downloaded."}
    return await of_page(website.page, website.headers, website.cookies, website.url)


if __name__ == "__main__":
    asked = json.load(sys.stdin)
    json.dump(detect(asked["html"], asked["headers"], asked["cookies"], asked["url"], *load()), sys.stdout)
