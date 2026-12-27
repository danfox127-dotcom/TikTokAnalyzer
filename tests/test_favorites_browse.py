"""Browse: every topic on one screen, every creator, and your saves by date."""

import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from favorites import db, looks, museum
from favorites.app import app, initials

ICONS = (Path(__file__).parent.parent / "favorites" / "templates" / "_icons.html").read_text()


@pytest.fixture
def conn():
    c = db.connect()
    yield c
    c.close()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("FAVORITES_TOKEN", raising=False)
    with TestClient(app) as c:
        yield c


def listed(page):
    """The names in the A to Z list."""
    found = re.search(r'<ul class="creator-list">.*?</ul>', page, re.S)
    return re.findall(r'<span class="t"><b>([^<]+)</b>', found.group(0)) if found else []


def add(conn, n, title, name=None, handle=None, platform="tiktok", saved="2025-03-0{d}T10:00:00+00:00"):
    item_id, _ = db.upsert_item(conn, {
        "canonical_url": f"https://www.tiktok.com/video/{n}", "shared_url": "x", "platform": platform,
        "resolve_status": "ok", "title": title, "creator_name": name, "creator_handle": handle,
        "saved_at": saved.format(d=n % 9 + 1)})
    return item_id


@pytest.fixture
def library(conn):
    add(conn, 1, "Good boy #dogs", "Barkley", "@barkley")
    add(conn, 2, "Zoomies #dogs", "Barkley", "@barkley")
    add(conn, 3, "Sit, stay #dogs", "Barkley", "@barkley")
    add(conn, 4, "Carbonara #pasta", "Chef Ana", "@chefana")
    add(conn, 5, "Cacio e pepe #pasta", "Chef Ana", "@chefana")
    add(conn, 6, "A cat in a box #cats", "🐾Whiskers Daily", "@whiskers")
    add(conn, 7, "hello there", "Abe", "@abe")
    add(conn, 8, "nobody says who", None, "@")
    return conn


class TestTopics:
    def test_every_topic_on_one_screen_biggest_first(self, client, library):
        page = client.get("/browse").text
        tiles = re.findall(r'<a class="topic-tile tone-(\w+)" href="([^"]+)">.*?<span class="name">([^<]+)</span>'
                           r'\s*<span class="n">([^<]+)</span>', page, re.S)
        assert [(name, n) for _, _, name, n in tiles] == [
            ("Dogs", "3 saves"), ("Food &amp; cooking", "2 saves"), ("Cats", "1 save")]
        assert tiles[0][:2] == ("peach", "/search?theme=Dogs")       # its own colour, and a way in
        assert "8 saves · 3 topics · 4 creators" in re.sub(r"\s+", " ", page)

    def test_a_to_z(self, client, library):
        page = client.get("/browse?sort=az").text
        assert re.findall(r'<span class="name">([^<]+)</span>', page) == ["Cats", "Dogs", "Food &amp; cooking"]
        assert '<a href="/browse?sort=az" aria-current="true">A–Z</a>' in page

    def test_the_saves_with_no_topic_come_first(self, client, library):
        notice = re.search(r'<a class="browse-notice".*?</a>', client.get("/browse").text, re.S).group(0)
        assert 'href="/shuffle?theme=Undefined&amp;order=newest"' in notice
        assert ">2</span>" in notice and "Saves with no topic yet" in notice

    def test_more_ways_in_stay_on_browse(self, client, library):
        page = client.get("/browse").text
        for href in ("/stats", "/rescue", "/wander", "/topics/sort"):
            assert f'href="{href}"' in page
        assert re.search(r'href="/stats\?range=\d{4}"', page)     # your year, in numbers

    def test_every_topic_has_an_icon_of_its_own(self):
        names = [icon for _, icon, _ in looks.THEME_LOOK.values()]
        assert len(set(names)) == len(names)
        for name in names + [icon for _, icon, _ in looks.SEASON_LOOK.values()]:
            assert f"'{name}': '<" in ICONS, name

    @pytest.mark.parametrize("path", ["/browse", "/browse/creators", "/browse/when", "/browse/from"])
    def test_one_tab_at_a_time_and_browse_lit(self, client, library, path):
        page = client.get(path).text
        tabs = re.search(r'<nav class="browse-tabs".*?</nav>', page, re.S).group(0)
        assert re.findall(r'<a href="([^"]+)" aria-current="page">', tabs) == [path]
        bar = re.search(r'<nav class="rr-tabbar".*?</nav>', page, re.S).group(0)
        assert '<a href="/browse" class="is-on" aria-current="page">' in bar


