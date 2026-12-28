"""Score footprint's matching on real accounts, which nobody here made up.

    python -m scripts.footprint_eval.real collect     # read the accounts, once
    python -m scripts.footprint_eval.real accounts    # list them, to check by eye
    python -m scripts.footprint_eval.real score       # the part for tuning
    python -m scripts.footprint_eval.real final       # the held-out part, once

An organisation's own website says which accounts are its own, so that is the
answer key: two accounts one website links to are the same organisation, two
accounts from different organisations are not. The score itself never sees the
website. Strangers are paired within a *family* of easily confused names.

What is collected stays in ``~/.footprint/eval`` on this computer, never in git.
Whole families are held out. ``final`` says how often it has been run, because a
held-out score only means something the first time.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import sys
from datetime import datetime
from pathlib import Path

import httpx

from footprint import brand, manifest, match, profile, store, tiers
from tests.eval_footprint_benchmark import metrics

LIST = Path(__file__).with_name("organisations.txt")
FIELDS = profile.Profile.__dataclass_fields__
PER_ORGANISATION = 8


def folder() -> Path:
    path = manifest.home() / "eval"
    path.mkdir(exist_ok=True)
    return path


def organisations(text: str) -> list[tuple[str, str]]:
    rows = (line.split("|", 1) for line in text.splitlines() if "|" in line and not line.startswith("#"))
    return [(family.strip(), url.strip()) for family, url in rows]


def held_out(family: str) -> bool:
    """Six families in ten, chosen by the name's hash: nobody picks."""
    return int(hashlib.sha256(("footprint:" + family).encode()).hexdigest(), 16) % 10 < 6


async def collect() -> dict:
    limit = asyncio.Semaphore(6)
    async with httpx.AsyncClient() as client:
        sites = await manifest.load(client)

        async def one(family: str, url: str) -> dict:
            async with limit:
                website = await brand.read_website(url, sites, client)
                listed, seen = [], set()
                for p in sorted(website.profiles, key=lambda p: tiers.rank(p["site"])):
                    # One account per platform: a second is often a partner's or a department's.
                    if p["site"] not in seen and tiers.is_big(p["site"]):
                        seen.add(p["site"])
                        listed.append(p)
                accounts = []
                for p in listed[:PER_ORGANISATION]:
                    got = await profile.fetch(p["site"], sites[p["site"]].name, p["username"], p["url"], client)
                    await match.fingerprint(got, client)
                    if not got.hidden and (got.display_name or got.bio or got.photo_hash):
                        got.photo_thumb = None
                        accounts.append(got.to_dict())
                return dict(family=family, website=url, error=website.error, accounts=accounts)

        found = await asyncio.gather(*(one(*o) for o in organisations(LIST.read_text(encoding="utf-8"))))
    return dict(collected_at=store.now_iso(), organisations=found)


def readable(a: dict) -> bool:
    """Does the platform show a signed-out visitor anything to judge by? X shows
    nothing at all, so no scoring could place an X account, right or wrong."""
    return bool(a["bio"] or a["photo_hash"] or a["links"])


def pairs(data: dict, final: bool) -> list[tuple[bool, profile.Profile, profile.Profile]]:
    families: dict[str, list[list[profile.Profile]]] = {}
    for org in data["organisations"]:
        if held_out(org["family"]) == final:
            families.setdefault(org["family"], []).append(
                [profile.Profile(**{k: v for k, v in a.items() if k in FIELDS}) for a in org["accounts"] if readable(a)])
    out = []
    for orgs in families.values():
        for accounts in orgs:
            out += [(True, a, b) for a, b in itertools.combinations(accounts, 2)]
        for one, two in itertools.combinations(orgs, 2):
            # Both websites may list one account (a project and its foundation): then
            # nothing says it belongs to different organisations.
            both = {a.key for a in one} & {b.key for b in two}
            out += [(False, a, b) for a in one for b in two if a.key not in both and b.key not in both]
    return out


def score(data: dict, final: bool) -> tuple[dict, list[str]]:
    outcomes, wrong = [], []
    when = datetime.fromisoformat(data["collected_at"])  # so an account's age doesn't change between runs
    for same, a, b in pairs(data, final):
        pair = match.score(a, b, match.Context(now=when))
        called = pair.score >= match.VERY_LIKELY
        outcomes.append((same, called))
        if same != called:
            wrong.append(f"{'missed' if same else 'WRONGLY JOINED'} {a.site}/{a.username} + "
                         f"{b.site}/{b.username} ({pair.score}): {'; '.join(pair.reasons) or 'no evidence'}")
    blank = sum(not readable(a) for org in data["organisations"] if held_out(org["family"]) == final
                for a in org["accounts"])
    return metrics(outcomes) | {"same": sum(s for s, _ in outcomes), "accounts_left_out_as_blank": blank}, wrong


def main() -> None:
    ap = argparse.ArgumentParser(description="Score footprint on real organisations' accounts.")
    ap.add_argument("step", choices=("collect", "accounts", "score", "final"))
    ap.add_argument("--misses", action="store_true")
    args = ap.parse_args()
    saved = folder() / "real.json"
    if args.step == "collect":
        if saved.exists():
            sys.exit(f"{saved} is already there. Collecting again would change the test; move it away first.")
        saved.write_text(json.dumps(asyncio.run(collect()), ensure_ascii=False), encoding="utf-8")
    if not saved.exists():
        sys.exit("Nothing collected yet. Run:  python -m scripts.footprint_eval.real collect")
    data = json.loads(saved.read_text(encoding="utf-8"))
    if args.step in ("collect", "accounts"):
        for org in data["organisations"]:
            names = ", ".join(f"{a['site']}/{a['username']}" for a in org["accounts"])
            print(f"{'held-out' if held_out(org['family']) else 'tune':8} {org['website']}: {org['error'] or names or '-'}")
        return
    final = args.step == "final"
    result, wrong = score(data, final)
    print(result)
    if final:
        log = folder() / "final_runs.txt"
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(result) + "\n")
        print(f"The held-out part has now been scored {len(log.read_text().splitlines())} time(s).")
    elif args.misses:
        print("\n".join(wrong))


if __name__ == "__main__":
    main()
