"""Following the links people publish: which count, which don't, and where
Footprint refuses to go."""

import asyncio
import socket

import httpx
import pytest

from footprint import match, pagefetch, pivot
from footprint.manifest import Probe, Site
from footprint.profile import Profile, account_key


def _site(key, url, name, **more):
    probe = Probe(source="whatsmyname", id=f"whatsmyname:{key}", url=url, found_codes=(200,),
                  found_text=("og:title",), missing_codes=(404,), missing_text=("No such user",))
    return Site(key=key, name=name, profile_url=url, probes=[probe], **more)


SITES = {s.key: s for s in [
    _site("instagram.com", "https://www.instagram.com/{account}/", "Instagram"),
    _site("tiktok.com", "https://www.tiktok.com/@{account}", "TikTok"),
    _site("x.com", "https://x.com/{account}", "X (Twitter)"),
    _site("pinterest.com", "https://www.pinterest.com/{account}/", "Pinterest"),
    _site("linktr.ee", "https://linktr.ee/{account}", "Linktree"),
    _site("news.test", "https://news.test/user?id={account}", "News"),
    _site("adult.test", "https://adult.test/{account}", "Adult", nsfw=True),
]}


def _p(site="instagram.com", username="marisol.cooks", name=None, **more):
    return Profile(site=site, name=name or SITES[site].name, username=username,
                   url=SITES[site].profile_for(username), **more)


def _page(*links, rel_me=(), same_as=(), head="", title="A page"):
    marked = "".join(f'<a rel="me" href="{u}">me</a>' for u in rel_me)
    ld = ('<script type="application/ld+json">{"@type":"Person","sameAs":['
          + ",".join(f'"{u}"' for u in same_as) + "]}</script>") if same_as else ""
    return (f'<html><head><meta property="og:title" content="{title}">{ld}{head}</head><body>{marked}'
            + "".join(f'<a href="{u}">x</a>' for u in links) + "</body></html>")


async def _run(found, web: dict, **more):
    """Pivot with ``web`` as the whole internet: address -> page text."""
    seen = []

    def handler(request):
        url = str(request.url).rstrip("/")
        seen.append(url)
        answer = web.get(url)
        if isinstance(answer, httpx.Response):
            return answer
        kind = "application/rss+xml" if answer and "<rss" in answer else "text/html"
        return httpx.Response(200, text=answer, headers={"content-type": kind}) if answer \
            else httpx.Response(404, text="No such user")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = pivot.Pivot(found, SITES, client, web=client, **more)
        events = [e async for e in p.run()]
    return p, events, seen


# ---------------------------------------------------------- safe addresses --

