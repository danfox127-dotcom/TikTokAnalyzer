"""What somebody has published under their name: packages, models, and research.

Public registries say who made a thing, which a profile only claims. Each is asked about the
accounts a search took to be the person's, and nothing counts on a name alone:

- **npm**: packages kept by their npm account. From an account that only shares their GitHub
  username, just the packages that come from their GitHub or have their website as home page
- **PyPI**: packages named like one of their own GitHub projects, that link back to it. (PyPI
  hides its pages about people behind a bot check, so those aren't read.)
- **Hugging Face**: models, datasets and apps, when their Hugging Face account was found, or
  one of their profiles links to an account there with a username of theirs
- **ORCID**: the research record their profiles or their own pages link to: jobs, studies and
  papers, as they chose to publish them. Never looked up by name: two researchers often share one.
  Only the link is shown unless the name on it fits, or it links back to them
- **OpenAlex**: who wrote those papers with them. Asked only about papers on that ORCID record,
  since OpenAlex sometimes files several people under one author

Anybody can publish a package that links to somebody else's project, so packages are "probably"
unless the npm account itself is one of theirs. Registries also list email addresses; those are
dropped, and taken out of descriptions. Nothing is kept. Only when the box is ticked, npm, Hugging
Face and GitHub are sent usernames (GitHub with the owner's token, if there is one), PyPI project
names, ORCID the number, and OpenAlex paper numbers.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional
from urllib.parse import quote, urlsplit

import httpx

from . import config, match, podcasts
from .manifest import HONEST_AGENT
from .profile import Profile, iso

logger = logging.getLogger(__name__)

TIMEOUT = 6.0
BUDGET = 15.0
MAX_NAMES = 3          # npm accounts to ask about
MAX_PROJECTS = 12      # GitHub projects to look for on PyPI
MAX_SHOWN = 20         # of each registry
MAX_PAPERS = 25
MAX_PEOPLE = 10
OWN_HF = "Their Hugging Face account"
ROLES = {"theirs": "Theirs", "likely": "Probably theirs"}
COMPILED = {"Python", "Cython", "Rust", "C", "C++", "Jupyter Notebook"}   # what PyPI packages are written in

ORCID = re.compile(r"^https?://(?:www\.)?orcid\.org/(\d{4}-\d{4}-\d{4}-\d{3}[\dX])/?$", re.I)
_GITHUB = re.compile(r"github\.com[/:]([A-Za-z0-9-]+)/([\w.-]+)", re.I)
_EMAIL = re.compile(r"[\w.+-]{1,64}@(?:[\w-]{1,63}\.){1,5}[a-z]{2,24}\b", re.I)
_BOT = re.compile(r"(?:\[bot\]|[-_]bot|-automation|^github-actions.*)$", re.I)


@dataclass
class Work:
    """One published thing."""

    registry: str
    title: str
    url: str
    role: str
    why: list[str]
    about: str = ""
    at: Optional[str] = None
    people: list[str] = field(default_factory=list)   # who else keeps it

    def to_dict(self) -> dict:
        return dict(registry=self.registry, title=self.title, url=self.url, role=self.role, label=ROLES[self.role],
                    why=self.why, about=self.about, at=self.at, people=self.people)


@dataclass
class Person:
    """What the registries can be asked about."""

    names: list[str] = field(default_factory=list)
    handles: set[str] = field(default_factory=set)
    github: list[str] = field(default_factory=list)
    npm: list[str] = field(default_factory=list)
    huggingface: dict[str, str] = field(default_factory=dict)   # username -> how it is known
    websites: set[str] = field(default_factory=set)
    orcid: dict[str, str] = field(default_factory=dict)         # number -> where it is linked
    accounts: list[Profile] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def one_person(sorted_out: dict) -> tuple[set[str], list[str]]:
    """Which of the accounts taken to be "them" can be treated as one person, and what to say
    about the rest. A clue such as a city can fit several strangers at once."""
    chosen = [a for a in sorted_out["accounts"] if a["key"] in set(sorted_out["them"])]
    groups: dict[str, list[dict]] = {}
    for a in chosen:
        groups.setdefault(a["group"] or a["key"], []).append(a)
    if len(groups) < 2:
        return {a["key"] for a in chosen}, []
    sizes = sorted(groups.values(), key=len, reverse=True)
    if len(sizes[0]) < 2 or len(sizes[0]) == len(sizes[1]):
        return set(), ["Nothing ties the accounts that fit your clues to each other, so they could be different "
                       "people and none was asked about"]
    return {a["key"] for a in sizes[0]}, [
        "Only the accounts tied to each other were asked about (" + ", ".join(a["name"] for a in sizes[0])
        + "). Others that fit your clues could be different people"]


def _own_sites(addresses: Iterable[str], who: "Person") -> set[str]:
    """Websites called exactly what they are: their username or their full name. Anything looser
    takes fordfoundation.org for Ana Ford's."""
    called = {match.fold(n).replace(" ", "") for n in [*who.handles, *(n for n in who.names if " " in match.fold(n))]}
    hosts = {a.split("/")[0].casefold() for a in addresses}
    return {h for h in hosts if called & {match.fold(part).replace(" ", "") for part in h.split(".")[:-1]} - {""}}


