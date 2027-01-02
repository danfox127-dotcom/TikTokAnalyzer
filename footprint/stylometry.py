"""Zero-dependency forensic stylometry for comparing two accounts' public writing.

You cannot fingerprint a 12-word bio, so this module refuses to score accounts
until both have at least :data:`MIN_WORDS` words of public writing (posts,
comments, commit messages, RSS entries). Above that floor, it combines three
independent, interpretable signals:

1. **Function-word profile** (~100 high-frequency English glue words such as
   *however*, *though*, *actually*, *just*) — unconscious habits that persist
   even when someone writes about different topics.
2. **Character 3-gram profile** (top 150 trigrams) — captures punctuation,
   contractions, and morphological habits.
3. **Mechanical & orthographic habits** — em-dash vs. double-hyphen, ellipsis,
   sentence length, exclamation/question/parenthetical rates, contraction rate,
   and US vs. UK spelling balance.

Stylometry is strictly a **supporting signal** (0–10 points, never a standalone
"Confirmed" match) and is intended to be tuned against an outside judge before
being wired into :mod:`footprint.match`.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

MIN_WORDS = 500
FULL_CONFIDENCE_WORDS = 1500
MAX_POINTS = 10

# ~100 high-frequency English function words (topic-agnostic stylometric core).
FUNCTION_WORDS: tuple[str, ...] = (
    "the", "of", "and", "to", "a", "in", "that", "is", "it", "for",
    "on", "with", "as", "was", "be", "at", "by", "this", "from", "or",
    "are", "but", "not", "an", "have", "they", "which", "one", "you", "all",
    "we", "can", "her", "has", "there", "been", "if", "more", "when", "will",
    "would", "who", "so", "no", "out", "up", "into", "about", "than", "its",
    "only", "just", "also", "very", "even", "much", "then", "now", "like", "how",
    "what", "where", "why", "because", "while", "though", "although", "however",
    "still", "yet", "already", "actually", "really", "pretty", "quite", "rather",
    "maybe", "perhaps", "probably", "always", "never", "often", "sometimes",
    "here", "both", "each", "either", "neither", "whether", "since", "until",
    "unless", "without", "within", "between", "through", "during", "before",
    "after", "above", "below",
)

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
_SENTENCE_SPLIT_RE = re.compile(r"[.!?]+(?:\s+|$)")
_CONTRACTION_RE = re.compile(r"\b[a-z]+(?:'(?:t|s|m|re|ve|ll|d))\b", re.I)


@dataclass(frozen=True)
class StyleProfile:
    """Compact stylometric fingerprint of one account's public writing."""

    word_count: int
    function_vec: dict[str, float]
    trigram_vec: dict[str, float]
    mechanics: dict[str, float]
    us_hits: int
    uk_hits: int

    @property
    def enough_text(self) -> bool:
        return self.word_count >= MIN_WORDS

    @property
    def spelling_dialect(self) -> str:
        """'us', 'uk', or 'mixed' when fewer than 3 dialect markers appear."""
        total = self.us_hits + self.uk_hits
        if total < 3:
            return "mixed"
        if self.us_hits / total >= 0.8:
            return "us"
        if self.uk_hits / total >= 0.8:
            return "uk"
        return "mixed"


@dataclass(frozen=True)
class StylometryResult:
    """Comparison between two :class:`StyleProfile` fingerprints."""

    enough_text: bool
    words_a: int
    words_b: int
    score: float = 0.0
    function_sim: float = 0.0
    trigram_sim: float = 0.0
    mechanics_sim: float = 0.0
    points: int = 0
    reasons: list[str] = field(default_factory=list)
    contradictions: list[str] = field(default_factory=list)


