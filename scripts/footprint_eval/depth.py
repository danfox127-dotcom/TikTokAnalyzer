"""Collect real public writing for ``tests/eval_footprint_depth.py`` to judge with.

    python -m scripts.footprint_eval.depth collect    # once: about 15 minutes
    python -m scripts.footprint_eval.depth norms      # write ~/.footprint/style-norms.json from the tuning half
    python -m scripts.footprint_eval.depth delete     # throw the writing away (totals from held-out runs stay)

People are found by following links, so nobody picks them: whoever commented on Hacker News'
front page lately, and names a personal site in their profile. Their other account counts as
theirs when the site names it **and** it links back to the site, and the site's address
carries one of their names or links to their Hacker News profile. (A company's site can be
named by several people who aren't each other.)

It all stays in ``~/.footprint/eval/depth.json`` on this computer, never in git. People are
numbered; their names, usernames and profiles aren't saved. What they wrote is, because that is
what is being judged, and it can name them. Delete it when the judging is done.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import json
import os
import random
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import httpx

from footprint import corpus, match, pagefetch, pivot, profile, store, stylometry
from footprint.brand import _LinkReader
from footprint.manifest import HONEST_AGENT
from footprint.profile import Profile
from tests.eval_footprint_depth import EVERYBODY, WEBSITE, _habits, enough, load, place, saved

HN = "https://hacker-news.firebaseio.com/v0"
STORIES, COMMENTS = 350, 40     # stories, and comments of each, to find people in
PEOPLE = 90                     # at most
GITHUB_PEOPLE = 25              # GitHub allows 60 requests an hour, and 10 searches a minute
ENGLISH = 0.30                  # of the words; the style profile only knows English


def held_out(person: str) -> bool:
    """Half the people, by a hash of their site: nobody picks."""
    return int(hashlib.sha256(("depth:" + person).encode()).hexdigest(), 16) % 2 == 0


def parents(host: str) -> set[str]:
    """``a.b.example`` and ``b.example``."""
    return {host.split(".", i)[-1] for i in range(host.count("."))}


def english(texts: list[str]) -> bool:
    words = stylometry._WORD_RE.findall(" ".join(texts).lower())
    return bool(words) and sum(w in set(stylometry.FUNCTION_WORDS) for w in words) / len(words) >= ENGLISH


def other_account(url: str) -> Optional[tuple[str, str]]:
    host, parts = match.link_host(url), [p for p in urlsplit(url).path.split("/") if p]
    if host == "bsky.app" and len(parts) == 2 and parts[0] == "profile" and not parts[1].startswith("did:"):
        return host, parts[1]
    if host in profile.MASTODON and len(parts) == 1 and parts[0].startswith("@") and "@" not in parts[0][1:]:
        return host, parts[0][1:]
    if host == "github.com" and len(parts) == 1:
        return host, parts[0]
    return None


class Collector:
    def __init__(self, web: httpx.AsyncClient) -> None:
        self.web, self.gate, self.github = web, asyncio.Semaphore(16), asyncio.Lock()
        self.github_people = 0
        self.closed: dict[str, str] = {}    # sites that refused: nobody is asked there again

    async def read(self, url: str, kinds: tuple[str, ...] = ("html",)) -> pagefetch.Page:
        host = urlsplit(url).hostname or ""
        async with self.gate:
            if host in self.closed:
                return pagefetch.Page(url, error=self.closed[host])
            page = await pagefetch.get(url, self.web, kinds, agent=HONEST_AGENT)
        if page.error and "refused" in page.error:
            self.closed[host] = page.error
        return page

    async def json(self, url: str):
        page = await self.read(url, ("json",))
        try:
            return None if page.error else json.loads(page.text)
        except ValueError:
            return None

    async def page(self, url: str) -> Optional[tuple[str, _LinkReader, str]]:
        page = await self.read(url)
        if page.error:
            return None
        reader = _LinkReader()
        reader.feed(page.text)
        return page.url, reader, page.text

    async def commenters(self) -> list[str]:
        lists = await asyncio.gather(*(self.json(f"{HN}/{k}stories.json") for k in ("top", "best")))
        ids = list(dict.fromkeys(i for both in zip(*(x or [] for x in lists)) for i in both))[:STORIES]
        stories = [s for s in await asyncio.gather(*(self.json(f"{HN}/item/{i}.json") for i in ids)) if s]
        kids = [k for s in stories for k in (s.get("kids") or [])[:COMMENTS]]
        comments = await asyncio.gather(*(self.json(f"{HN}/item/{k}.json") for k in kids))
        names = sorted({c["by"] for c in comments + stories if c and c.get("by")})
        random.Random(0).shuffle(names)
        return names

    async def links_back(self, site: str, username: str, host: str) -> Optional[Profile]:
        """Their account, if it links to ``host``."""
        url = {"bsky.app": f"https://bsky.app/profile/{username}", "github.com": f"https://github.com/{username}"}.get(
            site, f"https://{site}/@{username}")
        p = Profile(site=site, name=site, username=username, url=url)
        if site == "github.com":
            got = await self.page(url)
            if got:
                _, reader, _ = got
                p.add_links(reader.rel_me, "their GitHub page")
                title = reader.meta.get("og:title", "")
                p.set("bio", reader.meta.get("og:description"), "their GitHub page")
                p.set("display_name", profile.clean_title(reader.title.split("·")[0].split("(")[-1].rstrip(") ")
                                                         if "(" in reader.title else title.split("-")[0], site, username),
                      "their GitHub page")
        else:
            try:
                await profile.EXTRACTORS[site](p, self.web)
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                return None
        vouched = match.own_domain(p) == host
        return p if vouched or any(match.link_host(link) == host for link in p.links) else None

    async def person(self, name: str) -> Optional[dict]:
        user = await self.json(f"{HN}/user/{name}.json")
        if not isinstance(user, dict) or not user.get("about"):
            return None
        text, links = corpus._from_html(user["about"])
        links += profile.links_in(text)
        me = Profile(site="news.ycombinator.com", name="Hacker News", username=name,
                     url=f"https://news.ycombinator.com/user?id={name}", bio=text)
        me.add_links(links, "their Hacker News profile")
        for link in me.links:
            host = match.link_host(link)
            if not host or parents(host) & EVERYBODY:
                continue
            got = await self.page(link)
            if not got:
                continue
            address, reader, _ = got
            host = match.link_host(address)
            found = list(dict.fromkeys(a for u in reader.rel_me + reader.links + me.links if (a := other_account(u))))
            accounts = [p for p in await asyncio.gather(*(self.links_back(s, u, host) for s, u in found[:6])) if p]
            names = [name] + [p.username.split(".")[0] for p in accounts] + [p.display_name or "" for p in accounts]
            stems = {pivot._squash(host.rsplit(".", 1)[0]), pivot._squash(host.split(".")[0])}
            theirs = any(pivot._resembles(s, n) for s in stems for n in names) or any(
                f"ycombinator.com/user?id={name}".casefold() in u.casefold() for u in reader.links + reader.rel_me)
            per_site = {p.site: p for p in reversed(accounts)}
            if theirs:
                return dict(site=host, address=address, names=names, accounts=[me, *per_site.values()])
        return None

    async def writing(self, who: dict) -> list[tuple[Optional[Profile], str, corpus.AccountCorpus]]:
        reader = corpus.Harvester(self.web, self.closed)
        out = [(None, WEBSITE, await reader.website(who["address"], who["names"]))]
        for p in who["accounts"]:
            if p.site == "github.com":
                async with self.github:
                    if self.github_people >= GITHUB_PEOPLE:
                        continue
                    self.github_people += 1
                    c = await reader.account(p)
                    await asyncio.sleep(13)
            else:
                async with self.gate:
                    c = await reader.account(p)
            p.post_times = [s.at for s in c.samples if s.at]
            out.append((p, p.site, c))
        return [(p, site, c) for p, site, c in out
                if c.word_count >= stylometry.MIN_WORDS and english(c.texts)]


def sparse(p: Profile) -> Profile:
    return dataclasses.replace(p, links=[], bio=None, verified_proofs=[], external_ids={}, emails=[])


async def collect() -> dict:
    async with pagefetch.client() as web:
        c = Collector(web)
        names = await c.commenters()
        print(f"{len(names)} people commented; looking for the ones with a site of their own...", flush=True)
        people: dict[str, dict] = {}
        for start in range(0, len(names), 60):
            found = await asyncio.gather(*(c.person(n) for n in names[start:start + 60]))
            for who in filter(None, found):
                people.setdefault(who["site"], who)
            if len(people) >= PEOPLE:
                break
        print(f"{len(people)} of them found; reading what they wrote...", flush=True)
        everyone = list(people.values())[:PEOPLE]
        read = await asyncio.gather(*(c.writing(w) for w in everyone))

    accounts, profiles = [], {}
    for n, (who, theirs) in enumerate(zip(everyone, read)):
        if len(theirs) < 2:
            continue
        handles = {p.username.casefold() for p in who["accounts"]}
        # Every site their profiles name, not only the one that found them: today's score has those.
        own = {who["site"]} | {h for p in who["accounts"] for link in p.links
                               if (h := match.link_host(link)) and not parents(h) & EVERYBODY}
        for p, site, c in theirs:
            links = []
            for u in c.outbound_urls:
                parts = {x.casefold().lstrip("@") for x in urlsplit(u).path.split("/")}
                host = match.link_host(u)
                if not (parents(host) & own or parts & handles or host.split(".")[0] in handles):
                    links.append(u)
            # Only what the judge needs: a whole address can name the person.
            links = sorted({f"https://{x}" for u in links if (x := place(u))})
            a = dict(person=f"p{n:03}", site=site, texts=c.texts, links=links, held_out=held_out(who["site"]),
                     id=f"p{n:03}/{site}")
            accounts.append(a)
            if p:
                profiles[a["id"]] = p
    base = {}
    ids = sorted(profiles)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            one, two = profiles[a], profiles[b]
            if one.site != two.site:
                base[f"{a}|{b}"] = [match.score(one, two).score, match.score(sparse(one), sparse(two)).score]
    return dict(collected_at=store.now_iso(), accounts=accounts, base=base)


def norms(data: dict) -> dict:
    """What style is compared with: averages from the tuning half, of glue words and punctuation."""
    accounts = [a for a in load(data)[0] if not a.held_out and enough(a)]
    return dataclasses.asdict(stylometry.learn(_habits(tuple(a.texts), a.site) for a in accounts))


def write(path: Path, data: dict) -> None:
    """For the owner's eyes only, from the first byte."""
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def main() -> None:
    ap = argparse.ArgumentParser(description="Collect public writing to judge Footprint's new signals with.")
    ap.add_argument("step", choices=("collect", "norms", "delete"))
    step = ap.parse_args().step
    if step == "delete":
        saved().unlink(missing_ok=True)
        print(f"{saved()} is gone.")
        return
    if step == "norms":
        write(stylometry.norms_file(), norms(json.loads(saved().read_text(encoding="utf-8"))))
        print(f"Wrote {stylometry.norms_file()}")
        return
    if saved().exists():
        sys.exit(f"{saved()} is already there. Collecting again would change the test; delete it first.")
    saved().parent.mkdir(parents=True, exist_ok=True)
    data = asyncio.run(collect())
    write(saved(), data)
    print(f"{len({a['person'] for a in data['accounts']})} people, {len(data['accounts'])} accounts, in {saved()}")


if __name__ == "__main__":
    main()
