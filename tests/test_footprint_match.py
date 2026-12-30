"""The same-person score: proof, evidence against, and what a copycat can't get past.
And what post times say beyond the time zone."""

import random
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from footprint import match, semantic
from footprint import timezone as tz
from footprint.profile import Profile
from tests.eval_footprint_benchmark import picture

NOW = datetime(2026, 12, 28, tzinfo=timezone.utc)


def _p(site="instagram.com", user="marisol", name=None, **kw):
    return Profile(site=site, name=site, username=user, url=kw.pop("url", f"https://{site}/{user}"),
                   display_name=name, **kw)


def _posts(start, hours=15, n=80, seed=1, quiet=(), days=90):
    rnd, out = random.Random(seed), []
    while len(out) < n:
        day = rnd.randrange(1, days)
        if not any(a <= day <= b for a, b in quiet):
            out.append(datetime(2026, 9, 1, tzinfo=timezone.utc) + timedelta(
                days=day, hours=start + rnd.random() * hours))
    return [t.isoformat() for t in sorted(out)]


def score(a, b, **context):
    return match.score(a, b, match.Context(now=NOW, **context))


class TestProof:
    def test_a_signed_proof_confirms(self):
        kb = _p("keybase.io")
        kb.prove("keybase", "https://github.com/mreyes", "Keybase proof (github: mreyes)")
        pair = score(kb, _p("github.com", "mreyes"))
        assert (pair.score, pair.band) == (95, "confirmed")
        assert pair.reasons[0] == "keybase.io proves the github.com account: Keybase proof (github: mreyes) (proof)"

    def _both_on(self, one, two):
        a, b = _p(name=one), _p("mastodon.social", name=two)
        for p in (a, b):
            p.prove("rel_me", "https://reyes.example", "checked")
        return score(a, b)

    def test_one_page_that_vouches_for_both_confirms(self):
        assert self._both_on("Marisol Reyes", "Marisol R").band == "confirmed"

    @pytest.mark.parametrize("other", ["Theo Lang", None])
    def test_but_a_page_can_be_shared(self, other):
        assert self._both_on("Marisol Reyes", other).band != "confirmed"

    def test_the_same_account_number(self):
        a, b = _p(external_ids={"facebook_uid": "77"}), _p("x.com", external_ids={"facebook_uid": "77"})
        assert score(a, b).band == "confirmed"
        b.external_ids = {"tiktok_id": "77"}
        assert score(a, b).score == 0

    def test_a_bluesky_name_that_is_the_domain_they_link_to(self):
        sky = _p("bsky.app", "reyes.example", "Marisol", url="https://bsky.app/profile/reyes.example")
        pair = score(sky, _p(links=["https://reyes.example"]))
        assert pair.score == 40 and "the domain that proves" in pair.reasons[0]
        assert score(sky, _p(links=["https://reyes.example/blog"])).score == 0

    def test_points_alone_never_confirm(self):
        link = ["https://reyes.example"]
        same = dict(name="Marisol Reyes", links=link, bio="Braising, sourdough, weeknight recipes",
                    location="Lisbon", orgs=["Cookery"], photo_hash="f0f0f0f0f0f0f0f0")
        a, b = _p(**same), _p("x.com", **{**same, "links": link + ["https://instagram.com/marisol"]})
        pair = score(a, b)
        assert (pair.score, pair.band) == (94, "very_likely")


