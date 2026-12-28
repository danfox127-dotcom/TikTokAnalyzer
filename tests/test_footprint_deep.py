"""Reading more from each profile: PGP keys, page markup, and more platforms."""

import base64
import json

import httpx
import pytest
import respx

from footprint import gpg, match, pagedata, profile
from footprint.profile import Profile
from tests.eval_footprint_benchmark import picture


# ------------------------------------------------------------------ PGP keys --

def packet(tag, body, new=False):
    if new:
        return bytes([0xC0 | tag, len(body)]) + body
    return bytes([0x80 | tag << 2 | 1]) + len(body).to_bytes(2, "big") + body


def armour(data, header=""):
    text = base64.b64encode(data).decode()
    lines = "\n".join(text[i:i + 64] for i in range(0, len(text), 64))
    return f"-----BEGIN PGP PUBLIC KEY BLOCK-----\n{header}\n{lines}\n=abcd\n-----END PGP PUBLIC KEY BLOCK-----\n"


KEY = packet(6, b"\x04" + b"k" * 40)
SIGNED = packet(2, b"\x04\x13" + b"s" * 20)
REVOKED = packet(2, b"\x04\x30" + b"s" * 20)


class TestGpg:
    @pytest.mark.parametrize("new", [False, True])
    @pytest.mark.parametrize("header", ["", "Comment: hello\n"])
    def test_addresses_are_read(self, new, header):
        key = armour(KEY + packet(13, "Åsa Lind <Asa@Lind.example>".encode(), new) + SIGNED
                     + packet(13, b"asa@work.example", new), header)
        assert gpg.user_ids(key) == ["Åsa Lind <Asa@Lind.example>", "asa@work.example"]
        assert gpg.emails(key) == ["asa@lind.example", "asa@work.example"]

    def test_a_withdrawn_address_is_left_out(self):
        key = armour(KEY + packet(13, b"A <old@a.example>") + SIGNED + REVOKED + packet(13, b"A <new@a.example>") + SIGNED)
        assert gpg.emails(key) == ["new@a.example"]

    def test_githubs_no_reply_address_is_left_out(self):
        assert gpg.emails(armour(packet(13, b"A <1+a@users.noreply.github.com>"))) == []

    @pytest.mark.parametrize("text", [
        "", "not a key", armour(b""), armour(b"\x01\x02"), armour(packet(13, b"A <a@b.example>")[:-4]), armour(b"\xff" * 9),
        # What GitHub sends when a key can't be exported.
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\nNote: The keys with the following IDs couldn't be exported\n\n\n=twTO\n"
        "-----END PGP PUBLIC KEY BLOCK-----"])
    def test_nonsense_gives_nothing(self, text):
        assert gpg.emails(text) == []


# --------------------------------------------------------------- page markup --

def page(*blocks):
    return "<html><head>" + "".join(
        f'<script type="application/ld+json">{json.dumps({"@context": "https://schema.org", **b})}</script>'
        for b in blocks) + "</head><body></body></html>"


PLATFORM = {"@type": "Organization", "name": "BigSite", "url": "https://bigsite.example",
            "email": "support@bigsite.example", "sameAs": ["https://x.com/bigsite"]}
PERSON = {"@type": "Person", "name": "Wren Hale", "alternateName": "@wren", "description": "Luthier",
          "jobTitle": "Luthier", "worksFor": {"@type": "Organization", "name": "Hale Guitars"},
          "alumniOf": [{"@type": "CollegeOrUniversity", "name": "Leeds"}], "email": "mailto:Wren@hale.example",
          "homeLocation": {"@type": "Place", "address": {"addressLocality": "Leeds", "addressCountry": "UK"}},
          "sameAs": ["https://hale.example"]}


class TestStructuredData:
    def test_the_person_is_read_and_the_platform_is_not(self):
        got = pagedata.structured(page(PLATFORM, {"@type": "ProfilePage", "mainEntity": PERSON}), "https://bigsite.example/wren", "wren")
        assert got["display_name"] == "Wren Hale"
        assert got["location"] == "Leeds, UK"
        assert got["links"] == ["https://hale.example"]
        assert got["orgs"] == ["Hale Guitars"]
        assert got["emails"] == ["wren@hale.example"]
        assert got["meta"] == {"job_title": "Luthier", "alumni_of": "Leeds"}

    @pytest.mark.parametrize("blocks", [[PLATFORM], [{**PERSON, "alternateName": "@someone-else"}], []])
    def test_nobody_else_on_the_page_is_mistaken_for_them(self, blocks):
        assert pagedata.structured(page(*blocks), "https://bigsite.example/wren", "wren") == {}

    def test_broken_markup_is_survived(self):
        assert pagedata.structured('<script type="application/ld+json">{oops</script>', "https://a.example", "a") == {}


