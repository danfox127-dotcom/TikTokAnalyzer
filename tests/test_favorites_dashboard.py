"""Stats: one page to dig into -- your saves, your TikTok history, what
Instagram's download adds, and what the apps keep about you -- for any
range and any app, every number a way in."""

import json
import re
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from favorites import app as web
from favorites import dashboard, db, museum
from favorites.dashboard import Range
from test_favorites_rewind import DECEMBER, NY, activity, conn, october  # noqa: F401  (fixtures)

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


@pytest.fixture
def client():
    with TestClient(web.app) as c:
        yield c


def saved(conn, n, when, platform="tiktok", themes=(), handle=None, note=None, status="ok"):
    db.upsert_item(conn, {"canonical_url": f"https://example.com/{platform}/{n}", "shared_url": "x",
                          "platform": platform, "title": f"save {n}", "resolve_status": status,
                          "creator_handle": handle, "saved_at": when, "note": note})
    conn.execute("UPDATE items SET themes = ? WHERE canonical_url = ?",
                 (json.dumps(list(themes)), f"https://example.com/{platform}/{n}"))
    conn.commit()


@pytest.fixture
def library(conn):
    """Instagram in 2024, mostly TikTok since; Food and Music neck and neck in 2026."""
    for m in range(1, 13):
        saved(conn, f"a{m}", f"2024-{m:02d}-10T12:00:00+00:00", "instagram", ["Art & design"], "@painter")
    for m in range(1, 13):
        saved(conn, f"b{m}", f"2025-{m:02d}-10T12:00:00+00:00", "instagram" if m <= 3 else "tiktok",
              ["Food & cooking"], "@cook")
    for d in range(1, 21):
        saved(conn, f"c{d}", f"2026-11-{d:02d}T12:00:00+00:00", "tiktok",
              ["Food & cooking" if d % 2 else "Music"], "@cook" if d % 3 else "@band",
              note="good one" if d == 4 else None)
    saved(conn, "c99", "2026-11-25T12:00:00+00:00", "youtube", [])                 # no topic yet
    saved(conn, "x1", "2026-11-26T12:00:00+00:00", "tiktok", status="unresolved")  # not counted
    return conn


class TestTheRange:
    @pytest.mark.parametrize("raw, kind, key", [
        ("", "all", ""), ("all", "all", ""), ("2025", "year", "2025"), ("2026-03", "month", "2026-03"),
        ("2026-11", "month", "2026-11"),
        ("2027", "all", ""), ("2026-12", "all", ""), ("1989", "all", ""), ("2026-13", "all", ""),
        ("2026-00", "all", ""), ("abcd", "all", ""), ("2025-1", "all", ""), ("2025-ab", "all", "")])
    def test_what_it_reads(self, raw, kind, key):
        rng = dashboard.parse_range(raw, NOW)
        assert (rng.kind, rng.key) == (kind, key)

    def test_names_and_neighbours(self):
        assert Range("all").label == "All time" and Range("year", "2025").label == "2025"
        assert Range("month", "2026-01").label == "January 2026"
        assert Range("month", "2026-01").previous() == Range("month", "2025-12")
        assert Range("year", "2025").previous() == Range("year", "2024")
        assert Range("all").previous() is None
        assert Range("month", "2025-12").bounds() == ("2025-12", "2026-01")
        assert Range("year", "2025").bounds() == ("2025", "2026")

    def test_a_link_keeps_only_what_is_chosen(self):
        assert dashboard.href(Range("all"), "all") == "/stats"
        assert dashboard.href(Range("year", "2025"), "tiktok") == "/stats?range=2025&source=tiktok"
        assert dashboard.href(Range("month", "2025-03"), "all") == "/stats?range=2025-03"


