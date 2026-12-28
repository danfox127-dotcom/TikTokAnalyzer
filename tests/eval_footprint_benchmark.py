"""The outside judge for footprint's "same person?" score.

    python -m tests.eval_footprint_benchmark            # the score
    python -m tests.eval_footprint_benchmark --misses   # and what it got wrong

Sixty invented pairs of accounts (20 the same person, 40 not) and five invented
brands, in ``fixtures/footprint_eval.json``. No network. Pictures and post times
are drawn from the recipe in each case, the same way every time.

A pair is called "the same" when it reaches the *very likely* band: that is the
band that groups accounts together on the page. The gate for the new scoring is
precision >= 0.95 and recall >= 0.85, and a better F1 than the old scoring.

These cases are written by the people who tune the score, so passing here is
necessary, not sufficient. ``scripts/footprint_eval`` scores real accounts.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import io
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from PIL import Image, ImageDraw, ImageOps

from footprint import brand, match, pivot
from footprint.manifest import PLACEHOLDER, Site
from footprint.profile import Profile

FIXTURE = Path(__file__).parent / "fixtures" / "footprint_eval.json"
GATE = {"precision": 0.95, "recall": 0.85}
FIELDS = {f.name for f in dataclasses.fields(Profile)}


def load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


# ------------------------------------------------------- recipes to evidence --

def picture(seed: int, edit: str = "none") -> bytes:
    """A made-up portrait, then what a platform or its owner did to it."""
    rnd = random.Random(seed)
    colour = lambda: tuple(rnd.randrange(20, 236) for _ in range(3))  # noqa: E731
    img = Image.new("RGB", (400, 400), colour())
    draw = ImageDraw.Draw(img)
    for _ in range(9):
        x, y, r = rnd.randrange(400), rnd.randrange(400), rnd.randrange(30, 130)
        draw.ellipse((x - r, y - r, x + r, y + r), fill=colour())
    cx, cy = rnd.randrange(150, 250), rnd.randrange(150, 230)
    draw.ellipse((cx - 80, cy - 100, cx + 80, cy + 100), fill=colour())
    draw.rectangle((cx - 110, cy + 95, cx + 110, 400), fill=colour())
    if edit == "crop":
        img = img.crop((50, 35, 360, 345))
    elif edit == "border":
        img = ImageOps.expand(img, 45, "white")
    elif edit != "none" and edit != "small":
        raise ValueError(f"unknown edit: {edit}")
    if edit != "none":
        img = img.resize((180, 180))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=70 if edit != "none" else 92)
    return out.getvalue()


def post_times(recipe: dict, as_of: datetime) -> list[str]:
    """Posts spread over 90 days, only while this person is awake."""
    rnd = random.Random(recipe["seed"])
    quiet = recipe.get("quiet_days", [])
    out = []
    while len(out) < recipe["posts"]:
        day = rnd.randrange(1, 90)
        if any(first <= day <= last for first, last in quiet):
            continue
        hour = (recipe["start_utc"] + rnd.random() * recipe["hours"]) % 24
        out.append((as_of - timedelta(days=day) + timedelta(hours=hour)).isoformat())
    return sorted(out)


def profile_of(spec: dict, as_of: datetime) -> Profile:
    """The case as a Profile. Evidence Profile has no field for yet is left out,
    so the fixture doesn't change as Footprint learns to read more."""
    data = copy.deepcopy({k: v for k, v in spec.items() if k in FIELDS})
    p = Profile(name=spec["site"], url=f"https://{spec['site']}/{spec['username']}", **data)
    if "photo" in spec:
        p.photo_hashes = match.photo_hashes(picture(spec["photo"]["seed"], spec["photo"]["edit"]))
        p.photo_hash = p.photo_hashes.get("dhash")
    for proof in p.verified_proofs:
        if proof["source"] == "Keybase":  # the fixture names the platform proven; Footprint, the prover
            proof["type"] = "keybase"
    if "awake" in spec:
        p.post_times = post_times(spec["awake"], as_of)
    return p


def judge(case: dict, as_of: datetime) -> match.Pair:
    """What Footprint says about one pair, given what a search would have collected."""
    a, b = profile_of(case["a"], as_of), profile_of(case["b"], as_of)
    # rel=me both ways: the check Mastodon does itself, and marks as verified.
    for one, two, spec, other in ((a, b, case["a"], case["b"]), (b, a, case["b"], case["a"])):
        if one.site == "mastodon.social" and other.get("rel_me") and any(
                match.points_to(link, one) for link in other["rel_me"]):
            for link in spec.get("rel_me", []):
                if match.points_to(link, two):
                    one.prove("rel_me", link, "mastodon.social checked that this page links back")
    sites = {s: Site(key=s, name=s, profile_url=url, probes=()) for s, url in {
        "instagram.com": f"https://instagram.com/{PLACEHOLDER}", "tiktok.com": f"https://www.tiktok.com/@{PLACEHOLDER}",
        "youtube.com": f"https://youtube.com/@{PLACEHOLDER}", "github.com": f"https://github.com/{PLACEHOLDER}",
        "mastodon.social": f"https://mastodon.social/@{PLACEHOLDER}"}.items()}
    # The pages go through the code that reads them in a search.
    follow = pivot.Pivot([a, b], sites, None, web=None)
    for spec in case.get("pages", []):
        page = pivot.Page(spec["url"], pivot.link_page(spec["url"]), rel_me=spec.get("rel_me", []), links=spec["links"])
        page.linked_from = [p for p in (a, b) if match.link_key(page.url) in map(match.link_key, p.links)]
        follow.take(page, page.url)
        follow.pages.append(page)
    return match.score(a, b, match.Context(pages=follow.listings(), now=as_of))


