"""Choose the 200, ask what they're about, and lock the answers.

    python -m scripts.topics_eval.sample draw  LIBRARY OUT_DIR
    python -m scripts.topics_eval.sample again LIBRARY OUT_DIR YOU.json OTHER.json
    python -m scripts.topics_eval.sample lock  LIBRARY OUT_DIR YOU.json OTHER.json [SETTLED.json]

``draw`` writes plan.json (who was drawn, from which group, in which split),
sheet.json (the saves with nothing about their topics) and label.html (the
page to answer on). ``again`` makes a second page of only the disagreements.
``lock`` writes eval_themes.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from favorites import looks
from favorites import themes as T

from . import library as L
from . import methods as M

SEED = 20261227
PER_GROUP = 50
#: Drawn as well, for the saves nobody can judge (deleted, private).
SPARE_PER_GROUP = 10
TUNE_SHARE = 0.3
GROUPS = (*L.PLATFORMS, "undefined")
NONE = "None of these"

#: What a method may read about a save, frozen into the locked file.
FROZEN = ("platform", "title", "description", "creator_name", "creator_handle", "note",
          "tags", "transcript", "labels", "saved_at", "imported_at", "format", "duration")


def groups_of(lib: L.Library) -> dict[int, str]:
    """Each save's group. Undefined is what the rules leave blank by themselves:
    a save you then filed by hand is one they missed, whatever the app shows."""
    rules = M.Rules(M.World(lib.without_your_choices(lib.rows), ()))
    return {i: lib.rows[i]["platform"] if rules.answer(i).topics else "undefined" for i in lib.judged()}


def quotas(sizes: dict[str, int], per_group: int) -> dict[str, int]:
    """How many to draw from each group: the same from all, and the places a
    small one can't fill to the biggest, whose saves count for the most."""
    out = {g: min(per_group, n) for g, n in sizes.items()}
    for g in sorted(sizes, key=lambda g: -sizes[g]):
        out[g] += min(per_group * len(sizes) - sum(out.values()), sizes[g] - out[g])
    return out


def _share_out(total: int, sizes: dict[str, int]) -> dict[str, int]:
    """``total`` shared in proportion to ``sizes``, in whole numbers that add up."""
    whole = sum(sizes.values()) or 1
    exact = {k: total * n / whole for k, n in sizes.items()}
    out = {k: int(v) for k, v in exact.items()}
    for k in sorted(exact, key=lambda k: out[k] - exact[k])[:total - sum(out.values())]:
        out[k] += 1
    return out


def draw(lib: L.Library, seed: int = SEED, per_group: int = PER_GROUP, spare: int = SPARE_PER_GROUP,
         group: dict[int, str] | None = None, quota_of=None) -> dict:
    """{"picked": [...], "spares": [...], "sizes": {...}}: each entry says the
    save's link, group and split. The same library and seed draw the same saves."""
    rng = random.Random(seed)
    pools: dict[str, list[int]] = defaultdict(list)
    group = groups_of(lib) if group is None else group
    for i in sorted(group, key=lambda i: lib.rows[i]["canonical_url"]):
        pools[group[i]].append(i)
    sizes = {g: len(pools[g]) for g in GROUPS}
    quota = quota_of(sizes) if quota_of else quotas(sizes, per_group)
    chosen: dict[str, list[int]] = {}
    for g in GROUPS:
        want = quota[g] + spare
        if g != "undefined":
            chosen[g] = rng.sample(pools[g], min(want, len(pools[g])))
            continue
        # Undefined keeps the platforms in proportion, in the drawn and in the spares.
        by = {p: [i for i in pools[g] if lib.rows[i]["platform"] == p] for p in L.PLATFORMS}
        for p in by:
            rng.shuffle(by[p])
        first: list[int] = []
        for n in (quota[g], spare):
            left = {p: len(v) for p, v in by.items()}
            take = _share_out(min(n, sum(left.values())), left)
            part = [by[p].pop() for p in L.PLATFORMS for _ in range(min(take[p], len(by[p])))]
            rng.shuffle(part)
            first += part
        chosen[g] = first
    split = _split(lib, chosen, rng, quota)
    entry = (lambda i, g: {"url": lib.rows[i]["canonical_url"], "group": g, "split": split[i]})
    return {
        "seed": seed, "sizes": {g: len(pools[g]) for g in GROUPS},
        "picked": [entry(i, g) for g in GROUPS for i in chosen[g][:quota[g]]],
        "spares": [entry(i, g) for g in GROUPS for i in chosen[g][quota[g]:]],
    }


