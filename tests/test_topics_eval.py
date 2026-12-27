"""The test of Faves' topics: is the test itself fair? Made-up saves throughout."""

import json
import random

import pytest

np = pytest.importorskip("numpy")

from favorites import themes as T  # noqa: E402
from scripts.topics_eval import library as L  # noqa: E402
from scripts.topics_eval import methods as M  # noqa: E402
from scripts.topics_eval import sample as S  # noqa: E402
from scripts.topics_eval import score as X  # noqa: E402

SUBJECTS = {
    "Dogs": ("my puppy learns to fetch in the snow", "dogs"),
    "Food & cooking": ("a slow sourdough loaf with garlic butter", "recipe"),
    "Music": ("the guitar solo everyone asks me about", "music"),
    "Gardening & plants": ("repotting tired houseplants before spring", "gardening"),
}


def made_up(n=400, seed=1):
    """A library where every creator keeps to one subject, and a third of the
    saves say nothing at all about it. Returns (library, the true topics)."""
    rng, items, truth = random.Random(seed), [], {}
    for i in range(1, n + 1):
        creator = rng.randrange(n // 5)
        topic = list(SUBJECTS)[creator % len(SUBJECTS)]
        words, tag = SUBJECTS[topic]
        blank = rng.random() < 0.33
        items.append({
            "id": i, "canonical_url": f"https://example.com/{i}", "resolve_status": "ok",
            "platform": rng.choice(["tiktok", "tiktok", "instagram", "youtube"]),
            "title": "wait for it" if blank else f"{words} {i} #{tag}", "description": None,
            "tags": json.dumps([] if blank else [tag]), "creator_handle": f"@maker{creator}",
            "saved_at": f"2026-{1 + i % 12:02d}-01T00:00:00+00:00"})
        truth[f"https://example.com/{i}"] = topic
    lib = L.from_dict({"items": items})
    world = M.World(lib, ())
    way = M.Rules(world)
    for i in lib.rows:                      # filed the way the app would have
        lib.rows[i]["themes"] = json.dumps(way.answer(i).topics)
    return lib, truth


@pytest.fixture(scope="module")
def drawn():
    lib, truth = made_up()
    return lib, truth, S.draw(lib, per_group=20, spare=4)


def judged(plan, truth, change=()):
    return {e["url"]: {"main": "Travel" if e["url"] in change else truth[e["url"]], "also": []}
            for e in plan["picked"]}


@pytest.fixture(scope="module")
def golden(drawn):
    lib, truth, plan = drawn
    return S.lock(lib, plan, judged(plan, truth), judged(plan, truth))


def filed_by_hand(lib, choices):
    """The same library after you gave some saves a topic yourself."""
    rows = {i: {**r, "themes": json.dumps([choices[i]])} if i in choices else r for i, r in lib.rows.items()}
    return L.Library(rows, lib.filed, T.Rules(item_add={i: {t} for i, t in choices.items()}), lib.meta)


class TestTheDraw:
    def test_equal_groups_the_same_every_time(self, drawn):
        lib, _, plan = drawn
        assert [sum(e["group"] == g for e in plan["picked"]) for g in S.GROUPS] == [20] * 4
        assert plan == S.draw(lib, per_group=20, spare=4)
        assert len({e["url"] for e in plan["picked"] + plan["spares"]}) == 96

    def test_no_creator_is_in_both_splits(self, drawn):
        lib, _, plan = drawn
        sides = {}
        for e in plan["picked"] + plan["spares"]:
            sides.setdefault(lib.creator(lib.by_url[e["url"]]), set()).add(e["split"])
        assert all(len(s) == 1 for s in sides.values())
        tune = sum(e["split"] == "tune" for e in plan["picked"])
        assert 16 <= tune <= 24                       # 30% of 80, give or take a creator

    def test_a_small_group_gives_what_it_has(self):
        lib, _ = made_up(60)
        plan = S.draw(lib)
        assert len(plan["picked"]) == 60 and not plan["spares"]

    def test_a_small_groups_empty_places_go_to_the_biggest(self):
        lib, _ = made_up()
        for i in [i for i, r in lib.rows.items() if r["platform"] == "youtube"][8:]:
            lib.rows[i]["platform"] = "tiktok"
        plan = S.draw(lib, per_group=20, spare=4)
        got = {g: sum(e["group"] == g for e in plan["picked"]) for g in S.GROUPS}
        few = plan["sizes"]["youtube"]
        assert 0 < few <= 8 and got == {"tiktok": 40 - few, "instagram": 20, "youtube": few, "undefined": 20}
        assert len({e["url"] for e in plan["picked"] + plan["spares"]}) == len(plan["picked"] + plan["spares"])
        sides = {}
        for e in plan["picked"] + plan["spares"]:
            sides.setdefault(lib.creator(lib.by_url[e["url"]]), set()).add(e["split"])
        assert all(len(x) == 1 for x in sides.values())

    def test_undefined_is_what_the_rules_leave_blank_not_what_you_then_filed(self, drawn):
        lib, _, plan = drawn
        blank = next(lib.by_url[e["url"]] for e in plan["picked"] if e["group"] == "undefined")
        yours = filed_by_hand(lib, {blank: "Travel"})
        assert yours.stored(blank) == ["Travel"]
        assert S.groups_of(yours) == S.groups_of(lib) and S.groups_of(yours)[blank] == "undefined"


class TestThePage:
    def test_it_never_says_where_the_app_has_it(self, drawn):
        lib, _, plan = drawn
        cards = S.sheet(lib, plan)
        assert set(cards["cards"][0]) == {"url", "pool", "platform", "title", "text", "by", "handle"}
        assert "undefined" not in json.dumps(cards)
        order = [c["url"] for c in cards["cards"]]
        assert order != [e["url"] for e in plan["picked"]]

    def test_a_caption_cannot_break_out_of_the_page(self):
        card = {"url": "u", "title": "</script><script>alert(1)</script>"}
        html = S.page({"cards": [card], "spares": []}, "labels")
        assert "</script><script>alert" not in html and html.count("</script>") == 1

    def test_saves_are_never_written_into_a_git_folder(self, tmp_path):
        (tmp_path / "project" / ".git").mkdir(parents=True)
        with pytest.raises(SystemExit, match="public"):
            L.dump({}, tmp_path / "project" / "data" / "eval_themes.json")
        assert L.dump({}, tmp_path / "elsewhere" / "eval_themes.json").exists()


class TestTwoJudges:
    A = {"main": "Dogs", "also": ["Comedy & humour"]}

    @pytest.mark.parametrize("other,quarrel", [
        ({"main": "Dogs"}, False),
        ({"main": "Comedy & humour"}, False),                    # you called it fair
        ({"main": "Travel", "also": ["Dogs"]}, False),           # they called yours fair
        ({"main": "Travel"}, True),
        ({"main": S.NONE}, True),
        ({"main": None, "gone": True}, False),                   # couldn't tell
    ])
    def test_what_needs_settling(self, other, quarrel):
        assert S.disagree(self.A, other) is quarrel

    def test_agreement_allows_for_luck(self):
        a = {str(i): {"main": "Dogs" if i < 5 else "Cats"} for i in range(10)}
        b = {str(i): {"main": "Dogs" if i in (0, 1, 2, 3, 9) else "Cats"} for i in range(10)}
        got = S.agreement(a, b)
        assert got["same_main_topic"] == 0.8 and got["kappa"] == pytest.approx(0.6)

    def test_open_disagreements_stop_the_lock(self, drawn):
        lib, truth, plan = drawn
        one = plan["picked"][0]["url"]
        you, other = judged(plan, truth), judged(plan, truth, change={one})
        cards = S.second_look(S.sheet(lib, plan), you, other)
        assert [c["url"] for c in cards["cards"]] == [one]
        assert set(cards["cards"][0]["between"]) == {truth[one], "Travel"}
        with pytest.raises(SystemExit, match="1 disagreements"):
            S.lock(lib, plan, you, other)
        got = S.lock(lib, plan, you, other, {one: {"main": S.NONE}})
        assert next(x for x in got["items"] if x["url"] == one)["main"] is None

    def test_a_topic_that_is_not_one_is_refused(self):
        with pytest.raises(SystemExit, match="Doggos"):
            S.answers({"answers": {"u": {"main": "Doggos"}}})


class TestTheLock:
    def test_each_group_counts_for_its_size_in_the_library(self, drawn, golden):
        _, _, plan = drawn
        for g in S.GROUPS:
            assert sum(x["weight"] for x in golden["items"] if x["group"] == g) == pytest.approx(plan["sizes"][g], abs=1e-3)

    def test_a_save_nobody_can_judge_is_left_out(self, drawn):
        lib, truth, plan = drawn
        you = judged(plan, truth)
        you[plan["picked"][0]["url"]] = {"main": None, "gone": True}
        got = S.lock(lib, plan, you, judged(plan, truth))
        assert len(got["items"]) == 79 and got["could_not_judge"] == 1
        assert sum(x["weight"] for x in got["items"]) == pytest.approx(sum(plan["sizes"].values()), abs=1e-3)

    def test_a_changed_answer_shows(self, golden, tmp_path):
        path = L.dump(golden, tmp_path / "eval_themes.json")
        assert S.read_locked(path)["items"] == golden["items"]
        golden_copy = json.loads(path.read_text())
        golden_copy["items"][0]["main"] = "Travel"
        path.write_text(json.dumps(golden_copy))
        with pytest.raises(SystemExit, match="changed since"):
            S.read_locked(path)


def test_the_scores_worked_out_by_hand():
    item = lambda main, *also, weight=1: {"main": main, "also": list(also), "weight": weight}
    items = [item("Dogs"), item("Dogs", "Travel"), item("Music", weight=2), item(None), item("Cats")]
    given = [["Dogs"], ["Travel", "Music"], [], [], ["Dogs"]]
    got = X.score(items, given)
    assert got["precision"] == pytest.approx(2 / 4)      # Dogs, Travel right; Music, Dogs wrong
    assert got["recall"] == pytest.approx(1 / 5)         # of weight 5 with a topic, only the first
    assert got["undefined"] == pytest.approx(3 / 6)      # the Music one (counting double) and the None
    assert got["missed"] == pytest.approx(2 / 6)         # leaving the None blank was right
    assert got["f1"] == pytest.approx(2 * .5 * .2 / .7)


class TestNoPeeking:
    def test_your_own_choice_for_a_test_save_is_hidden(self, drawn):
        lib, _, _ = drawn
        lib = L.Library(lib.rows, rules=T.Rules(item_add={1: {"Travel"}, 2: {"Travel"}}))
        world = M.World(lib, [1])
        assert "Travel" not in world.alone[1] and "Travel" in world.alone[2]

    def test_the_nearest_topic_learns_from_no_test_save(self, drawn, golden):
        lib, _, _ = drawn
        contest = X.Contest(lib, golden, [])
        near = M.Nearest(contest.world, M.WordCounts(["a"]))
        assert near.known and not set(near.known) & set(contest.id.values())

    def test_a_creators_tally_leaves_the_save_itself_out(self, drawn):
        lib, _, _ = drawn
        world = M.World(lib, ())
        creator = M.Creator(world)
        i = next(i for i in lib.rows if world.alone[i] and len(world.others(i)) > 3)
        n = next(iter(creator.shares(i).values()))[2]
        assert n == sum(bool(world.alone[j]) for j in world.others(i))


class TestTheMethods:
    def test_the_rules_answer_as_the_app_filed_them(self, drawn):
        assert X.faithful(drawn[0])["matches_app"] == 1

    def test_one_other_save_can_be_enough_for_the_creator_method(self):
        lib = L.from_dict({"items": [
            {"id": 1, "canonical_url": "a", "platform": "tiktok", "title": "my puppy #dogs", "tags": '["dogs"]', "creator_handle": "@m"},
            {"id": 2, "canonical_url": "b", "platform": "tiktok", "title": "wait for it", "creator_handle": "@m"}]})
        world = M.World(lib, ())
        assert M.Rules(world).answer(2).topics == []
        got = M.Creator(world).answer(2)
        assert got.topics == ["Dogs"] and got.why["Dogs"] == "1 of 1 other saves by @m is in Dogs"

    def test_every_topic_comes_with_a_reason(self, drawn):
        world = M.World(drawn[0], ())
        near = M.Nearest(world, M.WordCounts([M.words_of(r) for r in drawn[0].rows.values()]), near=0.1, clear=0)
        both = M.Together(M.Rules(world), M.Creator(world), near)
        for i in list(drawn[0].rows)[:80]:
            for m in (near, both):
                a = m.answer(i)
                assert set(a.why) >= set(a.topics) and all(a.why[t] for t in a.topics)

    def test_too_few_words_is_not_placed(self, drawn):
        world = M.World(L.from_dict({"items": [
            {"id": 1, "canonical_url": "a", "platform": "tiktok", "title": "wow"}]}), ())
        assert M.Nearest(world, M.WordCounts(["wow"]), near=0, clear=0).answer(1).topics == []


class TestTheContest:
    def test_settings_come_only_from_the_tuning_saves(self, drawn, golden):
        lib, _, _ = drawn
        words = [M.WordCounts([M.words_of(r) for r in lib.rows.values()])]
        one = X.Contest(lib, golden, words).tune()
        shuffled = json.loads(json.dumps(golden))
        for x in shuffled["items"]:
            if x["split"] == "held-out":
                x["main"] = "Travel"
        assert X.Contest(lib, shuffled, words).tune() == one

    def test_a_better_method_wins_and_the_same_one_does_not(self, drawn, golden):
        lib, _, _ = drawn
        contest = X.Contest(lib, golden, [M.WordCounts([M.words_of(r) for r in lib.rows.values()])])
        card = contest.final(contest.tune())
        checks = card["methods"]["B"]["gate"]
        assert checks["recall is higher"] and checks["missed Undefined is lower"]
        items = contest.part("held-out")
        same = [a.topics for a in contest.run(M.Rules(contest.world), items)]
        draws = X.redraw(items, [x["url"] for x in items], same, same, draws=200)
        assert draws["f1"]["leads_in"] == 0
        s = X.score(items, same)
        assert not any(v for k, v in X.gate(s, s, draws, 1, True).items() if "lower" in k or "higher" in k)

    def test_what_can_be_seen_without_answers(self, drawn):
        got = X.look(drawn[0])
        assert got["saves"] == 400 and sum(got["groups"].values()) == 400
        assert sum(got["why_undefined"].values()) == got["groups"]["undefined"]
        assert got["creator_predicts_main_topic"]

    def test_your_own_filing_does_not_flatter_the_rules(self, drawn):
        lib, _, _ = drawn
        blank = [i for i, g in S.groups_of(lib).items() if g == "undefined"]
        got = X.look(filed_by_hand(lib, {i: "Travel" for i in blank[:10]}))
        assert got["undefined"]["rules_alone"] == pytest.approx(len(blank) / 400)
        assert got["undefined"]["in_the_app"] == pytest.approx((len(blank) - 10) / 400)
        assert got["filed_by_hand"] == {"saves": 10, "the_rules_left_blank": 10}
        assert got["within_reach"]["blank"] == len(blank)

    def test_saves_with_no_details_are_counted_by_month(self, drawn):
        rows = {i: dict(r) for i, r in drawn[0].rows.items()}
        for i in (3, 15):                                   # both saved in April
            rows[i]["resolve_status"] = "pending"
        got = X.look(L.Library(rows))
        assert got["saves"] == 398 and got["no_details"] == {"2026-04": 2}

    @pytest.mark.parametrize("text,english", [
        ("this is how you teach a puppy to sit and stay", True),
        ("Trying an IPA @someone #beer #fyp #craftbeer #brewery #hops #ale", None),
        ("bombastic side eye #dogs #fyp #pets #husky #puppy #funny", None),
        ("esta es la mejor receta de pan para hacer en casa", False),
        ("Любовь онлайн и ещё много разных историй о жизни", False),
        ("Trattoria Da Enzo Trastevere Roma pasta carbonara", None),
    ])
    def test_hashtags_and_names_are_not_a_foreign_language(self, text, english):
        assert X.looks_english(text) is english


class TestTheEarlyRead:
    def test_it_asks_only_about_saves_you_filed_that_were_not_drawn(self, drawn):
        lib, truth, plan = drawn
        out = {lib.by_url[e["url"]] for e in plan["picked"] + plan["spares"]}
        groups = S.groups_of(lib)
        free = [i for i in groups if i not in out and groups[i] == "undefined"][:12]
        assert len(free) == 12
        yours = filed_by_hand(lib, {i: truth[lib.rows[i]["canonical_url"]] for i in [*free, *out]})
        got = X.early(yours, plan, [])
        assert got["saves"] == {"the_rules_left_blank": 12, "the_rules_filed": 0}
        # A was blank on every one: seeing your choices would have filled them.
        assert got["the_rules_left_blank"]["A"]["gave_one_of_yours"] == 0
        assert got["the_rules_left_blank"]["B"]["gave_one_of_yours"] > 0.5

    def test_it_learns_from_none_of_the_saves_it_asks_about(self, drawn, monkeypatch):
        lib, truth, plan = drawn
        out = {lib.by_url[e["url"]] for e in plan["picked"] + plan["spares"]}
        free = [i for i in lib.rows if i not in out][:30]
        yours = filed_by_hand(lib, {i: truth[lib.rows[i]["canonical_url"]] for i in free})
        seen, real = [], M.Nearest.__init__
        def spy(self, *a, **k):
            real(self, *a, **k)
            seen.append(set(self.known))
        monkeypatch.setattr(M.Nearest, "__init__", spy)
        got = X.early(yours, plan, [M.WordCounts([M.words_of(r) for r in lib.rows.values()])])
        assert seen and all(k and not k & (set(free) | out) for k in seen)
        assert "https://" not in json.dumps(got)            # totals only
        assert 0 <= got["the_rules_filed"]["C (word counts)"]["best_guess_is_one_of_yours"] <= 1


@pytest.fixture(scope="module")
def second(drawn):
    from scripts.topics_eval import fresh as F
    lib, truth, first = drawn
    used = {e["url"] for e in first["picked"] + first["spares"]}
    plan = F.fresh_plan(lib, used, seed=5)
    words = M.WordCounts([M.words_of(r) for r in lib.rows.values()])
    return F, lib, truth, used, plan, F.seal(lib, plan, words, None)


class TestAFreshTest:
    """Answers are sealed before anyone labels, and nothing is used twice."""

    def test_it_draws_only_saves_no_test_has_used(self, second):
        F, lib, truth, used, plan, sealed = second
        urls = [e["url"] for e in plan["picked"] + plan["spares"]]
        assert len(plan["picked"]) == F.SAVES and len(set(urls)) == len(urls)
        assert not used & set(urls)

    def test_it_gives_one_topic_at_most(self, second):
        F, *_, sealed = second
        assert all(len(a) <= 1 for a in sealed["answers"][sealed["candidate"]].values())

    def test_changed_answers_are_refused(self, second):
        F, *_, sealed = second
        changed = json.loads(json.dumps(sealed))
        changed["answers"][sealed["candidate"]][next(iter(sealed["creators"]))] = ["Travel"]
        with pytest.raises(SystemExit):
            F.verdict(changed, [])

    def test_the_recall_rule_allows_three_points_and_no_more(self, second):
        F, lib, truth, used, plan, sealed = second
        items = [{"url": e["url"], "main": truth[e["url"]], "also": [], "weight": 1.0} for e in plan["picked"]]
        rules = {x["url"]: [x["main"]] if k < 90 else [] for k, x in enumerate(items)}
        def recall_passes(found):
            body = {k: v for k, v in sealed.items() if k != "seal"}
            body["answers"] = {"themes.py": rules, sealed["candidate"]: {
                x["url"]: [x["main"]] if k < found else [] for k, x in enumerate(items)}}
            got = F.verdict({**body, "seal": F.fingerprint([body])}, items)
            return got["gate"]["recall is at most 3 points lower"]
        assert recall_passes(88) and not recall_passes(86)
