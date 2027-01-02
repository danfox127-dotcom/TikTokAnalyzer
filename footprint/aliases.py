"""Usernames somebody might also go by, the likeliest first.

Two kinds, and the difference matters:

- ``known``: a name their own accounts, pages or the searcher already use for them.
  Worth checking everywhere;
- ``guess``: a name made up from how they write their username and real name. Most
  belong to other people, so :mod:`footprint.similar` asks more of them.

Each says in words where it came from. Nothing here asks the internet anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional
from urllib.parse import unquote, urlparse

from . import domain_intel, match, nicknames, pivot
from .manifest import Site
from .match import fold
from .people import Clues
from .profile import Profile

MAX_KNOWN = 5
MAX_GUESSES = 20
_NAME = re.compile(r"[a-z0-9](?:[a-z0-9._-]{1,28})[a-z0-9_]")
#: What ends a name and starts a description: "Sarah Miller | potter"
_AFTER_NAME = re.compile(r"\s*(?:[|•·,(/:]|\s[–—-]\s).*", re.S)

_ADDITION = "A common addition to"
_JOINING = {"and", "the", "of", "in", "with", "for", "by", "on", "at"}


@dataclass(frozen=True)
class Alias:
    name: str
    kind: str   # known | guess
    why: str    # where it came from, in words
    addition: bool = False  # "real", "official"...: what fans and impersonators use too


def usable(username: Optional[str]) -> Optional[str]:
    """A username as other platforms could have it, or None for an account number
    or anything else that isn't a name somebody chose."""
    name = (username or "").strip().lstrip("@").casefold().removesuffix(".bsky.social").split("@")[0]
    if not _NAME.fullmatch(name) or name.replace("-", "").isdigit() or re.fullmatch(r"uc[\w-]{22}", name):
        return None
    return name


def known(username: str, them: list[Profile], clues: Clues, sites: dict[str, Site],
          pages: Iterable[pivot.Page] = (), context: Optional[match.Context] = None) -> list[Alias]:
    """Names already in use for them. One of their accounts counts when it is very
    likely the same person as another of them, not just a fit for a clue."""
    out: dict[str, Alias] = {}

    def add(name: Optional[str], why: str) -> None:
        name = usable(name)
        if name and name != username.casefold():
            out.setdefault(name, Alias(name, "known", why))

    for clue in filter(None, (c.strip() for c in clues.other.split(","))):
        if clue.startswith("@"):
            add(clue, "You gave this name")
        elif "." in clue and " " not in clue:
            account = pivot._account(clue if "://" in clue else "https://" + clue, sites, False)
            if account:
                add(account[1], "You gave this account")
    for p in them:
        if match.own_domain(p):
            continue  # a web address, which few other platforms allow
        if any(match.score(p, q, context).score >= match.VERY_LIKELY for q in them if q is not p):
            add(p.username, f"Their name on {p.name}")
    mine = {p.key for p in them}
    for page in pages:
        if page.hub and any(p.key in mine for p in page.linked_from):
            link = urlparse(page.url)
            host = (link.hostname or "").removeprefix("www.")
            own = host.removesuffix("." + page.hub) if host != page.hub else unquote(link.path).strip("/").split("/")[0]
            add(own, f"Their name on {page.label}")
    return list(out.values())[:MAX_KNOWN]


def _words(name: str) -> list[str]:
    """A display name's words, without a job or a slogan after it."""
    words = re.findall(r"[a-z]+", fold(_AFTER_NAME.sub("", name)))
    return words if 2 <= len(words) <= 4 else []