def person(username: str, them: list[Profile], name: str, platforms: Iterable[str], pages: Iterable = ()) -> Person:
    """``them`` are the accounts taken to be the person's. ``pages`` are the outside pages
    that :mod:`footprint.pivot` read; only their own ones count."""
    known = podcasts.person(username, them, name, platforms)
    who = Person(known.names, {p.username.casefold() for p in them})
    who.accounts = list(them)
    who.websites = _own_sites(known.websites, who)
    for p in them:
        if p.site == "github.com":
            who.github.append(p.username)
        elif p.site in ("npmjs.com", "npmjs.org"):
            who.npm.append(p.username.lstrip("~"))
        elif p.site == "huggingface.co":
            who.huggingface[p.username] = OWN_HF
        for link in p.links:
            if m := ORCID.match(link):
                who.orcid.setdefault(m.group(1).upper(), f"Their {p.name} links to it")
            parts = [x for x in urlsplit(link).path.split("/") if x]
            # Profiles link to employers there too, so the name has to be theirs as well.
            if match.link_host(link) == "huggingface.co" and len(parts) == 1 and parts[0].casefold() in who.handles \
                    and parts[0].casefold() not in {n.casefold() for n in who.huggingface}:
                who.huggingface[parts[0]] = f"Their {p.name} links to this account, which has their username"
    keys = {p.key for p in them}
    for page in pages:
        # A page can name its author's colleagues too, so it has to name just one number.
        found = {m.group(1).upper() for link in page.links + page.rel_me + page.same_as if (m := ORCID.match(link))}
        if page.whose in ("hub", "named") and len(found) == 1 and keys & {p.key for p in page.linked_from}:
            who.orcid.setdefault(found.pop(), f"{page.label}, which is theirs, links to it")
    return who


# ------------------------------------------------------------------- asking --

def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _text(value: Any, limit: int = 160) -> str:
    return _EMAIL.sub("(email removed)", " ".join(value[:5000].split()))[:limit] if isinstance(value, str) else ""


class NoAnswer(Exception):
    pass


async def _ask(client: httpx.AsyncClient, url: str, headers: Optional[dict] = None, **params) -> Any:
    """The answer; None when there is no such thing. Raises :class:`NoAnswer` otherwise."""
    try:
        resp = await client.get(url, params=params or None, timeout=TIMEOUT, follow_redirects=True,
                                headers=headers or {"User-Agent": HONEST_AGENT, "Accept": "application/json"})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise NoAnswer(str(resp.status_code))
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise NoAnswer(type(exc).__name__) from exc


def _project(links: Iterable[Any], who: Person) -> Optional[str]:
    """Which of these leads to something of theirs, in words."""
    mine = {g.casefold() for g in who.github}
    for link in links:
        if not isinstance(link, str):
            continue
        m = _GITHUB.search(link)
        if m and m.group(1).casefold() in mine:
            return f"Its source is on their GitHub ({m.group(1)}/{m.group(2).removesuffix('.git')})"
        if match.link_host(link) in who.websites:
            return f"Its home page is on their website ({match.link_host(link)})"
    return None


def _others(names: Iterable[Any], who: Person) -> list[str]:
    return [n for n in dict.fromkeys(n for n in names if isinstance(n, str) and n)
            if n.casefold() not in who.handles and not _BOT.search(n)]


