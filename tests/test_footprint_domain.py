"""What a domain's public records say. Every registry is a stand-in; no network."""

import asyncio
import json
import time
from datetime import datetime, timezone

import httpx
import pytest

from footprint import brand, domain_intel, lookup, pivot, store
from footprint.domain_intel import (archived, bluesky, parse_certificates, parse_rdap, registration, services,
                                    shared_host, subdomains, warnings)
from footprint.manifest import Probe, Site
from footprint.profile import Profile

NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)
DID = "did:plc:abc123"
RDAP = {"events": [{"eventAction": "registration", "eventDate": "2013-04-02T10:00:00Z"},
                   {"eventAction": "expiration", "eventDate": "2029-04-02T10:00:00Z"},
                   {"eventAction": "last changed", "eventDate": "2026-04-01T10:00:00Z"}],
        "entities": [{"roles": ["abuse"]},
                     {"roles": ["registrar"], "vcardArray": ["vcard", [["version", {}, "text", "4.0"],
                                                                       ["fn", {}, "text", "Example Registrar"]]]}],
        "nameservers": [{"ldhName": "NS2.EXAMPLE.NET."}, {"ldhName": "ns1.example.net"}]}
CERTS = [{"name_value": "harbor.coffee\n*.harbor.coffee", "not_before": "2015-01-01T00:00:00"},
         {"name_value": "old.harbor.coffee", "not_before": "2016-05-01T00:00:00"},
         {"name_value": "*.shop.harbor.coffee\nowner@mail.harbor.coffee", "not_before": "2026-05-01T00:00:00"},
         {"name_value": "old.harbor.coffee\nharbor.coffee.evil.test", "not_before": "2014-05-01T00:00:00"}]


