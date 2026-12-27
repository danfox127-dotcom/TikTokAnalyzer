"""The contestants. Each is given a library and answers, for one save: which
topics, and why, in words.

A  Rules      themes.py as shipped
B  Creator    themes.py, with a steadier reading of a creator's other saves
C  Nearest    the topic whose confident saves this one's words sit closest to
D  Together   A leads; B and C fill what it left Undefined and may overrule its hunches

None of them ever sees a hand-made answer: ``World`` hides your own choices for
the test saves, and keeps those saves out of everything C learns from.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np

from favorites import themes as T
from favorites.blurb import clean_caption, headline

from .library import Library


@dataclass
class Answer:
    topics: list[str] = field(default_factory=list)
    why: dict[str, str] = field(default_factory=dict)      # topic -> the reason, in words
    hunch: bool = False
    by: str = "A"                                          # which method decided


class World:
    """A library with the test's answers hidden, and what every method needs from it."""

    def __init__(self, lib: Library, hidden: Iterable[int]):
        self.hidden = frozenset(hidden)
        self.lib = lib.without_your_choices(self.hidden)

    def evidence(self, i: int, regular: Iterable[str] = ()) -> dict:
        return T.evidence_for_row(self.lib.rows[i], self.lib.filed.get(i, ()),
                                  rules=self.lib.rules, regular=regular)

    @cached_property
    def alone(self) -> dict[int, list[str]]:
        """Every save's topics on its own words, before its creator is asked."""
        return {i: T.decide(self.evidence(i)) for i in self.lib.rows}

    @cached_property
    def sure(self) -> dict[int, str]:
        """The saves filed with certainty, and their main topic: what C learns
        from. Never one of the test saves."""
        out = {}
        for i, topics in self.alone.items():
            if topics and i not in self.hidden:
                if T.score(self.evidence(i)[topics[0]]) >= T.CERTAIN:
                    out[i] = topics[0]
        return out

    def others(self, i: int) -> list[int]:
        """The same creator's other saves."""
        c = self.lib.creator(i)
        return [j for j in self.lib.by_creator.get(c, ()) if j != i] if c else []


# --- A: the rules ------------------------------------------------------------

class Rules:
    """themes.py. ``lean`` is how it asks about the creator: "library" counts
    the save itself among its creator's (what re-filing the library does),
    "save" doesn't (what keeping one save does), "off" doesn't ask."""

    def __init__(self, world: World, lean: str = "library"):
        self.world, self.lean, self.name = world, lean, {"library": "A", "save": "A, as saved", "off": "A, no creator"}[lean]

    def regular(self, i: int) -> list[str]:
        if self.lean == "off":
            return []
        ids = self.world.others(i)
        if self.lean == "library" and self.world.lib.creator(i):
            ids = ids + [i]
        return T.lean(self.world.alone[j] for j in ids)

    def answer(self, i: int) -> Answer:
        ev = self.world.evidence(i, self.regular(i))
        kept = T.explain(ev, T.decide(ev))
        return Answer([k["theme"] for k in kept], {k["theme"]: "; ".join(k["reasons"]) for k in kept},
                      bool(kept) and all(k["hunch"] for k in kept))


# --- B: the creator ----------------------------------------------------------

class Creator:
    """themes.py, with its yes-or-no creator lean (three saves, 60%) replaced by
    a share: a topic's part of the creator's other saves, pulled towards the
    whole library's when there are few of them to go on."""

    name = "B"
    GRID = [dict(pull=p, floor=f, weight=w) for p in (0.5, 1.0, 2.0) for f in (0.3, 0.45, 0.6) for w in (2, 4)]

    def __init__(self, world: World, pull: float = 1.0, floor: float = 0.45, weight: float = 2):
        self.world, self.pull, self.floor, self.weight = world, pull, floor, weight
        themed = [t for t in world.alone.values() if t]
        self.base = {t: n / max(1, len(themed)) for t, n in Counter(x for ts in themed for x in ts).items()}

    def shares(self, i: int) -> dict[str, tuple[float, int, int]]:
        """topic -> (share after the pull, how many of the others are in it, how many others)."""
        lists = [t for t in (self.world.alone[j] for j in self.world.others(i)) if t]
        counts = Counter(x for t in lists for x in t)
        n = len(lists)
        return {t: ((k + self.pull * self.base.get(t, 0)) / (n + self.pull), k, n) for t, k in counts.items()}

    def answer(self, i: int) -> Answer:
        ev = self.world.evidence(i)
        who = "@" + self.world.lib.creator(i)
        said = {}
        for t, (share, k, n) in self.shares(i).items():
            if share >= self.floor and t not in self.world.lib.rules.creator_remove.get(who[1:], ()):
                ev.setdefault(t, []).append(("regular", who, self.weight * share))
                said[t] = f"{k} of {n} other saves by {who} {'is' if k == 1 else 'are'} in {t}"
        topics = T.decide(ev)
        why = {}
        for t in topics:
            words = [e for e in ev[t] if e[0] != "regular"]
            reasons = T.explain({t: words}, [t])[0]["reasons"] if words else []
            why[t] = "; ".join(reasons + ([said[t]] if t in said else []))
        hunch = bool(topics) and all(T.score(ev[t]) < 2 for t in topics)
        return Answer(topics, why, hunch, "B")