class TestAgainst:
    def test_different_names(self):
        a = _p("instagram.com", "hana", "Hana Sato", links=["https://show.example", "https://x.com/miles"])
        b = _p("x.com", "miles", "Miles Reed", links=["https://show.example"])
        pair = score(a, b)
        assert pair.band == "possibly" and pair.conflicts == ["Different names: “Hana Sato” and “Miles Reed”"]
        assert pair.reasons[-1].endswith("(−30)")

    @pytest.mark.parametrize("one,two,expected", [
        ("Marisol Reyes", "marisol reyes ✨", "same"), ("The Guardian", "Guardian", "same"),
        ("Annika Voss", "A. Voss", "agree"), ("P. Nwachukwu", "Peter N", "agree"), ("Dulce", "Dulce R.", "agree"),
        ("Mozilla", "Mozilla Foundation", "part"), ("The Guardian", "Guardian US", "part"),
        ("Lee Howard", "Lee Howarth", "clash"), ("Hana Sato", "Miles Reed", "clash"),
        ("Hana Sato", "Мила Рид", ""), ("Vera", "Jo", ""), (None, "Jo", "")])
    def test_names(self, one, two, expected):
        assert match.compare_names(_p(user="q", name=one), _p("x.com", "z", two)) == expected
        assert match.compare_names(_p(user="q", name=two), _p("x.com", "z", one)) == expected

    def test_a_handle_can_spell_out_the_short_name_but_not_overrule_one(self):
        assert match.compare_names(_p(user="yusufdemir", name="Yusuf"), _p("x.com", "y", "Yusuf Demir")) == "agree"
        assert match.compare_names(_p(user="leehoward", name="Lee Howarth"), _p("x.com", "y", "Lee Howard")) == "clash"

    def test_awake_on_opposite_sides_of_the_world(self):
        a, b = _p(name="Sam Lee", post_times=_posts(13)), _p("x.com", name="Sam Lee", post_times=_posts(1))
        pair = score(a, b)
        assert pair.score == 0 and "Different time zones" in pair.conflicts[0]
        a.links = [b.url]  # a link explains it: a move, or a team
        assert score(a, b).conflicts == []

    def test_a_shared_routine_is_said_in_general_terms(self):
        quiet = [(20, 25), (48, 54)]
        a = _p(name="Sam Lee", post_times=_posts(6, n=120, seed=13, quiet=quiet))
        b = _p("x.com", name="Sam Lee", post_times=_posts(6, n=120, seed=14, quiet=quiet))
        reasons = score(a, b).reasons
        assert "Similar posting pattern, going by their public posts (+15)" in reasons
        assert not any(word in " ".join(reasons).lower() for word in ("awake", "quiet", "hours", "days"))

    def test_different_alphabets(self):
        a, b = _p(name="Nika", bio="Milan design student"), _p("x.com", "nika", bio="Учитель химии, Казань")
        assert "Cyrillic" in score(a, b).conflicts[0]
        assert match.script("Tokyo 東京で働くイラスト") is None  # mixed: no opinion
        assert match.script("東京で働くイラストレーター") == "EAST ASIAN"

    @pytest.mark.parametrize("bio", ["Fan page! Go follow Luna", "Not affiliated with the band", "Parody."])
    def test_an_account_that_says_it_isnt_them(self, bio):
        star = _p(name="Luna Vega", user="lunavega", links=["https://luna.example"], photo_hash="f0f0f0f0f0f0f0f0")
        fan = _p("x.com", "lunavega", "Luna Vega", bio=bio, photo_hash="f0f0f0f0f0f0f0f0",
                 links=[star.url, "https://luna.example"])
        assert score(star, fan).score == match.SAYS_NO_CEILING

    def test_being_a_fan_of_something_isnt_that(self):
        assert match.says_not(_p(name="Ana", bio="Arsenal fan, mother of two")) is None
        assert match.says_not(_p(user="chiefsfans", name="Ana")) is None
        assert match.says_not(_p(user="luna.fans", name="Luna")) == "fans"

    def _copycat(self, made):
        real = _p(name="Jonas Berg", user="jonasberg", photo_hash="f0f0f0f0f0f0f0f0", bio="Skier, coach, Oslo, podcasts")
        fake = _p("x.com", "jonasberg_team", "Jonas Berg", photo_hash="f0f0f0f0f0f0f0f0", links=[real.url],
                  bio=real.bio, created_at=made)
        return real, fake

    def test_a_new_account_cant_copy_its_way_in(self):
        real, fake = self._copycat("2026-12-10T00:00:00+00:00")
        pair = score(real, fake)
        assert pair.score == match.COPYABLE_CEILING and "18 days old" in pair.conflicts[0]
        real.links = [fake.url]  # the older account points to it: that can't be copied
        assert score(real, fake).score > match.VERY_LIKELY

    def test_an_old_one_is_scored_as_it_stands(self):
        assert score(*self._copycat("2019-01-01T00:00:00+00:00")).score > match.VERY_LIKELY


