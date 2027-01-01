"""Podcasts by or about somebody: a name alone is never proof."""

import asyncio
import json
import time
from datetime import datetime, timezone

import httpx
import pytest

from footprint import podcasts
from footprint.brand import Website, build
from footprint.podcasts import Person, Show, judge, judge_brand
from footprint.profile import Profile

WHO = Person("anaruiz", ["Ana Ruiz"], ["ruizbakes"], {"x.com/anaruiz": "X"},
             {"anaruiz.example": "X", "bigbank.example": "X"})


def _show(author="Ana Ruiz", title="Slow Bread", feed="https://feeds.example/1", **more):
    return Show(title=title, author=author, url="https://podcasts.apple.com/1", feed=feed, **more)


def _feed(about="", *episodes):
    items = "".join(f"<item><title>{t}</title><description><![CDATA[{d}]]></description>"
                    "<pubDate>Tue, 03 Mar 2026 08:00:00 +0000</pubDate><link>https://feeds.example/e</link></item>"
                    for t, d in episodes)
    return f"<rss><channel><title>Show</title><description>{about}</description>{items}</channel></rss>"


class TestPerson:
    @pytest.mark.parametrize("author, feed, role", [
        ("Ana Ruiz", _feed("More at https://anaruiz.example/shop"), "host"),
        ("Ana Ruiz: baker and author", _feed("https://twitter.com/x https://x.com/AnaRuiz"), "host"),
        ("Tom Bell & Ana Ruiz", _feed("", ("One", "https://www.x.com/anaruiz?s=20")), "host"),
        ("anaruiz", _feed("anaruiz.example"), "host"),
        ("Ana R.", _feed("anaruiz.example"), "host"),          # an initial, but with proof
        ("Ana R.", _feed("Bread"), ""),                        # an initial alone is dropped
        ("Ana Ruiz", _feed("Bread, from somebody else"), "name"),
        ("Ana Ruiz", None, "name"),
        ("Tom Bell, talking to stars like Ana Ruiz", _feed("Hello"), ""),
        ("Tom Bell", _feed("Hello"), ""),
    ])
    def test_role(self, author, feed, role):
        assert judge(_show(author), feed, WHO).role == role

    @pytest.mark.parametrize("notes, counts", [
        ("Guest: https://x.com/anaruiz.", True),
        ("Guest: https://anaruiz.example", True),
        ("Follow Ana Ruiz, @anaruiz", True),
        ("Follow @anaruiz", False),                 # could be anybody with that username
        ("https://x.com/anaruizfan", False),
        ("https://notx.com/anaruiz", False),
        ("https://anaruiz.example.org", False),
        ("Sponsored by https://bigbank.example", False),   # where they work isn't them
        ("We talk about Ana Ruiz", False),
    ])
    def test_mentions_need_something_of_theirs(self, notes, counts):
        show = judge(_show("Tom Bell"), _feed("", ("Ep 1", "nothing"), ("Ep 2", notes)), WHO)
        assert (show.role == "mentioned") is counts
        assert [e["title"] for e in show.found_in] == (["Ep 2"] if counts else [])
        if counts:
            assert show.found_in[0]["at"] == "2026-03-03" and show.why

    def test_what_is_known_comes_from_their_own_accounts(self):
        them = [Profile(site="x.com", name="X", username="anaruiz", url="https://x.com/anaruiz", display_name="Ana Ruiz",
                        links=["https://anaruiz.example", "https://github.com/ruizbakes", "https://ana.myshopify.com"]),
                Profile(site="github.com", name="GitHub", username="ruizbakes", url="https://github.com/ruizbakes",
                        display_name="ruizbakes")]
        who = podcasts.person("anaruiz", them, "", {"x.com", "github.com"})
        assert who.terms() == ["Ana Ruiz", "anaruiz", "ruizbakes"]
        assert list(who.websites) == ["anaruiz.example"]
        assert {"x.com/anaruiz", "twitter.com/anaruiz", "github.com/ruizbakes"} == set(who.accounts)

    def test_a_hostile_feed_cant_hang_it(self):
        started = time.monotonic()
        for junk in ("<itunes:author>" * 130_000, "<item>" * 300_000, "<item><title>" * 150_000, "@" * 2_000_000):
            judge(_show("Tom Bell"), junk, WHO)
        assert time.monotonic() - started < 10


def _ask(handler, work):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await work(client)
    return asyncio.run(go())


def _apple(*results):
    return httpx.Response(200, text=json.dumps({"results": [
        {"collectionName": t, "artistName": a, "feedUrl": f, "collectionViewUrl": "https://podcasts.apple.com/1",
         "releaseDate": "2026-05-01T07:00:00Z", "trackCount": 3} for t, a, f in results]}))