class TestKnownSites:
    def read(self, monkeypatch, **found):
        monkeypatch.setattr(pagedata, "_socid", lambda: lambda page: found)
        return pagedata.known_site("<html>", "https://www.site.example/wren", "wren")

    def test_ids_are_the_accounts_own(self, monkeypatch):
        got = self.read(monkeypatch, username="wren", facebook_uid="1", uid="2", your_uid="3", photo_id="4",
                        fake_gaia_id="5", fullname="Wren")
        assert got["ids"] == {"facebook_uid": "1", "site.example uid": "2"}
        assert got["display_name"] == "Wren"

    def test_another_person_on_the_page_is_ignored(self, monkeypatch):
        assert self.read(monkeypatch, username="visitor", fullname="Somebody") == {}

    def test_an_address_the_page_doesnt_show_is_not_passed_on(self, monkeypatch):
        assert "hidden@a.example" not in str(self.read(monkeypatch, email="hidden@a.example", phone="123"))

    def test_the_package_makes_no_requests_of_its_own(self, monkeypatch):
        import sys

        import requests

        def refuse(*a, **k):
            raise AssertionError("a request was made")
        monkeypatch.setattr(requests.sessions.Session, "request", refuse)
        pagedata._socid()
        assert sys.modules["socid_extractor.schemes"].get_mymail_uid("wren") is None


@pytest.mark.parametrize("missing", ["extruct", "socid_extractor"])
def test_everything_works_without_the_packages(monkeypatch, missing):
    monkeypatch.setitem(__import__("sys").modules, missing, None)
    read = pagedata.structured if missing == "extruct" else pagedata.known_site
    assert read(page(PERSON), "https://a.example/wren", "wren") == {}


# ----------------------------------------------------------------- platforms --

async def fetch(site, username, url):
    async with httpx.AsyncClient() as client:
        return await profile.fetch(site, site, username, url, client)


def ok(**kw):
    return httpx.Response(200, **kw)


