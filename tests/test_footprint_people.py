"""Sure hits, and sorting them by person: made-up names, error pages, clues, other usernames, bulk."""

import copy

import httpx
import pytest
from fastapi.testclient import TestClient

from footprint import check, match, people, store
from footprint.app import BULK_LIMIT, create_app
from footprint.manifest import Probe, Site
from footprint.people import Clues
from footprint.profile import Profile, fetch, not_a_profile
from tests.test_footprint_app import SITES, _events


def _p(site="instagram.com", user="sarahmiller", name=None, **kw):
    return Profile(site=site, name=site, username=user, url=f"https://{site}/{user}", display_name=name, **kw)


def _site(**kw):
    probe = Probe(source="sherlock", id="sherlock:X", url="https://x.test/{account}", missing_text=("No such user",), **kw)
    return Site(key="x.test", name="X", profile_url="https://x.test/{account}", probes=[probe])


class TestCheckTwice:
    async def _ask(self, answer, site=None):
        asked = []

        def handler(request):
            asked.append(request.url.path.strip("/"))
            return answer(asked[-1])
        site = site or _site()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await check.check_twice(site, site.probes[0], "sarah", client), asked

    @pytest.mark.asyncio
    async def test_a_site_that_says_yes_to_everyone(self):
        r, asked = await self._ask(lambda name: httpx.Response(200, text="Welcome"))
        assert r.status == "unclear" and "made-up name exists too" in r.reason
        assert len(asked) == 2 and asked[1] != "sarah"

    @pytest.mark.asyncio
    async def test_an_honest_one_keeps_its_hit(self):
        r, _ = await self._ask(lambda name: httpx.Response(200, text="Hi" if name == "sarah" else "No such user"))
        assert r.status == "found" and "it said no" in r.reason

    @pytest.mark.asyncio
    async def test_a_site_that_blocks_the_second_question(self):
        r, _ = await self._ask(lambda name: httpx.Response(200 if name == "sarah" else 403, text="Hi"))
        assert r.status == "unclear"

    @pytest.mark.asyncio
    async def test_a_hit_that_cant_be_double_checked_is_not_a_hit(self):
        def answer(name):
            if name != "sarah":
                raise httpx.ConnectError("down")
            return httpx.Response(200, text="Hi")
        r, asked = await self._ask(answer)
        assert r.status == "unclear" and "couldn't be double-checked" in r.reason
        assert len(asked) == 3  # it was given a second chance

    @pytest.mark.asyncio
    async def test_two_signs_or_a_no_need_no_second_question(self):
        _, asked = await self._ask(lambda name: httpx.Response(200, text="No such user"))
        assert len(asked) == 1
        sure = _site(found_codes=(200,), found_text=("profile",), missing_codes=(404,))
        r, asked = await self._ask(lambda name: httpx.Response(200, text="profile"), sure)
        assert r.confidence == "confirmed" and len(asked) == 1


class TestNotAProfile:
    @pytest.mark.parametrize("title", ["Steam Community :: Error", "ERROR 404", "Page not found | Scribd",
                                       "User not found", "This account doesn’t exist", "Oops!"])
    def test_error_pages(self, title):
        assert "error page" in not_a_profile(_p(), 200, _p().url, title)

    @pytest.mark.parametrize("title", ["Sarah Miller", "Error Prone (@sarahmiller)", "Trial and Error Pottery", "", None])
    def test_profiles(self, title):
        assert not_a_profile(_p(), 200, _p().url, title) is None

    def test_sent_to_the_front_page(self):
        assert "front page" in not_a_profile(_p(), 200, "https://instagram.com/", "Instagram")
        blog = Profile("blog.test", "Blog", "sarahmiller", "https://sarahmiller.blog.test/")
        assert not_a_profile(blog, 200, blog.url, "Sarah") is None

    def test_a_404_with_a_real_profile_in_it(self):
        assert not_a_profile(_p(), 404, _p().url, "Sarah Miller") is None

    @pytest.mark.asyncio
    async def test_a_security_page_is_not_their_name(self):
        page = "<html><head><title>Just a moment...</title></head></html>"
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, text=page, headers={"content-type": "text/html"}))) as client:
            p = await fetch("small.test", "Small", "sarah", "https://small.test/sarah", client)
        assert p.display_name is None and p.doubt is None


class TestClues:
    A = _p(name="Sarah Miller", bio="Ceramics in Portland, OR", links=["https://www.sarahmakes.com/shop"])

    @pytest.mark.parametrize("clues,level", [
        (Clues("Sarah Miller"), 1), (Clues(place="portland"), 2), (Clues(other="ceramics"), 2),
        (Clues(other="sarahmakes.com"), 2), (Clues("Tomoko Ueda"), -1), (Clues("Tomoko Ueda", "Portland"), -1),
        (Clues(place="Port"), 0), (Clues(other="makes.com"), 0), (Clues("Sarah Miller", "Leeds"), 1)])
    def test_levels(self, clues, level):
        assert people.fits(self.A, clues)[0] == level

    def test_a_name_that_is_only_the_username(self):
        assert people.fits(_p(name="sarahmiller"), Clues("Sarah Miller"))[0] == 0

    def test_another_account(self):
        p = _p(links=["https://tiktok.com/@sarahpots"])
        assert people.fits(p, Clues(other="@sarahpots"))[0] == 2
        assert people.fits(p, Clues(other="@pots"))[0] == 0


def _sorted(*profiles, clues=Clues()):
    d = people.sort(list(profiles), match.assess(list(profiles)), clues)
    return d, {a["key"]: a["bucket"] for a in d["accounts"]}


