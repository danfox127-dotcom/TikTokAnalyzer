"""Do two accounts write alike? A lead to check by eye, never points.

This is Burrows' Delta, the usual way to ask who wrote something, kept to habits that have
nothing to do with the subject:

- **glue words**: how often somebody writes *the*, *though*, *just*, *I*;
- **punctuation**: commas, dashes, brackets, ellipses, sentences that start in lower case.

Everybody's English is mostly alike, so raw rates say little. What counts is how far each
rate is from normal **for that platform** (a commit message isn't a blog post), measured in
standard deviations. Two accounts that leave the normal in the same direction on the same
habits score high: 1 is the same habits, 0 is no relation, below 0 is opposite habits.

The normal is averages over a few dozen strangers' public writing, of glue words and punctuation
only. It was measured on real people, so it isn't in this public repo: ``python -m
scripts.footprint_eval.depth norms`` writes it to ``~/.footprint/style-norms.json``. Without that
file there are simply no leads. ``python -m tests.eval_footprint_depth`` judges the result.

**Not shown anywhere yet:** it missed its mark on the held-out half (January 2027).

**What a lead means.** Most people's two accounts don't reach :data:`LEAD_AT`, so no lead says
nothing either way. A lead isn't proof, and adds nothing in :mod:`footprint.match`. It needs
:data:`MIN_WORDS` words of English on both sides, and it is withheld when one side spells the
British way and the other the American.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from statistics import mean, pstdev
from pathlib import Path
from typing import Iterable, Optional

from . import manifest
from .profile import MASTODON

MIN_WORDS = 500
LEAD_AT = 0.39              # set on the half of the accounts kept for tuning
LEAD = "Strong style match — worth checking"
CLIP = 3.0                  # one odd habit can't decide it alone
PULL = 3                    # a platform with few examples leans on the overall normal

FUNCTION_WORDS: tuple[str, ...] = tuple("""
the of and to a in that is it for on with as was be at by this from or are but not an have they which one you all
we can her has there been if more when will would who so no out up into about than its only just also very even much
then now like how what where why because while though although however still yet already actually really pretty quite
rather maybe perhaps probably always never often sometimes here both each either neither whether since until unless
without within between through during before after above below
i me my he she him his them their your our us do does did were being some any most other such same own too over again
once few should could may might must am don't i'm it's that's can't i've you're doesn't isn't didn't
""".split())
_GLUE = frozenset(FUNCTION_WORDS)

#: Platforms that are written on alike, so a normal never describes just a couple of people.
GROUPS = {"news.ycombinator.com": "forum", "reddit.com": "forum", "github.com": "code", "gitlab.com": "code",
          "bsky.app": "social", "website": "article", "substack.com": "article", "medium.com": "article",
          "wordpress.com": "article", "blogspot.com": "article", "tumblr.com": "article", "dev.to": "article"}


def group(site: str) -> str:
    """``forum``, ``code``, ``article`` or ``social``; empty when it's none of them, and then
    everybody's normal is used. A blog or personal site goes by ``website``."""
    return "social" if site in MASTODON else GROUPS.get(site, "")


# Common US vs. UK spelling pairs (us, uk).
_US_UK_PAIRS: tuple[tuple[str, str], ...] = (
    ("color", "colour"), ("colors", "colours"), ("colored", "coloured"),
    ("favor", "favour"), ("favorite", "favourite"), ("favorites", "favourites"),
    ("honor", "honour"), ("humor", "humour"), ("labor", "labour"),
    ("neighbor", "neighbour"), ("neighbors", "neighbours"),
    ("behavior", "behaviour"), ("behaviors", "behaviours"),
    ("center", "centre"), ("centers", "centres"),
    ("meter", "metre"), ("theater", "theatre"),
    ("organize", "organise"), ("organized", "organised"), ("organizing", "organising"),
    ("realize", "realise"), ("realized", "realised"),
    ("analyze", "analyse"), ("analyzed", "analysed"),
    ("apologize", "apologise"), ("customize", "customise"),
    ("defense", "defence"), ("offense", "offence"), ("license", "licence"),
    ("catalog", "catalogue"), ("dialog", "dialogue"),
    ("gray", "grey"), ("canceled", "cancelled"), ("traveled", "travelled"),
    ("modeling", "modelling"), ("program", "programme"),
)
_US_WORDS = frozenset(us for us, _ in _US_UK_PAIRS)
_UK_WORDS = frozenset(uk for _, uk in _US_UK_PAIRS)

_URL_RE = re.compile(r"https?://\S+", re.I)
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.S)
_WORD_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
_QUOTES = str.maketrans("’‘“”", "''\"\"")

_MARKS = tuple(".,;:!?()\"'-—–…/&*")
_HABITS = {"...": re.compile(r"\.\.\."), " -- ": re.compile(r" -- "), " - ": re.compile(r" - "),
           "lower-case start": re.compile(r"[.!?] [a-z]"), "small i": re.compile(r"\bi\b")}


@dataclass(frozen=True)
class StyleProfile:
    """One account's habits: how often each turns up, as the square root of its rate per word."""

    word_count: int
    words: dict[str, float] = field(default_factory=dict, repr=False)
    marks: dict[str, float] = field(default_factory=dict, repr=False)
    us_hits: int = 0
    uk_hits: int = 0
    group: str = ""

    @property
    def enough_text(self) -> bool:
        return self.word_count >= MIN_WORDS

    @property
    def spelling_dialect(self) -> str:
        """'us', 'uk', or 'mixed' when fewer than 3 dialect markers appear."""
        total = self.us_hits + self.uk_hits
        if total < 3:
            return "mixed"
        return "us" if self.us_hits / total >= 0.8 else "uk" if self.uk_hits / total >= 0.8 else "mixed"