@pytest.mark.asyncio
class TestPlatforms:
    @respx.mock
    async def test_github(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "secret")
        api = respx.get("https://api.github.com/users/wren").mock(return_value=ok(
            json={"id": 7, "name": "Wren", "email": None, "company": "@halelabs", "avatar_url": None}))
        respx.get("https://api.github.com/users/wren/social_accounts").mock(return_value=httpx.Response(500))
        respx.get("https://api.github.com/users/wren/events/public").mock(side_effect=httpx.ConnectError("no"))
        respx.get("https://api.github.com/users/wren/orgs").mock(return_value=ok(json=[{"login": "luthiers"}]))
        respx.get("https://api.github.com/users/wren/repos").mock(return_value=ok(json=[
            {"language": "Rust", "topics": ["audio"], "fork": False}, {"language": "Go", "topics": ["k8s"], "fork": True}]))
        key = respx.get("https://github.com/wren.gpg").mock(return_value=ok(text=armour(packet(13, b"W <w@hale.example>"))))
        html = respx.get("https://github.com/wren").mock(return_value=ok(text="<html></html>"))
        p = await fetch("github.com", "wren", "https://github.com/wren")
        assert p.topics == ["Rust", "audio"]  # a copy of someone's project says nothing about them
        assert p.orgs == ["halelabs", "luthiers"]
        assert p.emails == ["w@hale.example"]
        assert p.sources["email w@hale.example"] == "their public PGP key on GitHub"
        assert p.external_ids == {"github_uid": "7"}
        assert api.calls[0].request.headers["Authorization"] == "Bearer secret"
        for route in (key, html):  # the token is for the API alone
            assert "Authorization" not in route.calls[0].request.headers

    @respx.mock
    async def test_keybase_keeps_only_proofs_that_still_hold(self):
        respx.get("https://keybase.io/_/api/1.0/user/lookup.json").mock(return_value=ok(json={"them": [{
            "basics": {"ctime": 1391657400}, "profile": {"full_name": "Wren", "bio": "hi", "location": "Leeds"},
            "proofs_summary": {"all": [
                {"proof_type": "twitter", "nametag": "wren", "state": 1, "service_url": "https://twitter.com/Wren"},
                {"proof_type": "github", "nametag": "old", "state": 2, "service_url": "https://github.com/old"}]}}]}))
        respx.get("https://keybase.io/wren").mock(return_value=ok(text="<html></html>"))
        p = await fetch("keybase.io", "wren", "https://keybase.io/wren")
        assert [v["target"] for v in p.verified_proofs] == ["x.com/wren"]
        assert p.links == ["https://twitter.com/Wren"]
        assert p.location == "Leeds"

    @respx.mock
    async def test_hacker_news(self):
        base = "https://hacker-news.firebaseio.com/v0"
        respx.get(f"{base}/user/wren.json").mock(return_value=ok(json={
            "created": 1160418092, "about": 'Guitars. <a href="https:&#x2F;&#x2F;hale.example">site</a> w@hale.example',
            "submitted": list(range(100))}))
        items = respx.get(url__regex=base + r"/item/\d+\.json").mock(return_value=ok(json={"time": 1790000000}))
        respx.get("https://news.ycombinator.com/user").mock(return_value=ok(text="<html></html>"))
        p = await fetch("news.ycombinator.com", "wren", "https://news.ycombinator.com/user?id=wren")
        assert p.links[0] == "https://hale.example"
        assert p.emails == ["w@hale.example"]
        assert items.call_count == len(p.post_times) == profile.HN_ITEMS

    @respx.mock
    async def test_youtube(self):
        cid = "UC" + "a" * 22
        respx.get("https://www.youtube.com/@wren").mock(return_value=ok(html=f'<html>"externalId":"{cid}" '
            '"url":"https://www.youtube.com/redirect?event=channel_header\\u0026redir_token=x\\u0026q=https%3A%2F%2Fhale.example%2F"'
            '"url":"https://www.youtube.com/redirect?event=video_description\\u0026q=https%3A%2F%2Fsponsor.example"</html>'))
        entry = "<entry><title>{}</title><published>2026-12-0{}T10:00:00+00:00</published></entry>"
        respx.get("https://www.youtube.com/feeds/videos.xml").mock(return_value=ok(text=(
            "<feed><title>Wren</title><published>2015-01-01T00:00:00+00:00</published>"
            + entry.format("Building a guitar", 1) + entry.format("My guitar &amp; me", 2) + "</feed>")))
        p = await fetch("youtube.com", "wren", "https://www.youtube.com/@wren")
        assert p.external_ids["youtube_channel_id"] == cid
        assert p.topics == ["guitar"]
        assert p.links == ["https://hale.example/"]  # not the sponsor's
        assert p.created_at.startswith("2015") and len(p.post_times) == 2

    @respx.mock
    async def test_any_mastodon_style_server(self):
        respx.get("https://small.example/@wren").mock(return_value=ok(html='<script id="initial-state"></script>'))
        respx.get("https://small.example/api/v1/accounts/lookup").mock(return_value=ok(json={
            "id": "9", "display_name": "Wren", "note": "<p>hi</p>", "fields": [
                {"name": "Site", "value": '<a href="https://hale.example">x</a>', "verified_at": "2024-01-01"},
                {"name": "Other", "value": '<a href="https://famous.example">x</a>', "verified_at": None}]}))
        respx.get("https://small.example/api/v1/accounts/9/statuses").mock(return_value=ok(json=[]))
        p = await fetch("small.example", "wren", "https://small.example/@wren")
        assert p.display_name == "Wren"
        assert [v["target"] for v in p.verified_proofs] == ["hale.example"]


@pytest.mark.parametrize("text,expected", [
    ("write to Me@Hale.example!", ["me@hale.example"]), ("@wren@small.example", []), ("a@b", []), (None, [])])
def test_addresses_in_a_bio(text, expected):
    assert profile.emails_in(text) == expected


def test_a_framed_photo_keeps_its_fingerprint():
    import imagehash

    def closest(a, b):
        a, b = (imagehash.hex_to_multihash(h["crop"]).segment_hashes for h in (a, b))
        return min(x - y for x in a for y in b)
    whole, framed, other = (match.photo_hashes(picture(*a)) for a in ((2,), (2, "border"), (9,)))
    assert set(whole) == {"dhash", "windows", "phash", "crop"}
    # Eight bits, not the package's own rule: that one matches some different pictures.
    assert closest(whole, framed) <= 8 < closest(whole, other)


def test_new_details_travel_with_the_profile():
    p = Profile(site="a", name="a", username="a", url="https://a.example")
    p.add("emails", ["x@a.example", "x@a.example", ""], "their bio")
    assert p.to_dict()["emails"] == ["x@a.example"]
