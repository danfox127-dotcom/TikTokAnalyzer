"""The outside judge for writing style and shared outbound links.

    python -m tests.eval_footprint_depth            # the half for tuning
    python -m tests.eval_footprint_depth --final    # the held-out half: what the gate goes by

Neither signal may add points in ``footprint/match.py`` until it passes here:

- **precision** of 0.90 or more: of the pairs it gives points to, how many are one person;
- **no false joins**: added to today's score, it never takes two strangers to *very likely*;
- **a lift**: it takes some real pairs to *very likely* that today's score leaves below. That
  is measured on accounts with their links, proofs and bios taken away, because those are the
  accounts the signal is for.

The writing is real, so it isn't here. ``scripts/footprint_eval/depth.py`` collects it into
``~/.footprint/eval/depth.json`` on this computer; this file only reads that, offline.

How the test is kept fair:

- Who is one person comes from links they published, both ways, not from the score.
- Links to people's own sites and accounts are taken out before this file sees them. They are
  the answer key.
- Lines that appear in both accounts are ignored, or this would measure cross-posting.
- Every real pair meets two hard strangers: on the same two platforms, and the closest in
  topic there is. ``all strangers`` counts every possible wrong pair as well.
- Half the people are held out, chosen by a hash.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from footprint import manifest, match, stylometry, tiers
from tests.eval_footprint_benchmark import metrics

GATE = 0.90
MIN_PAIRS = 20              # firings or real pairs; fewer say too little either way
STRANGERS = 2               # for each real pair
WEBSITE = "website"         # a blog. Not an account match.py scores, so it has no base score


@dataclass
class Account:
    person: str
    site: str
    texts: list[str] = field(repr=False)
    links: list[str] = field(repr=False)
    held_out: bool = False
    id: str = ""


@dataclass
class Case:
    same: bool
    a: Account
    b: Account
    base: Optional[tuple[int, int]] = None     # today's score: everything; without links, proofs and bios


def saved() -> Path:
    return manifest.home() / "eval" / "depth.json"


def load(data: dict) -> tuple[list[Account], dict[frozenset, tuple[int, int]]]:
    accounts = [Account(**a) for a in data["accounts"]]
    return accounts, {frozenset(k.split("|")): tuple(v) for k, v in data["base"].items()}


# -------------------------------------------------------------- the candidates --

def without_copies(a: list[str], b: list[str]) -> tuple[list[str], list[str]]:
    """Both sides' writing without the lines that are in both."""
    def lines(texts):
        return {line.casefold() for t in texts for line in t.splitlines() if len(line) >= 25}

    both = lines(a) & lines(b)

    def clean(texts):
        return ["\n".join(line for line in t.splitlines() if line.casefold() not in both) for t in texts]

    return clean(a), clean(b)


def style(a: Account, b: Account) -> stylometry.StylometryResult:
    one, two = without_copies(a.texts, b.texts)
    return stylometry.compare(stylometry.extract_profile(one), stylometry.extract_profile(two))


#: Sites that everybody links to. Two people citing one of these have nothing in common.
EVERYBODY = set(tiers.BIG) | match.LINK_PAGES | set("""
wikipedia.org wikimedia.org archive.org archive.is archive.ph google.com goo.gl bing.com duckduckgo.com apple.com
microsoft.com amazon.com aws.amazon.com cloudflare.com mozilla.org w3.org ietf.org rfc-editor.org whatwg.org arxiv.org
doi.org nature.com science.org acm.org ieee.org nih.gov nytimes.com washingtonpost.com wsj.com theguardian.com bbc.com
bbc.co.uk cnn.com reuters.com bloomberg.com apnews.com npr.org economist.com ft.com theatlantic.com newyorker.com
wired.com theverge.com arstechnica.com techcrunch.com theregister.com 404media.co politico.com axios.com cnbc.com
forbes.com businessinsider.com vox.com stackoverflow.com stackexchange.com serverfault.com superuser.com npmjs.com
pypi.org crates.io docker.com kernel.org python.org rust-lang.org golang.org go.dev nodejs.org typescriptlang.org
debian.org ubuntu.com fedoraproject.org postgresql.org sqlite.org huggingface.co openai.com anthropic.com claude.ai
chatgpt.com deepmind.google nvidia.com intel.com amd.com youtu.be t.co bit.ly tinyurl.com imgur.com githubusercontent.com
github.io gist.github.com gitlab.com bitbucket.org sourceforge.net codeberg.org sr.ht lobste.rs lwn.net slashdot.org
example.com example.org localhost shields.io readthedocs.io vercel.app netlify.app pages.dev workers.dev herokuapp.com
""".split())