@dataclass(frozen=True)
class Norms:
    """What is usual: each habit's average for each group ("" is everybody) and its spread."""

    means: dict[str, dict[str, float]]
    spread: dict[str, float]


@dataclass(frozen=True)
class StylometryResult:
    enough_text: bool
    words_a: int
    words_b: int
    score: float = 0.0            # -1 to 1
    words_sim: float = 0.0
    marks_sim: float = 0.0
    lead: bool = False
    reasons: list[str] = field(default_factory=list)
    contradictions: list[str] = field(default_factory=list)


def _clean_text(texts: Iterable[str]) -> str:
    """Without code blocks and addresses, which aren't prose."""
    return "\n".join(p for t in texts if t and (p := _URL_RE.sub(" ", _CODE_BLOCK_RE.sub(" ", t)).strip()))


def extract_profile(texts: Iterable[str], site: str = "") -> StyleProfile:
    """The habits in some writing. ``site`` is where it was written."""
    raw = " ".join(_clean_text(texts).translate(_QUOTES).split())
    found = _WORD_RE.findall(raw.lower())
    n = len(found)
    if not n:
        return StyleProfile(0, group=group(site))
    counts, chars = Counter(found), Counter(raw)
    marks = {m: chars[m] for m in _MARKS} | {name: len(p.findall(raw)) for name, p in _HABITS.items()}
    return StyleProfile(
        n, {w: math.sqrt(counts[w] / n) for w in FUNCTION_WORDS if counts[w]},
        {m: math.sqrt(c / n) for m, c in marks.items() if c},
        sum(counts[w] for w in _US_WORDS), sum(counts[w] for w in _UK_WORDS), group(site))


def learn(profiles: Iterable[StyleProfile]) -> Norms:
    """What is normal among these accounts."""
    profiles = list(profiles)
    rows = [(p.group, p.words | p.marks) for p in profiles]
    means: dict[str, dict[str, float]] = {g: {} for g in {""} | {g for g, _ in rows}}
    spread = {}
    for habit in (*FUNCTION_WORDS, *_MARKS, *_HABITS):
        values = [(g, r.get(habit, 0.0)) for g, r in rows]
        if sum(v > 0 for _, v in values) < max(5, len(rows) // 5):
            continue    # too rare to know what is normal
        everybody = mean(v for _, v in values)
        for g in means:
            own = [v for h, v in values if h == g] if g else []
            means[g][habit] = (sum(own) + PULL * everybody) / (len(own) + PULL)
        spread[habit] = pstdev(v - means[g][habit] for g, v in values)
    for kind in (FUNCTION_WORDS, (*_MARKS, *_HABITS)):
        kept = [h for h in kind if h in spread]
        floor = 0.25 * mean(spread[h] for h in kept) if kept else 0.0
        spread |= {h: spread[h] + floor for h in kept}
    return Norms(means, {h: s for h, s in spread.items() if s > 0})


def norms_file() -> Path:
    return manifest.home() / "style-norms.json"


def saved_norms() -> Optional[Norms]:
    try:
        data = json.loads(norms_file().read_text(encoding="utf-8"))
        return Norms(data["means"], data["spread"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _unusual(habits: dict[str, float], kind: Iterable[str], where: str, norms: Norms) -> dict[str, float]:
    """How far each habit is from normal there, in standard deviations."""
    usual = norms.means.get(where) or norms.means[""]
    return {h: max(-CLIP, min(CLIP, (habits.get(h, 0.0) - usual[h]) / norms.spread[h]))
            for h in kind if h in norms.spread}


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    size = math.sqrt(sum(v * v for v in a.values())) * math.sqrt(sum(v * v for v in b.values()))
    return sum(v * b.get(k, 0.0) for k, v in a.items()) / size if size else 0.0


def _said(a: dict[str, float], b: dict[str, float]) -> str:
    """The habits that did most to make the two alike, in words."""
    best = sorted((h for h in a if a[h] * b[h] > 0 and min(abs(a[h]), abs(b[h])) >= 0.5), key=lambda h: -a[h] * b[h])[:4]
    return ", ".join(f"“{h.strip()}” {'more' if a[h] > 0 else 'less'} than usual" for h in best)


def compare(a: StyleProfile, b: StyleProfile, norms: Optional[Norms] = None) -> StylometryResult:
    """How alike two accounts write, and whether that is worth somebody's time to check."""
    if not (a.enough_text and b.enough_text):
        return StylometryResult(False, a.word_count, b.word_count)
    norms = norms or saved_norms()
    if norms is None:
        return StylometryResult(True, a.word_count, b.word_count)
    one, two = (_unusual(p.words, FUNCTION_WORDS, p.group, norms) for p in (a, b))
    dots, dashes = (_unusual(p.marks, (*_MARKS, *_HABITS), p.group, norms) for p in (a, b))
    words, marks = _cosine(one, two), _cosine(dots, dashes)
    score = (words + marks) / 2
    against = []
    if {a.spelling_dialect, b.spelling_dialect} == {"us", "uk"}:
        against.append("Different spelling (American and British)")
    lead = score >= LEAD_AT and not against
    reasons = []
    if lead:
        both = _said(one | dots, two | dashes)
        reasons.append(f"{LEAD}: {a.word_count:,} and {b.word_count:,} public words with the same habits"
                       + (f", such as {both}" if both else ""))
    return StylometryResult(True, a.word_count, b.word_count, round(score, 4), round(words, 4), round(marks, 4),
                            lead, reasons, against)
