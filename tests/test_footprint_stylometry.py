"""Unit tests for Footprint v3 stylometry and Jan/OpenAI-compatible local LLM support."""

from __future__ import annotations

import asyncio
import json
import random
from urllib.parse import urlunparse

import httpx

from footprint import config, match, semantic, stylometry
from footprint.profile import Profile


GLUE = stylometry.FUNCTION_WORDS[:80]


def writing(person: int, sample: int, words: int = 1500, extra: str = "") -> list[str]:
    """An invented writer: always the same leanings, a different text for each sample."""
    likes, dice = random.Random(person), random.Random(f"{person}/{sample}")
    weights = [likes.uniform(0.2, 2.0) for _ in GLUE]
    marks, odds = (",", " --", "...", "!", ";", " ("), [likes.random() ** 3 * 0.2 for _ in range(6)]
    out = []
    for word in dice.choices(GLUE, weights, k=words):
        out.append(word + "".join(m for m, p in zip(marks, odds) if dice.random() < p))
        if dice.random() < 0.08:
            out[-1] += "."
    return [" ".join(out) + " " + extra]


def profile(person: int, sample: int = 0, site: str = "bsky.app", **more) -> stylometry.StyleProfile:
    return stylometry.extract_profile(writing(person, sample, **more), site)


NORMS = stylometry.learn([profile(n, site=site) for n in range(100, 120) for site in ("bsky.app", "github.com")])


def test_abstains_below_min_words():
    res = stylometry.compare(profile(1, words=400), profile(1, 1), NORMS)
    assert not res.enough_text and not res.lead and res.reasons == []


def test_the_same_writer_is_a_lead_and_strangers_arent():
    same = [stylometry.compare(profile(n), profile(n, 1, "github.com"), NORMS) for n in range(10)]
    others = [stylometry.compare(profile(n), profile(n + 1, 1, "github.com"), NORMS) for n in range(10)]
    assert all(r.lead for r in same)
    assert max(r.score for r in others) < min(r.score for r in same)
    assert same[0].reasons[0].startswith(stylometry.LEAD) and "than usual" in same[0].reasons[0]
    assert stylometry.compare(profile(1), profile(1, 1), NORMS) == stylometry.compare(profile(1), profile(1, 1), NORMS)


def test_british_and_american_spelling_withholds_the_lead():
    us, uk = "color behavior favorite center", "colour behaviour favourite centre"
    res = stylometry.compare(profile(1, extra=us), profile(1, 1, extra=uk), NORMS)
    assert res.score >= stylometry.LEAD_AT and not res.lead and "spelling" in res.contradictions[0]


def test_without_norms_there_are_no_leads(monkeypatch, tmp_path):
    monkeypatch.setenv("FOOTPRINT_HOME", str(tmp_path))
    res = stylometry.compare(profile(1), profile(1, 1))
    assert res.enough_text and not res.lead
    stylometry.norms_file().write_text("not json")
    assert stylometry.saved_norms() is None
    stylometry.norms_file().write_text(json.dumps({"means": NORMS.means, "spread": NORMS.spread}))
    assert stylometry.compare(profile(1), profile(1, 1)).lead


def test_norms_hold_only_glue_words_and_punctuation():
    """They are measured on real people, so nothing anybody wrote may be in them."""
    learned = stylometry.learn([profile(n, extra="Orla kiln glaze pottery " * 20) for n in range(8)])
    allowed = set(stylometry.FUNCTION_WORDS) | set(stylometry._MARKS) | set(stylometry._HABITS)
    assert set(learned.spread) <= allowed and all(set(m) <= allowed for m in learned.means.values())


def test_curly_and_straight_quotes_are_one_habit():
    a, b = (stylometry.extract_profile([t]) for t in ("I don\u2019t \u201cknow\u201d", "I don't \"know\""))
    assert a == b


def test_local_llm_rejects_non_loopback(monkeypatch):
    remote = urlunparse(("http", "192.0.2.10:1337", "/v1", "", "", ""))
    monkeypatch.setenv("FOOTPRINT_LLM_URL", remote)
    monkeypatch.setenv("FOOTPRINT_LLM_MODEL", "bonsai-27b")
    assert semantic.local_llm() is None


def test_local_llm_jan_openai_compatible(monkeypatch):
    loopback = urlunparse(("http", "127.0.0.1:1337", "/v1", "", "", ""))
    monkeypatch.setenv("FOOTPRINT_LLM_URL", loopback)
    monkeypatch.setenv("FOOTPRINT_LLM_MODEL", "bonsai-27b")

    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["host"] = request.url.host
        seen["body"] = json.loads(request.content.decode())
        payload = {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "same_entity_likelihood": 0.92,
                        "shared_facts": [{
                            "fact": "West Papua coral reef work",
                            "words_in_a": "reef fish in West Papua",
                            "words_in_b": "Coral ecologist in Raja Ampat",
                        }],
                    }),
                },
            }],
        }
        return httpx.Response(200, json=payload)

    a = Profile(site="GitHub", username="ada", url="",
                name="Ada Rivera", location="Sorong, Indonesia",
                bio="Counts reef fish in West Papua")
    b = Profile(site="Bluesky", username="ada", url="",
                name="Ada Rivera", location="Sorong, Indonesia",
                bio="Coral ecologist in Raja Ampat")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await semantic.shared_meaning([a, b], client, match.Context())

    out = asyncio.run(run())
    assert seen["host"] == "127.0.0.1"
    assert seen["path"] == "/v1/chat/completions"
    assert frozenset((a.key, b.key)) in out
    assert config.llm_config()[0] == "openai"