def _clean_text(texts: Iterable[str]) -> str:
    """Strip fenced code blocks and URLs so style reflects prose, not boilerplate."""
    parts = []
    for t in texts:
        if not t:
            continue
        cleaned = _CODE_BLOCK_RE.sub(" ", t)
        cleaned = _URL_RE.sub(" ", cleaned)
        parts.append(cleaned.strip())
    return "\n".join(p for p in parts if p)


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(val * b.get(k, 0.0) for k, val in a.items())
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def extract_profile(texts: Iterable[str]) -> StyleProfile:
    """Build a :class:`StyleProfile` from an iterable of public text samples."""
    raw = _clean_text(texts)
    lower = raw.lower()
    words = _WORD_RE.findall(lower)
    n_words = len(words)

    if n_words == 0:
        return StyleProfile(0, {}, {}, {}, 0, 0)

    counts = Counter(words)
    scale = 1000.0 / n_words
    function_vec = {w: counts[w] * scale for w in FUNCTION_WORDS if counts[w]}

    # Character 3-grams over whitespace-normalized lowercase text (top 150).
    compact = re.sub(r"\s+", " ", lower).strip()
    tri_counts = Counter(compact[i:i + 3] for i in range(max(0, len(compact) - 2)))
    top_tri = tri_counts.most_common(150)
    tri_total = sum(c for _, c in top_tri) or 1
    trigram_vec = {k: c / tri_total for k, c in top_tri}

    # Mechanical & orthographic features (per 1,000 words, bounded to [0, 1]).
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(raw) if len(_WORD_RE.findall(s.lower())) >= 2]
    avg_sent = (sum(len(_WORD_RE.findall(s.lower())) for s in sentences) / len(sentences)) if sentences else 15.0
    em_dash = (raw.count("—") + raw.count(" -- ")) * scale
    ellipsis = (raw.count("...") + raw.count("…")) * scale
    exclam = raw.count("!") * scale
    quest = raw.count("?") * scale
    parens = raw.count("(") * scale
    contractions = len(_CONTRACTION_RE.findall(lower)) * scale
    semicolons = raw.count(";") * scale

    mechanics = {
        "avg_sentence": min(1.0, avg_sent / 35.0),
        "em_dash": min(1.0, em_dash / 20.0),
        "ellipsis": min(1.0, ellipsis / 15.0),
        "exclam": min(1.0, exclam / 25.0),
        "quest": min(1.0, quest / 25.0),
        "parens": min(1.0, parens / 20.0),
        "contractions": min(1.0, contractions / 45.0),
        "semicolons": min(1.0, semicolons / 10.0),
    }

    us_hits = sum(counts[w] for w in _US_WORDS)
    uk_hits = sum(counts[w] for w in _UK_WORDS)

    return StyleProfile(
        word_count=n_words,
        function_vec=function_vec,
        trigram_vec=trigram_vec,
        mechanics=mechanics,
        us_hits=us_hits,
        uk_hits=uk_hits,
    )


def _mechanics_similarity(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    keys = tuple(a.keys())
    mean_abs_diff = sum(abs(a[k] - b.get(k, 0.0)) for k in keys) / len(keys)
    return max(0.0, min(1.0, 1.0 - mean_abs_diff * 2.5))


def compare(a: StyleProfile, b: StyleProfile) -> StylometryResult:
    """Compare two :class:`StyleProfile` fingerprints and return a transparent result."""
    if not (a.enough_text and b.enough_text):
        return StylometryResult(
            enough_text=False,
            words_a=a.word_count,
            words_b=b.word_count,
        )

    fn_sim = _cosine(a.function_vec, b.function_vec)
    tri_sim = _cosine(a.trigram_vec, b.trigram_vec)
    mech_sim = _mechanics_similarity(a.mechanics, b.mechanics)

    # Weighted blend: function words carry the most topic-independent signal.
    combined = 0.50 * fn_sim + 0.30 * tri_sim + 0.20 * mech_sim

    reasons: list[str] = []
    contradictions: list[str] = []

    dialect_a, dialect_b = a.spelling_dialect, b.spelling_dialect
    if {dialect_a, dialect_b} == {"us", "uk"}:
        contradictions.append("Different spelling conventions (US vs. UK English)")
        combined = max(0.0, combined - 0.12)

    # Confidence ramp from MIN_WORDS (0.6x) to FULL_CONFIDENCE_WORDS (1.0x).
    min_words = min(a.word_count, b.word_count)
    confidence = min(1.0, 0.6 + 0.4 * (min_words - MIN_WORDS) / max(1, FULL_CONFIDENCE_WORDS - MIN_WORDS))

    points = 0
    if combined >= 0.88 and not contradictions:
        points = min(MAX_POINTS, round(MAX_POINTS * confidence))
        reasons.append(
            f"Similar writing style across {a.word_count:,} and {b.word_count:,} public words "
            f"(function words {fn_sim:.0%}, punctuation/mechanics {mech_sim:.0%})"
        )
    elif combined >= 0.80 and not contradictions:
        points = min(MAX_POINTS, round(5 * confidence))
        reasons.append(
            f"Moderately similar writing style across {a.word_count:,} and {b.word_count:,} public words"
        )

    return StylometryResult(
        enough_text=True,
        words_a=a.word_count,
        words_b=b.word_count,
        score=round(combined, 4),
        function_sim=round(fn_sim, 4),
        trigram_sim=round(tri_sim, 4),
        mechanics_sim=round(mech_sim, 4),
        points=points,
        reasons=reasons,
        contradictions=contradictions,
    )