class TestSaves:
    def test_all_time(self, library):
        lib = dashboard.saves(library, Range("all"), "all", NOW)
        assert lib["total"] == 45 and lib["creators"] == 3
        assert [s["key"] for s in lib["series"]] == ["2024", "2025", "2026"]
        assert [s["total"] for s in lib["series"]] == [12, 12, 21]
        assert lib["series"][0]["href"] == "/stats?range=2024"
        assert lib["prev"] is None and lib["change"] is None
        assert [(a["platform"], a["count"]) for a in lib["apps"]] == [("tiktok", 29), ("instagram", 15), ("youtube", 1)]
        assert lib["busiest"]["key"] == "2026" and lib["no_topic"] == 1 and lib["notes"] == 1
        assert lib["waiting"] == 1                                    # the one still being looked up

    def test_a_year_in_progress_against_last_year_so_far(self, library):
        lib = dashboard.saves(library, Range("year", "2026"), "all", NOW)
        assert lib["total"] == 21
        assert len(lib["series"]) == 11                               # January to November, gaps and all
        assert lib["series"][10]["total"] == 21 and lib["series"][0]["total"] == 0
        assert lib["prev"] == {"label": "2025", "count": 11, "partial": True}   # 2025's December is after "now"
        assert lib["change"] == 91

    def test_a_month_day_by_day(self, library):
        lib = dashboard.saves(library, Range("month", "2026-11"), "all", NOW)
        assert len(lib["series"]) == 30 and lib["series"][0]["href"] == "/browse/when?date=2026-11-01"
        assert lib["days"] == 21 and lib["streak"] == 20
        assert lib["href"] == "/month/2026-11"

    def test_one_app(self, library):
        lib = dashboard.saves(library, Range("year", "2025"), "instagram", NOW)
        assert lib["total"] == 3 and [a["platform"] for a in lib["apps"]] == ["instagram"]
        assert lib["topics"][0]["href"] == "/search?theme=Food+%26+cooking&year=2025&platform=instagram"
        assert lib["href"] == "/search?year=2025&platform=instagram"

    def test_topics_and_people(self, library):
        lib = dashboard.saves(library, Range("month", "2026-11"), "tiktok", NOW)
        assert [(t["name"], t["count"]) for t in lib["topics"]] == [("Food & cooking", 10), ("Music", 10)]
        assert lib["topic_total"] == 2
        assert [(p["name"], p["count"]) for p in lib["people"]] == [("@cook", 14), ("@band", 6)]
        assert lib["people"][0]["href"] == "/creator/%40cook" and lib["people"][0]["tone"] in dashboard.TONES

    def test_an_empty_library(self, conn):
        lib = dashboard.saves(conn, Range("all"), "all", NOW)
        assert lib["total"] == 0 and lib["series"] == [] and lib["busiest"] is None and lib["streak"] == 0


class TestWhatsInHere:
    def test_nothing_saved_nothing_to_draw(self, conn):
        assert dashboard.coverage(conn, Range("all"), NOW)["lines"] == []

    def test_every_source_on_one_timeline(self, library):
        activity(library, "watch", "2026-03-11T12:00:00+00:00", "1")
        activity(library, "watch", "2025-09-12T12:00:00+00:00", "2")
        cover = dashboard.coverage(library, Range("year", "2025"), NOW)
        lines = {l["label"]: l for l in cover["lines"]}
        assert list(lines) == ["Your saves", "Instagram saves", "TikTok history", "Instagram history"]
        assert lines["Your saves"]["from"] == "Jan 2024" and lines["Your saves"]["to"] == "now"
        assert lines["Instagram saves"]["to"] == "Mar 2025"
        tt = lines["TikTok history"]
        assert (tt["from"], tt["to"], tt["stale"], tt["age"]) == ("Sep 2025", "Mar 2026", True, "8 months old")
        assert lines["Instagram history"] == {"label": "Instagram history", "missing": "not in Faves yet",
                                              "app": "instagram"}
        assert cover["mark"]["left"] == pytest.approx(33.3, abs=0.1)
        assert [y for y, _ in cover["ticks"]][0] == 2024

    def test_fresh_history_is_not_stale(self, library):
        activity(library, "watch", "2026-11-20T12:00:00+00:00", "1")
        tt = [l for l in dashboard.coverage(library, Range("all"), NOW)["lines"] if l["app"] == "tiktok"][0]
        assert tt["stale"] is False and dashboard.coverage(library, Range("all"), NOW)["mark"] is None

    def test_no_instagram_saves_no_line_for_them(self, conn):
        saved(conn, 1, "2026-01-01T00:00:00+00:00")
        labels = [l["label"] for l in dashboard.coverage(conn, Range("all"), NOW)["lines"]]
        assert labels == ["Your saves", "TikTok history", "Instagram history"]


