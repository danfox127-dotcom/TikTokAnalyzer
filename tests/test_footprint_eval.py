"""The outside judge itself: is the test set sound, and has the score slipped?"""

import dataclasses

import pytest

from footprint import match
from scripts.footprint_eval import real
from tests import eval_footprint_benchmark as bench

#: footprint's score when the judge was built (2026-12-27), before any tuning.
BASELINE = {"precision": 0.5, "recall": 0.15, "f1": 0.231}


def test_the_set_is_balanced_and_every_case_is_its_own():
    data = bench.load()
    ids = [c["id"] for c in data["pairs"]]
    assert len(ids) == len(set(ids))
    assert sum(c["same"] for c in data["pairs"]) >= 15
    assert sum(not c["same"] for c in data["pairs"]) >= 40  # enough that one mistake can be told from none
    assert len(data["brands"]) == 5


def test_nobody_real_is_in_it():
    """Websites are all in .example, which nobody can own."""
    platforms = {c[s]["site"] for c in bench.load()["pairs"] for s in "ab"} | set(match.HUBS) | {"t.me"}
    for case in bench.load()["pairs"]:
        for link in case["a"].get("links", []) + case["b"].get("links", []):
            host = match.link_host(link)
            assert host in platforms or host.endswith(".example"), link


def test_the_score_never_falls_below_where_it_started():
    result = bench.run()["very_likely"]
    for name, floor in BASELINE.items():
        assert result[name] >= floor, result


def test_the_new_scoring_passes_the_gate():
    result = bench.run()["very_likely"]
    for name, floor in bench.GATE.items():
        assert result[name] >= floor, result


def test_nothing_against_the_evidence_reaches_proof():
    """Only a proof says "confirmed", and never about two different people."""
    for row in bench.run()["rows"]:
        if row["score"] >= match.CONFIRMED:
            assert row["same"] and "(proof)" in row["reasons"][0], row


def test_brand_accounts_and_dead_links():
    assert bench.brands()["wrong"] == []


def test_pictures_and_post_times_are_the_same_every_run():
    assert bench.picture(3, "crop") == bench.picture(3, "crop")
    a, b = match.dhash(bench.picture(3)), match.dhash(bench.picture(4))
    assert match.distance(a, b) > match.PHOTO_MATCH_BITS


@pytest.mark.parametrize("outcomes,expected", [
    ([(True, True), (False, True), (True, False), (False, False)], (0.5, 0.5, 0.5)),
    ([(True, False), (False, False)], (0.0, 0.0, 0.0)),
    ([(True, True)], (1.0, 1.0, 1.0)),
])
def test_metrics(outcomes, expected):
    m = bench.metrics(outcomes)
    assert (m["precision"], m["recall"], m["f1"]) == expected


class TestRealAccounts:
    def test_a_family_is_never_split(self):
        rows = real.organisations(real.LIST.read_text(encoding="utf-8"))
        assert len(rows) >= 40
        families = {f for f, _ in rows}
        assert {real.held_out(f) for f in families} == {True, False}

    def test_pairs_are_same_within_an_organisation_and_different_across_a_family(self):
        def account(site, user):
            return dataclasses.asdict(bench.Profile(site=site, name=site, username=user, bio="hello",
                                                    url=f"https://{site}/{user}"))
        data = {"organisations": [
            {"family": "f", "accounts": [account("x.com", "one"), account("github.com", "one")]},
            {"family": "f", "accounts": [account("x.com", "two")]},
            {"family": "f", "accounts": [account("x.com", "blank") | {"bio": None}]}]}  # nothing to judge by
        got = real.pairs(data, real.held_out("f"))
        assert sorted(same for same, _, _ in got) == [False, False, True]
        assert real.pairs(data, not real.held_out("f")) == []

    def test_an_account_two_websites_list_is_not_two_organisations(self):
        shared, own = ({"site": s, "name": s, "username": "rust", "url": f"https://{s}/rust", "bio": "hello", "key": f"{s}/rust",
                        "photo_hash": None, "links": []} for s in ("github.com", "x.com"))
        data = {"organisations": [{"family": "f", "accounts": [shared, own]}, {"family": "f", "accounts": [shared]}]}
        assert [same for same, _, _ in real.pairs(data, real.held_out("f"))] == [True]
