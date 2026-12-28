"""What a site is built with, from invented signatures. No network."""

import json
import time

import httpx
import pytest

from footprint import techstack
from footprint.brand import Website
from footprint.techstack import detect

CATS = {"1": "CMS", "2": "Shop", "3": "Language", "4": "Themes"}
TECH = {
    "Pressly": {"cats": [1], "meta": {"generator": r"^Pressly(?: ([\d.]+))?\;version:\1"}, "implies": ["PHPish", r"Maybe\;confidence:20"]},
    "PHPish": {"cats": [3]}, "Maybe": {"cats": [3]},
    "Cartly": {"cats": [2], "scriptSrc": [r"cdn\.cartly\.test/v([\d.]+)/\;version:\1"]},
    "Edge": {"cats": [], "headers": {"Server": "^edge$"}}, "Tracker": {"cats": [], "cookies": {"_trk_*": ""}},
    "Inline": {"cats": [], "scripts": r"window\.__inline"}, "Weak": {"cats": [], "html": r"hello\;confidence:20"},
    "Cartly Theme": {"cats": [4], "html": "theme-x", "requires": "Cartly"},
    "Orphan Theme": {"cats": [4], "html": "theme-x", "requires": "Missing"},
    "Broken": {"cats": [], "html": "(?<bad"}, "Browser only": {"cats": [], "js": {"x": ""}, "dom": "div"},
}
PAGE = ('<html><head><meta name="generator" content="Pressly 6.2"><script src="//cdn.cartly.test/v3.1/a.js"></script>'
        "<script>window.__inline = 1</script></head><body class='theme-x'>hello</body></html>")


def test_each_kind_of_sign_is_read_with_its_evidence():
    found = {t["name"]: t for t in detect(PAGE, {"server": "edge"}, ["_trk_99"], "https://a.test/", TECH, CATS)}
    assert set(found) == {"Pressly", "PHPish", "Cartly", "Edge", "Tracker", "Inline", "Cartly Theme"}
    assert found["Pressly"]["version"] == "6.2" and found["Cartly"]["version"] == "3.1"
    assert found["Pressly"]["evidence"] == "the page's “generator” tag: Pressly 6.2"
    assert found["PHPish"]["evidence"] == "comes with Pressly" and found["Cartly"]["categories"] == ["Shop"]
    assert found["Edge"]["evidence"] == "the server header"


def _save(tech):
    (techstack.folder() / "categories.json").write_text(json.dumps({k: {"name": v} for k, v in CATS.items()}))
    (techstack.folder() / "technologies-a.json").write_text(json.dumps(tech))


@pytest.mark.asyncio
class TestProcess:
    async def test_it_runs_in_its_own_process(self):
        _save(TECH)
        got = await techstack.of_page(PAGE, {}, [], "https://a.test/")
        assert got["checked"] and "Pressly" in [t["name"] for t in got["technologies"]]

    async def test_a_runaway_pattern_costs_only_its_own_answer(self, monkeypatch):
        monkeypatch.setattr(techstack, "MATCH_TIMEOUT", 1.5)
        _save({"Runaway": {"cats": [], "html": "(a+)+$"}})
        began = time.monotonic()
        got = await techstack.of_page("a" * 60 + "!", {}, [], "https://a.test/")
        assert not got["checked"] and got["error"] and time.monotonic() - began < 5

    async def test_the_site_itself_is_never_asked_again(self):
        asked = []

        def handler(request):
            asked.append(request.url.host)
            return httpx.Response(200, json={k: {"name": v} for k, v in CATS.items()}
                                  if "categories" in request.url.path else {"Edge": TECH["Edge"]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            site = Website(url="https://a.test/", domain="a.test", page="<p>x</p>", headers={"server": "edge"})
            got = await techstack.check(site, client)
            assert [t["name"] for t in got["technologies"]] == ["Edge"]
            before = len(asked)
            await techstack.check(site, client)  # the copies are fresh
            assert set(asked) == {"raw.githubusercontent.com"} and len(asked) == before

    async def test_no_list_or_no_page_says_so(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
            site = Website(url="https://a.test/", domain="a.test", page="<p>x</p>")
            assert "couldn't be downloaded" in (await techstack.check(site, client))["error"]
            site.error = "The website answered 500"
            assert "couldn't be read" in (await techstack.check(site, client))["error"]