# ------------------------------------------------------------------ scoring --

def metrics(outcomes: Iterable[tuple[bool, bool]]) -> dict:
    """Precision, recall and F1 from ``(truly the same, called the same)``."""
    outcomes = list(outcomes)
    tp = sum(t and c for t, c in outcomes)
    fp = sum(c and not t for t, c in outcomes)
    fn = sum(t and not c for t, c in outcomes)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return dict(pairs=len(outcomes), right=tp, wrongly_joined=fp, missed=fn,
                precision=round(precision, 3), recall=round(recall, 3), f1=round(f1, 3))


def run(data: dict | None = None) -> dict:
    data = data or load()
    as_of = datetime.fromisoformat(data["as_of"]).astimezone(timezone.utc)
    rows = []
    for case in data["pairs"]:
        pair = judge(case, as_of)
        rows.append(dict(id=case["id"], why=case["why"], same=case["same"], score=pair.score,
                         called=pair.score >= match.VERY_LIKELY, reasons=pair.reasons))
    return dict(very_likely=metrics((r["same"], r["called"]) for r in rows),
                possibly=metrics((r["same"], r["score"] >= match.POSSIBLY) for r in rows), rows=rows)


def brands(data: dict | None = None) -> dict:
    """Which brand accounts and dead links the report gets right today. And what
    the domain's public records are read as."""
    from footprint import domain_intel

    data = data or load()
    right, wrong = 0, []
    as_of = datetime.fromisoformat(data["as_of"]).astimezone(timezone.utc)
    for case in data["brands"]:
        keys = set(case["results"])
        sites = {k: Site(key=k, name=k, profile_url=f"https://{k}/{PLACEHOLDER}", probes=()) for k in keys}
        page = "<html><head><script type='application/ld+json'>" + json.dumps({"sameAs": case["same_as"]}) \
            + "</script></head><body>" + "".join(f"<a href='{u}'>x</a>" for u in case["links"]) + "</body></html>"
        website = brand.parse_website(page, f"https://{case['domain']}/", sites)
        results, profiles = [], {}
        for site, (user, status) in case["results"].items():
            url = f"https://{site}/{user}"
            results.append(dict(site=site, name=site, username=user, url=url, status=status))
            if status == "found":
                profiles[(site, user)] = Profile(site=site, name=site, username=user, url=url)
        facts, rdap = case["facts"], case["facts"]["rdap"]
        sky = bool(facts.get("atproto"))
        domain = {
            "dns": {"checked": True, "services": domain_intel.services(facts["txt"]), "bluesky": dict(
                handle=case["domain"], proven=True, source="DNS") if sky else None},
            "registration": {"checked": bool(rdap), "domain": case["domain"]} | (rdap or {}),
            "subdomains": {"checked": facts["crtsh"] is not None}}
        archives = {}
        for url, copies in facts.get("wayback", {}).items():
            stamps = domain_intel.parse_captures([["timestamp", "statuscode"]] + copies)
            archives[url] = dict(archive_url=f"https://web.archive.org/web/{stamps[-1]}/{url}", last_seen=stamps[-1])
        report = brand.build(case["name"], [], website, results, profiles, now=as_of, domain=domain,
                             archives=archives)
        want, records = case["expect"], report["domain"]
        checks = [("services", sorted(s["name"] for s in records["dns"]["services"]), sorted(want["services"])),
                  ("warnings", [w["code"] for w in domain_intel.warnings(records, as_of)], want["warnings"]),
                  ("recovered", [r["site"] for r in report["rows"] if (r.get("archive") or {}).get("archive_url")],
                   want.get("recovered", [])),
                  ("bluesky", (records["dns"]["bluesky"] or {}).get("handle"), want.get("bluesky")),
                  ("unavailable", sorted({"registration": "rdap", "subdomains": "crtsh"}[k] for k in
                                         ("registration", "subdomains") if not records[k]["checked"]),
                   sorted(want.get("unavailable", [])))]
        for what, got, expected in checks:
            if got == expected:
                right += 1
            else:
                wrong.append(f"{case['id']}: {what} {got}, expected {expected}")
        for status, want in (("confirmed", case["expect"]["confirmed"]), ("dead_link", case["expect"]["dead"])):
            got = sorted(r["site"] for r in report["rows"] if r["status"] == status)
            if got == sorted(want):
                right += 1
            else:
                wrong.append(f"{case['id']}: {status} {got}, expected {sorted(want)}")
    return dict(right=right, wrong=wrong)


def main() -> None:
    ap = argparse.ArgumentParser(description="Score footprint's same-person matching.")
    ap.add_argument("--misses", action="store_true", help="list every pair it got wrong")
    args = ap.parse_args()
    result = run()
    for name in ("very_likely", "possibly"):
        print(f"{name:12}", result[name])
    print("brands      ", brands())
    m = result["very_likely"]
    print("gate:", "PASS" if all(m[k] >= v for k, v in GATE.items()) else "not met", GATE)
    if args.misses:
        for r in result["rows"]:
            if r["same"] != r["called"]:
                print(f"\n{'MISSED' if r['same'] else 'WRONGLY JOINED'} {r['id']} ({r['score']}): {r['why']}")
                print("   " + ("; ".join(r["reasons"]) or "no evidence found"))


if __name__ == "__main__":
    main()