def _split(lib, chosen, rng, quota) -> dict[int, str]:
    """tune or held-out, a creator's saves always together: a method that has
    seen one of someone's saves has a head start on the next."""
    group = {i: g for g, ids in chosen.items() for i in ids}
    main = {i for g, ids in chosen.items() for i in ids[:quota[g]]}
    want = {g: round(TUNE_SHARE * quota[g]) for g in chosen}
    clans: dict[str, list[int]] = defaultdict(list)
    for i in sorted(group):
        clans[lib.creator(i) or f"nobody:{i}"].append(i)
    order = sorted(clans)
    rng.shuffle(order)
    order.sort(key=lambda c: -len(clans[c]))      # the big ones first, while there's room
    have: Counter = Counter()
    out: dict[int, str] = {}
    for c in order:
        adds = Counter(group[i] for i in clans[c] if i in main)
        fits = bool(adds) and all(have[g] + n <= want[g] for g, n in adds.items())
        have.update(adds if fits else {})
        out.update({i: "tune" if fits else "held-out" for i in clans[c]})
    return out


# --- the page ----------------------------------------------------------------

def sheet(lib: L.Library, plan: dict) -> dict:
    """The saves to judge, in one shuffled order, with nothing that hints at
    where the app has them. ``pool`` only says which spare can stand in."""
    rng = random.Random(plan["seed"] + 1)
    codes = list("abcd")
    rng.shuffle(codes)
    code = dict(zip(GROUPS, codes))

    def card(e):
        r = lib.rows[lib.by_url[e["url"]]]
        title, text = (r.get("title") or "").strip(), (r.get("description") or "").strip()
        if text.startswith(title) or title.startswith(text):
            title, text = "", max(title, text, key=len)
        return {"url": e["url"], "pool": code[e["group"]], "platform": r["platform"], "title": title,
                "text": text, "by": r.get("creator_name") or "", "handle": r.get("creator_handle") or ""}

    picked, spares = [card(e) for e in plan["picked"]], [card(e) for e in plan["spares"]]
    rng.shuffle(picked)
    return {"cards": picked, "spares": spares}


def page(cards: dict, name: str) -> str:
    """The labelling page: one file, opened in a browser, sending nothing anywhere."""
    data = {"name": name, "none": NONE, **cards,
            "topics": [{"name": t, "tone": looks.look(t)[0], "emoji": looks.look(t)[2]} for t in T.THEMES]}
    html = (Path(__file__).parent / "label_page.html").read_text(encoding="utf-8")
    # "</script>" in a caption would end the page's own script early.
    return html.replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))


# --- two judges --------------------------------------------------------------

def answers(raw: dict) -> dict[str, dict]:
    """url -> {"main": topic, NONE or None, "also": [...], "opened", "unsure", "gone"}."""
    out = {}
    for url, a in raw["answers"].items():
        bad = {t for t in [a.get("main"), *a.get("also", ())] if t and t != NONE and t not in T.THEMES}
        if bad:
            raise SystemExit(f"{url}: no such topic as {', '.join(sorted(bad))}")
        if a.get("main") or a.get("gone"):
            out[url] = a
    return out


def disagree(a: dict, b: dict) -> bool:
    """Whether two answers need settling: neither's main topic is one the other
    would accept. A judge who couldn't tell ("gone") has no quarrel."""
    if a.get("gone") or b.get("gone"):
        return False
    return a["main"] not in (b["main"], *b.get("also", ())) and b["main"] not in (a["main"], *a.get("also", ()))


def agreement(a: dict[str, dict], b: dict[str, dict]) -> dict:
    """How far two judges agree: the most any method can fairly score."""
    both = [u for u in a if u in b and not a[u].get("gone") and not b[u].get("gone")]
    if not both:
        return {"judged_by_both": 0}
    same = sum(a[u]["main"] == b[u]["main"] for u in both) / len(both)
    ours, theirs = (Counter(x[u]["main"] for u in both) for x in (a, b))
    chance = sum(ours[t] * theirs[t] for t in ours) / len(both) ** 2
    return {"judged_by_both": len(both), "same_main_topic": same,
            "compatible": sum(not disagree(a[u], b[u]) for u in both) / len(both),
            "kappa": (same - chance) / (1 - chance) if chance < 1 else 1.0}