class TestSafeAddresses:
    @pytest.mark.parametrize("address", [
        "127.0.0.1", "10.1.2.3", "192.168.1.1", "172.16.0.9", "169.254.169.254", "100.64.0.1", "0.0.0.0",
        "224.0.0.1", "::1", "fe80::1%en0", "fd00::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::",
        "nonsense"])
    def test_private_addresses_are_refused(self, address):
        assert not pagefetch.is_public(address)

    @pytest.mark.parametrize("address", ["93.184.216.34", "2606:4700::1111", "64:ff9b::5db8:d822"])
    def test_public_ones_are_fine(self, address):
        assert pagefetch.is_public(address)

    @pytest.mark.parametrize("url", [
        "file:///etc/passwd", "ftp://a.example/", "http://localhost/", "http://127.0.0.1/", "http://[::1]/",
        "http://printer.local/", "http://a.example:8010/", "http://user:pw@a.example/", "http://router/",
        "javascript:alert(1)", "http://[bad/", ""])
    def test_only_plain_web_addresses(self, url):
        assert not pagefetch.allowed(url)

    def test_ordinary_addresses(self):
        assert pagefetch.allowed("https://marisol.kitchen/about") and pagefetch.allowed("http://a.example:80/")

    @pytest.mark.asyncio
    async def test_a_name_that_leads_to_this_computer_is_never_connected_to(self, monkeypatch):
        """The real client against a real local server: a public-looking name
        whose answer is 127.0.0.1, alone or beside a public address."""
        reached = []

        async def serve(reader, writer):
            reached.append(await reader.read(100))
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/html\r\ncontent-length: 6\r\n\r\nsecret")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        answers = ["127.0.0.1"]

        async def lookup(host, *_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in answers]

        monkeypatch.setattr(loop, "getaddrinfo", lookup)
        monkeypatch.setattr(pagefetch, "allowed", lambda url: True)  # only the last guard is left
        try:
            async with pagefetch.client() as web:
                for answers in (["127.0.0.1"], ["93.184.216.34", "127.0.0.1"]):
                    got = await pagefetch.get(f"http://innocent.example:{port}/", web)
                    assert got.error and not got.text
                assert not reached
                # The same request gets through once the guard is told it's fine:
                # so it was the guard that stopped it.
                answers = ["127.0.0.1"]
                monkeypatch.setattr(pagefetch, "is_public", lambda a: True)
                assert (await pagefetch.get(f"http://innocent.example:{port}/", web)).text == "secret"
        finally:
            server.close()

    @pytest.mark.asyncio
    async def test_a_redirect_inwards_is_refused(self):
        def handler(request):
            assert request.url.host == "a.example"
            return httpx.Response(302, headers={"location": "http://192.168.1.1/admin"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as web:
            assert "Not a public web address" in (await pagefetch.get("https://a.example/", web)).error

    @pytest.mark.asyncio
    async def test_a_bot_check_is_left_alone(self):
        wall = lambda r: httpx.Response(200, html="<p>cf-browser-verification</p>")  # noqa: E731
        async with httpx.AsyncClient(transport=httpx.MockTransport(wall)) as web:
            assert "Cloudflare" in (await pagefetch.get("https://a.example/", web)).error


# --------------------------------------------------------- whose page is it --

def _read(url, text, *linked_from):
    page = pivot.Page(url, pivot.link_page(url), list(linked_from))
    pivot._read(page, text)
    pivot._judge_owner(page, list(linked_from))
    return page, [(lead.site, lead.username, lead.how) for lead in pivot.leads_on(page, list(linked_from), SITES)]


class TestWhosePage:
    def test_everything_on_a_link_page_counts_but_its_own_footer(self):
        page, leads = _read("https://linktr.ee/marisol", _page(
            "https://www.tiktok.com/@reyes.eats", "https://x.com/mreyes", "https://www.instagram.com/linktr.ee/",
            "https://x.com/linktree"), _p())
        assert page.whose == "hub"
        assert leads == [("tiktok.com", "reyes.eats", "link"), ("x.com", "mreyes", "link")]

    def test_a_site_with_their_name(self):
        page, leads = _read("https://marisol.kitchen", _page(
            "https://x.com/friend_one", "https://x.com/friend_two", "https://www.pinterest.com/reyes/",
            rel_me=["https://www.tiktok.com/@reyes.eats"]), _p())
        assert page.whose == "named"
        # Two X accounts: no telling which is theirs. One on Pinterest: theirs.
        assert leads == [("tiktok.com", "reyes.eats", "rel=me"), ("pinterest.com", "reyes", "link")]

    def test_an_employers_page_gives_only_what_is_marked_or_named_theirs(self):
        page, leads = _read("https://bigpaper.example/staff/reyes", _page(
            "https://www.instagram.com/marisol.cooks/", "https://x.com/bigpaper", "https://x.com/marisol_cooks",
            same_as=["https://www.tiktok.com/@bigpaper"]), _p())
        assert page.whose == "links_back"
        assert leads == [("instagram.com", "marisol.cooks", "link"), ("x.com", "marisol_cooks", "link")]

    def test_a_page_with_no_tie_to_them_gives_nothing(self):
        page, leads = _read("https://bigpaper.example", _page("https://x.com/bigpaper"), _p())
        assert page.whose == "unknown" and leads == []

    def test_a_short_name_inside_a_long_one_is_not_a_match(self):
        page, _ = _read("https://johnsonnews.example", _page(), _p(username="john"))
        assert page.whose == "unknown"

    def test_posts_and_the_link_pages_own_menu_are_not_accounts(self):
        _, leads = _read("https://linktr.ee/marisol", _page(
            "https://x.com/somebody/status/123", "https://www.tiktok.com/@somebody/video/9",
            "https://linktr.ee/marketplace", "https://x.com/trends"), _p())
        assert leads == []

    def test_a_username_after_a_question_mark(self):
        _, leads = _read("https://linktr.ee/marisol", _page(
            "https://news.test/item?id=42", "https://news.test/user?id=mreyes"), _p())
        assert leads == [("news.test", "mreyes", "link")]

    def test_share_buttons_and_adult_sites_are_not_accounts(self):
        _, leads = _read("https://linktr.ee/marisol", _page(
            "https://x.com/intent/tweet?u=1", "https://adult.test/marisol"), _p())
        assert leads == []


class TestFeeds:
    def test_times_in_rss_and_atom(self):
        rss = "<rss><item><pubDate>Tue, 03 Mar 2026 09:15:00 -0500</pubDate></item></rss>"
        atom = "<feed><updated>2026-01-01T01:01:01Z</updated><entry><published>2026-03-03T14:15:00Z</published></entry></feed>"
        assert pivot.feed_times(rss) == pivot.feed_times(atom) == ["2026-03-03T14:15:00+00:00"]

    def test_date_only_posts_say_nothing_about_the_hour(self):
        assert pivot.feed_times("<item><pubDate>Tue, 03 Mar 2026 00:00:00 +0000</pubDate></item>") == []
        assert pivot.feed_times("<item><pubDate>last week</pubDate></item>") == []


# ------------------------------------------------------------------ the run --

@pytest.mark.asyncio
class TestRun:
    async def test_a_link_page_leads_to_another_username(self):
        ig = _p(links=["https://linktr.ee/marisol"])
        p, events, _ = await _run([ig], {
            "https://linktr.ee/marisol": _page("https://www.tiktok.com/@reyes.eats",
                                               "https://www.instagram.com/marisol.cooks"),
            "https://www.tiktok.com/@reyes.eats": _page(title="Marisol Reyes")}, name="marisol.cooks")
        assert [k for k, _ in events] == ["pivot_start", "pivot_result", "pivot_details"]
        result = events[1][1]
        assert result["key"] == "tiktok.com/reyes.eats" and result["status"] == "found"
        assert result["discovered_via"] == {"from_site": "Linktree", "via_url": "https://linktr.ee/marisol",
                                            "how": "link", "hop": 1}
        g = p.graph()
        kinds = {(e["source"], e["target"]): e["kind"] for e in g["edges"]}
        assert kinds[("instagram.com/marisol.cooks", "page:linktr.ee/marisol")] == "direct_link"
        assert kinds[("page:linktr.ee/marisol", "tiktok.com/reyes.eats")] == "hub_transitive"
        assert kinds[("name:marisol.cooks", "instagram.com/marisol.cooks")] == "handle_reuse"
        assert all(e["reason"] and e["weight"] for e in g["edges"])
        ids = {n["id"] for n in g["nodes"]}
        assert all(e["source"] in ids and e["target"] in ids for e in g["edges"])

    async def test_links_both_ways_with_rel_me_are_a_proof(self):
        ig = _p(links=["https://marisol.kitchen"])
        p, _, _ = await _run([ig], {"https://marisol.kitchen": _page(rel_me=[ig.url])})
        assert "rel_me_bidirectional" in {e["kind"] for e in p.graph()["edges"]}
        assert ig.verified_proofs[0]["target"] == "marisol.kitchen"

    async def test_an_ordinary_link_back_is_not_a_proof(self):
        ig = _p(links=["https://marisol.kitchen"])
        p, _, _ = await _run([ig], {"https://marisol.kitchen": _page(ig.url)})
        assert not ig.verified_proofs and "rel_me_bidirectional" not in {e["kind"] for e in p.graph()["edges"]}

    async def test_only_one_step(self):
        ig = _p(links=["https://www.tiktok.com/@second"])
        _, _, seen = await _run([ig], {
            "https://www.tiktok.com/@second": _page(title="Second").replace(
                "</head>", '<meta property="og:description" content="https://x.com/third"></head>'),
            "https://x.com/third": _page()})
        assert "https://www.tiktok.com/@second" in seen and "https://x.com/third" not in seen

    async def test_accounts_the_search_asked_about_are_not_asked_again(self):
        ig = _p(links=["https://x.com/marisol.cooks"])
        p, events, seen = await _run([ig], {}, asked={account_key("x.com", "marisol.cooks"): "unclear"})
        assert events == [] and seen == []
        (node,) = [n for n in p.graph()["nodes"] if n["id"] == "x.com/marisol.cooks"]
        assert node["status"] == "unclear"

    async def test_strangers_links_are_left_alone_when_the_person_is_clear(self):
        link = "https://marisol.kitchen"
        ig = _p(display_name="Marisol Reyes", links=[link, "https://www.tiktok.com/@marisol.cooks"])
        tt = _p("tiktok.com", display_name="Marisol Reyes", links=[link])
        stranger = _p("pinterest.com", display_name="M. Smith", links=["https://x.com/msmith"])
        _, _, seen = await _run([ig, tt, stranger], {})
        assert not any("msmith" in u for u in seen)

    async def test_a_strangers_link_page_is_left_alone_when_others_possibly_match(self):
        link = "https://marisol.kitchen"
        ig = _p(display_name="Marisol Reyes", links=[link])
        tt = _p("tiktok.com", display_name="Marisol Reyes", links=[link])
        page = _p("linktr.ee", display_name="Mari's cars")
        assert match.score(ig, tt).band == "possibly"
        _, _, seen = await _run([ig, tt, page], {})
        assert link in seen and not any("linktr.ee" in u for u in seen)

    async def test_a_page_that_refuses_is_reported(self):
        p, events, _ = await _run([_p(links=["https://marisol.kitchen"])],
                                  {"https://marisol.kitchen": httpx.Response(403)})
        assert [k for k, _ in events] == ["pivot_start"]
        (page,) = [n for n in p.graph()["nodes"] if n["kind"] == "page"]
        assert "refused" in page["note"]

    async def test_the_limits(self):
        many = [f"https://x.com/person{i}" for i in range(40)]
        sites = [f"https://site{i}.example" for i in range(20)]
        p, events, seen = await _run([_p(links=many + sites)], {})
        assert len(p.pages) == pivot.MAX_PIVOT_PAGES
        assert sum(k == "pivot_result" for k, _ in events) == pivot.MAX_ROUND2_CHECKS

    async def test_nothing_to_follow_is_silent(self):
        _, events, seen = await _run([_p()], {})
        assert events == [] and seen == []

    async def test_a_blog_gives_post_times_and_published_addresses(self):
        ig = _p(links=["https://marisol.kitchen"])
        feed = '<link rel="alternate" type="application/rss+xml" href="/feed.xml">'
        p, _, _ = await _run([ig], {
            "https://marisol.kitchen": _page("mailto:hi@marisol.kitchen?subject=x", head=feed),
            "https://marisol.kitchen/feed.xml": "<rss><item><pubDate>Tue, 03 Mar 2026 09:15:00 GMT</pubDate></item></rss>"})
        assert p.blog_times([ig.key]) == ["2026-03-03T09:15:00+00:00"]
        assert p.blog_times(["x.com/someone"]) == []
        assert next(n for n in p.graph()["nodes"] if n["kind"] == "page")["emails"] == ["hi@marisol.kitchen"]


def test_one_account_has_one_key():
    assert account_key("bsky.app", "Orla.bsky.social") == account_key("bsky.app", "orla") == "bsky.app/orla"
    assert account_key("x.com", "@Orla") == "x.com/orla" != account_key("x.com", "orla2")


def test_two_accounts_on_one_site_are_both_scored():
    a = _p(links=["https://www.instagram.com/marisol.bakes/"])
    b = _p(username="marisol.bakes")
    assert match.assess([a, b])["profiles"][b.key]["score"] == 40