# ---------------------------------------------------------- one per registry --

async def npm(who: Person, client: httpx.AsyncClient, out: "Found") -> None:
    async def one(name: str, known: bool) -> None:
        answer = _dict(await _ask(client, "https://registry.npmjs.org/-/v1/search", text=f"maintainer:{name}",
                                  size=MAX_SHOWN))
        kept = []
        for row in _dicts(answer.get("objects")):
            p = _dict(row.get("package"))
            keepers = [m.get("username") for m in _dicts(p.get("maintainers"))]
            if p.get("name") and name.casefold() in {str(k).casefold() for k in keepers}:
                links = _dict(p.get("links"))
                kept.append((p, keepers, _project((links.get("repository"), links.get("homepage")), who)))
        if not known and not any(proof for *_, proof in kept):
            if kept:
                out.note(f"An npm account called {name} publishes packages, but nothing ties it to them")
            return
        for p, keepers, proof in kept:
            if not known and not proof:
                continue
            why = [f"Published by {'their' if known else 'the'} npm account, {name}"]
            if proof:
                why.append(proof)
            out.work.append(Work("npm", _text(p["name"]), f"https://www.npmjs.com/package/{quote(p['name'], safe='@/')}",
                                 "theirs" if known else "likely", why, _text(p.get("description")),
                                 (iso(p.get("date")) or "")[:10] or None, _others(
                                     (k for k in keepers if str(k).casefold() != name.casefold()), who)))

    names = {n.casefold(): (n, True) for n in who.npm}
    for g in who.github:
        names.setdefault(g.casefold(), (g, False))
    await asyncio.gather(*(one(*n) for n in list(names.values())[:MAX_NAMES]))


async def pypi(who: Person, client: httpx.AsyncClient, out: "Found") -> None:
    async def one(login: str, project: str) -> None:
        answer = _dict(await _ask(client, f"https://pypi.org/pypi/{quote(project, safe='')}/json"))
        info = _dict(answer.get("info"))
        proof = _project([info.get("home_page"), *_dict(info.get("project_urls")).values()], who)
        if not info.get("name") or not proof:
            return
        keepers = [r.get("user") for r in _dicts(_dict(answer.get("ownership")).get("roles"))]
        why = [proof]
        mine = next((k for k in keepers if str(k).casefold() in who.handles), None)
        if mine:
            why.append(f"PyPI lists {mine} among the people who keep it")
        newest = max((u.get("upload_time_iso_8601") or "" for u in _dicts(answer.get("urls"))), default="")
        out.work.append(Work("PyPI", _text(info["name"]), f"https://pypi.org/project/{quote(str(info['name']), safe='')}/",
                             "likely", why, _text(info.get("summary")), (iso(newest) or "")[:10] or None,
                             _others(keepers, who) if mine else []))    # else they needn't know each other

    async def login(name: str) -> None:
        repos = _dicts(await _ask(client, f"https://api.github.com/users/{quote(name, safe='')}/repos",
                                  config.github_headers(), sort="pushed", per_page=100))
        own = sorted((r for r in repos if not r.get("fork") and r.get("language") in COMPILED and r.get("name")),
                     key=lambda r: -(r.get("stargazers_count") or 0))[:MAX_PROJECTS]
        answers = await asyncio.gather(*(one(name, str(r["name"])) for r in own), return_exceptions=True)
        _raise_if_all_failed(answers)

    await asyncio.gather(*(login(g) for g in who.github[:2]))


async def hugging_face(who: Person, client: httpx.AsyncClient, out: "Found") -> None:
    async def one(name: str, how: str, kind: str, path: str) -> None:
        for row in _dicts(await _ask(client, f"https://huggingface.co/api/{kind}s", author=name, limit=MAX_SHOWN,
                                     sort="likes", direction=-1)):
            if str(row.get("id")).casefold().startswith(name.casefold() + "/") and not row.get("private"):
                out.work.append(Work("Hugging Face", _text(row["id"]), f"https://huggingface.co/{path}{quote(row['id'])}",
                                     "theirs" if how == OWN_HF else "likely", [how], {"space": "An app"}.get(kind, f"A {kind}"),
                                     (iso(row.get("lastModified") or row.get("createdAt")) or "")[:10] or None))

    await asyncio.gather(*(one(n, how, k, path) for n, how in list(who.huggingface.items())[:2]
                           for k, path in (("model", ""), ("dataset", "datasets/"), ("space", "spaces/"))))


