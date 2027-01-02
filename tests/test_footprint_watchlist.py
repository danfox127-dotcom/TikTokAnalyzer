"""The Watchlist: opt-in, brands only, and quiet about what it couldn't check."""

import copy
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from footprint import store, watchlist
from footprint.app import create_app
from tests.test_footprint_app import HOME, SITES, _events


def _row(site, status, user="harbor", **profile):
    return dict(site=site, name=site.split(".")[0].title(), username=user, url=f"https://{site}/{user}", status=status,
                profile=dict(photo_hashes={}, photo_hash=None, display_name=None, bio=None) | profile)


def _report(*rows, missing=(), unknown=(), subs=("shop.harbor.coffee",), mail="protected", error=None):
    return dict(website=dict(error=error), rows=list(rows), checked=dict(missing=list(missing), unknown=list(unknown)),
                domain=dict(subdomains=dict(checked=subs is not None, every=list(subs or ()))),
                mail=dict(verdict=mail, spf="v=spf1 -all", dmarc="v=DMARC1" if mail != "open" else None))


def changes(before, after):
    return {c["kind"]: c for c in watchlist.diff(watchlist.snapshot(before), watchlist.snapshot(after))}


OURS = _row("instagram.com", "confirmed", display_name="Harbor Coffee", bio="Roasters", photo_hash="f0f0f0f0f0f0f0f0")


class TestDiff:
    def test_nothing_changed(self):
        assert changes(_report(OURS), _report(OURS)) == {}

    def test_a_new_lookalike(self):
        got = changes(_report(OURS, missing=["tiktok.com/harbor"]), _report(OURS, _row("tiktok.com", "taken")))
        assert got["new_account"]["level"] == "warn" and "Tiktok @harbor" in got["new_account"]["title"]

    def test_one_that_couldnt_be_checked_before_isnt_called_new(self):
        assert changes(_report(OURS, unknown=["tiktok.com/harbor"]), _report(OURS, _row("tiktok.com", "taken"))) == {}

    def test_our_own_name_bio_and_photo(self):
        now = _row("instagram.com", "confirmed", display_name="Harbor", bio="Tea now", photo_hash="0f0f0f0f0f0f0f0f")
        got = changes(_report(OURS), _report(now))
        assert set(got) == {"display_name", "bio", "photo"} and "Was “Roasters”. Now “Tea now”." == got["bio"]["detail"]

    def test_a_strangers_profile_is_neither_kept_nor_compared(self):
        one = _row("x.com", "taken", display_name="Jo Harbor", bio="Knitting")
        two = _row("x.com", "possibly", display_name="Joanna", bio="Moved to Leeds")
        assert "Knitting" not in json.dumps(watchlist.snapshot(_report(one)))
        assert "Joanna" not in json.dumps(watchlist.snapshot(_report(two)))
        assert changes(_report(one), _report(two)) == {}

    def test_an_account_only_others_call_ours(self):
        """It could have changed hands, so losing the tie is news, and so is one appearing."""
        named = _row("tiktok.com", "probably", display_name="Joanna") | {"named_only": True}
        ours = _row("tiktok.com", "confirmed")
        assert "not_ours" in changes(_report(ours), _report(named))
        assert "new_account" in changes(_report(missing=["tiktok.com/harbor"]), _report(named))
        assert "account_gone" in changes(_report(named), _report(missing=["tiktok.com/harbor"]))
        unclear = _report(named, unknown=["tiktok.com/harbor"])  # named, and the platform didn't answer
        assert not changes(_report(ours), unclear) and not changes(unclear, _report(ours))
        merged = watchlist.carry_over(watchlist.snapshot(_report(_row("tiktok.com", "confirmed", bio="Coffee"))),
                                      watchlist.snapshot(_report(named)))
        assert "Joanna" not in json.dumps(merged) and "Coffee" not in json.dumps(merged)

    def test_domain_and_links_getting_worse(self):
        got = changes(_report(OURS), _report(_row("instagram.com", "dead_link"), mail="open",
                                             subs=("shop.harbor.coffee", "test.harbor.coffee")))
        assert "test.harbor.coffee" in got["subdomain"]["detail"] and "shop." not in got["subdomain"]["detail"]
        assert "DMARC record is gone" in got["mail"]["detail"] and got["mail"]["level"] == "warn"
        assert "doesn't exist" in got["dead_link"]["title"]

    def test_a_bad_day_is_not_news_and_hides_nothing_later(self):
        first = watchlist.snapshot(_report(OURS, missing=["tiktok.com/harbor"]))
        bad = watchlist.snapshot(_report(unknown=["instagram.com/harbor", "tiktok.com/harbor"], subs=None, mail="unknown"))
        assert watchlist.diff(first, bad) == []
        kept = watchlist.carry_over(first, bad)
        assert kept == first
        later = watchlist.snapshot(_report(OURS, _row("tiktok.com", "taken"), subs=("new.harbor.coffee",)))
        assert {c["kind"] for c in watchlist.diff(kept, later)} == {"new_account", "subdomain"}

    def test_a_profile_that_came_back_empty_keeps_what_was_known(self):
        first, blank = (watchlist.snapshot(_report(r)) for r in (OURS, _row("instagram.com", "confirmed")))
        assert watchlist.diff(first, blank) == []
        assert watchlist.carry_over(first, blank)["accounts"]["instagram.com/harbor"]["bio"] == "Roasters"

    def test_an_unreadable_website_is_not_compared(self):
        assert watchlist.snapshot(_report(error="It answered 403")) is None