def second_look(cards: dict, you: dict, other: dict, seed: int = SEED) -> dict:
    """Only the disagreements, each with the two answers in random order."""
    rng = random.Random(seed + 2)
    out = []
    for c in cards["cards"] + cards["spares"]:
        a, b = you.get(c["url"]), other.get(c["url"])
        if a and b and disagree(a, b):
            two = [a["main"], b["main"]]
            rng.shuffle(two)
            out.append({**c, "between": two})
    return {"cards": out, "spares": []}


# --- the lock ----------------------------------------------------------------

def fingerprint(items: list[dict]) -> str:
    return hashlib.sha256(json.dumps(items, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def lock(lib: L.Library, plan: dict, you: dict, other: dict, settled: dict | None = None) -> dict:
    """The golden set. A judged save counts for as many as it stands for: its
    group's size in the library over the number judged from that group."""
    settled = settled or {}
    open_ = [u for u in you if u in other and disagree(you[u], other[u]) and u not in settled]
    if open_:
        raise SystemExit(f"{len(open_)} disagreements still to settle: run 'again' first.")
    entries = [e for e in plan["picked"] + plan["spares"] if e["url"] in you]
    final = {e["url"]: settled.get(e["url"], you[e["url"]]) for e in entries}
    used = [e for e in entries if not final[e["url"]].get("gone")]
    judged = Counter(e["group"] for e in used)
    items = []
    for e in sorted(used, key=lambda e: e["url"]):
        i, a = lib.by_url[e["url"]], final[e["url"]]
        items.append({
            "url": e["url"], "group": e["group"], "split": e["split"],
            "weight": round(plan["sizes"][e["group"]] / judged[e["group"]], 6),
            "main": None if a["main"] == NONE else a["main"], "also": sorted(a.get("also", ())),
            "opened": bool(you[e["url"]].get("opened")), "unsure": bool(a.get("unsure")),
            "text_enough": not other.get(e["url"], {}).get("gone", False),
            "save": {k: lib.rows[i].get(k) for k in FROZEN}, "categories": sorted(lib.filed.get(i, ())),
        })
    return {"format": 1, "made": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "seed": plan["seed"],
            "sizes": plan["sizes"], "topics": list(T.THEMES), "rules_generation": T.GENERATION,
            "could_not_judge": len(entries) - len(used), "agreement": agreement(you, other),
            "settled": len(settled), "fingerprint": fingerprint(items), "items": items}


def read_locked(path) -> dict:
    """The golden set, if it is still the one that was locked."""
    got = json.loads(Path(path).read_text(encoding="utf-8"))
    if fingerprint(got["items"]) != got["fingerprint"]:
        raise SystemExit(f"{path} has been changed since it was locked: scores from it can't be"
                         " compared with earlier ones.")
    return got


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("step", choices=("draw", "again", "lock"))
    ap.add_argument("library")
    ap.add_argument("out", type=Path)
    ap.add_argument("answers", nargs="*", help="YOU.json OTHER.json [SETTLED.json]")
    args = ap.parse_args(argv)
    lib = L.load(args.library)
    if args.step == "draw":
        plan = draw(lib)
        L.dump(plan, args.out / "plan.json")
        cards = sheet(lib, plan)
        L.dump(cards, args.out / "sheet.json")
        L.private(args.out / "label.html").write_text(page(cards, "labels"), encoding="utf-8")
        splits = Counter(e["split"] for e in plan["picked"])
        print(f"In the library: {plan['sizes']}\nDrawn: {Counter(e['group'] for e in plan['picked'])}\n"
              f"Splits: {dict(splits)}, plus {len(plan['spares'])} spares\nPage: {args.out / 'label.html'}")
        return 0
    plan = json.loads((args.out / "plan.json").read_text(encoding="utf-8"))
    you, other, *rest = [answers(json.loads(Path(p).read_text(encoding="utf-8"))) for p in args.answers]
    if args.step == "again":
        cards = second_look(json.loads((args.out / "sheet.json").read_text(encoding="utf-8")), you, other)
        L.private(args.out / "settle.html").write_text(page(cards, "settled"), encoding="utf-8")
        print(f"{agreement(you, other)}\n{len(cards['cards'])} to settle: {args.out / 'settle.html'}")
        return 0
    got = lock(lib, plan, you, other, rest[0] if rest else None)
    L.dump(got, args.out / "eval_themes.json")
    print(f"Locked {len(got['items'])} saves ({got['could_not_judge']} couldn't be judged)."
          f" Fingerprint {got['fingerprint'][:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
