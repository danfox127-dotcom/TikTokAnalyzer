"""Other usernames somebody might use: which are tried, and whose they turn out to be. Everybody here is made up."""

import io
import random
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, ImageDraw

from footprint import aliases, match, nicknames, people, similar
from footprint.manifest import Probe, Site
from footprint.people import Clues
from footprint.pivot import Page
from footprint.profile import Profile

KEYS = {"instagram.com": "https://www.instagram.com/{account}/", "tiktok.com": "https://www.tiktok.com/@{account}",
        "github.com": "https://github.com/{account}", "pinterest.com": "https://www.pinterest.com/{account}/"}
SITES = {k: Site(key=k, name=k.split(".")[0].capitalize(), profile_url=u, probes=[Probe(
    source="t", id="t:" + k, url=u, found_codes=(200,), found_text=("profile",), missing_codes=(404,))])
    for k, u in KEYS.items()}


def _p(site, user, name=None, **kw):
    return Profile(site=site, name=SITES[site].name, username=user, url=KEYS[site].format(account=user),
                   display_name=name, **kw)


def _names(found):
    return [a.name for a in found]


class TestGuesses:
    def test_the_names_the_old_list_cut_off(self):
        got = _names(aliases.guesses("sarah.miller92", ["Sarah Miller"]))
        assert {"sarahmiller92", "sarahmiller", "sarah.miller", "smiller", "millersarah", "sarahm"} <= set(got)
        assert "sarah.miller92" not in got and len(got) == len(set(got)) <= aliases.MAX_GUESSES
        assert got.index("sarahmiller") < got.index("millersarah")

    def test_a_name_with_their_number_and_its_short_forms(self):
        got = {a.name: a.why for a in aliases.guesses("smiller92", ["Elizabeth Jane Miller | potter"])}
        assert "number in their username" in got["elizabethmiller92"]
        assert got["lizmiller"] == "Liz is another form of Elizabeth"
        assert "elizabethjmiller" in got and not any("potter" in n for n in got)

    def test_how_they_separate_words_comes_first(self):
        got = _names(aliases.guesses("mira.pots", ["Mira Okafor"]))
        assert got.index("mira.okafor") < got.index("mira_okafor")

    def test_a_project_is_not_a_first_and_last_name(self):
        got = _names(aliases.guesses("mudandfire", ["Mud and Fire"]))
        assert "mud_and_fire" in got and "mudfire" in got and "mfire" not in got and "mudf" not in got

    def test_with_no_name_at_all(self):
        got = _names(aliases.guesses("mudandfire"))
        assert {"realmudandfire", "mudandfirehq", "mudandfireofficial"} <= set(got)

    def test_long_and_odd_names_are_left_out(self):
        assert all(4 <= len(n) <= 30 for n in _names(aliases.guesses("a" * 29, ["山田 太郎", "One", "a b c d e f g"])))

    def test_their_other_usernames_are_built_on_too(self):
        assert "mira_makes" in _names(aliases.guesses("mirapots", aliases=["mira.makes"]))


@pytest.mark.parametrize("raw,want", [
    ("@Liz.Makes", "liz.makes"), ("orla.bsky.social", "orla"), ("orla@mastodon.test", "orla"), ("1234567", None),
    ("UC" + "a1" * 11, None), ("channel/UCx", None), ("ab", None), ("", None), (None, None)])
def test_usable(raw, want):
    assert aliases.usable(raw) == want


class TestKnown:
    SHOP = "https://mirapots.example"
    A = _p("instagram.com", "mirapots", "Mira Okafor", links=[SHOP])
    B = _p("github.com", "okaforbuilds", "Mira Okafor", links=[SHOP])
    C = _p("tiktok.com", "someoneelse", "Hugo Brandt", bio="Portland")

    def test_only_accounts_very_likely_theirs(self):
        got = aliases.known("mirapots", [self.A, self.B, self.C], Clues(), SITES)
        assert [(a.name, a.why) for a in got] == [("okaforbuilds", "Their name on Github")]

    def test_what_the_searcher_gave(self):
        got = _names(aliases.known("mirapots", [], Clues(other="pots, @mira_o, https://tiktok.com/@miramud"), SITES))
        assert got == ["mira_o", "miramud"]

    def test_their_link_page(self):
        pages = [Page("https://linktr.ee/miramud", "linktr.ee", [self.A]), Page("https://mirao.carrd.co", "carrd.co", [self.A]),
                 Page("https://linktr.ee/hugob", "linktr.ee", [self.C])]
        assert _names(aliases.known("mirapots", [self.A], Clues(), SITES, pages)) == ["miramud", "mirao"]