# --- C: the nearest topic ----------------------------------------------------

def words_of(row: dict, filed: Iterable[str] = ()) -> str:
    """What a save says about itself, as one text: the same things the rules read."""
    title, text = clean_caption(row.get("title")), clean_caption(row.get("description"))
    if text.startswith(title) or title.startswith(text):
        title, text = "", max(title, text, key=len)
    tags = []
    for tag in row["tags"] if isinstance(row["tags"], list) else json.loads(row["tags"] or "[]"):
        tags.append(" ".join(T._split(tag.lower()) or (tag,)))      # #dogsoftiktok -> dogs of tiktok
    labels = T._labels(row.get("labels")) or {}
    said = [title, text, row.get("note") or "", ", ".join(tags), ", ".join(filed),
            ", ".join(str(x) for x in labels.get("categories") or ()),
            ", ".join(str(x) for x in (labels.get("keywords") or ())[:12]),
            (row.get("transcript") or "")[:600]]
    return ". ".join(s.strip() for s in said if s and s.strip())


class WordCounts:
    """No model: words and the beginnings of words, the rare ones counting most."""

    name = "word counts"
    SIZE = 4096

    def __init__(self, texts: Iterable[str]):
        seen = Counter(b for t in texts for b in set(self._bits(t)))
        n = max(seen.values(), default=1)
        self.idf = np.ones(self.SIZE, np.float32) * np.log(1 + n)
        for b, k in seen.items():
            self.idf[b] = np.log(1 + n / k)

    def _bits(self, text: str) -> list[int]:
        words = re.findall(r"\w+", text.lower())
        grams = [w for w in words if len(w) > 2 and w not in T.STOPWORDS] + [w[:5] + "*" for w in words if len(w) > 5]
        return [int.from_bytes(hashlib.blake2b(g.encode(), digest_size=4).digest(), "big") % self.SIZE for g in grams]

    def __call__(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.SIZE), np.float32)
        for r, t in enumerate(texts):
            for b, k in Counter(self._bits(t)).items():
                out[r, b] = (1 + np.log(k)) * self.idf[b]
        return _unit(out)