def lib(total=0, prev=None, change=None, topics=(), series=(), busiest=None):
    return {"total": total, "prev": prev, "change": change, "series": list(series), "busiest": busiest,
            "href": "/search?year=2025", "topics": [
                {"name": n, "count": c, "share": round(100 * c / total) if total else 0, "href": f"/search?theme={n}"}
                for n, c in topics]}


def years(*rows):
    return {"years": [{"year": y, "count": n, "apps": [{"platform": p, "share": s} for p, s in apps]}
                      for y, n, apps in rows]}


class TestWorthKnowing:
    def test_thin_ranges_say_nothing(self):
        assert dashboard.findings(Range("year", "2025"), "all", lib(6, {"label": "2024", "count": 2}, 200,
                                                                     [("Food", 3), ("Music", 3)]), {}) == []

    def test_the_app_that_took_over(self):
        y = years(("2025", 20, [("tiktok", 78), ("instagram", 22)]), ("2024", 20, [("instagram", 74), ("tiktok", 26)]))
        found = dashboard.findings(Range("all"), "all", lib(), {}, y)
        assert found[0]["text"] == "Instagram was 74% of your 2024 saves, then 22% in 2025."
        assert found[0]["href"] == "/stats?range=2025"
        assert dashboard.findings(Range("year", "2025"), "all", lib(), {}, y)          # the year it changed
        assert not dashboard.findings(Range("year", "2024"), "all", lib(), {}, y)      # not the year before
        assert not dashboard.findings(Range("all"), "tiktok", lib(), {}, y)            # not within one app

    def test_no_swing_across_a_gap_or_a_small_shift(self):
        gap = years(("2025", 20, [("tiktok", 78)]), ("2023", 20, [("instagram", 74)]))
        small = years(("2025", 20, [("tiktok", 60)]), ("2024", 20, [("tiktok", 45)]))
        thin = years(("2025", 20, [("tiktok", 100)]), ("2024", 3, [("instagram", 100)]))
        for y in (gap, small, thin):
            assert dashboard.findings(Range("all"), "all", lib(), {}, y) == []

    @pytest.mark.parametrize("now, was, partial, says", [
        (30, 10, False, "About 3× as many saves as 2024: 30, up from 10."),
        (14, 10, False, "40% more saves than 2024."),
        (14, 10, True, "40% more saves than 2024 by this point."),
        (10, 20, False, "Quieter than 2024: 10 saves, down from 20."),
        (11, 10, False, None)])
    def test_up_or_down(self, now, was, partial, says):
        change = round(100 * (now - was) / was)
        found = dashboard.findings(Range("year", "2025"), "all",
                                   lib(now, {"label": "2024", "count": was, "partial": partial}, change), {})
        assert [f["text"] for f in found] == ([says] if says else [])

    def test_topics_neck_and_neck_or_a_clear_lead(self):
        race = dashboard.findings(Range("year", "2025"), "all", lib(40, topics=[("Food", 10), ("Music", 9)]), {})
        assert race[0]["text"] == "Food and Music are neck and neck: 10 and 9 saves."
        lead = dashboard.findings(Range("year", "2025"), "all", lib(40, topics=[("Food", 16), ("Music", 5)]), {})
        assert lead[0]["text"] == "Food leads: 40% of your saves in 2025."

    def test_when_you_watch(self):
        tt = {"m": {"busiest": {"day": "Friday", "hour": 21}, "opened": 100}}
        assert dashboard.findings(Range("all"), "all", lib(), tt)[0]["text"] == "You watch TikTok most on Fridays, in the evening."
        tt["m"]["opened"] = 20
        assert dashboard.findings(Range("all"), "all", lib(), tt) == []

    def test_a_range_before_the_export_says_why(self):
        tt = {"empty": True, "covers": {"label": "September 2025 to March 2026"}}
        found = dashboard.findings(Range("year", "2019"), "all", lib(), tt)
        assert found[0]["text"] == "No TikTok history for 2019: your export covers September 2025 to March 2026."
        assert dashboard.findings(Range("year", "2019"), "instagram", lib(), tt) == []

    def test_four_at_most(self):
        y = years(("2025", 20, [("tiktok", 78), ("instagram", 22)]), ("2024", 20, [("instagram", 74), ("tiktok", 26)]))
        series = [{"key": "2025-01", "label": "Jan", "total": 9, "href": "/x"}, {"key": "2025-02", "label": "Feb", "total": 1, "href": "/y"}]
        tt = {"m": {"busiest": {"day": "Friday", "hour": 2}, "opened": 100}}
        found = dashboard.findings(Range("year", "2025"), "all",
                                   lib(40, {"label": "2024", "count": 10}, 300, [("Food", 20), ("Music", 5)],
                                       series, series[0]), tt, y)
        assert len(found) == 4 and found[1]["text"] == "January was your busiest month of 2025: 9 saves."