def place(url: str) -> Optional[str]:
    """What a link says somebody cares about: a small site, or one project or page on a big
    one. None for a front page, or anything else that everybody links to."""
    key = match.link_key(url)
    host, _, path = key.partition("/")
    parts = [p for p in path.split("/") if p]
    if host in ("github.com", "gitlab.com", "codeberg.org"):
        return "/".join([host, *parts[:2]]) if len(parts) >= 2 else None
    parents = {host.split(".", i)[-1] for i in range(host.count("."))}
    return None if parents & EVERYBODY or "." not in host else host


def places(a: Account, b: Account) -> list[str]:
    return sorted(({place(u) for u in a.links} & {place(u) for u in b.links}) - {None})


def link_points(a: Account, b: Account) -> int:
    """A candidate, for Phase 3: two places in common earn 5, three or more 10."""
    shared = len(places(a, b))
    return 10 if shared >= 3 else 5 if shared == 2 else 0


SIGNALS: dict[str, Callable[[Account, Account], int]] = {
    "writing style": lambda a, b: style(a, b).points,
    "shared links": link_points,
}


# ------------------------------------------------------------------- the pairs --

def _topics(accounts: list[Account]) -> dict[str, dict[str, float]]:
    """Each account's subject words, weighted so common ones count for little."""
    glue = set(stylometry.FUNCTION_WORDS) | match.STOPWORDS
    counts = {a.id: Counter(w for t in a.texts for w in re.findall(r"[a-z]{4,}", t.lower()) if w not in glue)
              for a in accounts}
    seen = Counter(w for c in counts.values() for w in c)
    return {k: {w: (1 + math.log(n)) * math.log(len(accounts) / seen[w]) for w, n in c.items()}
            for k, c in counts.items()}


def enough(a: Account) -> bool:
    return stylometry.extract_profile(a.texts).enough_text


def pairs(accounts: list[Account], base: dict) -> tuple[list[Case], list[Case]]:
    """Real pairs with their hard strangers; and every pair of strangers there is."""
    accounts = [a for a in accounts if enough(a)]
    topics = _topics(accounts)

    def case(same: bool, a: Account, b: Account) -> Case:
        return Case(same, a, b, base.get(frozenset((a.id, b.id))))

    chosen: dict[frozenset, Case] = {}
    real = [(a, b) for i, a in enumerate(accounts) for b in accounts[i + 1:] if a.person == b.person]
    for a, b in real:
        chosen[frozenset((a.id, b.id))] = case(True, a, b)
    for a, b in real:
        # One stranger for each side in turn, standing in for the other.
        for i in range(STRANGERS):
            me, other = ((a, b), (b, a))[i % 2]
            rest = [c for c in accounts if c.site == other.site and c.person != me.person
                    and frozenset((me.id, c.id)) not in chosen]
            if rest:
                near = max(rest, key=lambda c: (stylometry._cosine(topics[me.id], topics[c.id]), c.id))
                chosen[frozenset((me.id, near.id))] = case(False, me, near)
    every = [case(False, a, b) for i, a in enumerate(accounts) for b in accounts[i + 1:] if a.person != b.person
             and a.site != b.site]
    return list(chosen.values()), every


# ----------------------------------------------------------------- the verdict --

def with_points(score: int, points: int) -> int:
    return max(0, min(match.CONFIRMED - 1, score + points)) if score < match.CONFIRMED else score


