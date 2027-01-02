"""Unit tests for Footprint v3 stylometry and Jan/OpenAI-compatible local LLM support."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import urlunparse

import httpx

from footprint import config, match, semantic, stylometry
from footprint.profile import Profile


def _author_a_posts() -> list[str]:
    base = (
        "Honestly, though, I still think the quietest part of building software — the part "
        "nobody really talks about — is how much time you spend deleting your own cleverness. "
        "Maybe it's just me, or maybe we all learn the same lesson after a few years, because "
        "every time I've tried to optimize something too early, it's come back to bite me. "
        "Still, you can't just ignore performance altogether; you've got to measure first, "
        "actually look at the numbers, and only then decide whether the complexity is worth it. "
        "Here's what I usually do: write the plain version, check the color and behavior in real "
        "use, organize the tests, and analyze where the time really goes — not where I guess it goes. "
    )
    return [base] * 8  # ~900+ words


def _author_a_other_topic() -> list[str]:
    base = (
        "Honestly, though, cooking weeknight pasta — the kind you actually make on a Tuesday — "
        "isn't about fancy ingredients at all. Maybe it's just me, or maybe everyone realizes "
        "this eventually, because every time I've overcomplicated a sauce, it's tasted flatter "
        "than the simple version. Still, you can't just toss cold noodles in a pan; you've got "
        "to save the pasta water, actually taste as you go, and organize your prep before the "
        "water boils. Here's my favorite trick: watch the color of the garlic, keep the heat "
        "gentle, and honor the texture — it's really that simple, and it never fails. "
    )
    return [base] * 8


def _author_b_uk_formal() -> list[str]:
    base = (
        "Furthermore, the committee concluded that longitudinal assessment of metropolitan "
        "infrastructure requires rigorous methodological consistency across municipal districts. "
        "In particular, colour grading, public behaviour metrics, and regional theatre funding "
        "must be analysed prior to drafting any statutory programme. Where earlier frameworks "
        "favoured rapid decentralisation, contemporary scholarship demonstrates that centralised "
        "catalogues yield superior accountability. Consequently, neighbouring authorities ought "
        "to organise periodic audits and maintain transparent licences for every contractor "
        "engaged in civic maintenance! Why would any council abandon documented standards? "
        "Such omissions inevitably compromise institutional credibility over subsequent decades. "
    )
    return [base] * 8


def test_abstains_below_min_words():
    short_a = stylometry.extract_profile(["Short bio about coffee and hiking."])
    short_b = stylometry.extract_profile(["Another short bio about coffee and hiking."])
    res = stylometry.compare(short_a, short_b)
    assert not res.enough_text
    assert res.points == 0
    assert res.reasons == []


def test_same_author_different_topics_scores_high():
    prof_a = stylometry.extract_profile(_author_a_posts())
    prof_b = stylometry.extract_profile(_author_a_other_topic())
    res = stylometry.compare(prof_a, prof_b)
    assert res.enough_text
    assert res.score >= 0.80
    assert res.points > 0
    assert res.reasons
    assert not res.contradictions


def test_different_author_and_dialect_flagged():
    prof_a = stylometry.extract_profile(_author_a_posts())
    prof_b = stylometry.extract_profile(_author_b_uk_formal())
    res = stylometry.compare(prof_a, prof_b)
    assert res.enough_text
    assert res.points == 0
    assert res.contradictions
    assert any("US vs. UK" in c for c in res.contradictions)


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