class TestTikTok:
    def test_before_any_export(self, conn):
        assert dashboard.tiktok(conn, Range("all"), NY, DECEMBER) == {"none": True}

    def test_a_range_it_covers(self, october):
        tt = dashboard.tiktok(october, Range("year", "2026"), NY, DECEMBER)
        assert [t["key"] for t in tt["shown"]] == ["2026-09", "2026-10"] and not tt["month"]
        assert tt["m"]["opened"] == 34 and tt["covers"]["label"] == "September 2026 to October 2026"

    def test_a_month_against_the_one_before(self, october):
        tt = dashboard.tiktok(october, Range("month", "2026-10"), NY, DECEMBER)
        assert tt["month"] and tt["changes"]["opened"] == 109 and tt["changes"]["liked"] is None

    def test_a_range_it_doesnt(self, october):
        tt = dashboard.tiktok(october, Range("year", "2019"), NY, DECEMBER)
        assert tt["empty"] and tt["covers"]["first"] == "2026-09" and tt["most"]["opened"] == 23


class TestInstagram:
    def test_before_its_download(self, library):
        ig = dashboard.instagram(library, Range("all"), NY)
        assert ig["history"] is False and ig["likes"] == 0
        assert ig["years"] == [("2024", 12), ("2025", 3)] and ig["years_most"] == 12

    def test_likes_by_month(self, library):
        for n, at in enumerate(["2025-12-31T23:30:00+00:00", "2026-01-05T12:00:00+00:00", "2026-01-06T12:00:00+00:00"]):
            library.execute("INSERT INTO activity (platform, kind, at, ref) VALUES ('instagram', 'like', ?, ?)", (at, str(n)))
        library.commit()
        ig = dashboard.instagram(library, Range("year", "2026"), NY)
        assert ig["history"] and ig["likes"] == 2 and ig["months"] == [("2026-01", 2)]
        # 11:30pm on 31 December in UTC is 6:30pm in New York: still 2025 there.
        assert dashboard.instagram(library, Range("year", "2025"), NY)["likes"] == 1
        assert dashboard.instagram(library, Range("all"), NY)["likes"] == 3