@pytest.fixture
def app():
    """The app, with a TikTok squatter that can be switched on and a website that can fail."""
    world = dict(squatter=False, down=False)

    def handler(request):
        host = request.url.host
        if host == "harbor.coffee":
            return httpx.Response(503) if world["down"] else \
                httpx.Response(200, text=HOME, headers={"content-type": "text/html"})
        if host == "www.instagram.com" and "harborcoffee" in str(request.url) or \
                host == "www.tiktok.com" and "harborcoffee" in str(request.url) and world["squatter"]:
            return httpx.Response(200, text='<div class="profile"></div>', headers={"content-type": "text/html"})
        return httpx.Response(404, text="No such user")

    conn = store.connect(":memory:")
    with TestClient(create_app(sites=copy.deepcopy(SITES), conn=conn, auto_health=False,
                               client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))) as tc:
        yield tc, conn, world
    conn.close()


def _build(tc):
    with tc.stream("GET", "/brand/stream?name=Harbor&site=harbor.coffee&handles=harborcoffee") as r:
        return _events(r)


def _kept(conn):
    return [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("watchlist", "watchlist_snapshots")]


class TestOptIn:
    def test_nothing_is_watched_by_searching_or_reporting(self, app):
        tc, conn, _ = app
        for url in ("/search/stream?u=harborcoffee", "/lookup/stream?q=a@harbor.coffee"):
            with tc.stream("GET", url) as r:
                _events(r)
        assert "changes" not in dict(_build(tc))
        assert _kept(conn) == [0, 0]
        assert "Nothing tracked yet" in tc.get("/watchlist").text

    def test_track_check_again_and_stop(self, app):
        tc, conn, world = app
        first = dict(_build(tc))["report"]
        assert first["tracked"] is False
        watch = tc.post(f"/watchlist/track/{first['id']}").json()["watch"]
        assert tc.post(f"/watchlist/track/{first['id']}").json()["watch"] == watch  # twice is once
        assert _kept(conn) == [1, 1]

        world["squatter"] = True
        events = _build(tc)
        assert [k for k, _ in events][-2:] == ["changes", "done"]
        got = dict(events)["changes"]
        assert [c["kind"] for c in got["changes"]] == ["new_account"]
        report = dict(events)["report"]
        assert report["tracked"] is True
        page = tc.get(f"/brand/report/{report['id']}?download=1").text
        assert "Changes since" in page and "New account with your handle" in page and "<script src" not in page
        assert "New account with your handle" in tc.get("/watchlist").text

        world["down"] = True
        assert "Couldn't read the website" in dict(_build(tc))["changes"]["error"]
        assert _kept(conn) == [1, 2]

        assert 'value="harbor.coffee"' in tc.get(f"/brand?watch={watch}").text.replace("https://", "").replace("coffee/", "coffee")
        assert tc.post(f"/watchlist/{watch}/stop", follow_redirects=False).status_code == 303
        assert _kept(conn) == [0, 0]

    def test_other_websites_cant_press_the_buttons(self, app):
        tc, conn, _ = app
        report = dict(_build(tc))["report"]
        for url in (f"/watchlist/track/{report['id']}", "/watchlist/x/stop"):
            assert tc.post(url, headers={"origin": "https://evil.example"}).status_code == 403
        assert _kept(conn) == [0, 0]
        assert tc.post("/watchlist/track/nope").status_code == 404

    def test_an_unreadable_website_cant_be_a_starting_point(self, app):
        tc, conn, world = app
        world["down"] = True
        report = dict(_build(tc))["report"]
        assert tc.post(f"/watchlist/track/{report['id']}").status_code == 409
        assert _kept(conn) == [0, 0]

    def test_old_looks_are_dropped(self, app):
        _, conn, _ = app
        store.add_watch(conn, "w", "a.example", dict(name="", site="", handles=[], scope="big"))
        for i in range(store.KEEP_SNAPSHOTS + 5):
            store.save_snapshot(conn, "w", f"r{i}", "2026-12-28", {}, [])
        assert len(store.looks(conn, "w")) == store.KEEP_SNAPSHOTS
