"""The judge of writing style and shared links, checked on invented accounts.

This shows the judge itself is fair. It says nothing about how good the signals are:
only real writing can, and that stays on the owner's computer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from footprint import match, stylometry
from scripts.footprint_eval import depth
from tests import eval_footprint_depth as judge

SITES = ("news.ycombinator.com", "bsky.app")


def people(n: int) -> tuple[list[judge.Account], dict]:
    """``n`` people with an account on each of two sites, on one of two subjects."""
    accounts = []
    for i in range(n):
        subject = ("kiln glaze pottery", "orbit rocket launch")[i % 2]
        for site in SITES:
            text = " ".join(f"The {subject} of {site.split('.')[0]} is what I think about number {j}." for j in range(60))
            accounts.append(judge.Account(f"p{i}", site, [text], [f"https://only{i}.example/a"], id=f"p{i}/{site}"))
    base = {frozenset((a.id, b.id)): ((70, 55) if a.person == b.person else (20, 5))
            for a in accounts for b in accounts if a.site < b.site}
    return accounts, base


def test_hard_strangers_are_on_the_same_sites_and_the_same_subject():
    cases, every = judge.pairs(*people(8))
    real, strangers = [c for c in cases if c.same], [c for c in cases if not c.same]
    assert len(real) == 8 and 8 <= len(strangers) <= 16
    assert all({c.a.site, c.b.site} == set(SITES) for c in strangers)
    # The first person chooses from everybody; later ones can find the closest taken.
    assert all(int(c.a.person[1:]) % 2 == int(c.b.person[1:]) % 2 == 0 for c in strangers[:2])
    assert len(every) == 8 * 7 and not any(c.same for c in every)


def test_a_perfect_signal_passes_and_the_others_dont():
    cases, every = judge.pairs(*people(24))
    perfect = judge.judge(cases, every, lambda a, b: 10 * (a.person == b.person))
    assert perfect["passed"] and perfect["fired"]["precision"] == 1 and perfect["lift"]["very_likely"] == (0, 24)
    assert not judge.judge(cases, every, lambda a, b: 10)["passed"], "points for everybody"
    silent = judge.judge(cases, every, lambda a, b: 0)
    assert not silent["passed"] and "too little" in silent["why"][0]


def test_one_false_join_is_enough_to_fail():
    accounts, base = people(24)
    strangers = frozenset(("p0/bsky.app", "p7/news.ycombinator.com"))
    base[strangers] = (55, 5)
    cases, every = judge.pairs(accounts, base)
    result = judge.judge(cases, every, lambda a, b: 10 * (a.person == b.person or {a.person, b.person} == {"p0", "p7"}))
    assert result["false_joins"] == 1 and not result["passed"]


def test_too_few_people_never_pass():
    result = judge.judge(*judge.pairs(*people(6)), lambda a, b: 10 * (a.person == b.person))
    assert not result["passed"]


def test_cross_posts_dont_count_as_style():
    shared = "This very sentence was posted in both of the places at once."
    a, b = judge.without_copies([shared + "\nOnly here, and long enough to be counted."], [shared.upper()])
    assert a == ["Only here, and long enough to be counted."] and b == [""]


@pytest.mark.parametrize("url, want", [
    ("https://kiln.example/a/b", "kiln.example"), ("https://github.com/Orla/Kiln/issues/3", "github.com/orla/kiln"),
    ("https://github.com/orla", None), ("https://en.wikipedia.org/wiki/Kiln", None), ("https://www.nytimes.com/x", None),
    ("https://youtube.com/watch?v=1", None), ("nonsense", None)])
def test_places(url, want):
    assert judge.place(url) == want


def test_points_never_pass_for_proof():
    assert judge.with_points(90, 20) == match.CONFIRMED - 1
    assert judge.with_points(match.CONFIRMED, 10) == match.CONFIRMED


def test_leads_have_to_be_right_rare_and_more_than_a_few():
    cases, every = judge.pairs(*people(24))
    assert judge.judge_leads(cases, every, lambda a, b: a.person == b.person)["passed"]
    assert not judge.judge_leads(cases, every, lambda a, b: a.person == b.person == "p1")["passed"], "one lead"
    assert not judge.judge_leads(cases, every, lambda a, b: True)["passed"]


def test_the_tuning_normal_leaves_out_both_people(monkeypatch):
    seen = []
    monkeypatch.setattr(judge.stylometry, "learn", lambda profiles: seen.append(len(list(profiles))))
    accounts, _ = people(6)
    norms = judge.normal_without(accounts)
    norms(accounts[0], accounts[3])
    norms(accounts[3], accounts[0])
    assert seen == [8]


def test_ranking():
    cases = [judge.Case(same, None, None, (score, 0)) for same, score in ((True, 9), (True, 5), (False, 5), (False, 1))]
    assert judge.ranking(cases, lambda c: c.base[0]) == 0.875


def test_finding_people_only_follows_profile_addresses():
    assert depth.other_account("https://bsky.app/profile/orla.example") == ("bsky.app", "orla.example")
    assert depth.other_account("https://mastodon.social/@orla") == ("mastodon.social", "orla")
    assert depth.other_account("https://github.com/orla") == ("github.com", "orla")
    for other in ("https://github.com/orla/kiln", "https://mastodon.social/@orla/1", "https://bsky.app/profile/did:plc:x",
                  "https://kiln.example/@orla"):
        assert depth.other_account(other) is None
    assert depth.parents("a.kiln.example") == {"a.kiln.example", "kiln.example"}


def test_only_english_is_judged():
    assert depth.english(["I think that this is what we have to do about it, though not now."])
    assert not depth.english(["Ich glaube, dass wir das jetzt machen müssen, aber nicht heute."])


def test_match_doesnt_use_the_new_signals_yet():
    """They go in when the judge passes them on real accounts, and not before."""
    source = Path(match.__file__).read_text(encoding="utf-8")
    assert "stylometry" not in source and "corpus" not in source
    assert not hasattr(stylometry.StylometryResult(True, 1, 1), "points"), "style is a lead, not points"