def guesses(username: str, names: Iterable[str] = (), aliases: Iterable[str] = (), sites_named: Iterable[str] = (),
            limit: int = MAX_GUESSES) -> list[Alias]:
    """Made-up variations. ``names`` are real names, ``aliases`` other usernames of
    theirs, ``sites_named`` the addresses of websites that carry their name."""
    handles = [h for h in dict.fromkeys([username.casefold(), *aliases]) if h]
    people = list(dict.fromkeys(tuple(w) for n in names if (w := _words(n))))[:3]
    ranked: list[tuple[int, str, str]] = []   # lower is likelier

    def add(rank: int, name: str, why: str) -> None:
        ranked.append((rank, name, why))

    # How they write: the separator and the number in the usernames already known.
    seps = [s for h in handles for s in re.findall(r"[._-]", h)]
    numbers = list(dict.fromkeys(m.group() for h in handles if (m := re.search(r"(?<!\d)\d{1,4}$", h))))[:2]
    spaced = list(dict.fromkeys(seps + ["_", "."]))[:3]

    for i, host in enumerate(sites_named):
        labels = host.split(".")[:-1]
        if labels:
            add(10 + i, max(labels, key=len), f"The name of their website, {host}")
    for i, handle in enumerate(handles):
        parts = [x for x in re.split(r"[._-]+", handle) if x]
        shown = f"Another way to write @{handle}"
        if len(parts) > 1:
            add(10 + 4 * i, "".join(parts), shown)
            for j, sep in enumerate("_.-"):
                add((14, 15, 23)[j] + 4 * i, sep.join(parts), shown)
        stem = handle.rstrip("0123456789").rstrip("._-")
        if stem != handle and len(stem) >= 4:
            add(12 + 4 * i, stem, f"@{handle} without the number")
        # With no real name to work from, these are the best there is.
        late = (24 if people else 14) + 6 * i
        plain = "".join(parts)
        bare = plain.rstrip("0123456789") or plain
        for j, name in enumerate(("real" + bare, plain + "_", "the" + bare, bare + "official", bare + "hq",
                                  "its" + bare, "iam" + bare, bare + "writes")):
            add(late + j, name, f"{_ADDITION} @{handle}")
    for i, words in enumerate(people):
        a, z, middle = words[0], words[-1], words[1:-1]
        full = " ".join(w if w in _JOINING else w.capitalize() for w in words)
        why, late = f"From the name {full}", 5 * i
        if _JOINING & set(words):  # Mud and Fire: a project, not somebody's first and last name
            for j, sep in enumerate(("", "_", ".")):
                add(11 + j + late, sep.join(words), why)
                add(15 + j + late, sep.join(w for w in words if w not in _JOINING), why)
            continue
        add(11 + late, a + z, why)
        for j, sep in enumerate(spaced):
            add(13 + 2 * j + late, a + sep + z, why)
        add(16 + late, a[0] + z, why)
        add(21 + late, z + a, why)
        add(22 + late, a + z[0], why)
        if middle:
            add(13 + late, "".join(words), why)
            add(17 + late, a + "".join(m[0] for m in middle) + z, why)
        for j, other in enumerate(nicknames.others(a)[:3]):
            short = f"{other.capitalize()} is another form of {a.capitalize()}"
            add(15 + 2 * j + late, other + z, short)
            if numbers:
                add(20 + 2 * j + late, other + z + numbers[0], f"{short}, with their number")
        for j, n in enumerate(numbers):
            their = f"The name {full} with the number in their username"
            add(12 + 3 * j + late, a + z + n, their)
            add(18 + 3 * j + late, a[0] + z + n, their)
            add(19 + 3 * j + late, a + spaced[0] + z + n, their)
    ranked.sort(key=lambda r: r[0])
    out: dict[str, Alias] = {}
    for _, name, why in ranked:
        if name not in handles and 4 <= len(name) <= 30:
            out.setdefault(name, Alias(name, "guess", why, why.startswith(_ADDITION)))
    return list(out.values())[:limit]


def sites_named_after(pages: Iterable[pivot.Page], them: list[Profile]) -> list[str]:
    """Websites of theirs whose address carries their name."""
    mine = {p.key for p in them}
    hosts = (match.link_host(g.url) for g in pages
             if g.whose == "named" and not g.hub and any(p.key in mine for p in g.linked_from))
    return list(dict.fromkeys(h for h in hosts if not domain_intel.shared_host(h)))[:2]
