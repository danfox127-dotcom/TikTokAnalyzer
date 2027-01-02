"""Footprint's look at public registries. Every person, package and paper here is invented."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from footprint import registries
from footprint.profile import Profile
from footprint.registries import Person

NUMBER = "0000-0001-2345-6789"
NPM = "registry.npmjs.org/-/v1/search"
REPOS = "api.github.com/users/orla/repos"
RECORD = f"pub.orcid.org/v3.0/{NUMBER}/record"


def find(answers: dict, who: Person) -> tuple[dict, list[httpx.Request]]:
    asked = []

    def answer(request):
        asked.append(request)
        got = answers.get(request.url.host + request.url.path, 404)
        return httpx.Response(got) if isinstance(got, int) else httpx.Response(200, json=got)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await registries.find(who, client)

    return asyncio.run(go()), asked


def package(name: str, repo: str = "", keepers=("orla",), **links) -> dict:
    return {"package": {"name": name, "description": "A kiln timer", "date": "2026-05-01T00:00:00Z",
                        "maintainers": [{"username": k, "email": f"{k}@mail.example"} for k in keepers],
                        "links": {"repository": repo, **links}}}


def orla(**more) -> Person:
    return Person(**dict(names=["Orla Byrne"], handles={"orla"}, github=["orla"], websites={"orlabyrne.example"}) | more)


# ------------------------------------------------------------------ packages --

def test_npm_account_with_their_name_counts_once_a_package_leads_back():
    answer = {"objects": [package("kiln", "git+https://github.com/Orla/kiln.git", ("orla", "finn", "release[bot]")),
                          package("glaze", "https://github.com/else/glaze"), package("other", keepers=("finn",))]}
    found, _ = find({NPM: answer}, orla())
    assert [(w["title"], w["label"]) for w in found["work"]] == [("kiln", "Probably theirs")]
    assert "on their GitHub (Orla/kiln)" in found["work"][0]["why"][1]
    assert found["people"] == [dict(name="finn", where="npm", count=1, what="package", sure=False, shared=[
        dict(title="kiln", url="https://www.npmjs.com/package/kiln")])]
    assert "mail.example" not in str(found), "addresses in a registry aren't shown"


def test_npm_account_with_only_the_same_name_is_not_theirs():
    found, _ = find({NPM: {"objects": [package("kiln", "https://github.com/someone/kiln")]}}, orla())
    assert found["work"] == [] and found["people"] == [] and "nothing ties it" in found["notes"][0]


def test_their_own_npm_account_needs_no_more():
    found, _ = find({NPM: {"objects": [package("kiln")]}}, orla(github=[], npm=["orla"]))
    assert found["work"][0]["label"] == "Theirs" and found["work"][0]["why"] == ["Published by their npm account, orla"]


def repo(name: str, language: str = "Python", fork: bool = False) -> dict:
    return {"name": name, "language": language, "fork": fork, "stargazers_count": 1}


def pypi(name: str, url: str, keepers=("orla", "marta")) -> dict:
    return {"info": {"name": name, "summary": "Fires pots", "project_urls": {"Source": url},
                     "author_email": "orla@mail.example"}, "urls": [{"upload_time_iso_8601": "2026-04-02T00:00:00Z"}],
            "ownership": {"roles": [{"role": "Owner", "user": k} for k in keepers]}}


def test_pypi_goes_from_their_projects_to_packages_that_link_back():
    answers = {REPOS: [repo("kiln"), repo("glaze"), repo("copy", fork=True), repo("site", "HTML")],
               "pypi.org/pypi/kiln/json": pypi("kiln", "https://github.com/orla/kiln"),
               "pypi.org/pypi/glaze/json": pypi("glaze", "https://github.com/stranger/glaze")}
    found, asked = find(answers, orla())
    (w,) = found["work"]
    assert (w["title"], w["at"], w["role"]) == ("kiln", "2026-04-02", "likely")
    assert w["why"][1] == "PyPI lists orla among the people who keep it" and w["people"] == ["marta"]
    assert not [r for r in asked if "copy" in str(r.url) or "site" in str(r.url)]
    assert "mail.example" not in str(found)


def test_keepers_of_a_strangers_copy_dont_work_with_them():
    found, _ = find({REPOS: [repo("kiln")], "pypi.org/pypi/kiln/json": pypi("kiln", "https://github.com/orla/kiln", ("marta",))}, orla())
    assert len(found["work"]) == 1 and found["work"][0]["people"] == [] == found["people"]


def test_addresses_in_descriptions_are_taken_out():
    p = package("kiln")
    p["package"]["description"] = "By Orla <orla.b@mail.example>, see kiln@2.0.1"
    found, _ = find({NPM: {"objects": [p]}}, orla(github=[], npm=["orla"]))
    assert found["work"][0]["about"] == "By Orla <(email removed)>, see kiln@2.0.1"


def test_the_github_token_goes_to_github_only(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "invented")
    _, asked = find({REPOS: [repo("kiln")], RECORD: record()}, orla(orcid={NUMBER: "x"}, huggingface={"orla": "x"}))
    assert {r.url.host for r in asked if "authorization" in r.headers} == {"api.github.com"}
    assert len({r.url.host for r in asked}) >= 5


def test_hugging_face_lists_only_that_account():
    answers = {"huggingface.co/api/models": [{"id": "orla/pots", "lastModified": "2026-03-01T00:00:00.000Z"},
                                             {"id": "else/pots"}, {"id": "orla/secret", "private": True}]}
    found, _ = find(answers, orla(github=[], huggingface={"orla": "Their Hugging Face account"}))
    assert [(w["title"], w["about"], w["at"]) for w in found["work"]] == [("orla/pots", "A model", "2026-03-01")]


# ------------------------------------------------------------------ research --

def record(given="Orla", family="Byrne", links=(), dois=("10.5555/one", "10.5555/two")) -> dict:
    def value(v):
        return {"value": v}
    return {"person": {"name": {"given-names": value(given), "family-name": value(family), "credit-name": None},
                       "emails": {"email": [{"email": "orla@mail.example"}]},
                       "researcher-urls": {"researcher-url": [{"url": value(u)} for u in links]}},
            "activities-summary": {
                "employments": {"affiliation-group": [{"summaries": [{"employment-summary": {
                    "role-title": "Kiln lead", "organization": {"name": "Invented University"},
                    "start-date": {"year": value("2019")}, "end-date": None}}]}]},
                "educations": {"affiliation-group": []},
                "works": {"group": [{"external-ids": {"external-id": [{"external-id-type": "doi", "external-id-value": d}]},
                                     "work-summary": [{"title": {"title": value(f"On glaze {d[-3:]}")},
                                                       "publication-date": {"year": value(str(2020 + i))}}]}
                                    for i, d in enumerate(dois)]}}}


def author(name: str, orcid: str | None = None) -> dict:
    return {"raw_author_name": name, "author": {"display_name": "Somebody OpenAlex mixed up", "orcid": orcid}}


def test_an_orcid_record_and_who_wrote_the_papers_with_them():
    openalex = {"results": [
        {"doi": "https://doi.org/10.5555/ONE", "authorships": [author("O. Byrne", f"https://orcid.org/{NUMBER}"), author("Finn Marsh"), author("Ida Quist")]},
        {"doi": "https://doi.org/10.5555/two", "authorships": [author("Orla Byrne"), author("Finn Marsh")]},
        {"doi": "https://doi.org/10.5555/two", "authorships": [author(f"Member {i}") for i in range(200)]}]}
    found, asked = find({RECORD: record(links=["https://orlabyrne.example/about"]), "api.openalex.org/works": openalex},
                        orla(github=[], orcid={NUMBER: "Their GitHub links to it"}))
    r = found["record"]
    assert r["name"] == "Orla Byrne" and r["why"] == ["Their GitHub links to it", "The record links back to their website (orlabyrne.example)",
                                                         "The name on it fits theirs"]
    assert r["jobs"] == [dict(what="Kiln lead", where="Invented University", start="2019", end="")]
    assert [(p["year"], p["url"]) for p in r["papers"]] == [("2021", "https://doi.org/10.5555/two"), ("2020", "https://doi.org/10.5555/one")]
    assert [(p["name"], p["count"], p["what"]) for p in found["people"]] == [("Finn Marsh", 2, "papers"), ("Ida Quist", 1, "paper")]
    assert found["people"][1]["shared"] == [dict(title="On glaze one", url="https://doi.org/10.5555/one")]
    assert found["asked"] == ["ORCID", "OpenAlex"] and "mail.example" not in str(found)
    sent = dict(asked[-1].url.params)
    assert sent["filter"] == "doi:10.5555/two|10.5555/one" and "Byrne" not in str(asked[-1].url)


def test_a_record_with_somebody_elses_name_is_left_out():
    found, _ = find({RECORD: record("Hugo", "Brandt")}, orla(github=[], orcid={NUMBER: "x"}))
    assert found["record"] is None and "somebody else's" in found["notes"][0]


def test_two_records_mean_neither():
    found, asked = find({}, orla(github=[], orcid={NUMBER: "x", "0000-0001-0000-0001": "y"}))
    assert found["record"] is None and not asked and "more than one" in found["notes"][0]


def test_a_paper_number_cant_change_the_question():
    found, asked = find({RECORD: record(dois=("10.5555/a|10.9999/b", "10.5555/c,author.id:1"))},
                        orla(github=[], orcid={NUMBER: "x"}))
    assert found["record"]["papers_total"] == 2 and not [r for r in asked if r.url.host == "api.openalex.org"]


@pytest.mark.parametrize("names, links, shown", [
    (["Orla"], [], False), ([], [], False), (["Orla"], ["https://x.example/orla"], False),
    (["Orla"], ["https://github.com/orla"], True), (["Hugo"], [], True)])
def test_a_record_is_read_only_when_something_on_it_fits(names, links, shown):
    gh = account("github.com", "orla")
    found, asked = find({RECORD: record("Hugo", "Brandt", links)},
                        orla(names=names, github=[], orcid={NUMBER: "x"}, accounts=[gh]))
    r = found["record"]
    assert r["url"].endswith(NUMBER) and bool(r["jobs"]) == shown == bool(r["papers"])
    assert shown or ("Brandt" not in str(found) and "only the link" in r["why"][1] and len(asked) == 1)


def test_they_are_never_their_own_co_author():
    papers = {"results": [{"doi": "https://doi.org/10.5555/one", "authorships": [author("Orla Maria Byrne"), author("Finn Marsh")]}]}
    answers = {RECORD: record("", "", ["https://orlabyrne.example"]), "api.openalex.org/works": papers}
    found, _ = find(answers, orla(github=[], orcid={NUMBER: "x"}))
    assert [p["name"] for p in found["people"]] == ["Finn Marsh"]
    found, asked = find(answers, orla(names=["Orla"], github=[], orcid={NUMBER: "x"}))
    assert found["people"] == [] and "full name" in found["notes"][0] and len(asked) == 1


# ------------------------------------------------------------ who to ask about --

def account(site, username, links=(), **more) -> Profile:
    return Profile(site=site, name=site, username=username, url=f"https://{site}/{username}", links=list(links), **more)


def page(numbers, whose="named", linked_from=()):
    return SimpleNamespace(links=[f"https://orcid.org/{n}" for n in numbers], rel_me=[], same_as=[], whose=whose,
                           label="orlabyrne.example", linked_from=list(linked_from))


def test_who_to_ask_about():
    gh = account("github.com", "orla", ["https://orlabyrne.example", "https://employer.example",
                                        "https://huggingface.co/their-employer", "https://huggingface.co/Orla"], display_name="Orla Byrne")
    who = registries.person("orla", [gh, account("npmjs.com", "~orla")], "", {"github.com", "huggingface.co"},
                            [page([NUMBER], linked_from=[gh])])
    assert who.github == ["orla"] and who.npm == ["orla"]
    assert who.websites == {"orlabyrne.example"}, "an employer's site isn't theirs"
    assert who.huggingface == {"Orla": "Their github.com links to this account, which has their username"}
    assert who.orcid == {NUMBER: "orlabyrne.example, which is theirs, links to it"}


def test_a_website_is_theirs_only_when_called_what_they_are():
    def sites(name, *links):
        gh = account("github.com", "anaf", links, display_name=name)
        return registries.person("anaf", [gh], "", {"github.com"}).websites
    assert sites("Ana Ford", "https://fordfoundation.example", "https://ford.example") == set()
    assert sites("Ana Ford", "https://ana-ford.example/me", "https://anaf.pages.example") == {"ana-ford.example", "anaf.pages.example"}


def sorted_out(*groups):
    rows = [dict(key=f"{g}{i}", name=f"Site {i}", group=g if g != "-" else None) for i, g in enumerate(groups)]
    return dict(accounts=rows + [dict(key="x", name="X", group=None)], them=[a["key"] for a in rows])


@pytest.mark.parametrize("groups, kept, said", [
    ("a", {"a0"}, ""), ("-", {"-0"}, ""), ("aa", {"a0", "a1"}, ""), ("--", set(), "different people"),
    ("aabb", set(), "different people"), ("aa-", {"a0", "a1"}, "(Site 0, Site 1)")])
def test_clues_that_fit_several_strangers(groups, kept, said):
    keys, notes = registries.one_person(sorted_out(*groups))
    assert keys == kept and (said in notes[0] if said else not notes)


def test_strangers_are_not_asked_about():
    who = registries.person("orla", [], "", set())
    who.notes = ["They could be different people"]
    found, asked = find({}, who)
    assert found["notes"] == who.notes and not asked


@pytest.mark.parametrize("other", [page([NUMBER, "0000-0001-0000-0001"]), page([NUMBER], "links_back"), page([NUMBER], "unknown")])
def test_an_orcid_link_on_a_page_about_several_people_says_nothing(other):
    gh = account("github.com", "orla")
    other.linked_from = [gh]
    assert registries.person("orla", [gh], "", set(), [other]).orcid == {}


def test_a_page_a_stranger_links_to_says_nothing():
    stranger = account("bsky.app", "orla")
    assert not registries.person("orla", [account("github.com", "orla")], "", set(), [page([NUMBER], linked_from=[stranger])]).orcid


# ------------------------------------------------------------------- faults --

def test_nothing_to_ask_about():
    found, asked = find({}, Person(names=["Orla Byrne"]))
    assert not asked and "nothing to ask about" in found["notes"][0]


def test_one_registry_down_leaves_the_others():
    found, _ = find({NPM: 503, REPOS: [repo("kiln")], "pypi.org/pypi/kiln/json": pypi("kiln", "https://github.com/orla/kiln")}, orla())
    assert found["notes"] == ["npm didn't answer"] and found["asked"] == ["GitHub", "PyPI"] and len(found["work"]) == 1


@pytest.mark.parametrize("junk", [[], {}, 7, "text", None, {"objects": [3, {"package": []}]}, [{"name": 5, "language": "Python"}],
                                  {"person": [], "activities-summary": 4}, [{"id": None}]])
def test_strange_answers_never_raise(junk):
    hosts = (NPM, REPOS, RECORD, "huggingface.co/api/models", "huggingface.co/api/datasets", "api.openalex.org/works")
    found, _ = find({h: junk for h in hosts}, orla(orcid={NUMBER: "x"}, huggingface={"orla": "x"}))
    assert found["work"] == []