class TestAsking:
    def test_each_feed_is_read_once_and_apple_gets_only_the_names(self):
        asked = []

        def handler(request):
            asked.append(request)
            if request.url.host == "itunes.apple.com":
                return _apple(("Slow Bread", "Ana Ruiz", "https://feeds.example/1"), ("Other", "Ana Ruiz", "https://feeds.example/2"))
            if request.url.path == "/2":
                return httpx.Response(500)
            return httpx.Response(200, text=_feed("x.com/anaruiz"), headers={"content-type": "application/rss+xml"})

        got = _ask(handler, lambda c: podcasts.for_person(WHO, c, c))
        assert [(s["title"], s["role"], s["read"]) for s in got["shows"]] == [("Slow Bread", "host", True), ("Other", "name", False)]
        assert sorted(r.url.path for r in asked if r.url.host == "feeds.example") == ["/1", "/2"]
        apple = [r for r in asked if r.url.host == "itunes.apple.com"]
        assert [r.url.params["term"] for r in apple] == ["Ana Ruiz", "anaruiz", "ruizbakes"]
        assert {r.headers["user-agent"] for r in apple} == {"Footprint/2.0"}

    def test_one_odd_feed_doesnt_cost_the_others(self, monkeypatch):
        odd = _feed("", ("Ep", "x.com/anaruiz")).replace("2026 08:00:00 +0000", "0001 00:00:00 +9999")
        assert judge(_show("Tom Bell"), odd, WHO).role == "mentioned"
        real = podcasts.judge
        monkeypatch.setattr(podcasts, "judge", lambda s, f, w: 1 / 0 if s.title == "Odd" else real(s, f, w))

        def handler(request):
            if request.url.host == "itunes.apple.com":
                return _apple(("Odd", "Ana Ruiz", "https://feeds.example/1"), ("Slow Bread", "Ana Ruiz", "https://feeds.example/2"))
            return httpx.Response(200, text=_feed("x.com/anaruiz"), headers={"content-type": "text/xml"})

        got = _ask(handler, lambda c: podcasts.for_person(WHO, c, c))
        assert [s["title"] for s in got["shows"]] == ["Slow Bread"]

    def test_no_answer_is_said_not_taken_for_none(self):
        got = _ask(lambda r: httpx.Response(403), lambda c: podcasts.for_person(WHO, c, c))
        assert not got["checked"] and got["error"] == podcasts.NO_ANSWER and got["shows"] == []

    def test_a_feed_on_a_private_address_isnt_opened(self):
        def handler(request):
            assert request.url.host == "itunes.apple.com"
            return _apple(("Slow Bread", "Ana Ruiz", "http://192.168.0.1/feed"))

        got = _ask(handler, lambda c: podcasts.for_person(WHO, c, c))
        assert got["shows"][0]["role"] == "name" and not got["shows"][0]["read"]


class TestBrand:
    @pytest.mark.parametrize("author, title, feed_at, feed, role", [
        ("Somebody", "Radio", "https://pods.harbor.coffee/1", None, "ours"),
        ("Harbor Coffee Ltd", "Radio", "https://f.example/1", _feed("Visit www.harbor.coffee"), "likely"),
        ("Tom Bell", "Radio", "https://f.example/1", _feed("Thanks to harbor.coffee"), "about"),
        ("Harbor Coffee", "Radio", "https://f.example/1", _feed("Hello", ("Ep", "harbor.coffee")), "name"),
        ("Tom Bell", "The Harbor Coffee story", "https://f.example/1", _feed("Hello"), "about"),
        ("Tom Bell", "Radio", "https://notharbor.coffee/1", _feed("notharbor.coffee"), ""),
    ])
    def test_role(self, author, title, feed_at, feed, role):
        assert judge_brand(_show(author, title, feed_at), feed, "Harbor Coffee", "harbor.coffee").role == role

    def test_a_page_on_a_shared_site_proves_nothing(self):
        """For medium.com/harbor, a feed on medium.com could be anybody's."""
        show = _show("Harbor", "Radio", "https://medium.com/feed/someone")
        assert judge_brand(show, _feed("See medium.com/someone"), "Harbor", "").role == "name"

    def _findings(self, *shows):
        site = Website(url="https://harbor.coffee/", domain="harbor.coffee")
        report = build("Harbor", ["harbor"], site, [], {}, now=datetime(2026, 12, 28, tzinfo=timezone.utc),
                       shows=dict(checked=True, shows=[s.to_dict() for s in shows]))
        return {f["title"]: f["detail"] for f in report["findings"]}

    def test_findings(self):
        found = self._findings(_show(title="Old", role="ours", latest="2020-01-01"), _show(title="New", role="ours", latest="2026-12-01"),
                               _show(title="Loose", role="name", read=True), _show(title="Unread", role="name"))
        assert found["1 of your 2 podcasts on Apple Podcasts has had no new episode in over a year"].startswith("“Old”.")
        loose = found["1 podcast carries your name without linking to harbor.coffee"]
        assert "Loose" in loose and "Unread" not in loose

    def test_one_show(self):
        assert "Your podcast has had no new episode in over a year" in self._findings(_show(role="ours", latest="2020-01-01"))
        assert not [t for t in self._findings(_show(role="ours", latest="2026-12-01")) if "podcast" in t.lower()]
