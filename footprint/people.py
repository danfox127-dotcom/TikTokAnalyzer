"""Who is behind the accounts a search found?

A username is often used by many people, so a list of everything found is mostly
strangers. This sorts the accounts instead, using the same-person score
(:mod:`footprint.match`) and anything the searcher already knows:

- ``fits``: matches a place, job, website or account the searcher gave
- ``could``: matches only the name they gave, which others may share
- ``linked``: two or more accounts that are very likely the same person
- ``alone``: a real profile, with nothing tying it to the others
- ``other``: something on it says it is somebody else
- ``bare``: the name is taken there, and nothing about its owner is public

Also here: the summary in words and the timeline, both made only of what those
accounts say, and similar usernames worth trying.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional

from . import match
from .match import fold
from .profile import Profile, target_of

BUCKETS = ("fits", "could", "linked", "alone", "other", "bare")


@dataclass
class Clues:
    """What the searcher already knows. Used for this search only, never kept."""
    name: str = ""
    place: str = ""
    other: str = ""  # job, website or another account, separated by commas

    def __bool__(self) -> bool:
        return bool(self.name or self.place or self.other)


def _has(words: str, *texts: Optional[str]) -> bool:
    """``words`` as whole words, whatever the accents, capitals or punctuation."""
    want = fold(words)
    return bool(want) and any(f" {want} " in f" {fold(t)} " for t in texts if t)


def fits(p: Profile, clues: Clues) -> tuple[int, list[str]]:
    """How an account sits with the clues: 2 fits, 1 could, 0 can't tell, -1 somebody else."""
    why, strong, named = [], False, ""
    # A "name" that only repeats the username says nothing about who it is.
    own_name = fold(p.display_name).replace(" ", "") != fold(p.username).replace(" ", "") or " " in fold(p.display_name)
    if clues.name and own_name:
        named = match.compare_names(Profile("", "", "-", "", display_name=clues.name), p)
        if named in ("same", "agree"):
            why.append(f"Goes by “{p.display_name}”")
        elif named == "clash":
            why.append(f"Goes by “{p.display_name}”, not “{clues.name}”")
    if clues.place and _has(clues.place, p.location, p.bio):
        strong = True
        why.append(f"Mentions {clues.place}")
    about = [p.bio, *p.orgs, *p.topics, p.schema_meta.get("job_title"), p.schema_meta.get("alumni_of")]
    links = [target_of(x) for x in p.links]
    for clue in filter(None, (c.strip() for c in clues.other.split(","))):
        address = "." in clue and " " not in clue and "@" not in clue
        if address:
            want = target_of(clue)
            hit = any(x == want or x.startswith(want + "/") for x in [*links, target_of(p.url)])
        else:
            handle = clue.lstrip("@").casefold()
            hit = _has(clue, *about) or (clue.startswith("@") and any(x.rsplit("/", 1)[-1].lstrip("@") == handle
                                                                     for x in links))
        if hit or (address and _has(clue, p.bio)):
            strong = True
            why.append(f"Links to {clue}" if address else f"Mentions {clue}")
    if named == "clash":
        return -1, why
    if strong:
        return 2, why
    return (1 if named in ("same", "agree") else 0), why


def bare(p: Profile) -> bool:
    """Is there nothing here but a name that's taken?"""
    if p.bio or p.links or p.location or p.post_times or p.created_at or p.orgs or p.emails:
        return False
    return not p.display_name or fold(p.display_name).replace(" ", "") == fold(p.username).replace(" ", "")