class TestThePage:
    @pytest.mark.parametrize("q", ["", "?range=2026", "?range=2026-11", "?range=2019", "?range=2024&source=instagram",
                                   "?source=tiktok", "?range=nonsense&source=nonsense", "?range=2026-10&source=tiktok"])
    def test_every_view_opens(self, client, library, october, q):
        r = client.get("/stats" + q + ("&" if "?" in q else "?") + "tz=America/New_York")
        assert r.status_code == 200 and '<h1 class="rr-h-l">Stats</h1>' in r.text

    def test_nonsense_is_all_time_and_everything(self, client, library):
        page = client.get("/stats?range=2099&source=myspace").text
        assert "<title>Stats · Faves</title>" in page
        assert re.search(r'<a class="rr-pill is-on" href="/stats" aria-current="true">All time</a>', page)
        assert '<a class="src-all is-on" href="/stats" aria-current="true">' in page

    def test_the_controls_are_links(self, client, library):
        page = client.get("/stats?range=2026&source=tiktok").text
        assert 'aria-label="Months of 2026"' in page
        assert 'href="/stats?range=2026-11&amp;source=tiktok"' in page               # a month, same app
        assert '<a class="src-instagram" href="/stats?range=2026&amp;source=instagram">' in page   # an app, same year
        assert 'href="/stats?range=2025&amp;source=tiktok"' in page                   # another year
        assert 'aria-label="Months of' not in client.get("/stats").text

    def test_the_numbers_are_ways_in(self, client, library):
        page = client.get("/stats?range=2025").text
        assert 'href="/search?year=2025"' in page                                     # every save that year
        assert 'href="/search?theme=Food+%26+cooking&amp;year=2025"' in page          # a topic that year
        assert 'href="/creator/%40cook"' in page
        assert 'href="/stats?range=2025-03"' in page                                  # a month's column

    def test_one_app_hides_the_other(self, client, library):
        tt = client.get("/stats?source=tiktok").text
        ig = client.get("/stats?source=instagram").text
        assert 'id="tiktok"' in tt and 'id="instagram"' not in tt
        assert 'id="instagram"' in ig and 'id="tiktok"' not in ig
        assert 'id="known"' in tt and 'id="known"' in ig

    def test_instagram_before_and_after_its_download(self, client, library):
        page = client.get("/stats?source=instagram").text
        assert "What your Instagram download adds" in page and "Waiting for your Instagram download." in page
        assert "Add Instagram&#39;s download" in page or "Add Instagram's download" in page
        library.execute("INSERT INTO activity (platform, kind, at, ref) VALUES ('instagram', 'like', ?, 'p1')",
                        ("2026-11-02T12:00:00+00:00",))
        library.commit()
        page = client.get("/stats?source=instagram").text
        assert "What your Instagram download adds" not in page and "From your Instagram download" in page
        assert '<span class="lab">Likes</span><span class="val">1</span>' in page

    def test_the_tiktok_band_before_any_export(self, client, library):
        page = client.get("/stats").text
        assert "Needs a TikTok export" in page and "No TikTok history yet." in page
        assert "Get a fresh TikTok export" in page

    def test_an_empty_library(self, client):
        page = client.get("/stats").text
        assert "No saves yet." in page and 'class="dash-cover"' not in page


class TestOldAddresses:
    @pytest.mark.parametrize("path, to", [
        ("/known", "/stats?source=tiktok#known"),
        ("/year/2024", "/stats?range=2024"),
        ("/stats/2026-01", "/stats?range=2026-01&source=tiktok"),
    ])
    def test_they_open_the_dashboard(self, client, path, to):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == to

    def test_your_year_is_this_year(self, client):
        r = client.get("/year", follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == f"/stats?range={datetime.now(timezone.utc).year}"

    @pytest.mark.parametrize("path", ["/year/24", "/year/abcd", "/stats/2026-13", "/stats/nope"])
    def test_nonsense_is_not_found(self, client, path):
        assert client.get(path, follow_redirects=False).status_code == 404

    def test_rewind_stays_a_story(self, client, october):
        page = client.get("/rewind/2026-10?tz=America/New_York").text
        assert 'href="/stats?range=2026-10&amp;source=tiktok#tiktok"' in page