class MiniLM:
    """all-MiniLM-L6-v2, run on this machine: a text becomes 384 numbers, near
    each other when two texts mean similar things. Mostly English."""

    name = "MiniLM"
    URL = "https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz"
    SHA256 = "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3"

    def __init__(self, folder, threads: int = 0):
        import onnxruntime as ort
        from tokenizers import Tokenizer, Truncation
        self.tok = Tokenizer.from_file(str(Path(folder) / "tokenizer.json")).compile()
        self.short = Truncation(max_length=256)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        self.model = ort.InferenceSession(str(Path(folder) / "model.onnx"), opts, providers=["CPUExecutionProvider"])

    def __call__(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), 384), np.float32)
        read = [e.ids for e in self.tok.encode_batch(list(texts), padding=None, truncation=self.short)]
        # Alike lengths together, so a short caption isn't padded out to a long one.
        order = sorted(range(len(texts)), key=lambda k: len(read[k]))
        for start in range(0, len(order), 32):
            batch = order[start:start + 32]
            wide = max(len(read[k]) for k in batch)
            ids = np.array([read[k] + [0] * (wide - len(read[k])) for k in batch], np.int64)
            mask = np.array([[1] * len(read[k]) + [0] * (wide - len(read[k])) for k in batch], np.int64)
            hidden = self.model.run(None, {"input_ids": ids, "attention_mask": mask,
                                           "token_type_ids": np.zeros_like(ids)})[0]
            out[batch] = (hidden * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
        return _unit(out)


def _unit(a: np.ndarray) -> np.ndarray:
    return a / np.maximum(np.linalg.norm(a, axis=-1, keepdims=True), 1e-9)


class Nearest:
    """The topic whose confident saves this one sits closest to, if it is close
    enough and clearly closer than to the next; otherwise Undefined."""

    #: Fewer words than this and there is nothing to place.
    MIN_WORDS = 3
    #: How many saves a topic's own name and word list count as, so that a topic
    #: with few saves still has a middle.
    SEED = 3

    def __init__(self, world: World, embed: Callable[[list[str]], np.ndarray], near: float = 0.35, clear: float = 0.05,
                 also: float = 0.03):
        self.world, self.embed = world, embed
        self.near, self.clear, self.also = near, clear, also
        self.name = f"C ({embed.name})"
        self.topics = list(T.THEMES)
        self.known = [i for i in world.sure if self._enough(self.text(i))]
        seeds = embed([f"{t}: {T.THEMES[t].replace('#', '')}" for t in self.topics])
        vecs = embed([self.text(i) for i in self.known]) if self.known else np.zeros((0, seeds.shape[1]), np.float32)
        # Every caption has something in common ("follow for more"); taking the
        # average out leaves what sets each apart.
        self.common = vecs.mean(0) if len(vecs) else np.zeros(seeds.shape[1], np.float32)
        self.vecs, seeds = _unit(vecs - self.common), _unit(seeds - self.common)
        self.of = np.array([self.topics.index(world.sure[i]) for i in self.known], int)
        self.middles = _unit(np.stack([
            self.vecs[self.of == k].sum(0) + self.SEED * seeds[k] for k in range(len(self.topics))]))

    def text(self, i: int) -> str:
        return words_of(self.world.lib.rows[i], self.world.lib.filed.get(i, ()))

    def _enough(self, text: str) -> bool:
        return len(re.findall(r"\w{2,}", text)) >= self.MIN_WORDS

    def place(self, i: int) -> Optional[np.ndarray]:
        text = self.text(i)
        return _unit(self.embed([text])[0] - self.common) if self._enough(text) else None

    def scores(self, i: int) -> list[tuple[str, float]]:
        v = self.place(i)
        if v is None:
            return []
        s = self.middles @ v
        return [(self.topics[k], float(s[k])) for k in np.argsort(-s)]

    def judge(self, ranked: list[tuple[str, float]]) -> list[str]:
        """The topics for a save's scores: the part the settings change."""
        if len(ranked) < 2 or ranked[0][1] < self.near:
            return []
        # Two close topics may both be right; a third just as close means neither is clear.
        if ranked[0][1] - ranked[2][1] < self.clear:
            return []
        return [ranked[0][0]] + [t for t, s in ranked[1:2] if s >= self.near and ranked[0][1] - s <= self.also]

    def because(self, i: int, topic: str, v: Optional[np.ndarray] = None) -> str:
        """The three saves already in the topic that are most like this one."""
        v = self.place(i) if v is None else v
        mine = np.flatnonzero(self.of == self.topics.index(topic))
        if v is None or not len(mine):
            return f"its words are closest to what {topic} is about"
        best = mine[np.argsort(-(self.vecs[mine] @ v))[:3]]
        names = "”, “".join(headline(self.world.lib.rows[self.known[k]])[:60] or "an untitled save" for k in best)
        return f"closest to saves already in {topic}: “{names}”"

    def words(self, i: int, topic: str, top: int = 3) -> list[str]:
        """The words that pull a save towards the topic: how far it moves away
        without each. For the save's own page, not for filing."""
        text = self.text(i)
        words = list(dict.fromkeys(w for w in re.findall(r"\w{3,}", text) if w.lower() not in T.STOPWORDS))[:40]
        if not words:
            return []
        v = _unit(self.embed([text] + [re.sub(rf"\b{re.escape(w)}\b", " ", text) for w in words]) - self.common)
        s = v @ self.middles[self.topics.index(topic)]
        order = np.argsort(s[1:])
        return [words[k] for k in order[:top] if s[1 + k] < s[0]]

    def answer(self, i: int) -> Answer:
        v = self.place(i)
        if v is None:
            return Answer(by="C")
        s = self.middles @ v
        topics = self.judge([(self.topics[k], float(s[k])) for k in np.argsort(-s)[:3]])
        return Answer(topics, {t: self.because(i, t, v) for t in topics}, by="C")


# --- D: together -------------------------------------------------------------

class Together:
    """The rules lead. Where they say nothing, the creator is asked, then the
    nearest topic; where they only have a hunch, a clear answer from either
    replaces it."""

    def __init__(self, rules, creator: Creator, nearest: Nearest, overrule: bool = True):
        self.rules, self.creator, self.nearest, self.overrule = rules, creator, nearest, overrule
        self.name = f"D ({nearest.embed.name})"

    def answer(self, i: int) -> Answer:
        a = self.rules.answer(i)
        if a.topics and not (a.hunch and self.overrule):
            return a
        b = self.creator.answer(i)
        if b.topics and not b.hunch:
            return b
        c = self.nearest.answer(i)
        if c.topics:
            return c
        return a if a.topics else b