class TestCreators:
    def test_regulars_as_faces_most_saves_first(self, client, library):
        page = client.get("/browse/creators").text
        cards = re.findall(r'<a class="creator-card" href="([^"]+)">.*?>(\w+)</span>\s*<span class="name">([^<]+)</span>'
                           r'.*?<span class="n[^"]*">([^<]+)</span>', page, re.S)
        assert cards == [("/creator/%40barkley", "B", "Barkley", "3 saves"),
                         ("/creator/%40chefana", "CA", "Chef Ana", "2 saves")]
        assert "2 creators you've saved from more than once" in page

    def test_a_to_z_by_handle(self, client, library):
        page = client.get("/browse/creators?sort=az").text
        assert re.findall(r'<span class="name">([^<]+)</span>', page) == ["Barkley", "Chef Ana"]

    def test_everyone_else_a_letter_at_a_time(self, client, library):
        page = client.get("/browse/creators").text
        letters = re.search(r'<nav class="browse-letters".*?</nav>', page, re.S).group(0)
        assert re.findall(r">(\w)</a>", letters) == ["A", "W"]
        assert '<a href="/browse/creators?letter=a#everyone" aria-current="true">A</a>' in letters
        assert listed(page) == ["Abe"]
        page = client.get("/browse/creators?letter=w").text
        # Emoji in a name are passed over for its initials.
        assert listed(page) == ["🐾Whiskers Daily"]
        assert '<span class="avatar tone-' in page and ">WD</span>" in page

    def test_finding_someone(self, client, library):
        page = client.get("/browse/creators?q=whisk").text
        assert "1 creator matches “whisk”" in page and "🐾Whiskers Daily" in page and "Barkley" not in page
        assert "browse-letters" not in page and "browse-notice" not in page
        assert "Nobody by that name." in client.get("/browse/creators?q=zzz").text

    def test_saves_missing_a_creator(self, client, library):
        page = client.get("/browse/creators").text
        notice = re.search(r'<a class="browse-notice".*?</a>', page, re.S).group(0)
        assert 'href="/browse/creators/missing"' in notice and "Save missing a creator" in notice
        page = client.get("/browse/creators/missing").text
        assert "Saves missing a creator" in page and "nobody says who" in page and "Good boy" not in page

    def test_the_index(self, library):
        everyone = {c["key"]: c for c in museum.creator_index(library)}
        assert set(everyone) == {"@barkley", "@chefana", "@whiskers", "@abe"}    # a bare "@" is no one
        assert everyone["@whiskers"]["letter"] == "w" and everyone["@barkley"]["count"] == 3
        assert museum.creator_count(library) == 4


def saved(conn, n, when, platform="tiktok", title="a save", **more):
    """A save made on ``when`` (a date or ``YYYY-MM-DD``)."""
    item_id, _ = db.upsert_item(conn, {
        "canonical_url": f"https://example.com/{platform}/{n}", "shared_url": "x", "platform": platform,
        "resolve_status": "ok", "title": title, "saved_at": f"{when}T12:00:00+00:00", **more})
    return item_id


def years_back(n):
    today = datetime.now(timezone.utc).date()
    try:
        return today.replace(year=today.year - n)
    except ValueError:
        return today.replace(year=today.year - n, day=28)