def _value(node: Any, *path: str) -> str:
    for key in path:
        node = _dict(node).get(key)
    return _text(_dict(node).get("value"))


def _posts(activities: dict, kind: str, one: str) -> list[dict]:
    out = []
    for group in _dicts(_dict(activities.get(kind)).get("affiliation-group")):
        for row in _dicts(group.get("summaries")):
            s = _dict(row.get(one + "-summary"))
            place = _text(_dict(s.get("organization")).get("name"))
            if place:
                out.append(dict(what=_text(s.get("role-title")), where=place, start=_value(s, "start-date", "year"),
                                end=_value(s, "end-date", "year")))
    return out


async def research(who: Person, client: httpx.AsyncClient, out: "Found") -> None:
    """The ORCID record, then who shares its papers."""
    if len(who.orcid) > 1:
        out.note("Their pages link to more than one ORCID record, so none was read")
        return
    number, how = next(iter(who.orcid.items()))
    record = _dict(await _ask(client, f"https://pub.orcid.org/v3.0/{number}/record"))
    about, done = _dict(record.get("person")), _dict(record.get("activities-summary"))
    if not about:
        return
    name = _value(about, "name", "credit-name") or " ".join(
        filter(None, (_value(about, "name", "given-names"), _value(about, "name", "family-name"))))
    said = {_compare(n, name) for n in who.names}
    if said == {"clash"}:
        out.note("They link to somebody else's ORCID record, going by the name on it, so it was left out")
        return
    why = [how]
    links = [_value(u, "url") for u in _dicts(_dict(about.get("researcher-urls")).get("researcher-url"))]
    back = next((f"The record links back to their {p.name}" for u in links for p in who.accounts
                 if match.points_to(u, p)), None) or next(
        (f"The record links back to their website ({match.link_host(u)})" for u in links
         if match.link_host(u) in who.websites), None)
    url = f"https://orcid.org/{number}"
    if not back and not said & {"same", "agree", "part"}:
        out.record = dict(number=number, url=url, name="", papers_total=0, jobs=[], studies=[], papers=[], why=[
            how, "Nothing on the record confirms it is theirs, so only the link is shown"])
        return
    if back:
        why.append(back)
    if said & {"same", "agree", "part"}:
        why.append("The name on it fits theirs")
    papers = []
    for group in _dicts(_dict(done.get("works")).get("group")):
        s = next(iter(_dicts(group.get("work-summary"))), {})
        ids = _dicts(_dict(group.get("external-ids")).get("external-id"))
        doi = _doi(next((i.get("external-id-value") for i in ids if i.get("external-id-type") == "doi"), ""))
        if title := _value(s, "title", "title"):
            papers.append(dict(title=title, year=_value(s, "publication-date", "year"),
                               url=f"https://doi.org/{quote(doi, safe='/')}" if doi.startswith("10.") else "", doi=doi))
    papers.sort(key=lambda p: p["year"], reverse=True)
    out.record = dict(number=number, url=url, name=name, why=why, papers_total=len(papers),
                      jobs=_posts(done, "employments", "employment"), studies=_posts(done, "educations", "education"),
                      papers=[{k: v for k, v in p.items() if k != "doi"} for p in papers[:MAX_PAPERS]])
    # A comma or a bar would change the question.
    by_doi = {p["doi"]: dict(title=p["title"], url=p["url"]) for p in papers
              if re.fullmatch(r"10\.\d{4,9}/[^\s|,]+", p["doi"])}
    by_doi = dict(list(by_doi.items())[:MAX_PAPERS])
    names = [n for n in [name, *who.names] if " " in match.fold(n)]
    if by_doi and not names:    # they couldn't be told from the others
        out.note("Without a full name for them, the people they write with aren't shown")
    elif by_doi:
        try:
            out.papers_with = await _co_authors(by_doi, number, names, client)
            out.asked.append("OpenAlex")
        except NoAnswer:
            out.note("OpenAlex didn't answer, so the people they write with aren't shown")