class TestMoreEvidence:
    def test_what_the_platform_wrote_is_not_a_bio(self):
        a, b = (_p("github.com", u, bio=f"{u} has {n} repositories available. Follow their code on GitHub.")
                for u, n in (("eff", 5), ("efforg", 240)))
        assert score(a, b).score == 0

    @pytest.mark.parametrize("one,two,points", [
        ("Delta Faucet", "Delta Faucet", 20), ("EFF", "E FF", 10), ("The Met", "The Met", 10), ("Leilani K", "Leilani K", 20)])
    def test_a_full_name_says_more_than_a_short_one(self, one, two, points):
        assert score(_p(name=one, user="q"), _p("x.com", "z", two)).score == points

    def test_one_link_page_that_lists_both(self):
        ig, tt = _p(name="Dulce"), _p("tiktok.com", "cakes", "Dulce R.")
        page = match.Listing("Linktree", "https://linktr.ee/dulce", {ig.key}, {tt.key})
        pair = score(ig, tt, pages=[page])
        assert pair.score == 60 and pair.reasons[0] == \
            "instagram.com links to Linktree, which lists the tiktok.com account (+35)"

    def test_an_article_both_link_to_is_weaker_than_a_site_of_their_own(self):
        def both(link):
            return score(_p(links=[link]), _p("x.com", "other", links=[link])).score
        assert both("https://charity.example/donate") == 20
        assert both("https://reyes.example") == both("https://linktr.ee/reyes") == both("https://reyes.carrd.co") == 35

    def test_organisations_and_uncommon_topics(self):
        assert score(_p(orgs=["Open Maps"]), _p("x.com", orgs=["open maps"])).score == 10
        assert score(_p(topics=["gis", "amharic"]), _p("x.com", topics=["GIS", "Amharic"])).score == 10
        assert score(_p(topics=["Python", "Rust"]), _p("x.com", topics=["python", "rust"])).score == 0

    @pytest.mark.parametrize("edit", ["crop", "border", "small"])
    def test_photos_that_were_cropped_or_framed(self, edit):
        whole, other = _p(), _p("x.com")
        whole.photo_hashes, other.photo_hashes = (match.photo_hashes(picture(2, e)) for e in ("none", edit))
        whole.photo_hash, other.photo_hash = whole.photo_hashes["dhash"], other.photo_hashes["dhash"]
        assert match.same_photo(whole, other)
        other.photo_hashes = match.photo_hashes(picture(9, edit))
        other.photo_hash = other.photo_hashes["dhash"]
        assert match.same_photo(whole, other) is None