class TestWhen:
    """Years and Dates, as one tab: any date, every year, every month."""

    def test_your_saves_by_when(self, client, library):
        page = client.get("/browse/when").text
        assert "By month" in page and 'href="/month/2025-03"' in page and "The last month" in page
        assert "topic-grid" not in page and "creator-card" not in page
        assert '<form class="when-pick" action="/browse/when" method="get">' in page

    def test_today_in_other_years(self, client, conn):
        saved(conn, 1, years_back(1), title="A year ago today")
        saved(conn, 2, years_back(3), title="Three years ago today")
        page = client.get("/browse/when").text
        assert "On this day" in page and "A year ago today" in page and "Three years ago today" in page
        day = years_back(0).strftime("%m-%d")
        assert f'href="/search?day={day}"' in page

    def test_a_date_you_pick(self, client, conn):
        saved(conn, 1, years_back(1), title="A year ago today")
        saved(conn, 2, years_back(3), title="Three years ago today")
        picked = years_back(1)
        page = client.get(f"/browse/when?date={picked.isoformat()}").text
        # The day's own part: further down, the week's old save may be any of them.
        day = page[:page.index("That day in other years")]
        assert "A year ago today" in day and "Three years ago today" not in day
        assert f"{picked.day} " in page and "1 save that day" in page
        assert f'href="/search?day={picked.strftime("%m-%d")}&amp;year={picked.year}"' in page
        # The same day in other years, one tap each.
        assert f'href="/browse/when?date={years_back(3).isoformat()}#day"' in page

    def test_years_ago_are_shortcuts(self, client, conn):
        saved(conn, 1, years_back(5))
        page = client.get(f"/browse/when?date={years_back(5).isoformat()}").text
        ago = re.search(r'<nav class="when-ago".*?</nav>', page, re.S).group(0)
        assert re.findall(r">([^<]+)</a>", ago) == ["Every year", "1 year ago", "2 years ago", "3 years ago",
                                                    "5 years ago", "10 years ago"]
        assert f'href="/browse/when?date={years_back(5).isoformat()}#day" aria-current="true">5 years ago' in ago

    def test_a_quiet_day_widens_to_its_week_unless_asked(self, client, conn):
        picked = date(2023, 6, 15)
        saved(conn, 1, "2023-06-17", title="Two days later")
        def day_card(url):
            page = client.get(url).text
            return page[page.index('class="when-day"'):page.index('class="when-years"')]
        card = day_card("/browse/when?date=2023-06-15")
        assert "The week of 15 June 2023" in card and "Two days later" in card
        card = day_card("/browse/when?date=2023-06-15&span=day")
        assert "Nothing saved that day." in card and "Two days later" not in card
        page = card
        assert 'href="/browse/when?date=2023-06-15&amp;span=week#day"' in page
        assert picked.isoformat() in page

    @pytest.mark.parametrize("bad", ["nonsense", "2999-01-01", "1850-05-05"])
    def test_a_date_that_cannot_be_falls_back_to_today(self, client, library, bad):
        page = client.get(f"/browse/when?date={bad}").text
        assert "On this day" in page

    def test_every_year_at_a_glance(self, conn):
        for n in range(3):
            saved(conn, 10 + n, f"2024-0{n + 1}-10", title="#dogs")
        saved(conn, 20, "2024-05-01", platform="instagram", title="#dogs")
        for n in range(5):
            saved(conn, 21 + n, f"2023-02-0{n + 1}")
        for n, y in enumerate(("2011", "2014")):
            saved(conn, 30 + n, f"{y}-07-01", platform="youtube")
        found = museum.year_counts(conn)
        years = {y["year"]: y for y in found["years"]}
        assert list(years) == ["2024", "2023"]
        assert years["2024"]["count"] == 4 and years["2024"]["months"][:5] == [1, 1, 1, 0, 1]
        assert [(a["platform"], a["count"]) for a in years["2024"]["apps"]] == [("tiktok", 3), ("instagram", 1)]
        assert years["2024"]["topic"] == "Dogs" and years["2024"]["href"] == "/search?year=2024"
        # The thin years at the very start fold into one.
        assert found["earlier"]["years"] == ["2011", "2014"] and found["earlier"]["count"] == 2
        assert found["busiest"]["year"] == "2023"

    def test_the_year_cards(self, client, library):
        page = client.get("/browse/when").text
        assert '<a class="year-card tone-lilac" href="/search?year=2025">' in page
        assert 'class="app-tiktok" style="width: 100.0%"' in page

    def test_old_addresses(self, client):
        for old in ("/browse/dates", "/browse/years"):
            resp = client.get(old, follow_redirects=False)
            assert resp.status_code == 301 and resp.headers["location"] == "/browse/when"