class TestNicknames:
    @pytest.mark.parametrize("a,b,want", [("Liz Miller", "Elizabeth Miller", "agree"), ("Sam Oda", "Samantha Oda", "agree"),
                                          ("Alexander Roe", "Alexandra Roe", "clash"), ("Liz Miller", "Elizabeth Stone", "clash"),
                                          ("Liz Miller", "Beth Miller", "clash")])
    def test_comparing_names(self, a, b, want):
        one, two = _p("github.com", "x", a), _p("tiktok.com", "y", b)
        assert match.compare_names(one, two) == match.compare_names(two, one) == want

    def test_others(self):
        assert nicknames.others("liz") == ["elizabeth"] and nicknames.others("zora") == []


def _photo(seed):
    rng = random.Random(seed)
    img = Image.new("L", (120, 120), rng.randrange(256))
    draw = ImageDraw.Draw(img)
    for _ in range(14):
        x, y, r = (rng.randrange(120) for _ in range(3))
        draw.ellipse((x - r // 2, y - r // 2, x + r // 2, y + r // 2), fill=rng.randrange(256))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


class Town:
    """Sites with these accounts on them: {(site, username): (name, bio, photo)}"""

    def __init__(self, accounts, broken=()):
        self.accounts, self.broken, self.asked = accounts, broken, []

    def __call__(self, request):
        host = request.url.host.removeprefix("www.")
        if host == "img.test":
            return httpx.Response(200, content=_photo(request.url.path), headers={"content-type": "image/png"})
        user = request.url.path.strip("/@")
        self.asked.append((host, user))
        if host in self.broken:
            return httpx.Response(429)
        if (host, user) not in self.accounts:
            return httpx.Response(404, text="nothing")
        name, bio, photo = self.accounts[host, user]
        image = f'<meta property="og:image" content="https://img.test/{photo}">' if photo else ""
        return httpx.Response(200, headers={"content-type": "text/html"}, text=(
            f'<html><head><title>{name}</title><meta property="og:title" content="{name}">{image}'
            f'<meta property="og:description" content="{bio}"></head><body class="profile"></body></html>'))


async def _find(town, username, anchors, clues=Clues(), **kw):
    async with httpx.AsyncClient(transport=httpx.MockTransport(town)) as client:
        for a in anchors:
            await match.fingerprint(a, client)
        return await similar.find(username, anchors, clues, SITES, client, None, {a.key for a in anchors}, **kw)


def _keys(rows):
    return {a["key"] for a in rows}


SHOP = "https://sarahmakes.example"


def _sarah(**kw):
    return _p("instagram.com", "sarah.miller92", "Sarah Miller", bio=f"Ceramics and glaze tests. {SHOP}", links=[SHOP],
              location="Portland", avatar_url="https://img.test/sarah", **kw)


@pytest.mark.asyncio
class TestFind:
    async def test_hers_are_found_and_strangers_are_not(self):
        town = Town({
            ("tiktok.com", "sarahmiller92"): ("Sarah Miller", f"clay! {SHOP}", ""),           # hers: same website
            ("pinterest.com", "millersarah"): ("Sarah M", "boards", "sarah"),                 # hers: same photo and name
            ("github.com", "sarahmiller"): ("Sarah Miller", "Kernel developer", "other"),     # same name only
            ("tiktok.com", "sarahmiller"): ("Sarah Miller", "Ceramics and glaze tests daily", "x1"),  # a likeness
            ("instagram.com", "smiller"): ("Steve Miller", "Trout", "x2"),
            ("instagram.com", "sarahm"): ("Sarah Mbeki", "Poems", "x3"),
            ("pinterest.com", "realsarahmiller"): ("Sarah Miller fan page", f"{SHOP}", ""),
        })
        r = await _find(town, "sarah.miller92", [_sarah()])
        assert _keys(r["accounts"]) == {"tiktok.com/sarahmiller92", "pinterest.com/millersarah"}
        assert _keys(r["maybe"]) == {"tiktok.com/sarahmiller"}
        assert r["found"] == 7
        row = next(t for t in r["tried"] if t["name"] == "sarahmiller92")
        assert row["found"] == row["tied"] == 1 and row["unsure"] == 0

    async def test_strangers_are_counted_and_never_named(self):
        town = Town({("github.com", "sarahmiller"): ("Sarah Miller", "Kernel developer in Leeds", "")})
        r = await _find(town, "sarah.miller92", [_sarah()])
        assert r["found"] == 1 and "Leeds" not in str(r) and "Kernel" not in str(r)

    async def test_an_account_that_only_links_to_her_may_be_a_fan(self):
        link = "https://www.instagram.com/sarah.miller92/"
        town = Town({("tiktok.com", "realsarahmiller"): ("Claydaily", f"Best potter: {link}", ""),
                     ("tiktok.com", "sarahmiller"): ("Sarah Miller", f"me: {link}", "")})
        r = await _find(town, "sarah.miller92", [_sarah()])
        assert _keys(r["accounts"]) == {"tiktok.com/sarahmiller"} and _keys(r["maybe"]) == {"tiktok.com/realsarahmiller"}

    async def test_a_cropped_looking_photo_is_not_enough_for_a_guess(self, monkeypatch):
        monkeypatch.setattr(match, "same_photo", lambda a, b: match.CROPPED)
        town = Town({("tiktok.com", "sarahmiller"): ("Sarah Miller", "", "x1")})
        r = await _find(town, "sarah.miller92", [_sarah()])
        assert r["accounts"] == [] and _keys(r["maybe"]) == {"tiktok.com/sarahmiller"}

    async def test_a_sites_stock_photo_is_not_her_photo(self):
        town = Town({("pinterest.com", n): ("Sarah Miller", "", "sarah") for n in ("sarahmiller", "sarahmiller92")})
        r = await _find(town, "sarah.miller92", [_sarah()])
        assert r["accounts"] == [] and r["found"] == 2

    async def test_a_name_she_really_uses_needs_less(self):
        also = _p("github.com", "glazelab", "Sarah Miller", links=[SHOP])
        town = Town({("tiktok.com", "glazelab"): ("Sarah Miller", "Ceramics and glaze tests daily", "")})
        r = await _find(town, "sarah.miller92", [_sarah(), also])
        assert _keys(r["accounts"]) == {"tiktok.com/glazelab"}
        assert r["tried"][0]["name"] == "glazelab" and r["accounts"][0]["from"] == "Their name on Github"

    async def test_a_nickname(self):
        liz = _p("instagram.com", "ehart7", "Elizabeth Hart", links=[SHOP])
        town = Town({("tiktok.com", "lizhart"): ("Liz Hart", SHOP, "")})
        r = await _find(town, "ehart7", [liz])
        assert r["accounts"][0]["key"] == "tiktok.com/lizhart" and r["accounts"][0]["score"] == 60

    async def test_a_colleague_is_not_her_because_of_a_clue(self):
        work = "https://acme.example"
        her = _p("instagram.com", "sarah.miller92", "Sarah Miller", links=[work])
        town = Town({("tiktok.com", "smiller"): ("Steve Miller", f"Sales {work}", ""),
                     ("github.com", "smiller"): ("Steve Miller", "Portland", "")})
        r = await _find(town, "sarah.miller92", [her], Clues(other="acme.example"))
        assert r["accounts"] == [] and _keys(r["maybe"]) == {"tiktok.com/smiller"}
        assert any(w.startswith("Different names") for w in r["maybe"][0]["why"])
        r = await _find(town, "sarah.miller92", [her], Clues(place="Portland"))
        assert r["accounts"] == r["maybe"] == []

    async def test_a_university_is_not_one_persons_page(self):
        uni = "https://www.westmoor.ac.uk"
        her = _p("instagram.com", "sarah.miller92", "Sarah Miller", links=[uni])
        r = await _find(Town({("tiktok.com", "sarahmiller"): ("Sarah Miller", uni, "")}), "sarah.miller92", [her])
        assert r["accounts"] == [] and _keys(r["maybe"]) == {"tiktok.com/sarahmiller"}

    async def test_a_copy_that_links_to_her(self):
        link = "https://www.instagram.com/sarah.miller92/"
        town = Town({("tiktok.com", "realsarahmiller"): ("Sarah Miller", link, "")})
        r = await _find(town, "sarah.miller92", [_sarah()])
        assert r["accounts"] == [] and "nothing of theirs links back" in r["maybe"][0]["why"][-1]
        assert r["maybe"][0]["compared"] == "Instagram @sarah.miller92"

    async def test_no_step_from_a_page_not_shown_to_be_hers(self):
        town = Town({("tiktok.com", "sarahmiller92"): ("Sarah Miller", f"{SHOP} https://github.com/clayhour", "")})
        r = await _find(town, "sarah.miller92", [_sarah()])
        assert _keys(r["accounts"]) == {"tiktok.com/sarahmiller92"} and ("github.com", "clayhour") not in town.asked

    async def test_one_step_further_and_no_more(self):
        town = Town({
            ("tiktok.com", "sarahmiller92"): ("Sarah Miller", f"{SHOP} https://www.pinterest.com/clayhour/ "
                                                               "https://github.com/bobstone", ""),
            ("pinterest.com", "clayhour"): ("Sarah Miller", f"{SHOP} https://github.com/thirdname", ""),
            ("github.com", "bobstone"): ("Bob Stone", "Friend", ""),
            ("github.com", "thirdname"): ("Sarah Miller", SHOP, ""),
            ("instagram.com", "clayhour"): ("Sarah Miller", SHOP, "")})
        her = _sarah()
        read = SimpleNamespace(pages=[Page(SHOP, None, [her], whose="named")], listings=lambda: [])
        r = await _find(town, "sarah.miller92", [her], pivoted=read)
        assert _keys(r["accounts"]) == {"tiktok.com/sarahmiller92", "pinterest.com/clayhour",
                                       "instagram.com/clayhour"}  # not her friend
        assert {h for h, u in town.asked if u == "bobstone"} == {"github.com"}  # who isn't looked up elsewhere
        step = {t["name"]: t["why"] for t in r["tried"] if t["kind"] == "step"}
        assert step["clayhour"] == "@sarahmiller92 on Tiktok links to it" and "thirdname" not in step
        assert not [u for _, u in town.asked if u == "thirdname"]

    async def test_what_the_searcher_knows(self):
        town = Town({("tiktok.com", "sarahmiller"): ("Sarah Miller", "Portland", ""),
                     ("github.com", "sarahmiller"): ("Sarah Miller", "See sarahmakes.example/shop", ""),
                     ("pinterest.com", "sarahmiller"): ("Hugo Brandt", "Portland", "")})
        r = await _find(town, "sarahpots", [], Clues("Sarah Miller", "Portland", "sarahmakes.example"))
        assert _keys(r["accounts"]) == {"github.com/sarahmiller"} and _keys(r["maybe"]) == {"tiktok.com/sarahmiller"}

    async def test_nothing_to_compare_with_asks_nobody(self):
        town = Town({})
        r = await _find(town, "sarahpots", [])
        assert town.asked == [] and r["tried"] == [] and "couldn't tell" in r["note"]

    async def test_a_site_that_refuses_is_left_alone(self):
        town = Town({}, broken=("github.com",))
        r = await _find(town, "sarah.miller92", [_sarah()])
        asked = [u for host, u in town.asked if host == "github.com"]
        assert len(asked) <= similar.GIVE_UP + similar.PER_SITE < len(r["tried"])
        assert all(t["unsure"] == 1 for t in r["tried"])

    async def test_progress_and_running_out_of_time(self, monkeypatch):
        seen = []

        async def tell(done, of):
            seen.append((done, of))
        r = await _find(Town({}), "sarah.miller92", [_sarah()], tell=tell)
        assert seen[-1] == (len(r["tried"]),) * 2
        monkeypatch.setattr(similar, "BUDGET", 0.0)
        r = await _find(Town({}), "sarah.miller92", [_sarah()])
        assert r["accounts"] == [] and all(t["found"] == 0 for t in r["tried"])


def test_who_to_compare_with():
    a, b = _p("instagram.com", "sarah", "Sarah Miller", bio="Clay"), _p("github.com", "sarah", "Sarah Oda", bio="Rust")
    bare = _p("tiktok.com", "sarah")

    def who(*profiles, clues=Clues()):
        found = list(profiles)
        return [p.key for p in similar.who(found, people.sort(found, match.assess(found), clues))]
    assert who(a, bare) == [a.key]             # the only real profile there is
    assert who(a, b, bare) == []               # two people, perhaps
    assert who(a, clues=Clues(place="Leeds")) == []
