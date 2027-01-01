"""Wikidata as a second opinion, and a big platform's "no such account" double-checked."""

from datetime import datetime, timezone

import httpx
import pytest

from footprint import check, watchlist, wikidata
from footprint.brand import Website, build, jsonld
from footprint.manifest import HONEST_AGENT, USER_AGENT, Probe, Site, agent_for
from footprint.profile import Profile

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _claim(value, rank="normal", **extra):
    return {"rank": rank, "mainsnak": {"datavalue": {"value": value}}} | extra


def _entity(id_="Q1", site="https://www.harbor.coffee/", **claims):
    return {"id": id_, "labels": {"en": {"value": "Harbor Coffee"}}, "descriptions": {"en": {"value": "coffee roaster"}},
            "aliases": {"en": [{"value": "Harbor Roasters"}]},
            "claims": {"P856": [_claim(site)]} | {k: v if isinstance(v, list) else [_claim(v)] for k, v in claims.items()}}


def _client(*entities, hits=True):
    def handler(request):
        if request.url.params["action"] == "wbsearchentities":
            return httpx.Response(200, json={"search": [{"id": e["id"]} for e in entities] if hits else []})
        return httpx.Response(200, json={"entities": {e["id"]: e for e in entities}})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestWikidata:
    @pytest.fixture(autouse=True)
    def contact(self, monkeypatch):
        monkeypatch.setenv("FOOTPRINT_CONTACT", "https://harbor.test/contact")

    @pytest.mark.asyncio
    async def test_it_is_off_until_there_is_a_contact_to_give(self, monkeypatch, tmp_path):
        agents = []

        def handler(request):
            agents.append(request.headers["user-agent"])
            return httpx.Response(200, json={"search": []})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await wikidata.find("Harbor", "harbor.coffee", client)
            assert set(agents) == {"Footprint/2.0 (https://harbor.test/contact)"}
            monkeypatch.delenv("FOOTPRINT_CONTACT")
            monkeypatch.setenv("FOOTPRINT_HOME", str(tmp_path))
            agents.clear()
            got = await wikidata.find("Harbor", "harbor.coffee", client)
        assert not got["checked"] and agents == []

    @pytest.mark.asyncio
    async def test_only_an_entry_with_the_brands_own_website_counts(self):
        namesake = _entity("Q1", "https://harborcoffee.test", P2003="wrongharbor")
        a_part = _entity("Q2", "https://harbor.coffee/academy", P2003="harboracademy")
        theirs = _entity("Q3", P2003="harborcoffee", P571={"time": "+1998-00-00T00:00:00Z"})
        async with _client(namesake, a_part, theirs) as client:
            got = await wikidata.find("Harbor Coffee", "harbor.coffee", client)
        assert got["id"] == "Q3" and got["founded"] == "1998" and got["aliases"] == ["Harbor Roasters"]
        assert [(a["site"], a["username"]) for a in got["accounts"]] == [("instagram.com", "harborcoffee")]
        async with _client(namesake, a_part) as client:
            got = await wikidata.find("Harbor Coffee", "harbor.coffee", client)
        assert got["checked"] and got["id"] is None

    @pytest.mark.asyncio
    async def test_no_answer_is_not_no_entry(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as client:
            got = await wikidata.find("Harbor Coffee", "harbor.coffee", client)
        assert not got["checked"] and got["accounts"] == []

    def test_old_withdrawn_repeated_and_odd_values_are_left_out(self):
        got = wikidata.accounts(_entity(
            P2002=[_claim("Harbor"), _claim("harbor"), _claim("oldharbor", qualifiers={"P582": [{}]}),
                   _claim("nope", rank="deprecated"), _claim("a/../b")],
            P12361="harborcoffee.bsky.social", P4264="harbor-coffee", P2013="100064"))
        assert [(a["site"], a["username"]) for a in got] == [
            ("x.com", "Harbor"), ("bsky.app", "harborcoffee"), ("linkedin.com", "company/harbor-coffee")]


def _result(site, status, username="harbor"):
    return dict(site=site, name=site, username=username, url=f"https://{site}/{username}", status=status,
                confidence="confirmed" if status != "unclear" else "", reason="a bot check", big=True)


SITES = {k: Site(key=k, name=k, profile_url=f"https://{k}/{{account}}", probes=[])
         for k in ("instagram.com", "x.com", "youtube.com", "tiktok.com")}


class TestReport:
    WEBSITE = Website(url="https://harbor.coffee/", domain="harbor.coffee")
    LISTED = dict(checked=True, id="Q3", url="https://www.wikidata.org/wiki/Q3", error=None, accounts=[
        dict(site=s, username="harbor", url=f"https://{s}/harbor") for s in ("instagram.com", "x.com", "tiktok.com")])

    def _build(self, *results, listed=LISTED, profiles=(), website=WEBSITE):
        report = build("Harbor", ["harbor"], website, list(results), {(p.site, p.username): p for p in profiles},
                       now=NOW, listed_on=listed, sites=SITES)
        return {r["site"]: r for r in report["rows"]}, {f["title"]: f["detail"] for f in report["findings"]}

    def test_a_listed_account_is_never_free_to_claim(self):
        rows, findings = self._build(_result("instagram.com", "not_found"))
        assert rows["instagram.com"]["status"] == "unknown" and "Free to claim" not in findings
        assert "Wikidata" in findings["instagram.com: two sources disagree about @harbor"]
        rows, findings = self._build(_result("instagram.com", "not_found"), listed=None)
        assert rows["instagram.com"]["status"] == "free" and "Free to claim" in findings

    def test_wikidata_makes_it_probable_never_certain(self):
        stranger = Profile(site="tiktok.com", name="TikTok", username="harbor", url="https://tiktok.com/harbor")
        rows, _ = self._build(_result("tiktok.com", "found"), _result("x.com", "unclear"), profiles=[stranger])
        assert [rows[s]["status"] for s in ("tiktok.com", "x.com")] == ["probably", "probably"]
        assert "Listed as an official account on Wikidata" in rows["tiktok.com"]["evidence"]

    def test_an_account_only_wikidata_names_keeps_no_details_when_tracked(self):
        """The handle may have changed hands since: that would be a stranger's bio."""
        stranger = Profile(site="tiktok.com", name="TikTok", username="harbor", url="https://tiktok.com/harbor",
                           display_name="Joanna", bio="Knitting")
        rows, _ = self._build(_result("tiktok.com", "found"), profiles=[stranger])
        assert rows["tiktok.com"]["named_only"]
        kept = watchlist.snapshot(dict(website={}, rows=list(rows.values())))
        assert kept["accounts"]["tiktok.com/harbor"]["status"] == "named"
        assert "Knitting" not in str(kept) and "Joanna" not in str(kept)

    def test_the_brands_own_profile_can_name_an_account_too(self):
        channel = Profile(site="youtube.com", name="YouTube", username="harbor", url="https://youtube.com/harbor",
                          links=["https://harbor.coffee", "https://instagram.com/harbor"])
        rows, findings = self._build(_result("youtube.com", "found"), _result("instagram.com", "not_found"),
                                     listed=None, profiles=[channel])
        assert rows["instagram.com"]["status"] == "unknown"
        assert "Linked from your YouTube profile" in rows["instagram.com"]["evidence"]

    def test_a_stranger_linking_to_the_website_cant_vouch_for_others(self):
        """Anyone can link to harbor.coffee. Only a profile it links to as well speaks for it."""
        fake = Profile(site="youtube.com", name="YouTube", username="harbor", url="https://youtube.com/harbor",
                       links=["https://harbor.coffee", "https://x.com/harbor"])
        asked = [_result("youtube.com", "found"), _result("x.com", "found")]
        also = Profile(site="x.com", name="X", username="harbor", url="https://x.com/harbor", display_name="Joanna",
                       created_at="2026-12-01T00:00:00+00:00")
        rows, _ = self._build(*asked, listed=None, profiles=[fake, also])
        assert rows["x.com"]["status"] == "possibly"
        trusted = Website(url="https://harbor.coffee/", domain="harbor.coffee", profiles=[
            dict(site="youtube.com", username="harbor", url="https://youtube.com/harbor", how="link")])
        rows, _ = self._build(*asked, listed=None, profiles=[fake, also], website=trusted)
        assert rows["x.com"]["status"] == "probably"

    def test_an_account_only_named_isnt_offered_as_sameas(self):
        rows, _ = self._build(_result("x.com", "unclear"))
        report = build("Harbor", ["harbor"], Website(url="https://harbor.coffee/", domain="harbor.coffee"),
                       [_result("x.com", "unclear")], {}, listed_on=self.LISTED)
        assert rows["x.com"]["named_only"] and report["same_as"] == []

    def test_an_address_cant_break_out_of_the_sameas_block(self):
        block = jsonld("Harbor </script>", "https://harbor.coffee", ["https://x.com/a</script><script>alert(1)</script>"])
        assert block.count("</script>") == 1 and block.count("<script") == 1

    def test_gaps_in_the_entry_are_pointed_out(self):
        channel = Profile(site="youtube.com", name="YouTube", username="harbor", url="https://youtube.com/harbor",
                          links=["https://harbor.coffee"])
        _, findings = self._build(_result("youtube.com", "found"), profiles=[channel])
        assert "youtube.com (@harbor)" in findings["Not on your Wikidata entry"]

    def test_a_website_that_couldnt_be_read_isnt_said_to_leave_things_out(self):
        unread = Website(url="https://harbor.coffee/", domain="harbor.coffee", error="The website answered 403")
        _, findings = self._build(_result("x.com", "unclear"), website=unread)
        assert "These may be yours: worth a look" in findings and "Probably yours, but not on your website" not in findings


class TestDoubtedNo:
    PROBE = Probe(source="whatsmyname", id="whatsmyname:IG", url="https://www.instagram.com/{account}/",
                  found_codes=(200,), found_text=("a profile",), missing_codes=(200,), missing_text=("nobody",),
                  known=("gone", "famous"))
    SITE = Site(key="instagram.com", name="Instagram", profile_url="https://www.instagram.com/{account}/", probes=[PROBE])

    async def _ask(self, exists, site=SITE, times=1, other="nobody"):
        asked = []

        def handler(request):
            asked.append(request.url.path.strip("/"))
            return httpx.Response(200, text="a profile" if asked[-1] in exists else other if asked[-1] != "harbor"
                                  else "nobody")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(times):
                r = await check.check_twice(site, self.PROBE, "harbor", client)
        return r, asked

    @pytest.mark.asyncio
    async def test_a_site_that_says_no_to_everyone(self):
        r, asked = await self._ask(())
        assert r.status == "unclear" and "well-known accounts" in r.reason
        assert asked == ["harbor", "gone", "famous"]

    @pytest.mark.asyncio
    async def test_a_site_that_still_sees_real_accounts_is_believed_and_not_asked_again(self):
        r, asked = await self._ask(("famous",), times=2)
        assert (r.status, r.confidence) == ("not_found", "confirmed")
        assert asked == ["harbor", "gone", "famous", "harbor"]

    @pytest.mark.asyncio
    async def test_no_clear_second_answer_means_unclear(self):
        r, _ = await self._ask((), other="something else")
        assert r.status == "unclear" and "double-checked" in r.reason

    @pytest.mark.asyncio
    async def test_small_sites_arent_asked_twice(self):
        small = Site(key="small.test", name="Small", profile_url="https://small.test/{account}", probes=[self.PROBE])
        r, asked = await self._ask((), site=small)
        assert r.status == "not_found" and asked == ["harbor"]


def test_instagram_is_told_who_is_asking():
    assert agent_for("https://www.instagram.com/harbor/") == HONEST_AGENT
    assert agent_for("https://x.com/harbor") == USER_AGENT