class TestFrom:
    def test_which_app_how_long_what_kind(self, client, conn):
        saved(conn, 1, "2020-01-01", platform="instagram", duration=30)
        saved(conn, 2, "2024-01-01", duration=45)
        saved(conn, 3, "2024-02-01", duration=400, format="video")
        saved(conn, 4, "2024-03-01")
        page = client.get("/browse/from").text
        cards = re.findall(r'<a class="from-card app-card-(\w+)" href="([^"]+)">.*?<span class="n">([^<]+)</span>\s*'
                           r'<span class="sub">([^<]+)</span>', page, re.S)
        assert cards == [("tiktok", "/search?platform=tiktok", "3", "75% · since 2024"),
                         ("instagram", "/search?platform=instagram", "1", "25% · since 2020")]
        assert 'href="/search?length=under1"' in page and 'href="/search?length=3to10"' in page
        assert "1 not measured yet" in page
        assert 'href="/search?format=video">Long-form video <span class="n">1</span>' in page

    def test_nothing_yet(self, client):
        assert "Nothing to browse yet." in client.get("/browse/from").text


class TestSearchLivesInBrowse:
    @pytest.mark.parametrize("path", ["/browse", "/browse/creators", "/browse/when", "/browse/from"])
    def test_one_search_box_on_every_tab(self, client, library, path):
        page = client.get(path).text
        assert page.count('name="q"') == 1
        assert '<form class="rr-search browse-search" action="/search" method="get" role="search" data-suggest>' in page
        # Browse has its own box, so the masthead's magnifier stays away.
        assert "masthead-search" not in page

    def test_results_wear_browse(self, client, library):
        page = client.get("/search?q=pasta&theme=Food+%26+cooking").text
        head = re.search(r'<header class="browse-head is-compact">.*?</header>', page, re.S).group(0)
        assert 'value="pasta"' in head and '<input type="hidden" name="theme" value="Food &amp; cooking">' in head
        assert "Search within these" in head and 'aria-current="page"' not in head
        bar = re.search(r'<nav class="rr-tabbar".*?</nav>', page, re.S).group(0)
        assert '<a href="/browse" class="is-on" aria-current="page">' in bar
        assert page.count('name="q"') == 1

    def test_finding_a_creator_is_who_not_q(self, client, library):
        page = client.get("/browse/creators?who=whisk").text
        assert "1 creator matches “whisk”" in page and 'name="who" value="whisk"' in page


@pytest.mark.parametrize("name, letters", [
    ("Marisol Cooks", "MC"), ("@city.desk", "CD"), ("🐾🐺SIBERIAN HUSKY PUPPIES🐺🐾", "SH"), ("✧✭", "?"), ("", "?")])
def test_initials(name, letters):
    assert initials(name) == letters


def test_an_empty_library(client):
    for path in ("/browse", "/browse/when", "/browse/from"):
        assert "Nothing to browse yet." in client.get(path).text
