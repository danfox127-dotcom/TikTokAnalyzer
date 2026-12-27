"""A second, unseen test for one method whose settings are already decided.

    python -m scripts.topics_eval.fresh draw  LIBRARY OUT_DIR EARLIER_PLAN.json MODEL [BEFORE.json]
    python -m scripts.topics_eval.fresh score OUT_DIR EVAL.json

``draw`` picks saves no earlier test has used, writes the labelling page, and
seals every method's answers for them in sealed.json before anyone has labelled
one. ``score`` only compares those sealed answers with the labels: by then no
setting can move. BEFORE.json ({url: topics}) is an older themes.py's answers,
to be beaten as well. Lock the labels with ``sample lock`` in between.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from favorites import themes as T

from . import library as L
from . import methods as M
from .sample import _share_out, draw, fingerprint, groups_of, page, read_locked, sheet
from .score import Contest, redraw, score

SAVES, SPARES, BLANKS = 100, 10, 20
MAX_MS, RECALL_SLACK, MUST_LEAD_IN = 150.0, 0.03, 0.90


class TopOne(M.Nearest):
    """The one topic whose confident saves this one sits closest to, or none.
    ``T.LAST`` is only given when nothing else is close enough."""

    NEAR = 0.23

    def __init__(self, world, embed):
        super().__init__(world, embed, near=self.NEAR, clear=0.0, also=-1.0)
        self.name = "meaning match, top 1"

    def answer(self, i: int) -> M.Answer:
        v = self.place(i)
        if v is None:
            return M.Answer(by="C")
        s = self.middles @ v
        close = [k for k in (-s).argsort() if s[k] >= self.near]
        close.sort(key=lambda k: self.topics[k] == T.LAST)      # keeps the order otherwise
        topics = [self.topics[k] for k in close[:1]]
        return M.Answer(topics, {t: self.because(i, t, v) for t in topics}, by="C")


def quota(sizes: dict[str, int]) -> dict[str, int]:
    """Every save counts for about as many, but enough Undefined ones to judge."""
    blank = min(BLANKS, sizes["undefined"])
    rest = {g: n for g, n in sizes.items() if g != "undefined"}
    return {**_share_out(SAVES - blank, rest), "undefined": blank}


def fresh_plan(lib: L.Library, used: set[str], seed: int) -> dict:
    left = L.Library({i: r for i, r in lib.rows.items() if r["canonical_url"] not in used},
                     lib.filed, lib.rules, lib.meta)
    # Groups come from the whole library, where a creator's other saves count.
    group = {i: g for i, g in groups_of(lib).items() if i in left.rows}
    plan = draw(left, seed=seed, group=group, quota_of=quota, spare=SPARES)
    for e in plan["picked"] + plan["spares"]:
        e["split"] = "held-out"
    return plan


def seal(lib: L.Library, plan: dict, model, before: dict | None) -> dict:
    urls = [e["url"] for e in plan["picked"] + plan["spares"]]
    contest = Contest(lib, {"items": [{"url": u, "save": {}} for u in urls]}, [])
    rules, new = M.Rules(contest.world), TopOne(contest.world, model)
    got = {m: {u: m.answer(contest.id[u]) for u in urls} for m in (rules, new)}
    out = {"themes.py": {u: a.topics for u, a in got[rules].items()},
           new.name: {u: a.topics for u, a in got[new].items()}}
    if before is not None:
        out["themes.py before the fixes"] = {u: before[u] for u in urls}
    body = {"candidate": new.name, "near": TopOne.NEAR, "rules": [T.GENERATION, T.VERSION], "answers": out,
            "creators": {u: lib.creator(contest.id[u]) or u for u in urls},
            "why": {u: a.why for u, a in got[new].items()}, "ms": contest.timing(new),
            "gate": {"max_ms": MAX_MS, "recall_slack": RECALL_SLACK, "must_lead_in": MUST_LEAD_IN}}
    return {**body, "seal": fingerprint([body])}


def verdict(sealed: dict, items: list[dict]) -> dict:
    """Against the better themes.py on each measure, by the rules sealed with the answers."""
    body = {k: v for k, v in sealed.items() if k != "seal"}
    if fingerprint([body]) != sealed["seal"]:
        raise SystemExit("The sealed answers have been changed since they were made.")
    gate, name = sealed["gate"], sealed["candidate"]
    given = {m: [a[x["url"]] for x in items] for m, a in sealed["answers"].items()}
    scores = {m: score(items, g) for m, g in given.items()}
    old = [m for m in given if m != name]
    creators = [sealed["creators"][x["url"]] for x in items]
    sure = {m: redraw(items, creators, given[m], given[name]) for m in old}
    new, best = scores[name], lambda k, pick=max: pick(scores[m][k] for m in old)
    why = sealed["why"]
    checks = {
        "precision is higher": new["precision"] > best("precision"),
        f"precision leads in {gate['must_lead_in']:.0%} of re-draws":
            min(s["precision"]["leads_in"] for s in sure.values()) >= gate["must_lead_in"],
        f"recall is at most {100 * gate['recall_slack']:.0f} points lower":
            new["recall"] >= best("recall") - gate["recall_slack"],
        "Undefined is lower": new["undefined"] < best("undefined", min),
        f"95% of saves take under {gate['max_ms']:.0f} ms": sealed["ms"]["p95"] < gate["max_ms"],
        "every topic has a reason": all(why[x["url"]].get(t) for x, ts in zip(items, given[name]) for t in ts)}
    return {"saves": len(items), "scores": scores, "against": sure, "ms": sealed["ms"],
            "gate": checks, "wins": all(checks.values())}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("step", choices=("draw", "score"))
    ap.add_argument("rest", nargs="+")
    args = ap.parse_args(argv)
    read = lambda p: json.loads(Path(p).read_text(encoding="utf-8"))
    if args.step == "score":
        out = Path(args.rest[0])
        if (out / "scorecard.json").exists():
            raise SystemExit("These saves have been scored: they are scored once.")
        card = verdict(read(out / "sealed.json"), read_locked(args.rest[1])["items"])
        L.dump(card, out / "scorecard.json")
        print(json.dumps(card, indent=2, ensure_ascii=False))
        return 0
    lib, out, earlier = L.load(args.rest[0]), Path(args.rest[1]), read(args.rest[2])
    if (out / "plan.json").exists():
        raise SystemExit(f"{out} already holds a draw.")
    used = {e["url"] for e in earlier["picked"] + earlier["spares"]}
    plan = fresh_plan(lib, used, earlier["seed"] + 100)
    sealed = seal(lib, plan, M.MiniLM(args.rest[3]), read(args.rest[4]) if len(args.rest) > 4 else None)
    L.dump(plan, out / "plan.json")
    L.dump(sealed, out / "sealed.json")
    cards = sheet(lib, plan)
    L.dump(cards, out / "sheet.json")
    L.private(out / "label.html").write_text(page(cards, "fresh"), encoding="utf-8")
    print(f"Left to draw from: {plan['sizes']}\nDrawn: {dict(Counter(e['group'] for e in plan['picked']))},"
          f" plus {len(plan['spares'])} spares\nSealed: {sealed['seal'][:12]}, {sealed['ms']}\nPage: {out / 'label.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