class TestSort:
    IG = _p(name="Sarah Miller", links=["https://sarahmakes.com"], created_at="2015-04-02T00:00:00+00:00")
    TT = _p("tiktok.com", name="Sarah Miller", links=["https://sarahmakes.com"], location="Portland",
            last_active="2026-12-01T00:00:00+00:00")
    BARE = _p("chess.com", name="sarahmiller")
    ALONE = _p("dev.to", name="Sarah M", bio="Rust and tea")
    ELSE = _p("etsy.com", name="Hugo Brandt", bio="Lamps")

    def test_buckets_without_clues(self):
        d, got = _sorted(self.BARE, self.ALONE, self.IG, self.ELSE, self.TT)
        assert got == {"instagram.com/sarahmiller": "linked", "tiktok.com/sarahmiller": "linked",
                       "dev.to/sarahmiller": "alone", "etsy.com/sarahmiller": "other", "chess.com/sarahmiller": "bare"}
        assert [a["bucket"] for a in d["accounts"]][:2] == ["linked", "linked"]
        assert set(d["them"]) == {self.IG.key, self.TT.key}
        assert d["timeline"][0]["what"] == "Joined instagram.com" and len(d["timeline"]) == 2
        assert "Says they're in Portland." in [s["text"] for s in d["summary"]]

    def test_a_clue_carries_to_the_same_persons_other_accounts(self):
        d, got = _sorted(self.IG, self.TT, self.ALONE, self.ELSE, clues=Clues("Sarah Miller", "Portland"))
        assert got[self.TT.key] == got[self.IG.key] == "fits"
        assert got[self.ELSE.key] == "other"

    def test_a_group_that_fits_no_clue_is_not_them(self):
        d, _ = _sorted(self.IG, self.TT, clues=Clues("Sarah Miller", "Leeds"))
        assert d["counts"] == {"could": 2} and d["them"] == [] and d["summary"] == []

    def test_nothing_connected_says_nothing_about_anyone(self):
        d, _ = _sorted(self.ALONE, self.BARE)
        assert d["them"] == [] and d["summary"] == [] and d["timeline"] == []


PAGE = ('<html><head><title>{t}</title><meta property="og:title" content="{t}"><meta property="og:description" '
        'content="{b}"></head><body><div class="profile"></div></body></html>')


@pytest.fixture
def client():
    def handler(request):
        host, path = request.url.host, request.url.path.strip("/@")
        pages = {("www.instagram.com", "mirapots"): ("Mira Okafor", "Pots. https://mirapots.example"),
                 ("www.tiktok.com", "mirapots"): ("Oops", ""),
                 ("www.tiktok.com", "miraokafor"): ("Mira Okafor", "Pots! https://mirapots.example"),
                 ("www.instagram.com", "miraokafor"): ("Hugo Brandt", "Lamps")}
        if (host, path) in pages:
            t, b = pages[host, path]
            return httpx.Response(200, text=PAGE.format(t=t, b=b), headers={"content-type": "text/html"})
        return httpx.Response(404, text="No such user")
    conn = store.connect(":memory:")
    with TestClient(create_app(sites=copy.deepcopy(SITES), conn=conn, auto_health=False,
                               client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))) as tc:
        yield tc
    conn.close()


class TestApp:
    def test_an_error_page_stops_being_a_find(self, client):
        with client.stream("GET", "/search/stream?u=mirapots") as r:
            events = _events(r)
        got = dict(events)
        assert got["doubt"]["site"] == "tiktok.com"
        assert got["done"]["counts"]["found"] == 1 and got["done"]["counts"]["unclear"] == 1
        assert [a["key"] for a in got["people"]["accounts"]] == ["instagram.com/mirapots"]
        assert "similar" not in got

    def test_podcasts_only_when_asked(self, client):
        with client.stream("GET", "/search/stream?u=mirapots") as r:
            assert not [e for e, _ in _events(r) if e.startswith("podcasts")]
        with client.stream("GET", "/search/stream?u=mirapots&podcast_search=1") as r:
            got = dict(_events(r))
        assert "mirapots" in got["podcasts"]["tried"] and "done" in got

    def test_published_work_only_when_asked(self, client):
        with client.stream("GET", "/search/stream?u=mirapots") as r:
            assert not [e for e, _ in _events(r) if e.startswith("published")]
        with client.stream("GET", "/search/stream?u=mirapots&published=1&name=Mira+Okafor") as r:
            got = dict(_events(r))
        assert got["published"]["work"] == [] and "nothing to ask about" in got["published"]["notes"][0] and "done" in got

    def test_similar_names_need_something_in_common(self, client):
        with client.stream("GET", "/search/stream?u=mirapots&similar_names=1&name=Mira+Okafor&other=pots") as r:
            got = dict(_events(r))
        assert got["people"]["counts"] == {"fits": 1}
        s = got["similar"]
        assert "miraokafor" in [t["name"] for t in s["tried"]] and s["found"] == 2
        assert [a["key"] for a in s["accounts"]] == ["tiktok.com/miraokafor"] and s["maybe"] == []  # not Hugo's
        assert got["similar_progress"]["done"] == got["similar_progress"]["of"] == len(s["tried"])

    def test_bulk(self, client):
        assert "Many names" in client.get("/bulk").text
        with client.stream("GET", "/bulk/stream?u=@mirapots,+nobodyhere%0Amirapots") as r:
            events = _events(r)
        rows = {d["username"]: d for k, d in events if k == "name"}
        assert set(rows) == {"mirapots", "nobodyhere"} and rows["nobodyhere"]["found"] == []
        assert events[-1][0] == "done"
        many = "+".join(f"name{i}" for i in range(BULK_LIMIT + 1))
        assert client.get(f"/bulk/stream?u={many}").status_code == 400
        assert client.get("/bulk/stream?u=a/b").status_code == 400
