"""The Footprint web app: pages render, results stream, reports download."""

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from footprint import store
from footprint.app import create_app
from footprint.manifest import Probe, Site


def _site(key, url, name):
    probe = Probe(source="whatsmyname", id=f"whatsmyname:{key}", url=url, found_codes=(200,),
                  found_text=('class="profile"',), missing_codes=(404,), missing_text=("No such user",),
                  known=("harborcoffee",))
    return Site(key=key, name=name, profile_url=url, probes=[probe])


SITES = {s.key: s for s in [
    _site("instagram.com", "https://www.instagram.com/{account}/", "Instagram"),
    _site("tiktok.com", "https://www.tiktok.com/@{account}", "TikTok"),
    _site("small.test", "https://small.test/{account}", "Small"),
]}

HOME = """<html><head><meta property="og:site_name" content="Harbor Coffee">
<script type="application/ld+json">{"@type":"Organization","sameAs":["https://instagram.com/harborcoffee"]}</script>
</head><body></body></html>"""


def _handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if request.url.host == "harbor.coffee":
        return httpx.Response(200, text=HOME, headers={"content-type": "text/html"})
    if request.url.host == "haveibeenpwned.com":
        return httpx.Response(200, json=[{
            "Name": "HarborShop", "Title": "Harbor Shop", "Domain": "harbor.coffee",
            "BreachDate": "2021-06-01", "AddedDate": "2021-07-01T00:00:00Z", "PwnCount": 5200,
            "DataClasses": ["Email addresses"], "IsVerified": True}])
    if "harborcoffee" in url and request.url.host != "small.test":
        page = ('<html><head><meta property="og:title" content="Harbor Coffee (@harborcoffee)">'
                '<meta property="og:description" content="Roasters. harbor.coffee/shop"></head>'
                '<body><div class="profile"></div></body></html>')
        return httpx.Response(200, text=page, headers={"content-type": "text/html"})
    return httpx.Response(404, text="No such user")


@pytest.fixture
def client():
    conn = store.connect(":memory:")
    http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    app = create_app(sites=SITES, client=http, conn=conn, auto_health=False)
    with TestClient(app) as tc:
        yield tc
    conn.close()


def _events(response) -> list[tuple[str, dict]]:
    out, event = [], None
    for line in response.iter_lines():
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            out.append((event, json.loads(line[6:])))
    return out


class TestPages:
    def test_search_page(self, client):
        r = client.get("/?u=harborcoffee")
        assert r.status_code == 200
        assert "Where does" in r.text and 'value="harborcoffee"' in r.text

    def test_brand_page(self, client):
        assert "one brand" in client.get("/brand").text

    def test_health_page_lists_every_site(self, client):
        r = client.get("/health")
        assert r.status_code == 200
        assert "Instagram" in r.text and "untested" in r.text


class TestSearchStream:
    def test_streams_results_details_match_and_done(self, client):
        with client.stream("GET", "/search/stream?u=@harborcoffee&scope=all") as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            events = _events(r)
        kinds = [k for k, _ in events]
        assert kinds[0] == "start" and kinds[-1] == "done"
        start = events[0][1]
        assert start["total"] == 3
        assert [b["site"] for b in start["big"]] == ["tiktok.com", "instagram.com"]
        results = [d for k, d in events if k == "result"]
        assert {r["site"]: r["status"] for r in results} == {
            "instagram.com": "found", "tiktok.com": "found", "small.test": "not_found"}
        details = [d for k, d in events if k == "details"]
        assert {d["display_name"] for d in details} == {"Harbor Coffee"}
        assert "match" in kinds and "timezone" in kinds
        assert kinds.index("match") < kinds.index("graph") < kinds.index("done")

    def test_links_are_followed_after_the_results_are_in(self, client):
        with client.stream("GET", "/search/stream?u=harborcoffee") as r:
            events = _events(r)
        kinds = [k for k, _ in events]
        # Both bios name harbor.coffee/shop, which lists the Instagram account.
        assert max(i for i, k in enumerate(kinds) if k == "result") < kinds.index("pivot_start")
        assert kinds.index("timezone") < kinds.index("pivot_start") < kinds.index("graph")
        graph = dict(events)["graph"]
        page = next(n for n in graph["nodes"] if n["kind"] == "page")
        assert page["theirs"] and page["url"] == "https://harbor.coffee/shop"

    def test_big_only_by_default(self, client):
        with client.stream("GET", "/search/stream?u=nobody") as r:
            events = _events(r)
        assert {d["site"] for k, d in events if k == "result"} == {"instagram.com", "tiktok.com"}

    def test_impossible_usernames_are_refused(self, client):
        assert client.get("/search/stream?u=two words").status_code == 400

    def test_speed_is_remembered(self, client):
        with client.stream("GET", "/search/stream?u=x&scope=all") as r:
            _events(r)
        n = client.app.state.conn.execute("SELECT COUNT(*) FROM timings").fetchone()[0]
        assert n == 3