class TestRhythm:
    def test_work_hours_and_free_time(self):
        monday = datetime(2026, 9, 7, tzinfo=timezone.utc)

        def rhythm(hours, days):
            times = [monday + timedelta(days=7 * w + d, hours=h, minutes=17) for w in range(6) for d in days for h in hours]
            return tz.hint(times)
        office = rhythm(range(9, 17), range(5))
        assert office.rhythm == "work_hours" and office.weekday_work_share >= 0.65
        assert rhythm(range(17, 23), range(7)).rhythm == "personal_offhours"

    def test_a_search_for_a_person_doesnt_say_when_they_work(self):
        h = tz.hint(_posts(12))
        assert h.rhythm and h.rhythm_note
        shown = h.for_a_person()
        assert set(shown) == {"posts", "platforms", "offset", "low", "high", "strength", "examples", "summary",
                              "automation", "automation_note"}
        assert ":00" in h.summary and ":00" not in shown["summary"]
        assert shown["summary"].split(".")[0] == h.summary.split(".")[0]  # the same guess

    def test_a_scheduler_posts_on_the_dot(self):
        day = datetime(2026, 9, 7, tzinfo=timezone.utc)
        rnd = random.Random(3)
        times = [day + timedelta(days=d, hours=rnd.randrange(8, 20), minutes=rnd.choice((0, 30))) for d in range(60)]
        h = tz.hint(times)
        assert h.automation == "likely_scheduled" and "100% of posts" in h.automation_note
        assert tz.hint(_posts(8)).automation == "organic"

    def test_quiet_gaps(self):
        day = datetime(2026, 9, 7, tzinfo=timezone.utc)
        assert tz.quiet_gaps([day, day + timedelta(hours=71), day + timedelta(hours=150)]) == \
            [(day + timedelta(hours=71), day + timedelta(hours=150))]

    def test_two_accounts_that_go_quiet_together(self):
        quiet = [(20, 25), (48, 54)]
        a, b = _posts(6, n=120, seed=1, quiet=quiet), _posts(6, n=120, seed=2, quiet=quiet)
        assert tz.shared_silences(a, b) == 2
        assert tz.shared_silences(a, _posts(6, n=120, seed=2, quiet=[(5, 10), (70, 76)])) == 0
        assert tz.shared_silences(a[:20], b) == 0

    def test_christmas_is_not_a_coincidence(self):
        def posts(seed):
            rnd = random.Random(seed)
            return [datetime(2026, 12, 1, rnd.randrange(8, 22), tzinfo=timezone.utc) + timedelta(days=d)
                    for d in [*range(0, 23), *range(33, 60)] for _ in range(2)]
        gaps = tz.quiet_gaps(posts(1))
        assert len(gaps) == 1 and tz._holidays(*gaps[0])


class TestLocalModel:
    A = _p(name="Leilani K", bio="Marine biologist in Hilo. I count reef fish")
    B = _p("x.com", "lk", "Leilani K", bio="Surveys of coral animals around Hilo, mostly parrotfish")

    def _answer(self, **kw):
        fact = dict(fact="Hilo", words_in_a="Hilo", words_in_b="around Hilo") | kw.pop("fact", {})
        return {"same_entity_likelihood": 0.9, "shared_facts": [fact]} | kw

    def test_a_fact_has_to_be_in_both_bios(self):
        assert semantic.checked_facts(self._answer(), self.A.bio, self.B.bio)
        for bad in (self._answer(fact=dict(words_in_b="works at Kaimana")), self._answer(fact=dict(words_in_a="in")),
                    self._answer(same_entity_likelihood=0.4), {}, None, "yes"):
            assert semantic.checked_facts(bad, self.A.bio, self.B.bio) == []

    async def _ask(self, respond):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await semantic.shared_meaning([self.A, self.B], client)

    @pytest.mark.asyncio
    async def test_ten_points_at_most(self, monkeypatch):
        import json
        monkeypatch.setenv("FOOTPRINT_OLLAMA_URL", "http://localhost:11434/")
        meaning = await self._ask(lambda r: httpx.Response(200, json={"response": json.dumps(self._answer())}))
        before, after = score(self.A, self.B), score(self.A, self.B, meaning=meaning)
        assert after.score == before.score + 10 and "a model on this computer" in after.reasons[-1]

    @pytest.mark.parametrize("url", [None, "https://ollama.example", "http://192.168.1.5:11434"])
    @pytest.mark.asyncio
    async def test_bios_never_leave_this_computer(self, monkeypatch, url):
        if url:
            monkeypatch.setenv("FOOTPRINT_OLLAMA_URL", url)
        else:
            monkeypatch.delenv("FOOTPRINT_OLLAMA_URL", raising=False)

        def never(request):
            raise AssertionError("asked " + str(request.url))
        assert await self._ask(never) == {}

    @pytest.mark.asyncio
    async def test_a_model_that_isnt_running_changes_nothing(self, monkeypatch):
        monkeypatch.setenv("FOOTPRINT_OLLAMA_URL", "http://localhost:11434")
        assert await self._ask(lambda r: httpx.Response(500)) == {}
