"""Score the methods against the golden set, once.

    python -m scripts.topics_eval.score look  LIBRARY                       # needs no answers
    python -m scripts.topics_eval.score early LIBRARY OUT_DIR MODEL         # after the draw
    python -m scripts.topics_eval.score tune  LIBRARY EVAL.json MODEL OUT_DIR
    python -m scripts.topics_eval.score final LIBRARY EVAL.json MODEL OUT_DIR

``look`` measures what can be measured without knowing the right answers.
``early`` tries the methods on saves you had already filed by hand and that
weren't drawn. It decides nothing: you filed those because the rules hadn't.
``tune`` picks each method's settings on the tuning saves and writes them down.
``final`` scores the held-out saves with those settings, and refuses to do it
twice: a test you can retake until you pass is not a test.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from favorites import themes as T
from favorites.blurb import clean_caption

from . import library as L
from . import methods as M
from .sample import groups_of, read_locked

DRAWS = 10_000
MUST_LEAD_IN = 0.90
MAX_MS = 50.0
#: The rules were last tuned on this library on this day (#86).
TUNED_UNTIL = "2026-11-19"


# --- scoring -----------------------------------------------------------------

def tallies(items: list[dict], given: list[list[str]]) -> np.ndarray:
    """One row a save: weight, topics given, of them right, has a topic,
    its main topic was found, left Undefined, left Undefined wrongly."""
    out = []
    for item, topics in zip(items, given):
        fair = {item["main"], *item["also"]} - {None}
        w = item["weight"]
        out.append([w, w * len(topics), w * len(fair & set(topics)), w * bool(item["main"]),
                    w * (item["main"] in topics), w * (not topics), w * (not topics and bool(item["main"]))])
    return np.array(out, float).reshape(-1, 7)


def rates(sums: np.ndarray) -> dict[str, np.ndarray]:
    """The scores, from summed tallies (one set, or one per re-draw)."""
    w, given, right, topical, found, blank, missed = np.moveaxis(np.asarray(sums, float), -1, 0)
    div = lambda a, b: np.divide(a, b, out=np.zeros_like(a, float), where=np.asarray(b) > 0)
    p, r = div(right, given), div(found, topical)
    return {"precision": p, "recall": r, "f1": div(2 * p * r, p + r),
            "undefined": div(blank, w), "missed": div(missed, w)}


def score(items, given) -> dict[str, float]:
    return {k: float(v) for k, v in rates(tallies(items, given).sum(0)).items()}


def redraw(items, creators: list[str], a, b, draws: int = DRAWS, seed: int = 7) -> dict:
    """How sure the difference between two methods is: draw the creators again,
    with repeats, many times, and see how often ``b`` still leads."""
    clans = {c: k for k, c in enumerate(dict.fromkeys(creators))}
    where = np.array([clans[c] for c in creators])
    def per_clan(t):
        out = np.zeros((len(clans), t.shape[1]))
        np.add.at(out, where, t)
        return out
    counts = np.random.default_rng(seed).multinomial(len(clans), np.full(len(clans), 1 / len(clans)), draws)
    ra, rb = (rates(counts @ per_clan(tallies(items, g))) for g in (a, b))
    return {k: {"leads_in": float(((rb[k] > ra[k]) if k in ("precision", "recall", "f1") else (rb[k] < ra[k])).mean()),
                "difference_95": [float(x) for x in np.percentile(rb[k] - ra[k], [2.5, 97.5])],
                "own_95": [float(x) for x in np.percentile(rb[k], [2.5, 97.5])]} for k in ra}


def gate(base: dict, new: dict, sure: dict, p95_ms: float, all_explained: bool) -> dict[str, bool]:
    return {"precision is higher": new["precision"] > base["precision"],
            "recall is higher": new["recall"] > base["recall"],
            "missed Undefined is lower": new["missed"] < base["missed"],
            "total Undefined is lower": new["undefined"] < base["undefined"],
            f"F1 leads in {MUST_LEAD_IN:.0%} of re-draws": sure["f1"]["leads_in"] >= MUST_LEAD_IN,
            f"95% of saves take under {MAX_MS:.0f} ms": p95_ms < MAX_MS,
            "every topic has a reason": all_explained}


# --- what needs no answers ---------------------------------------------------

_ENGLISH = frozenset("the and you this that with for are was have not but they what when how your from just is it to of in my on we so "
                     "be at do if all can i a".split())
#: The small words of Spanish, Portuguese, French, German, Italian and Dutch.
_ELSEWHERE = frozenset("el la los las que de y una con para por es su lo como pero esta este del se mi os em um uma com não seu mais mas "
                       "le les des et un une avec pour est pas cette ce du je vous sur dans der die das und ist nicht mit für ein eine auf "
                       "von zu il gli che di più questo questa het een van ik dat niet voor en".split())


def looks_english(text: str) -> bool | None:
    """A rough guess from the small words, or None where there is too little to
    tell. Hashtags, names and titles have none, in any language."""
    words = re.findall(r"[^\W\d_]+", re.sub(r"[#@]\S+", " ", clean_caption(text)).lower())
    if len(words) < 4:
        return None
    if sum(ord(w[0]) > 0x24F for w in words) > len(words) / 3:       # past the Latin letters
        return False
    here, there = sum(w in _ENGLISH for w in words), sum(w in _ELSEWHERE for w in words)
    if there >= 2 and there > here:
        return False
    return True if here else None


def look(lib: L.Library) -> dict:
    """The rules by themselves, with everything you filed by hand hidden: what
    the app shows is their work and yours together."""
    group, judged = groups_of(lib), lib.judged()
    world = M.World(lib.without_your_choices(lib.rows), ())
    blank = [i for i in judged if group[i] == "undefined"]
    yours = [i for i in judged if i in lib.rules.item_add or i in lib.rules.item_remove]
    size = {i: len(re.findall(r"\w{2,}", M.words_of(lib.rows[i], lib.filed.get(i, ())))) for i in judged}
    kinds = Counter("nothing written at all" if not size[i] else
                    "too few words to place" if size[i] < M.Nearest.MIN_WORDS else
                    "mentions several subjects, none clearly" if world.evidence(i) else
                    "has words, none in the word list" for i in blank)
    known = {i: sum(bool(world.alone[j]) for j in world.others(i)) for i in blank}
    # A creator's other saves, asked about a save whose topic is certain.
    ask = [(i, [world.alone[j] for j in world.others(i) if world.alone[j]]) for i in judged if i in world.sure]
    asked = [(world.sure[i], Counter(t for ts in o for t in ts).most_common(1)[0][0], len(o)) for i, o in ask if o]
    by_n = defaultdict(list)
    for real, guess, n in asked:
        by_n[min(n, 5)].append(real == guess)
    month = lambda i: (lib.rows[i].get("saved_at") or "")[:7]
    months, platforms = defaultdict(list), defaultdict(list)
    for i in judged:
        months[month(i)].append(group[i] == "undefined")
        platforms[lib.rows[i]["platform"]].append(i)
    rules = M.Rules(world)
    tongues = [e for e in (looks_english(f"{lib.rows[i]['title'] or ''} {lib.rows[i]['description'] or ''}") for i in judged)
               if e is not None]
    share = lambda xs: round(float(np.mean(xs)), 4) if len(xs) else None
    return {
        "saves": len(judged), "left_out": dict(Counter(r.get("resolve_status", "ok") if r["platform"] in L.PLATFORMS
                                                       else "another platform" for i, r in lib.rows.items() if i not in group)),
        "no_details": dict(sorted(Counter(month(i) for i, r in lib.rows.items() if r.get("resolve_status") == "pending").items())),
        "rules": {"copy": lib.meta.get("themes_version"), "code": T.VERSION, **faithful(lib)},
        "groups": Counter(group.values()),
        "undefined": {"in_the_app": sum(not lib.stored(i) for i in judged) / max(1, len(judged)),
                      "rules_alone": len(blank) / max(1, len(judged))},
        "filed_by_hand": {"saves": len(yours), "the_rules_left_blank": sum(group[i] == "undefined" for i in yours)},
        "hunches": sum(a.hunch and bool(a.topics) for a in map(rules.answer, judged)),
        "by_platform": {p: {"saves": len(ids), "undefined": share([group[i] == "undefined" for i in ids]),
                            "with_platform_labels": share([bool(lib.rows[i].get("labels")) for i in ids])}
                        for p, ids in sorted(platforms.items())},
        "why_undefined": dict(kinds.most_common()),
        # The most the creator and the words could fill, if they were never wrong.
        "within_reach": {"blank": len(blank), "of_the_creator": sum(n > 0 for n in known.values()),
                         "of_the_words": sum(size[i] >= M.Nearest.MIN_WORDS for i in blank)},
        "creator_predicts_main_topic": {f"{n}+" if n == 5 else str(n): [share(v), len(v)] for n, v in sorted(by_n.items())},
        "undefined_by_month": {m: [share(v), len(v)] for m, v in sorted(months.items()) if len(v) >= 10},
        "captions_not_english": 1 - sum(tongues) / max(1, len(tongues)),
    }


def early(lib: L.Library, plan: dict, embedders: list) -> dict:
    """How often each method, untuned, gives a topic you gave: on the saves you
    filed by hand, less any drawn for the test. Totals only, and all of your
    choices hidden from every method."""
    drawn = {lib.by_url[e["url"]] for e in plan["picked"] + plan["spares"]}
    group = groups_of(lib)
    yours = {i: set(lib.rules.item_add[i]) for i in group if lib.rules.item_add.get(i) and i not in drawn}
    world = M.World(lib.without_your_choices(lib.rows), {*yours, *drawn})
    rules, creator = M.Rules(world), M.Creator(world)
    nearest = [M.Nearest(world, e) for e in embedders]
    methods = [rules, creator, *nearest, *(M.Together(rules, creator, n) for n in nearest)]
    parts = {"the_rules_left_blank": [i for i in yours if group[i] == "undefined"],
             "the_rules_filed": [i for i in yours if group[i] != "undefined"]}
    out: dict = {"saves": {k: len(ids) for k, ids in parts.items()}}
    share = lambda xs: round(float(np.mean(xs)), 3) if xs else None
    for part, ids in parts.items():
        out[part] = {}
        for m in methods:
            got = {i: set(m.answer(i).topics) for i in ids}
            out[part][m.name] = {"gave_a_topic": share([bool(got[i]) for i in ids]),
                                 "gave_one_of_yours": share([bool(got[i] & yours[i]) for i in ids])}
            if isinstance(m, M.Nearest):            # with no "not close enough" to hold it back
                best = {i: m.scores(i)[:1] for i in ids}
                out[part][m.name]["best_guess_is_one_of_yours"] = share([bool(b) and b[0][0] in yours[i] for i, b in best.items()])
    return out


def faithful(lib: L.Library) -> dict:
    """Does method A file the library as the app did? Either of the app's two
    ways of asking about a creator counts (they can differ: see README)."""
    world, judged = M.World(lib, ()), lib.judged()
    ways = [M.Rules(world, lean) for lean in ("library", "save")]
    got = {i: [set(w.answer(i).topics) for w in ways] for i in judged}
    return {"matches_app": sum(set(lib.stored(i)) in got[i] for i in judged) / max(1, len(judged)),
            "two_ways_differ_on": sum(a != b for a, b in got.values())}


# --- the contest -------------------------------------------------------------

class Contest:
    def __init__(self, lib: L.Library, golden: dict, embedders: list):
        self.golden, self.items = golden, golden["items"]
        gone = [x["url"] for x in self.items if x["url"] not in lib.by_url]
        if gone:
            raise SystemExit(f"{len(gone)} of the judged saves aren't in this library copy.")
        for x in self.items:                       # as they were when they were judged
            lib.rows[lib.by_url[x["url"]]].update(x["save"])
        self.lib = lib
        self.id = {x["url"]: lib.by_url[x["url"]] for x in self.items}
        self.world = M.World(lib, self.id.values())
        self.embedders = embedders

    def part(self, split: str) -> list[dict]:
        return [x for x in self.items if x["split"] == split]

    def run(self, method, items) -> list[M.Answer]:
        return [method.answer(self.id[x["url"]]) for x in items]

    def tune(self) -> dict:
        """The settings that do best on the tuning saves: beating A on precision
        and recall both, where any do, and by F1 among those."""
        items = self.part("tune")
        base = score(items, [a.topics for a in self.run(M.Rules(self.world), items)])
        def rank(s):
            return (s["precision"] >= base["precision"] and s["recall"] >= base["recall"], s["f1"], s["precision"])
        chosen: dict = {"A": {"tune": base}}
        tried = []
        for grid in M.Creator.GRID:
            s = score(items, [a.topics for a in self.run(M.Creator(self.world, **grid), items)])
            tried.append((rank(s), grid, s))
        _, grid, s = max(tried, key=lambda x: x[0])
        chosen["B"] = {"settings": grid, "tune": s}
        creator, rules = M.Creator(self.world, **grid), M.Rules(self.world)
        a, b = self.run(rules, items), self.run(creator, items)
        for embed in self.embedders:
            near = M.Nearest(self.world, embed)
            ranked = [near.scores(self.id[x["url"]]) for x in items]
            top = [r[0][1] for r in ranked if r] or [0.0]
            grid_c = [dict(near=float(n), clear=c, also=o) for n, c, o in itertools.product(
                np.unique(np.round(np.percentile(top, [0, 10, 20, 30, 40, 50, 60, 70, 80, 90]), 3)),
                (0.0, 0.03, 0.06, 0.1), (0.0, 0.03))]
            alone, together = [], []
            for g in grid_c:
                near.near, near.clear, near.also = g["near"], g["clear"], g["also"]
                c = [near.judge(r) for r in ranked]
                s = score(items, c)
                alone.append((rank(s), g, s))
                for overrule in (False, True):
                    d = [_together(x, y, z, overrule) for x, y, z in zip(a, b, c)]
                    s = score(items, d)
                    together.append((rank(s), {**g, "overrule": overrule}, s))
            for letter, got in (("C", alone), ("D", together)):
                _, g, s = max(got, key=lambda x: x[0])
                chosen[f"{letter} ({embed.name})"] = {"settings": g, "tune": s}
        return chosen

    def methods(self, chosen: dict) -> list:
        rules = M.Rules(self.world)
        out = [rules, M.Rules(self.world, "save"), M.Rules(self.world, "off")]
        creator = M.Creator(self.world, **chosen["B"]["settings"])
        out.append(creator)
        for embed in self.embedders:
            c = M.Nearest(self.world, embed, **chosen[f"C ({embed.name})"]["settings"])
            d = dict(chosen[f"D ({embed.name})"]["settings"])
            over = d.pop("overrule")
            inner = M.Nearest.__new__(M.Nearest)
            inner.__dict__.update(c.__dict__, **d)
            out += [c, M.Together(rules, creator, inner, over)]
        return out

    def timing(self, method, n: int = 200) -> dict[str, float]:
        """Milliseconds for one save at a time, its embedding included. The rest
        of the library is ready beforehand, as it would be in the app."""
        ids = (self.lib.judged() * (1 + n // max(1, len(self.lib.judged()))))[:n]
        method.answer(ids[0])
        took = []
        for i in ids:
            t = time.perf_counter()
            method.answer(i)
            took.append(1000 * (time.perf_counter() - t))
        return {"p50": float(np.percentile(took, 50)), "p95": float(np.percentile(took, 95))}

    def final(self, chosen: dict) -> dict:
        items = self.part("held-out")
        creators = [self.lib.creator(self.id[x["url"]]) or x["url"] for x in items]
        methods = self.methods(chosen)
        runs = {m.name: self.run(m, items) for m in methods}
        given = {n: [a.topics for a in r] for n, r in runs.items()}
        scores = {n: score(items, g) for n, g in given.items()}
        # The app files the same save two ways. A challenger has to beat the better one.
        base = max(("A", "A, as saved"), key=lambda n: scores[n]["f1"])
        card = {"held_out": len(items), "baseline": base, "methods": {}}
        for m in methods:
            ms = self.timing(m)
            entry = {"scores": scores[m.name], "ms": ms}
            if not m.name.startswith("A"):
                sure = redraw(items, creators, given[base], given[m.name])
                explained = all(a.why.get(t) for a in runs[m.name] for t in a.topics)
                checks = gate(scores[base], scores[m.name], sure, ms["p95"], explained)
                entry |= {"against_baseline": sure, "gate": checks, "wins": all(checks.values())}
            card["methods"][m.name] = entry
        card["baseline_95"] = {k: v["own_95"] for k, v in redraw(items, creators, given[base], given[base]).items()}
        card["what_goes_wrong"] = self.wrongs(items, runs[base], base)
        card["agreement"], card["could_not_judge"] = self.golden["agreement"], self.golden["could_not_judge"]
        return card

    def wrongs(self, items, answers, base: str) -> dict:
        """Where the rules go wrong: by the clue that decided, by how sure they
        were, by when it was saved and by whether the text was enough."""
        rules = M.Rules(self.world, "save" if base == "A, as saved" else "library")
        clue, sure = defaultdict(list), defaultdict(list)
        for x, a in zip(items, answers):
            i = self.id[x["url"]]
            ev = self.world.evidence(i, rules.regular(i))
            for t in a.topics:
                right = t in (x["main"], *x["also"])
                clue[max(ev[t], key=lambda e: e[2])[0]].append(right)
                sure["hunch" if a.hunch else "sure"].append(right)
        def part(keep):
            some = [(x, a.topics) for x, a in zip(items, answers) if keep(x)]
            return {"saves": len(some), **(score(*zip(*some)) if some else {})}
        when = lambda x: (x["save"].get("imported_at") or x["save"].get("saved_at") or "")[:10]
        return {"right_by_clue": {k: [round(float(np.mean(v)), 3), len(v)] for k, v in sorted(clue.items())},
                "right_by_confidence": {k: [round(float(np.mean(v)), 3), len(v)] for k, v in sure.items()},
                "saved_before_last_tuning": part(lambda x: when(x) <= TUNED_UNTIL),
                "saved_since": part(lambda x: when(x) > TUNED_UNTIL),
                "text_was_enough": part(lambda x: x["text_enough"]),
                "text_was_not": part(lambda x: not x["text_enough"]),
                "by_group": {g: part(lambda x, g=g: x["group"] == g) for g in dict.fromkeys(x["group"] for x in items)}}


def _together(a: M.Answer, b: M.Answer, c: list[str], overrule: bool) -> list[str]:
    """methods.Together, from answers already worked out."""
    if a.topics and not (a.hunch and overrule):
        return a.topics
    if b.topics and not b.hunch:
        return b.topics
    return c or a.topics or b.topics


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("step", choices=("look", "early", "tune", "final"))
    ap.add_argument("library")
    ap.add_argument("rest", nargs="*", help="EVAL.json MODEL OUT_DIR (early: OUT_DIR MODEL)")
    args = ap.parse_args(argv)
    lib = L.load(args.library)
    if args.step == "look":
        print(json.dumps(look(lib), indent=2, ensure_ascii=False))
        return 0
    if args.step == "early":
        plan = json.loads((Path(args.rest[0]) / "plan.json").read_text(encoding="utf-8"))
        texts = [M.words_of(lib.rows[i], lib.filed.get(i, ())) for i in lib.judged()]
        print(json.dumps(early(lib, plan, [M.MiniLM(args.rest[1]), M.WordCounts(texts)]), indent=2, ensure_ascii=False))
        return 0
    golden, out = read_locked(args.rest[0]), Path(args.rest[2])
    started = time.perf_counter()
    model = M.MiniLM(args.rest[1])
    load_s = time.perf_counter() - started
    texts = [M.words_of(lib.rows[i], lib.filed.get(i, ())) for i in lib.judged()]
    contest = Contest(lib, golden, [model, M.WordCounts(texts)])
    settings, card = out / "settings.json", out / "scorecard.json"
    if args.step == "tune":
        if card.exists():
            raise SystemExit(f"{card} exists: the held-out saves have been scored, so the settings are final.")
        L.dump({"eval": golden["fingerprint"], "chosen": contest.tune()}, settings)
        print(settings.read_text(encoding="utf-8"))
        return 0
    if card.exists():
        raise SystemExit(f"{card} exists: the held-out saves are scored once.")
    kept = json.loads(settings.read_text(encoding="utf-8"))
    if kept["eval"] != golden["fingerprint"]:
        raise SystemExit("Those settings were tuned on another golden set.")
    result = {"eval": golden["fingerprint"], "rules_generation": T.GENERATION,
              "model_start_seconds": round(load_s, 2), **contest.final(kept["chosen"])}
    L.dump(result, card)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