class TestLookup:
    def test_an_email_in_the_search_box_goes_to_look_up(self, client):
        r = client.get("/", params={"u": "someone@harbor.coffee"}, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/lookup?q=someone%40harbor.coffee"

    def test_a_username_on_look_up_goes_to_search(self, client):
        r = client.get("/lookup", params={"q": "@harborcoffee"}, follow_redirects=False)
        assert r.headers["location"] == "/?u=harborcoffee"

    def test_the_page(self, client):
        r = client.get("/lookup", params={"q": "+1 212 555 0100"})
        assert r.status_code == 200
        assert "linked to" in r.text and "Have I Been Pwned" in r.text

    def test_a_phone_number_streams_its_facts(self, client):
        with client.stream("GET", "/lookup/stream", params={"q": "+1 212 555 0100"}) as r:
            events = _events(r)
        assert [k for k, _ in events] == ["kind", "phone", "done"]
        assert events[1][1]["area"] == "New York, NY"

    def test_an_email_streams_every_source(self, client):
        with client.stream("GET", "/lookup/stream", params={"q": "someone@harbor.coffee"}) as r:
            events = _events(r)
        kinds = [k for k, _ in events]
        assert kinds[0] == "kind" and kinds[-1] == "done"
        assert {"mail", "gravatar", "github", "linked", "handles"} <= set(kinds)

    def test_a_username_is_refused_by_the_stream(self, client):
        assert client.get("/lookup/stream", params={"q": "harborcoffee"}).status_code == 400


class TestBrand:
    def _report(self, client):
        url = "/brand/stream?name=Harbor%20Coffee&site=harbor.coffee&handles=@harborcoffee&scope=all"
        with client.stream("GET", url) as r:
            events = _events(r)
        assert events[0][0] == "website" and events[-1][0] == "done"
        return dict(events)["report"]

    def test_report_streams_and_saves(self, client):
        report = self._report(client)
        status = {r["site"]: r["status"] for r in report["rows"]}
        assert status["instagram.com"] == "confirmed"       # in the website's sameAs
        assert status["tiktok.com"] == "confirmed"          # links back to harbor.coffee
        assert status["small.test"] == "free"
        assert client.get(f"/brand/report/{report['id']}.json").json()["id"] == report["id"]

    def test_html_report_downloads_with_the_chosen_sameas(self, client):
        report = self._report(client)
        keep = "https://www.tiktok.com/@harborcoffee"
        r = client.get(f"/brand/report/{report['id']}",
                       params={"download": 1, "same_as": [keep, "https://evil.test/"]})
        assert r.status_code == 200
        assert 'filename="harbor-coffee-report.html"' in r.headers["content-disposition"]
        assert keep in r.text and "evil.test" not in r.text
        assert "<script src" not in r.text  # self-contained
        # Breach data shown to others must credit Have I Been Pwned, with a link.
        assert "Harbor Shop, Jun 2021: 5,200 accounts" in r.text
        assert '<a href="https://haveibeenpwned.com/">Breach data from Have I Been Pwned</a>' in r.text

    def test_unknown_report(self, client):
        assert client.get("/brand/report/nope").status_code == 404


class TestHealthRun:
    def test_re_check_now_runs_in_the_background(self, client):
        r = client.post("/health/run", follow_redirects=False)
        assert r.status_code == 303
        for _ in range(50):
            if not client.get("/health/progress").json()["running"]:
                break
            time.sleep(0.05)
        status = client.get("/health/progress").json()
        assert status["last_run"]
        page = client.get("/health?state=working").text
        assert "Instagram" in page


class TestQuiet:
    """What a search for a person must not leave behind or give away."""

    def _logged(self, path):
        import logging
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                 ("127.0.0.1:5000", "GET", path, "1.1", 200), None)

    def test_the_server_log_has_no_searches(self, client):
        import logging
        log = logging.getLogger("uvicorn.access")
        for path in ("/?u=someone", "/lookup/stream?q=ana%40example.com", "/search/stream?u=x&name=Ana&place=Lisbon"):
            record = self._logged(path)
            assert log.filter(record)
            assert record.getMessage() == f'127.0.0.1:5000 - "GET {path.split("?")[0]}?… HTTP/1.1" 200'
        record = self._logged("/health")
        assert log.filter(record) and '"GET /health HTTP' in record.getMessage()

    def test_post_times_never_reach_the_page(self, client):
        for url in ("/search/stream?u=harborcoffee", "/lookup/stream?q=harborcoffee@harbor.coffee"):
            with client.stream("GET", url) as r:
                events = _events(r)
            shown = [d for k, d in events if k in ("details", "pivot_details")]
            assert not any("post_times" in d for d in shown)
            for k, d in events:
                if k == "timezone":
                    assert not {"histogram", "quiet_utc", "rhythm_note"} & set(d)
        assert "tz-bars" not in client.get("/").text and "b-tz-bars" in client.get("/brand").text

    def test_a_crash_doesnt_print_who_was_searched(self, client, monkeypatch, caplog):
        async def broken(q, *a, **k):
            raise RuntimeError(f"no answer from https://site.test/{q}")
            yield
        monkeypatch.setattr("footprint.app.lookup.run", broken)
        with client.stream("GET", "/lookup/stream?q=ana@example.com") as r:
            assert "failed" in [k for k, _ in _events(r)]
        assert "lookup failed: RuntimeError" in caplog.text and "line " in caplog.text
        assert "ana@example.com" not in caplog.text

    def test_a_failed_background_step_doesnt_print_who_was_searched(self, client, monkeypatch, caplog):
        import gc

        async def broken(site, name, username, url, http):
            raise RuntimeError(f"no answer from {url}")
        monkeypatch.setattr("footprint.app.profile_mod.fetch", broken)
        with client.stream("GET", "/search/stream?u=harborcoffee") as r:
            assert "done" in [k for k, _ in _events(r)]
        gc.collect()  # Python reports a forgotten error when it clears the step away
        client.get("/healthz")
        assert "background step failed: RuntimeError" in caplog.text
        assert "harborcoffee" not in caplog.text

    def test_the_servers_own_crash_report_has_no_searches(self, client):
        import logging
        import sys
        searched = "ana@example.com"
        try:
            raise RuntimeError(searched)
        except RuntimeError:
            record = logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, "Exception in ASGI application\n", (),
                                       sys.exc_info())
        assert logging.getLogger("uvicorn.error").filter(record)
        shown = logging.Formatter().format(record)
        assert "Exception in ASGI application: RuntimeError" in shown and "line " in shown
        assert "ana@" not in shown