def _world(**change):
    """A stand-in internet. ``change`` replaces one host's answer: a response, or
    something to raise."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        host, params = request.url.host, request.url.params
        name = {"dns.google": "dns", "rdap.org": "rdap", "crt.sh": "crtsh", "web.archive.org": "cdx",
                "public.api.bsky.app": "bsky"}.get(host, host)
        if name in change:
            answer = change[name](request) if callable(change[name]) else change[name]
            if isinstance(answer, Exception):
                raise answer
            return answer
        if name == "dns":
            txt = {"harbor.coffee": ["google-site-verification=abc", "v=spf1 -all"],
                   "_atproto.harbor.coffee": [f"did={DID}"]}.get(params["name"], [])
            return httpx.Response(200, json={"Status": 0, "Answer": [
                {"type": 16, "data": f'"{t}"'} for t in txt if params["type"] == "TXT"]})
        if name == "bsky":
            return httpx.Response(200, json={"handle": "harbor.coffee", "displayName": "Harbor"})
        if name == "rdap":
            return httpx.Response(200, json=RDAP) if request.url.path == "/domain/harbor.coffee" else httpx.Response(404)
        if name == "crtsh":
            return httpx.Response(200, json=CERTS)
        if name == "cdx":
            rows = {"https://twitter.com/harbor": ["20160301000000", "20210704000000"],
                    "https://harbor.coffee/": ["20140101000000"]}.get(params["url"], [])
            return httpx.Response(200, json=[["timestamp", "statuscode"]] + [[r, "200"] for r in rows] if rows else [])
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.seen = seen
    return client


class TestDNS:
    def test_services_are_named_once_and_codes_are_not_kept(self):
        found = services(["google-site-verification=SECRET", "google-site-verification=2", "MS=ms123",
                          "ZOOM_verify_x", "stripe-verification=9", "v=spf1 -all", "random"])
        assert [s["name"] for s in found] == ["Google Search Console", "Microsoft 365", "Stripe", "Zoom"]
        assert "SECRET" not in json.dumps(found)
        assert all("DNS TXT record" in s["source"] for s in found)

    @pytest.mark.asyncio
    async def test_bluesky_is_proven_only_when_both_sides_agree(self):
        async with _world() as client:
            sky = await bluesky("harbor.coffee", client)
        assert sky["proven"] and sky["handle"] == "harbor.coffee" and "_atproto.harbor.coffee" in sky["source"]
        async with _world(bsky=httpx.Response(200, json={"handle": "other.bsky.social"})) as client:
            sky = await bluesky("harbor.coffee", client)
        assert sky["handle"] == "other.bsky.social" and not sky["proven"]

    @pytest.mark.asyncio
    async def test_no_record_means_no_question_to_bluesky(self):
        async with _world() as client:
            assert await bluesky("nothing.test", client) is None
            assert {r.url.host for r in client.seen} == {"dns.google"}


@pytest.mark.asyncio
class TestRegistration:
    async def test_reads_the_dates_and_the_registrar(self):
        got = parse_rdap(RDAP, NOW)
        assert (got["registered_at"], got["expires_at"]) == ("2013-04-02", "2029-04-02")
        assert got["registrar"] == "Example Registrar" and got["age_days"] == 5017
        assert got["nameservers"] == ["ns1.example.net", "ns2.example.net"]

    async def test_a_subdomain_is_answered_by_its_parent(self):
        async with _world() as client:
            got = await registration("mail.harbor.coffee", client, NOW)
        assert got["checked"] and got["domain"] == "harbor.coffee" and got["warnings"] == []

    async def test_a_shared_host_is_not_the_brands_registration(self):
        assert shared_host("harbor.myshopify.com") == "myshopify.com" and shared_host("myshopify.com") is None
        async with _world() as client:
            got = await registration("harbor.myshopify.com", client, NOW)
            assert not got["checked"] and "myshopify.com" in got["error"] and not client.seen

    @pytest.mark.parametrize("registered,expires,codes", [
        ("2013-01-01", "2029-01-01", []), ("2026-12-01", "2027-12-01", ["new_domain"]),
        ("2013-01-01", "2027-01-20", ["expires_soon"]), ("2013-01-01", "2026-12-01", ["expires_soon"])])
    async def test_warnings(self, registered, expires, codes):
        facts = {"registration": dict(checked=True, domain="a.test", registered_at=registered, expires_at=expires)}
        assert [w["code"] for w in warnings(facts, NOW)] == codes

    async def test_an_unanswered_registry_warns_about_nothing(self):
        assert warnings({"registration": {"checked": False}}, NOW) == warnings({}, NOW) == []


@pytest.mark.asyncio
class TestSubdomains:
    async def test_the_list_is_deduped_newest_first_without_the_domain_or_people(self):
        got = parse_certificates(json.dumps(CERTS), "harbor.coffee")
        assert [n["name"] for n in got["names"]] == ["shop.harbor.coffee", "old.harbor.coffee"]
        assert got["total"] == 2 and got["first_certificate"] == "2014-05-01"

    async def test_it_shows_fifty_and_counts_them_all(self):
        many = [{"name_value": f"h{i}.a.test", "not_before": "2020-01-01"} for i in range(80)]
        got = parse_certificates(json.dumps(many), "a.test")
        assert len(got["names"]) == 50 and got["total"] == 80

    async def test_a_second_try_then_the_last_good_answer(self):
        conn = store.connect(":memory:")
        tries = iter([httpx.Response(502), httpx.Response(200, json=CERTS)])
        async with _world(crtsh=lambda r: next(tries)) as client:
            assert (await subdomains("harbor.coffee", client, conn, pause=0))["total"] == 2
            again = await subdomains("harbor.coffee", client, conn, pause=0)  # same day: not asked
            assert again["total"] == 2 and again["saved_at"] is None
        conn.execute("UPDATE domain_facts SET at = ?", (time.time() - 5 * 86400,))
        async with _world(crtsh=httpx.Response(502)) as client:
            old = await subdomains("harbor.coffee", client, conn, pause=0)
            assert old["checked"] and old["total"] == 2 and old["saved_at"]
            none = await subdomains("other.test", client, conn, pause=0)
            assert not none["checked"] and "didn't answer" in none["error"]


@pytest.mark.asyncio
class TestArchive:
    async def test_x_is_looked_for_under_its_old_name_too(self):
        async with _world() as client:
            got = await archived("https://x.com/harbor", client)
        assert (got["first_seen"], got["last_seen"], got["months"]) == ("2016-03-01", "2021-07-04", 2)
        assert got["archive_url"] == "https://web.archive.org/web/20210704000000/https://twitter.com/harbor"

    async def test_never_saved_is_not_the_same_as_not_asked(self):
        async with _world() as client:
            assert (await archived("https://a.test/", client))["checked"] is True
        async with _world(cdx=httpx.ConnectTimeout("slow")) as client:
            assert (await archived("https://a.test/", client))["checked"] is False


def _site(key, url):
    return Site(key=key, name=key, profile_url=url, probes=[Probe(
        source="whatsmyname", id=key, url=url, found_codes=(200,), found_text=("profile",),
        missing_codes=(404,), missing_text=("No such user",))])


SITES = {s.key: s for s in [_site("x.com", "https://x.com/{account}"),
                            _site("bsky.app", "https://bsky.app/profile/{account}")]}


@pytest.mark.asyncio
class TestTogether:
    async def _all(self, domain, client):
        got = {}

        async def tell(part, facts):
            got[part] = facts
        tasks = domain_intel.start(domain, client, tell)
        if tasks:
            await asyncio.wait(tasks.values())
        return got

    async def test_one_broken_registry_spoils_nothing_else(self):
        async with _world(rdap=RuntimeError("surprise")) as client:
            got = await self._all("harbor.coffee", client)
        assert {k: v["checked"] for k, v in got.items()} == {
            "dns": True, "registration": False, "archive": True, "subdomains": True}

    @pytest.mark.parametrize("name", ["localhost", "127.0.0.1", "", "a b.com", "x" * 80 + ".com"])
    async def test_only_public_names_are_asked_about(self, name):
        async with _world() as client:
            assert await self._all(name, client) == {} and not client.seen

    async def _report(self, conn=None, **change):
        page = '<meta name="generator" content="Thing"><a href="https://x.com/harbor">X</a>'
        change = {"harbor.coffee": httpx.Response(200, text=page), "x.com": httpx.Response(404, text="No such user"),
                  "bsky.app": httpx.Response(200, text="profile")} | change
        async with _world(**change) as client:
            return [e async for e in brand.run("Harbor", ["harbor"], "harbor.coffee", SITES, client, conn)]

    async def test_a_report_recovers_a_dead_link_and_counts_the_vouched_for_account(self):
        events = await self._report()
        report = dict(events)["report"]
        rows = {(r["site"], r["username"]): r for r in report["rows"]}
        assert rows["x.com", "harbor"]["status"] == "dead_link"
        assert "20210704" in rows["x.com", "harbor"]["archive"]["archive_url"]
        assert rows["bsky.app", "harbor.coffee"]["status"] == "confirmed"
        assert rows["bsky.app", "harbor.coffee"]["evidence"] == ["Your domain's own DNS record names this account"]
        titles = [f["title"] for f in report["findings"]]
        assert "Your domain proves your Bluesky account, @harbor.coffee" in titles
        assert {d["part"] for k, d in events if k == "domain"} == {
            "dns", "registration", "archive", "subdomains", "technology"}
        assert "page" not in report["website"] and "headers" not in report["website"]

    async def test_a_slow_certificate_log_arrives_after_the_report_and_is_saved(self, monkeypatch):
        release = asyncio.Event()

        async def slow(domain, client):
            await release.wait()
            return parse_certificates(json.dumps(CERTS), domain)
        monkeypatch.setattr(domain_intel, "_crtsh", slow)
        conn = store.connect(":memory:")
        order = []
        page = httpx.Response(200, text="<p>hello</p>")
        async with _world(**{"harbor.coffee": page}) as client:
            async for kind, data in brand.run("Harbor", ["harbor"], "harbor.coffee", SITES, client, conn):
                if kind == "report":
                    order.append("report")
                    assert "subdomains" not in store.load_report(conn, data["id"])["domain"]
                    report_id = data["id"]
                    release.set()
                elif kind == "domain" and data["part"] == "subdomains":
                    order.append("subdomains")
        assert order == ["report", "subdomains"]
        assert store.load_report(conn, report_id)["domain"]["subdomains"]["total"] == 2

    async def test_a_lookup_reads_the_domain_and_keeps_nothing(self):
        conn = store.connect(":memory:")
        async with _world() as client:
            events = [e async for e in lookup.run("ana@harbor.coffee", SITES, client, conn=conn)]
            to_registries = [str(r.url) for r in client.seen if r.url.host in (
                "rdap.org", "crt.sh", "web.archive.org", "dns.google", "public.api.bsky.app")]
        assert events[0][0] == "kind" and events[-1][0] == "done"
        assert len([1 for k, _ in events if k == "domain"]) == 4
        assert to_registries and not any("ana" in u for u in to_registries)
        assert conn.execute("SELECT COUNT(*) FROM domain_facts").fetchone()[0] == 0

    async def test_webmail_is_never_asked_about(self):
        async with _world() as client:
            events = [e async for e in lookup.run("ana@gmail.com", SITES, client)]
            assert not {"rdap.org", "crt.sh", "web.archive.org"} & {r.url.host for r in client.seen}
        assert "domain" not in dict(events)

    async def test_a_personal_sites_record_joins_its_bluesky_account_on_the_map(self, monkeypatch):
        async def page(url, web, kinds=()):
            return pivot.pagefetch.Page(url="https://harbor.coffee/", text="<title>Harbor Coffee</title>")
        monkeypatch.setattr(pivot.pagefetch, "get", page)
        me = Profile(site="x.com", name="X", username="harbor", url="https://x.com/harbor",
                     display_name="Harbor Coffee", links=["https://harbor.coffee"])
        async with _world(**{"bsky.app": httpx.Response(200, text="profile")}) as client:
            p = pivot.Pivot([me], SITES, client, web=client)
            [e async for e in p.run()]
        edge, = [e for e in p.graph()["edges"] if e["target"] == "bsky.app/harbor.coffee"]
        assert edge["kind"] == "atproto_dns" and "_atproto.harbor.coffee" in edge["reason"]