async def _co_authors(papers: dict[str, dict], number: str, names: list[str], client: httpx.AsyncClient) -> dict:
    """Each co-author, with the papers they share."""
    answer = _dict(await _ask(client, "https://api.openalex.org/works", filter="doi:" + "|".join(papers),
                              select="doi,authorships", **{"per-page": MAX_PAPERS}))
    shared: dict[str, list[dict]] = {}
    for work in _dicts(answer.get("results")):
        paper = papers.get(_doi(work.get("doi")))
        people = set()
        for a in _dicts(work.get("authorships")):
            other = _text(a.get("raw_author_name")) or _text(_dict(a.get("author")).get("display_name"))
            if other and number not in str(_dict(a.get("author")).get("orcid")) and not any(
                    _compare(other, n) in ("same", "agree", "part") for n in names):
                people.add(other)
        if paper and len(people) <= 30:    # a paper by hundreds says nothing about who works with whom
            for other in people:
                shared.setdefault(other, []).append(paper)
    return shared


def _doi(value: Any) -> str:
    return re.sub(r"^https?://(?:dx\.)?doi\.org/", "", str(value or "").lower())


def _compare(a: str, b: str) -> str:
    return match.compare_names(Profile("", "", "-", "", display_name=a), Profile("", "", "-", "", display_name=b))


# ------------------------------------------------------------------ together --

@dataclass
class Found:
    work: list[Work] = field(default_factory=list)
    record: Optional[dict] = None
    papers_with: dict[str, list[dict]] = field(default_factory=dict)    # who, and which papers
    asked: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def people(self) -> list[dict]:
        """Who they make things with, most often first."""
        kept: dict[tuple[str, str], list[Work]] = {}
        for w in self.work:
            for n in w.people:
                kept.setdefault((w.registry, n), []).append(w)
        rows = [dict(name=n, where=where, count=len(ws), what="package" if len(ws) == 1 else "packages",
                     sure=any(w.role == "theirs" for w in ws), shared=[dict(title=w.title, url=w.url) for w in ws])
                for (where, n), ws in kept.items()]
        rows += [dict(name=n, where="OpenAlex", count=len(ps), what="paper" if len(ps) == 1 else "papers",
                      sure=True, shared=ps) for n, ps in self.papers_with.items()]
        return sorted(rows, key=lambda r: (-r["count"], r["name"].casefold()))[:MAX_PEOPLE]


def _raise_if_all_failed(answers: list) -> None:
    bad = [a for a in answers if isinstance(a, BaseException)]
    if bad and (len(bad) == len(answers) or not all(isinstance(b, NoAnswer) for b in bad)):
        raise bad[0]


async def find(who: Person, client: httpx.AsyncClient) -> dict:
    """``{"work", "record", "people", "asked", "notes"}``. Never raises for a registry's faults."""
    out = Found(notes=list(who.notes))
    steps = {"npm": (npm, who.github or who.npm), "PyPI": (pypi, who.github),
             "Hugging Face": (hugging_face, who.huggingface), "ORCID": (research, who.orcid)}

    async def step(name: str, work) -> None:
        try:
            await asyncio.wait_for(work(who, client, out), BUDGET)
            out.asked += ["GitHub", name] if name == "PyPI" else [name]
        except (NoAnswer, asyncio.TimeoutError) as exc:
            logger.debug("%s: %s", name, type(exc).__name__)
            out.note(f"{name} didn't answer" + (", or GitHub didn't" if name == "PyPI" else ""))
        except (TypeError, ValueError, KeyError, AttributeError) as exc:   # an answer in an unexpected shape
            logger.debug("%s: %s", name, type(exc).__name__)
            out.note(f"{name}'s answer couldn't be read")

    await asyncio.gather(*(step(name, work) for name, (work, on) in steps.items() if on))
    if not any(on for _, on in steps.values()) and (who.handles or not who.notes):
        out.note("None of the accounts that look like theirs is on GitHub, npm or Hugging Face, and nothing links "
                 "to an ORCID record, so there was nothing to ask about")
    order = {r: i for i, r in enumerate(ROLES)}
    newest = sorted(out.work, key=lambda w: w.at or "", reverse=True)
    return dict(work=[w.to_dict() for w in sorted(newest, key=lambda w: order[w.role])], record=out.record,
                people=out.people(), asked=sorted(out.asked), notes=out.notes)