def sort(profiles: list[Profile], assessment: dict, clues: Clues) -> dict:
    """Each account's bucket and the reasons for it, plus which accounts are "them"."""
    by_key = {p.key: p for p in profiles}
    verdicts = {p.key: fits(p, clues) for p in profiles} if clues else {}
    group_of = {k: g for g in assessment["groups"] if len(g) > 1 for k in g}
    main = set(assessment["main"])
    accounts = []
    for p in profiles:
        level, why = verdicts.get(p.key, (0, []))
        group = group_of.get(p.key, [])
        if 0 <= level < 2:  # one of the same person's accounts may say more
            best = max((verdicts.get(k, (0, []))[0] for k in group), default=0)
            if best > level:
                level = best
                why = ["Very likely the same person as " + next(
                    by_key[k].name for k in group if verdicts[k][0] == best and k in by_key)]
        seen = assessment["profiles"].get(p.key) or {}
        clash = [c for c in seen.get("conflicts", []) if c.startswith("Different names")]
        if level > 0:
            bucket = "fits" if level == 2 else "could"
        elif level < 0:
            bucket = "other"
        elif group:
            bucket, why = "linked", [r for r in seen.get("reasons", []) if "(\u2212" not in r][:2]
        elif bare(p):
            bucket, why = "bare", [p.note or "The name is taken, and nothing about its owner is public"]
        elif clash and main and seen.get("score", 0) < match.POSSIBLY:
            bucket, why = "other", clash
        else:
            bucket, why = "alone", ["Nothing on it links it to the others"]
        accounts.append(dict(key=p.key, site=p.site, name=p.name, username=p.username, url=p.url,
                             bucket=bucket, why=why, group=sorted(group)[0] if group else None))
    order = {b: i for i, b in enumerate(BUCKETS)}
    accounts.sort(key=lambda a: (order[a["bucket"]], a["group"] or "~", match._rank(a["key"])))
    them = [a["key"] for a in accounts if a["bucket"] == "fits"]
    if not them and not clues:  # with clues, a group that fits none of them isn't "them"
        them = list(assessment["main"])
    chosen = [by_key[k] for k in them if k in by_key]
    return dict(accounts=accounts, counts=Counter(a["bucket"] for a in accounts), them=them, clued=bool(clues),
                summary=summary(chosen, accounts), timeline=timeline(chosen))


# ----------------------------------------------------------- in a few words --

def _list(items: list[str], limit: int = 4) -> str:
    items = list(dict.fromkeys(items))
    more = len(items) - limit
    items = items[:limit] + ([f"{more} more"] if more > 0 else [])
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def summary(them: list[Profile], accounts: list[dict]) -> list[dict]:
    """Plain sentences, each naming the accounts it came from."""
    if not them:
        return []
    out = []

    def say(text: str, sources: list[Profile]) -> None:
        out.append(dict(text=text, source=_list([p.name for p in sources], 6)))

    names = Counter(p.display_name for p in them if p.display_name)
    if names:
        say("Goes by " + _list([n for n, _ in names.most_common()], 3) + ".", [p for p in them if p.display_name])
    for label, pick in (("Says they're in ", lambda p: [p.location] if p.location else []),
                        ("Works as ", lambda p: [p.schema_meta["job_title"]] if p.schema_meta.get("job_title") else []),
                        ("Part of ", lambda p: p.orgs),
                        ("Posts about ", lambda p: p.topics[:4]),
                        ("Links to ", lambda p: [target_of(x) for x in p.links]),
                        ("Gives the email address ", lambda p: p.emails)):
        having = [p for p in them if pick(p)]
        if having:
            say(label + _list([x for p in having for x in pick(p)]) + ".", having)
    active = [p for p in them if p.last_active]
    if active:
        latest = max(active, key=lambda p: p.last_active)
        say(f"Last posted {latest.last_active[:10]}, on {latest.name}.", [latest])
    return out


def timeline(them: list[Profile]) -> list[dict]:
    """When their accounts were made, and when each last posted."""
    out = []
    for p in them:
        if p.created_at:
            out.append(dict(at=p.created_at[:10], what=f"Joined {p.name}", source=p.sources.get("created_at", "")))
        if p.last_active:
            out.append(dict(at=p.last_active[:10], what=f"Last public post on {p.name}",
                            source=p.sources.get("last_active", "")))
    return sorted(out, key=lambda e: e["at"])


# -------------------------------------------------------- similar usernames --

def similar(username: str, names: list[str], limit: int = 8) -> list[str]:
    """Usernames the same person might use elsewhere: other separators, no
    trailing numbers, and the usual ways of writing their real name."""
    base = username.casefold()
    parts = [x for x in re.split(r"[._-]+", base) if x]
    out = []
    if len(parts) > 1:
        out += ["".join(parts), "_".join(parts), ".".join(parts), "-".join(parts)]
    stem = base.rstrip("0123456789").rstrip("._-")
    if len(stem) >= 4:
        out.append(stem)
    for name in names:
        words = re.findall(r"[a-z]+", fold(name))
        if len(words) >= 2:
            a, z = words[0], words[-1]
            out += [a + z, f"{a}.{z}", f"{a}_{z}", a[0] + z, a + z[0], z + a]
    out += ["real" + base, base + "_", "the" + base]
    return [x for x in dict.fromkeys(out) if x != base and 4 <= len(x) <= 30][:limit]