def judge(cases: list[Case], every: list[Case], signal: Callable[[Account, Account], int]) -> dict:
    """What one signal (or several added up) is worth, and whether it may be used."""
    points = {id(c): signal(c.a, c.b) for c in cases}
    every_points = {id(c): signal(c.a, c.b) for c in every}
    fired = metrics((c.same, points[id(c)] > 0) for c in cases)
    joins = sum(with_points(before, points.get(id(c)) or every_points.get(id(c), 0)) >= match.VERY_LIKELY > before
                for c in every + [c for c in cases if not c.same] if c.base for before in c.base)
    scored = [c for c in cases if c.same and c.base]

    def reached(at: int, extra: bool) -> int:
        return sum(with_points(c.base[1], points[id(c)] if extra else 0) >= at for c in scored)

    lift = {name: (reached(at, False), reached(at, True))
            for name, at in (("very_likely", match.VERY_LIKELY), ("possibly", match.POSSIBLY))}
    out = dict(fired=fired, false_joins=joins, strangers_given_points=sum(p > 0 for p in every_points.values()),
               all_strangers=len(every), lift=lift, scored=len(scored))
    real = sum(c.same for c in cases)
    given = fired["right"] + fired["wrongly_joined"]
    why = []
    if real < MIN_PAIRS or given < MIN_PAIRS:
        why.append(f"too little to go on ({real} real pairs, {given} given points; each needs {MIN_PAIRS})")
    if fired["precision"] < GATE:
        why.append(f"precision {fired['precision']:.2f} is under {GATE:.2f}")
    if joins:
        why.append(f"{joins} false joins")
    if lift["very_likely"][1] <= lift["very_likely"][0]:
        why.append("no real pair was brought to very likely")
    return out | dict(passed=not why, why=why)


def ranking(cases: Iterable[Case], value: Callable[[Case], float]) -> float:
    """How often a real pair outranks a stranger: 0.5 is a coin toss, 1 is perfect."""
    cases = list(cases)
    yes, no = ([value(c) for c in cases if c.same is same] for same in (True, False))
    won = sum((y > n) + (y == n) / 2 for y in yes for n in no)
    return round(won / (len(yes) * len(no)), 3) if yes and no else 0.0


def run(data: dict, final: bool) -> dict:
    accounts, base = load(data)
    cases, every = pairs([a for a in accounts if a.held_out == final], base)
    signals = SIGNALS | {"both together": lambda a, b: sum(s(a, b) for s in SIGNALS.values())}
    kinds = Counter(" + ".join(sorted((c.a.site, c.b.site))) for c in cases if c.same)
    return dict(people=len({c.a.person for c in cases if c.same}), real=sum(c.same for c in cases),
                strangers=sum(not c.same for c in cases), kinds=dict(kinds),
                ranking={"writing style": ranking(cases, lambda c: style(c.a, c.b).score),
                         "shared links": ranking(cases, lambda c: len(places(c.a, c.b)))},
                signals={name: judge(cases, every, s) for name, s in signals.items()})


def main() -> None:
    ap = argparse.ArgumentParser(description="Judge writing style and shared links on real accounts.")
    ap.add_argument("--final", action="store_true", help="the held-out half. Don't tune on it")
    args = ap.parse_args()
    if not saved().exists():
        sys.exit("Nothing collected yet. Run:  python -m scripts.footprint_eval.depth collect")
    result = run(json.loads(saved().read_text(encoding="utf-8")), args.final)
    print("held-out half" if args.final else "tuning half", {k: result[k] for k in ("people", "real", "strangers", "kinds")})
    for name, r in result["signals"].items():
        print(f"\n{name}: {'PASS' if r['passed'] else 'NOT MET: ' + '; '.join(r['why'])}")
        if name in result["ranking"]:
            print(f"  ranks a real pair above a hard stranger {result['ranking'][name]:.0%} of the time (chance: 50%)")
        print("  given points:", r["fired"])
        print(f"  all strangers given points: {r['strangers_given_points']} of {r['all_strangers']}")
        print(f"  false joins: {r['false_joins']}; real pairs without links or bios, before and after, "
              f"of {r['scored']}: {r['lift']}")
    if args.final:
        log = saved().with_name("depth_final_runs.txt")
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(result) + "\n")
        print(f"\nThe held-out half has now been scored {len(log.read_text().splitlines())} time(s).")


if __name__ == "__main__":
    main()
