# Footprint v3: Deep Public Intelligence & Stylometry

**Branch:** `feat/footprint-v3-deep-intelligence`
**Status:** Phase 0 foundation started (`footprint/stylometry.py` + Jan/OpenAI-compatible local LLM support in `config.py` and `semantic.py`).
**Hard constraints:**
- **100% public data & ToS-compliant** — read only unauthenticated public endpoints and public registries. Never bypass login walls/Cloudflare, never probe password-reset/signup forms, never call data brokers.
- **$0 new spend** — pure Python / open-source libraries, free official APIs, and optional local LLMs (Jan or Ollama, strictly loopback-only).
- **Privacy boundary preserved** — harvested public posts/writing for person searches stay **in memory only** (never persisted to `~/.footprint/footprint.db`). Only user-initiated brand reports and watchlists are saved, matching Footprint's existing commitment.
- **Outside judge before tuning** — every new scoring signal (stylometry, outbound-link overlap, collaborator overlap) must be gated on an offline benchmark before adding points to `match.py`.

---

## What Footprint v2 already covers (do not duplicate)

Through PR #109, `main` already ships:
- Multi-platform existence checks (`check.py`, `manifest.py`, `tiers.py`) + 1-hop link-hub pivoting (`pivot.py`, `pagefetch.py`)
- Profile extraction (`profile.py`, `pagedata.py`, `gpg.py`) + alias/nickname expansion (`aliases.py`, `nicknames.py`, `similar.py`)
- Posting-time rhythm + **co-silence** (`timezone.py` — "Quiet for the same days, more often than chance" = +10 pts)
- Apple Podcasts discovery (`podcasts.py`) + Wikidata brand second opinion (`wikidata.py`)
- Domain intel (`domain_intel.py`, `techstack.py`, `mailcheck.py`, `breaches.py`) + Watchlist diffing (`watchlist.py`)
- Brand Case File export + AI citation checker (`casefile.py`)
- Bio semantic comparison via local Ollama (`semantic.py`)

**The v3 gap:** Footprint v2 is strong at *finding* accounts, but barely reads *what a person or brand actually writes, cites, builds, or changed over time*.

---

## Phased Plan

### Phase 0 — Local LLM (Jan) + Stylometry Foundation *(started on this branch)*
- **`footprint/config.py` & `footprint/semantic.py`:** Support OpenAI-compatible local endpoints (`FOOTPRINT_LLM_URL` for Jan or any local OpenAI-compatible server on loopback port 1337, plus `FOOTPRINT_LLM_MODEL` and optional `FOOTPRINT_LLM_API_KEY`) alongside `FOOTPRINT_OLLAMA_URL`, strictly enforcing loopback-only (`localhost`, `127.0.0.1`, `::1`).
- **`footprint/stylometry.py`:** Pure-Python, zero-new-dependency forensic stylometry engine combining:
  1. Function-word profile (~100 high-frequency English function words, cosine similarity)
  2. Character 3-gram profile (top 150 trigrams, cosine similarity)
  3. Mechanical/orthographic habits (em-dash vs. `--`, ellipsis, sentence-length profile, contraction rate, exclamation/question density, US vs. UK spelling balance)
  - Strictly gated on `MIN_WORDS = 500` (abstains below 500 words) and `FULL_CONFIDENCE_WORDS = 1500`.
  - Supporting signal only (0–10 points, never standalone `Confirmed`; flags clear US vs. UK spelling contradictions).

### Phase 1 — Public Text Corpus Harvester (`footprint/corpus.py`)
Collect recent public writing (in-memory only, strict per-site byte/item caps and timeouts) from free, unauthenticated endpoints Footprint already trusts:
- **Bluesky:** public author feed endpoint (`getAuthorFeed`, up to 50 original posts, excluding reposts)
- **Mastodon / Fediverse:** public account statuses endpoint (`exclude_reblogs=true`, limit 40)
- **Reddit:** public user comments JSON (honest User-Agent, graceful 429 skip)
- **Hacker News:** public Firebase user/item API (top 30 submitted comments/stories)
- **GitHub:** public events (`PushEvent` commit messages + `PullRequestEvent` / `IssueCommentEvent` bodies) and top repo `README.md`s
- **Personal site / blog / YouTube:** RSS/Atom autodiscovery (`rel="alternate"`) + YouTube channel feed descriptions

Returns a unified `AccountCorpus(account_key, samples, word_count, outbound_urls, mentions, fetched_at)` ready for Phases 2, 3, and 5.

### Phase 2 — Outside Judge for Stylometry & Outbound Links (`tests/eval_footprint_depth.py`)
Before wiring `stylometry.py` or outbound-link overlap into `match.py`:
- Build a 40+ pair offline benchmark of real multi-platform public writing (same author across blog + Bluesky/HN/GitHub vs. different authors in the *same niche* as hard negatives).
- Gate: **>= 0.90 precision**, **0 false joins** when added to `match.py`, and confirmed recall lift on accounts with different handles and sparse bios.

### Phase 3 — Outbound Link & Collaboration Graph (`footprint/graph.py`)
From `AccountCorpus` + GitHub public API:
- **Outbound domain/URL fingerprint:** Strip mega-domains and score shared *niche* outbound domains, newsletters, and specific repositories.
- **Collaboration & reply graph:** Top recurring `@mentions` / reply partners (Bluesky, Mastodon, HN) and GitHub co-contributors / org peers.
- **UI:** "What they cite & who they build with" panel on the person/brand page.

### Phase 4 — Public Registries & Wayback Archaeology (`footprint/registries.py`, `footprint/wayback_diff.py`)
- **Free public registries (opt-in or auto on verified names/handles):**
  - **OpenAlex / ORCID:** publications, affiliations, co-authors
  - **PyPI / npm / Hugging Face:** packages/models maintained and co-maintainers
- **Wayback Archaeology:** Given a confirmed personal site or `/about` page, query Wayback CDX for 2–4 spaced yearly snapshots (e.g., 2018, 2021, 2024), extract visible bio/title/heading text, and produce a clean chronological diff (past employers, renamed handles, retired projects).
- **Cross-site technical breadcrumbs:** Extend `domain_intel.py` to compare verification meta-tags (`google-site-verification`, `_atproto` DIDs) and favicon perceptual hashes across linked domains.

### Phase 5 — Cited Person / Creator Dossier (`casefile.py` + Jan)
- Extend `casefile.py` (currently Brand Reports only) so person searches can also generate a numbered-fact Case File (including harvested writing themes, outbound domains, collaborators, and Wayback changes).
- Optional 1-click **Local Dossier Summary** powered by Jan (`FOOTPRINT_LLM_URL`) or Ollama (`FOOTPRINT_OLLAMA_URL`), with every bullet checked by `casefile.py`'s existing citation verifier so zero uncited claims can slip through.
