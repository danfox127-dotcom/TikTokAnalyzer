"""Footprint's reader of public writing. Every account and post here is invented."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from footprint import corpus, pagefetch
from footprint.manifest import HONEST_AGENT
from footprint.profile import Profile

SKY = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
HN = "https://hacker-news.firebaseio.com/v0"


def account(site: str, username: str, url: str, **more) -> Profile:
    return Profile(site=site, name=site, username=username, url=url, **more)


def read(answers: dict, *profiles: Profile, website: str | None = None, names=()):
    """Harvest against made-up answers. Returns the corpora and the requests made."""
    asked: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        got = answers.get(str(request.url).split("?")[0], 404)
        if isinstance(got, int):
            return httpx.Response(got)
        if isinstance(got, str):
            kind = "text/html" if got.lstrip().startswith("<html") else \
                "application/rss+xml" if got.lstrip().startswith("<") else "text/plain"
            return httpx.Response(200, text=got, headers={"content-type": kind})
        return httpx.Response(200, json=got)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as web:
            h = corpus.Harvester(web)
            out = [await h.account(p) for p in profiles]
            return out + ([await h.website(website, names)] if website else [])

    return asyncio.run(go()), asked


def sky_post(text: str, n: int = 1, **more) -> dict:
    record = {"text": text, "createdAt": "2027-01-01T10:00:00Z"} | more.pop("record", {})
    return {"post": {"uri": f"at://did:plc:x/app.bsky.feed.post/p{n}", "record": record,
                     "author": {"handle": "orla.example"} | more.pop("author", {})}} | more


ORLA = account("bsky.app", "orla.example", "https://bsky.app/profile/orla.example")


def test_bluesky_keeps_their_words_and_says_where_from():
    text = "Café notes for @finn.example at kiln.example/glaze today"
    raw = text.encode()

    def facet(part: str, feature: dict) -> dict:
        start = raw.index(part.encode())
        return {"index": {"byteStart": start, "byteEnd": start + len(part.encode())}, "features": [feature]}

    feed = {"feed": [
        sky_post(text, record={"facets": [
            facet("@finn.example", {"$type": "app.bsky.richtext.facet#mention", "did": "did:plc:f"}),
            facet("kiln.example/glaze", {"$type": "app.bsky.richtext.facet#link", "uri": "https://kiln.example/glaze"})]}),
        sky_post("somebody else's words", 2, reason={"$type": "app.bsky.feed.defs#reasonRepost"}),
        sky_post("I agree", 3, reply={"parent": {"author": {"handle": "marta.bsky.social"}}})]}
    (c,), _ = read({SKY: feed}, ORLA)
    assert c.texts == ["Café notes for at today", "I agree"]
    assert c.outbound_urls == {"https://kiln.example/glaze": ["https://bsky.app/profile/orla.example/post/p1"]}
    assert set(c.mentions) == {"bsky.app/finn.example", "bsky.app/marta"}
    assert c.samples[0].source == "Bluesky's public API" and c.samples[0].at == "2027-01-01T10:00:00+00:00"


def test_bluesky_signed_out_visitors_turned_away_means_nothing_is_read():
    (c,), _ = read({SKY: {"feed": [sky_post("hello", author={"labels": [{"val": "!no-unauthenticated"}]})]}}, ORLA)
    assert not c.samples and "asked Bluesky" in c.notes[0]


def test_a_facet_that_claims_gigabytes_is_cut_to_the_text():
    facet = {"index": {"byteStart": 0, "byteEnd": 10**12}, "features": [{"$type": "x#link", "uri": "https://kiln.example/"}]}
    (c,), _ = read({SKY: {"feed": [sky_post("hello", record={"facets": [facet]})]}}, ORLA)
    assert list(c.outbound_urls) == ["https://kiln.example/"] and c.texts == [""]


def test_reposting_somebody_who_asked_that_changes_nothing():
    theirs = sky_post("hers", 2, reason={"$type": "x#reasonRepost"}, author={"labels": [{"val": "!no-unauthenticated"}]})
    (c,), _ = read({SKY: {"feed": [sky_post("mine"), theirs]}}, ORLA)
    assert c.texts == ["mine"]


def test_mastodon_without_boosts_mentions_or_quotes():
    base = "https://mastodon.social/api/v1/accounts"
    statuses = [
        {"url": "https://mastodon.social/@orla/1", "created_at": "2027-01-01T10:00:00Z",
         "content": '<p><a href="https://else.example/@finn" class="u-url mention">@finn</a> look at '
                    '<a href="https://kiln.example/a">this</a></p><blockquote>not mine</blockquote><p>Lovely</p>',
         "mentions": [{"acct": "finn@else.example"}]},
        {"reblog": {"id": "9"}, "content": "<p>boosted</p>"}]
    (c,), asked = read({f"{base}/lookup": {"id": "7"}, f"{base}/7/statuses": statuses},
                       account("mastodon.social", "orla", "https://mastodon.social/@orla"))
    assert c.texts == ["look at this\nLovely"]
    assert list(c.outbound_urls) == ["https://kiln.example/a"]
    assert list(c.mentions) == ["mastodon.social/finn@else.example"]
    assert parse_qs(urlsplit(str(asked[-1].url)).query)["exclude_reblogs"] == ["true"]


def test_hacker_news_reads_the_latest_and_drops_quotes_and_code():
    answers = {f"{HN}/user/orla.json": {"submitted": list(range(1, 90))}}
    answers |= {f"{HN}/item/{i}.json": {"id": i, "type": "comment", "deleted": True} for i in range(3, 90)}
    answers[f"{HN}/item/1.json"] = {"id": 1, "type": "comment", "time": 1798800000, "text":
                                    "&gt; what you said<p>I don&#x27;t think so, see "
                                    '<a href="https:&#x2F;&#x2F;kiln.example&#x2F;b">here</a><p><pre><code>x = 1</code></pre>'}
    answers[f"{HN}/item/2.json"] = {"id": 2, "type": "story", "url": "https://glaze.example/", "title": "Glaze"}
    (c,), asked = read(answers, account("news.ycombinator.com", "orla", "https://news.ycombinator.com/user?id=orla"))
    assert c.samples[0].text == "I don't think so, see here"
    assert c.outbound_urls == {"https://kiln.example/b": ["https://news.ycombinator.com/item?id=1"],
                               "https://glaze.example/": ["https://news.ycombinator.com/item?id=2"]}
    assert len(asked) == 1 + corpus.HN_ITEMS


def test_reddit_refusing_is_taken_as_an_answer():
    url = "https://www.reddit.com/user/{}/comments.json"
    a, b = (account("reddit.com", n, f"https://www.reddit.com/user/{n}") for n in ("orla", "finn"))
    (c, d), asked = read({url.format("orla"): 429, url.format("finn"): 200}, a, b)
    assert not c.samples and "refused to answer (429)" in c.notes[0]
    assert len(asked) == 1 and d.notes == c.notes, "a site that refused isn't asked again"
    assert asked[0].headers["user-agent"] == HONEST_AGENT


def test_reddit_comments():
    body = "&gt;".replace("&gt;", ">") + " quoted\n\nThanks u/finn_m, [this](https://kiln.example/c) helped"
    data = {"data": {"children": [{"data": {"body": body, "permalink": "/r/pots/1", "created_utc": 1798800000}},
                                  {"data": {"body": "[removed]"}}]}}
    (c,), _ = read({"https://www.reddit.com/user/orla/comments.json": data},
                   account("reddit.com", "orla", "https://www.reddit.com/user/orla"))
    assert c.texts == ["Thanks u/finn_m, this helped"]
    assert c.outbound_urls == {"https://kiln.example/c": ["https://www.reddit.com/r/pots/1"]}
    assert list(c.mentions) == ["reddit.com/finn_m"]


def test_github_their_words_only_and_no_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    api = "https://api.github.com"

    def commit(message, parents=1):
        return {"html_url": "https://github.com/orla/kiln/commit/1", "parents": [{}] * parents,
                "commit": {"message": message, "author": {"date": "2027-01-01T10:00:00Z", "email": "orla@kiln.example"}}}

    def comment(login, body):
        return {"type": "IssueCommentEvent", "payload": {"comment": {
            "user": {"login": login}, "body": body, "html_url": "https://github.com/a/b/issues/1#c"}}}

    answers = {
        f"{api}/search/commits": {"items": [commit("Fix the glaze timer\n\nCo-authored-by: Finn <finn@else.example>"),
                                            commit("Merge branch 'main'", 2), commit("Bump left-pad from 1 to 2")]},
        f"{api}/search/issues": {"items": [{"html_url": "https://github.com/a/b/pull/2", "body":
                                            "<!-- template -->\nThis adds a timer.\n```\ncode()\n```\n- [x] tests"}]},
        f"{api}/users/orla/events/public": [comment("orla", "> old\n\nThanks @finn!"), comment("finn", "not hers")],
        f"{api}/users/orla/repos": [{"name": "kiln", "html_url": "https://github.com/orla/kiln", "stargazers_count": 3},
                                    {"name": "copy", "fork": True}],
        "https://raw.githubusercontent.com/orla/kiln/HEAD/README.md":
            "# Kiln\n![badge](https://img.example/x.svg)\nA timer, see [docs](https://kiln.example/docs)."}
    (c,), asked = read(answers, account("github.com", "orla", "https://github.com/orla"))
    assert {s.kind: s.text for s in c.samples} == {"commit": "Fix the glaze timer", "issue": "This adds a timer.",
                                                   "comment": "Thanks @finn!", "readme": "Kiln\nA timer, see docs."}
    assert list(c.outbound_urls) == ["https://kiln.example/docs"] and list(c.mentions) == ["github.com/finn"]
    assert not any("authorization" in r.headers for r in asked)
    assert not any("copy" in str(r.url) for r in asked)


def rss(*items: tuple[str, str]) -> str:
    return "<rss><channel>" + "".join(
        f"<item><title>T</title><link>https://orla.example/{i}</link><dc:creator>{who}</dc:creator>"
        f"<pubDate>Fri, 01 Jan 2027 10:00:00 GMT</pubDate><content:encoded><![CDATA[{body}]]></content:encoded></item>"
        for i, (who, body) in enumerate(items)) + "</channel></rss>"


PAGE = ('<html><head><link rel="alternate" type="application/rss+xml" href="/comments/feed/">'
        '<link rel="alternate" type="application/rss+xml" href="/feed.xml"></head></html>')


def test_a_personal_site_by_the_feed_it_offers():
    footer = "<p>Subscribe to my newsletter for more kiln news</p>"
    feed = rss(("Orla", f"<p>First firing &amp; notes, <a href='/old'>as before</a>.</p>{footer}"),
               ("Orla", f"<p>Second firing</p>{footer}"))
    (c,), _ = read({"https://orla.example/": PAGE, "https://orla.example/feed.xml": feed}, website="https://orla.example/")
    assert c.texts == ["First firing & notes, as before.\nSubscribe to my newsletter for more kiln news", "Second firing"]
    assert c.samples[0].at == "2027-01-01T10:00:00+00:00" and not c.outbound_urls


def test_a_shared_blog_gives_only_their_own_posts():
    answers = {"https://orla.example/": PAGE,
               "https://orla.example/feed.xml": rss(("Orla Byrne", "<p>Mine</p>"), ("Finn", "<p>His</p>"))}
    (c,), _ = read(answers, website="https://orla.example/", names=["orla byrne"])
    assert c.texts == ["Mine"] and "other people" in c.notes[0]
    (c,), _ = read(answers, website="https://orla.example/")
    assert not c.samples, "nothing says whose posts are whose"


def test_a_colleagues_feed_isnt_theirs():
    answers = {"https://orla.example/": PAGE, "https://orla.example/feed.xml": rss(("Finn Marsh", "<p>His</p>"))}
    (c,), _ = read(answers, website="https://orla.example/", names=["orla byrne"])
    assert not c.samples and "other people" in c.notes[0]
    answers["https://orla.example/feed.xml"] = rss(("admin", "<p>Hers</p>"))
    (c,), _ = read(answers, website="https://orla.example/", names=["orla byrne"])
    assert c.texts == ["Hers"]


def test_youtube_descriptions():
    feed = ("<feed><entry><link rel='alternate' href='https://www.youtube.com/watch?v=1'/><published>2027-01-01T10:00:00Z"
            "</published><media:description>We fire a pot. https://kiln.example/v</media:description></entry></feed>")
    p = account("youtube.com", "orla", "https://youtube.com/@orla", external_ids={"youtube_channel_id": "UCx"})
    (c, none), _ = read({"https://www.youtube.com/feeds/videos.xml": feed}, p,
                        account("youtube.com", "finn", "https://youtube.com/@finn"))
    assert c.samples[0].kind == "video" and c.samples[0].url == "https://www.youtube.com/watch?v=1"
    assert list(c.outbound_urls) == ["https://kiln.example/v"]
    assert not none.samples and none.notes


@pytest.mark.parametrize("junk", [[], {}, None, 7, "text", {"feed": [None, {"post": []}, {"post": {"record": 3}}]},
                                  [{"content": 5, "mentions": "x"}], {"items": [{"commit": []}]}, {"submitted": "abc"}])
def test_strange_answers_never_raise(junk):
    places = [ORLA, account("mastodon.social", "orla", "https://mastodon.social/@orla"),
              account("news.ycombinator.com", "orla", "https://news.ycombinator.com/user?id=orla"),
              account("reddit.com", "orla", "https://www.reddit.com/user/orla"),
              account("github.com", "orla", "https://github.com/orla")]

    async def go():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=junk))
        async with httpx.AsyncClient(transport=transport) as web:
            return [await corpus.Harvester(web).account(p) for p in places]

    assert all(c.word_count == 0 for c in asyncio.run(go()))


def test_slow_sites_keep_what_arrived(monkeypatch):
    monkeypatch.setattr(corpus, "BUDGET", 0.1)

    async def answer(request):
        if request.url.path.endswith("2.json"):
            await asyncio.sleep(5)
        if "/user/" in request.url.path:
            return httpx.Response(200, json={"submitted": [1, 2]})
        return httpx.Response(200, json={"id": 1, "text": "hello", "type": "comment"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as web:
            return await corpus.Harvester(web).account(
                account("news.ycombinator.com", "orla", "https://news.ycombinator.com/user?id=orla"))

    c = asyncio.run(go())
    assert "Stopped after" in c.notes[0]


def test_limits_on_requests_and_samples(monkeypatch):
    monkeypatch.setitem(corpus.REQUESTS, "hacker-news.firebaseio.com", 4)
    answers = {f"{HN}/user/orla.json": {"submitted": list(range(1, 20))}}
    answers |= {f"{HN}/item/{i}.json": {"id": i, "text": f"post {i}", "type": "comment"} for i in range(1, 20)}
    (c,), asked = read(answers, account("news.ycombinator.com", "orla", "https://news.ycombinator.com/user?id=orla"))
    assert len(asked) == 4 and len(c.samples) == 3 and "limit" in c.notes[0]
    full = corpus.AccountCorpus("x/y")
    for i in range(corpus.MAX_SAMPLES + 5):
        full.add(f"post {i} " + "word " * 9000, "s", "u")
    assert len(full.samples) == corpus.MAX_SAMPLES and len(full.texts[0]) <= corpus.MAX_CHARS


def test_private_addresses_are_refused():
    p = account("home.example", "orla", "http://127.0.0.1/@orla", sources={"bio": "127.0.0.1's public API"})
    (c, d), asked = read({}, p, website="http://192.168.1.1/")
    assert not asked and "Not a public web address".lower() in c.notes[0].lower() and d.notes


def test_hostile_markup_is_quick():
    import time
    began = time.perf_counter()
    for junk in ("<" * 200_000, "<item" * 40_000, "<!--" * 50_000, "[" * 200_000, "![](" * 50_000, "![](" + "a" * 200_000, "[](" + " " * 200_000, "<a " * 70_000):
        corpus._from_html(junk), corpus._from_markdown(junk), corpus._entries(junk)
    assert time.perf_counter() - began < 5


def test_nothing_is_kept_or_printed():
    c = corpus.AccountCorpus("bsky.app/orla")
    c.add("a private-sounding thought", "Bluesky's public API", "https://bsky.app/x", urls=["https://kiln.example/"])
    assert "thought" not in repr(c) + repr(c.samples) and "kiln" not in repr(c) + repr(c.samples)
    source = Path(corpus.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\bstore\b|sqlite|logging|open\(|write_text|github_headers", source)


def test_pagefetch_json_may_quote_a_bot_wall():
    async def go():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"t": "captcha-delivery.com"}))
        async with httpx.AsyncClient(transport=transport) as web:
            return await pagefetch.get("https://a.example/", web, ("json",))

    assert json.loads(asyncio.run(go()).text)["t"]
