# Footprint v2: Deep Public OSINT, 1-Hop Pivoting & Domain Archaeology

**Date:** 2026-12-27  
**Target Package:** `footprint/`  
**Constraints:** 100% Terms-of-Service compliant · \$0 new spend · Public data only · Provenance on every claim  

---

## 1. Objective & Architectural Thesis

`footprint` already beats Sherlock on speed, streaming verdicts, daily site health checks, and provenance. Its current ceiling is structural:

1. **Shallow extraction:** `footprint/profile.py` only deeply parses 5 platforms (GitHub, GitLab, Bluesky, 12 hardcoded Mastodon hosts, Reddit) plus TikTok HTML and OpenGraph fallback.
2. **Single-handle dead end:** `profile.py` extracts `links` (including link-in-bio hubs listed in `match.py:HUBS`), but never follows them—missing alternate usernames, `rel="me"` proofs, `mailto:` addresses, and personal-site schema.
3. **Underused public registries:** `brand.py` and `lookup.py` only query MX/SPF/DMARC (`mailcheck.py`) and HIBP's free breach catalog (`breaches.py`), ignoring DNS TXT stack/cryptographic records (`_atproto`), RDAP domain age, Certificate Transparency (`crt.sh`), Wayback CDX history, and web tech-stack fingerprints.
4. **Heuristic-only matching & rhythm:** `match.py` uses a 64-bit `dhash` (breaks on crops/borders), exact 4-letter bio word overlap, and additive-only points with zero contradiction penalties. `timezone.py` only checks a 5-hour sleep window.

**Goal:** Upgrade `footprint/` into a **1-hop public identity graph, domain archaeology, and behavioral-matching engine** while preserving every existing contract: fast SSE streaming, offline-safe mocked unit tests, zero login walls bypassed, zero password-reset probing, and \$0 in new paid APIs.

---

## 2. Hard Guardrails (Do Not Violate)

1. **Zero ToS violations:** Never probe signup/password-reset flows (no Holehe-style enumeration), never use credentialed session cookies, never bypass login walls or Cloudflare challenges with headless browsers, and never call residential data brokers.
2. **\$0 new spend:** Use only free open-source libraries, free public registries/APIs, and optional BYOK reuse of free/already-owned credentials loaded from `~/.footprint/.env` (specifically an optional free `GITHUB_TOKEN` to raise GitHub's rate limit from 60 to 5,000 req/hr, and an optional local `OLLAMA_URL` for semantic bio matching). Every feature must degrade gracefully with zero env vars set.
3. **Provenance on every field and score:** Every extracted attribute, graph edge, contradiction penalty, and domain finding must record its exact source string so users can verify it by eye.
4. **Privacy boundary:** Regular person/handle lookups remain ephemeral (not persisted). Only explicit opt-in **Watchlist** targets (for brands or self-audits) are stored in `~/.footprint/footprint.db`.
5. **Non-blocking SSE latency budget:** Slow third-party registries (`crt.sh`, Wayback CDX, RDAP) must run concurrently with strict per-call timeouts (5–6s) and emit independent SSE events so they never stall primary search results.

---

## 3. New Dependencies (`footprint/requirements.txt`)

Add these free, open-source Python packages (all optional-import guarded where appropriate so core search still runs if omitted):

- `socid-extractor` (`github.com/soxoj/socid-extractor`) — Uniform public HTML/API profile extractor across 150+ sites / 250+ schemes, including stable internal platform IDs (`instagram_pk`, `facebook_uid`, `gaia_id`, etc.).
- `extruct` (`github.com/scrapinghub/extruct`) — Extracts JSON-LD, Microdata, RDFa, and OpenGraph in one call.
- `ImageHash` (`github.com/JohannesBuchner/imagehash`) — Crop-resistant perceptual hashing (`crop_resistant_hash`), `phash`, `dhash`, and `colorhash` (builds on existing `Pillow`).
- `python-dotenv` (or a 15-line stdlib `.env` parser in `footprint/config.py`) — Reads `~/.footprint/.env` for optional `GITHUB_TOKEN` and `OLLAMA_URL`.

Additionally, cache the open-source **`enthec/webappanalyzer`** technology signature JSONs in `~/.footprint/webappanalyzer/` via `manifest.py` (refreshed weekly alongside Sherlock/WhatsMyName) rather than vendoring them into git.

---

## 4. Outside Judge First (Phase 0 — Mandatory Before Tuning Logic)

Do **not** tune `match.py` weights or extraction heuristics by eyeball. Build an automated evaluation harness first:

- **New file:** `tests/eval_footprint_benchmark.py` + fixture `tests/fixtures/footprint_eval.json` (offline, deterministic, no live network calls in CI).
- **Fixture contents:**
  - **15 positive same-person pairs:** Real-world structural patterns (cropped/bordered avatars, different handles linked via Linktree/personal domain, semantic bio variations, Keybase/`rel="me"`/`_atproto` proofs, matching GitHub+Reddit active hours).
  - **15 negative handle-collision / squatter pairs:** Identical handles on different platforms belonging to distinct people (incompatible clear time zones, mismatched languages/scripts, freshly created accounts vs. legacy accounts, unrelated bios/photos).
  - **5 brand fixtures:** Websites with `sameAs`, `dead_link`s, DNS TXT verification records, RDAP ages, and `crt.sh` subdomains.
- **Pass/fail gates:**
  - Run baseline `match.py` on the fixture first and record baseline Precision, Recall, and F1.
  - Updated `match.py` must achieve **Precision ≥ 0.95** and **Recall ≥ 0.85** on the eval set and strictly outperform baseline F1.
  - All existing `pytest tests/test_footprint_*.py` must continue to pass with zero regressions.

---

## 5. Modular Architecture & Detailed Specifications

### Module A: Optional Config (`footprint/config.py` — NEW)
- Load `~/.footprint/.env` (or `$FOOTPRINT_HOME/.env`) using stdlib parsing (no secrets logged).
- Expose:
  - `github_headers() -> dict[str, str]`: returns standard GitHub Accept/User-Agent headers, adding `Authorization: Bearer <GITHUB_TOKEN>` if set.
  - `ollama_config() -> Optional[tuple[str, str]]`: `(base_url, model)` if `FOOTPRINT_OLLAMA_URL` is configured (default model e.g. `qwen2.5:7b` or `llama3.2`).

### Module B: Deep Profile Extraction (`footprint/profile.py` — UPGRADE)
Extend `Profile` dataclass with:
```python
external_ids: dict[str, str] = field(default_factory=dict)   # e.g. {"instagram_pk": "12345"}
verified_proofs: list[dict] = field(default_factory=list)    # {type, target, url, source}
topics: list[str] = field(default_factory=list)              # repo languages/topics, subreddits
orgs: list[str] = field(default_factory=list)                # GitHub orgs, schema worksFor
emails: list[str] = field(default_factory=list)              # self-published mailto / GPG UIDs
schema_meta: dict = field(default_factory=dict)              # jobTitle, alumniOf, etc.
photo_hashes: dict[str, str] = field(default_factory=dict)   # dhash, phash, crop_hash
```

Upgrade extraction pipeline in `fetch()`:
1. **Run `socid_extractor.extract(page)` inside `_page()`** on HTML already fetched (guard with `try/except ImportError`). Map normalized fields (`fullname`, `bio`/`about`, `location`, `created_at`, `links`, and any `*_id`/`uid`/`pk` keys into `external_ids`) with source `"socid-extractor (public page)"`.
2. **Run `extruct.extract(page, base_url=final, syntaxes=["json-ld", "microdata", "opengraph"])`** inside `_page()` to populate `display_name`, `bio`, `links` (`sameAs`), `orgs` (`worksFor`), `schema_meta` (`jobTitle`, `alumniOf`), and `emails` (`email` / `mailto:`).
3. **Deepen `_github()`** (using `config.github_headers()`):
   - Fetch `/users/{u}/repos?sort=updated&per_page=30` → top languages, repo `topics`, original-vs-fork count.
   - Fetch `/users/{u}/orgs` → public org logins into `p.orgs`.
   - Fetch `https://github.com/{u}.gpg` (plain text armored public key). Write a small pure-Python RFC 4880 User ID packet (Tag 13) parser (`footprint/gpg.py`) to extract self-published `Name <email>` UIDs into `p.emails` and `p.sources["emails"] = "GitHub public GPG key"`. (No `gpg` binary dependency.)
4. **Add 4 new zero-auth extractors in `EXTRACTORS`:**
   - **`keybase.io` (`_keybase`):** `GET https://keybase.io/_/api/1.0/user/lookup.json?usernames={u}` → extract `profile.full_name`, `bio`, `location`, `pictures.primary.url`, and every active proof in `proofs_summary.all` (`proof_type`, `nametag`, `service_url`) into `p.verified_proofs` and `p.links`.
   - **`news.ycombinator.com` (`_hackernews`):** `GET https://hacker-news.firebaseio.com/v0/user/{u}.json` → `created`, `karma`, `about` (strip HTML, extract links & `mailto:`), plus fetch up to 30 most recent item IDs (`submitted[:30]`) concurrently for `post_times`.
   - **`youtube.com` (`_youtube`):** From channel HTML, extract `channelId` (`"externalId":"UC..."` or `<meta itemprop="channelId">`), then fetch `https://www.youtube.com/feeds/videos.xml?channel_id={cid}` → exact upload timestamps into `p.post_times` and recent video titles into `p.topics` (lightweight keyword extraction).
   - **Dynamic Fediverse / Mastodon:** Instead of limiting `_mastodon` to the 12 hardcoded hosts in `MASTODON`, detect Mastodon/Pleroma/Misskey pages (e.g., `<meta name="generator" content="Mastodon...">` or WebFinger `/.well-known/webfinger`) and call `/api/v1/accounts/lookup` on *any* instance.

### Module C: 1-Hop Identity Graph & Iterative Pivoting (`footprint/pivot.py` — NEW)
Break out of single-username search:
1. **Candidate link selection:** Given Phase 1 `profiles`, collect outbound URLs from `p.links` prioritizing:
   - Link-in-bio hubs (`match.HUBS`: `linktr.ee`, `beacons.ai`, `carrd.co`, `bio.link`, `lnk.bio`, `campsite.bio`, `stan.store`, `solo.to`).
   - Personal domains (non-platform hosts).
   - Cap at `MAX_PIVOT_PAGES = 10` per search, timeout `6.0s` each, strict SSRF guard (block private/loopback IPs, allow only `http`/`https`).
2. **Extraction on each pivot page:**
   - Parse with `extruct` + `_LinkReader` (`rel="me"`, `<a href>`, `mailto:`, `<link rel="alternate" type="application/rss+xml|atom+xml">`).
   - Run `brand.profile_from_link(url, sites)` to discover `(site, discovered_username)` pairs.
   - Record **bidirectional `rel="me"` proofs** whenever Profile A links to URL X with `rel="me"` and URL X links back to Profile A (with `rel="me"` or direct profile URL).
   - If an RSS/Atom feed is found on a personal blog, fetch its XML (max 1 per domain) and extract `<pubDate>`/`<updated>` timestamps into `post_times`.
3. **Round 2 alternate-handle expansion:**
   - For every newly discovered `(site, alt_username)` not already checked in Round 1 (capped at `MAX_ROUND2_CHECKS = 15`), run `check.check_one()` + `profile.fetch()` + `match.fingerprint()`.
   - Record provenance: `discovered_via = {"from_site": ..., "via_url": ..., "hop": 1}`.
4. **Graph serialization:**
   - Return `{"nodes": [...], "edges": [...]}` where each edge has `{source, target, kind, weight, reason}` (`kind` ∈ `keybase_proof`, `atproto_dns`, `rel_me_bidirectional`, `direct_link`, `hub_transitive`, `photo_match`, `external_id_match`, `handle_reuse`, `contradiction`).
   - Emit SSE events in `app.py` (`/search/stream` and `/lookup/stream`): `pivot_start`, `pivot_result`, `pivot_details`, `graph`.

### Module D: Domain & Infrastructure Archaeology (`footprint/domain_intel.py` — NEW)
Wire into both `brand.run()` and `lookup.run()` (for non-webmail domains), running all checks concurrently with strict timeouts and graceful `None`/error degradation:

1. **DNS TXT Stack & `_atproto` Bluesky Proof** (reusing `mailcheck.records()` via Google DoH):
   - Query `_atproto.<domain>` TXT → if `did=did:...` is present, resolve via `https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor={did}` to return a cryptographically verified Bluesky handle + profile link.
   - Parse root TXT records against a curated signature dictionary (`google-site-verification`, `apple-domain-verification`, `stripe-verification`, `shopify-verification`, `hubspot-developer-verification`, `atlassian-domain-verification`, `facebook-domain-verification`, `keybase-site-verification`, `docusign`, `notion-domain-verification`, `slack-domain-verification`, `ms=`, `ZOOM_verify_`, etc.) → returns `verified_services: list[dict]`.
2. **RDAP Domain Age & Registrar (`https://rdap.org/domain/{domain}`, 6s timeout):**
   - Extract `registered_at`, `updated_at`, `expires_at`, `registrar`, `nameservers`, `age_days`.
   - In `brand.consistency()`: warn if domain age < 180 days or expires within 60 days.
3. **Certificate Transparency (`https://crt.sh/?q=%.{domain}&output=json`, 6s timeout):**
   - Deduplicate `name_value` entries (strip wildcards `*.`), exclude apex, sort by recency, cap display list at top 50 subdomains + total count + earliest cert date.
   - Surface in `brand.py` as an "Exposed Subdomains (Certificate Transparency)" section.
4. **Web Tech Stack (`footprint/techstack.py` — NEW, powered by `enthec/webappanalyzer`):**
   - Download/cache `enthec/webappanalyzer` JSON signatures in `~/.footprint/webappanalyzer/` via `manifest.py` (weekly refresh).
   - Match against the homepage HTML, `<meta>`, `<script src>`, and HTTP response headers already fetched by `brand.read_website()` (zero extra HTTP requests!).
   - Return `technologies: list[{name, categories, version, evidence}]`.
5. **Wayback Machine CDX Recovery (`https://web.archive.org/cdx/search/cdx`, 5s timeout):**
   - Triggered automatically for any `dead_link` in `brand.py` (capped at 5 per report) and optionally for the brand apex domain.
   - Query `?url={url}&output=json&fl=timestamp,statuscode&filter=statuscode:200&collapse=timestamp:6&limit=100` → returns `first_seen`, `last_seen`, `snapshot_count`, and direct Wayback URL to the last live capture.

### Module E: Behavioral Rhythm & Contradiction-Aware Matching (`footprint/timezone.py`, `footprint/match.py`)

1. **`footprint/timezone.py` upgrades:**
   - Keep existing 5-hour quiet-window UTC offset estimation.
   - Add **Weekday vs. Weekend & Work-Hours Split** (computed in the estimated local offset when `strength in ("clear", "some")`):
     - `weekday_work_share` (Mon–Fri, 09:00–17:00 local) vs. `evening_weekend_share`.
     - Classify `rhythm_type`: `work_hours` (≥ 65% weekday 9–5), `personal_offhours` (≥ 65% evenings/weekends), or `mixed`.
   - Add **Automation / Scheduler Detection**:
     - Measure fraction of posts landing on exact `:00`, `:15`, `:30`, `:45` minutes (within ±1 min) and coefficient of variation of inter-post intervals.
     - Set `automation_signal: "likely_scheduled" | "possible_scheduled" | "organic"` with plain-English explanation (e.g., *"48% of posts go out on the :00 or :30 mark"*).
   - Expose `quiet_gaps(times, min_hours=72)` returning `(start_dt, end_dt)` intervals for cross-platform silence correlation.

2. **`footprint/match.py` upgrades:**
   - **Image hashing:** Replace hand-rolled `dhash()` with `imagehash.crop_resistant_hash()` + `imagehash.phash()` + `imagehash.dhash()` (stored in `Profile.photo_hashes`). Match if `dhash <= 10` OR `phash <= 10` OR `crop_resistant_hash` segments match (threshold calibrated on the Phase 0 eval set).
   - **Cryptographic Proof Tier (score floor 95, band `confirmed`):**
     - Keybase signed proof tying `a` and `b`.
     - Bidirectional `rel="me"` between `a` and `b` (or both verified on the same domain).
     - `_atproto.<domain>` DNS proof tying a Bluesky profile to a website/brand.
     - Identical `external_ids` entry across two records.
   - **Transitive Hub Match (`+35`):** Both `a` and `b` are linked from the same fetched personal site or link-in-bio hub (`pivot.py`).
   - **Topic / Org Overlap (`+10`):** Shared GitHub orgs / `worksFor` / distinctive repo/subreddit topics.
   - **Cross-Platform Silence Correlation (`+10`):** Both accounts have ≥ 30 overlapping posts and share ≥ 2 simultaneous multi-day quiet stretches (≥ 72h) exceeding random baseline overlap.
   - **Contradiction Penalties (transparent, shown in `reasons` with negative points, floor 0):**
     - **Timezone clash (`-20`):** Both accounts have `strength == "clear"` in `timezone.py`, circular UTC offset difference ≥ 6 hours, and zero direct/cryptographic links.
     - **Script/Language clash (`-15`):** Primary Unicode script or detected language of bios/titles differs cleanly (e.g., Latin vs. Cyrillic/CJK/Arabic), with zero direct/cryptographic links.
     - **Brand impersonator flag (in `brand.py`):** Account is unlinked (`taken`) and `created_at` is < 90 days old while confirmed brand accounts average > 2 years old → attach `impersonator_risk: "high"`.
   - **Optional local Ollama semantic bio check (zero-cost, opt-in):** If `config.ollama_config()` is set and two bios have low lexical overlap (`bio_words`) but aren't already `confirmed`, ask the local model for a strict JSON `{same_entity_likelihood: 0..1, shared_facts: [...]}`—only awarding `+10` if it cites concrete overlapping facts (e.g., same employer/specialty/city).

### Module F: Opt-In Local Watchlist & Diffing (`footprint/store.py` + `footprint/watchlist.py` — NEW)
- Add `watchlist` and `watchlist_snapshots` tables to `store.py` (never populated by normal `/search` or `/lookup` runs).
- Allow users on `/brand` (or a new `/watchlist` tab) to click **"Track changes"** for a brand or self-audit.
- `watchlist.diff(prev_snapshot, curr_snapshot)` computes human-readable deltas:
  - New accounts found under tracked handles (squatter alert).
  - Bio, display name, or avatar hash changes on confirmed or squatted accounts.
  - New subdomains appearing in `crt.sh`.
  - DMARC/SPF policy regressions or newly dead website links.

---

## 6. UI / SSE Integration (`footprint/app.py`, `templates/`, `static/footprint.js`)

Keep the UI clean and progressive—never dump raw JSON walls:
- **Search & Lookup pages:**
  - Show a collapsible **"Identity Graph & Pivots"** strip when Round 2 discovers alternate handles or `rel="me"` / Keybase proofs.
  - Badge verified proofs clearly (`Cryptographic proof`, `Via Linktree`, `Conflict: timezone mismatch`).
  - Show `rhythm_type` + `automation_signal` alongside the 24-hour posting chart.
- **Brand report (`report.html` — must remain 100% self-contained single-file HTML on download):**
  - Add compact sections for **Domain Archaeology** (RDAP age/registrar, DNS verified services, `_atproto` proof, `crt.sh` subdomains, `webappanalyzer` tech stack) and **Wayback Recovery** inline next to any `dead_link`.
  - Add a **"Track on Watchlist"** button and a **"Changes since last run"** banner when a prior snapshot exists.

---

## 7. Phased Implementation Plan for Claude Code

Execute strictly in order; run `pytest tests/test_footprint_*.py` after every phase:

1. **Phase 0 — Outside Judge & Config:** Create `footprint/config.py`, `tests/fixtures/footprint_eval.json`, and `tests/eval_footprint_benchmark.py`. Record baseline Precision/Recall/F1.
2. **Phase 1 — Deep Extraction:** Add `socid-extractor`, `extruct`, `ImageHash` to `footprint/requirements.txt`; implement `footprint/gpg.py` and upgrade `footprint/profile.py` (GitHub repos/orgs/GPG, Keybase, HN, YouTube RSS, dynamic Fediverse). Add unit tests with mocked responses.
3. **Phase 2 — 1-Hop Pivoting & Graph:** Build `footprint/pivot.py` with SSRF protections, hub/personal-site fetching, `rel="me"` bidirectional checks, Round 2 alternate-handle checks, and SSE events in `app.py`.
4. **Phase 3 — Domain Archaeology:** Build `footprint/domain_intel.py` and `footprint/techstack.py` (DNS TXT + `_atproto`, RDAP, `crt.sh`, `webappanalyzer`, Wayback CDX) and wire into `brand.py`, `lookup.py`, and `report.html`.
5. **Phase 4 — Behavioral Rhythm, Contradiction Scoring & Watchlist:** Upgrade `timezone.py` and `match.py` (verifying Precision ≥ 0.95 / Recall ≥ 0.85 on `eval_footprint_benchmark.py`), then add opt-in Watchlist snapshot diffing in `store.py` + `watchlist.py`.

---

## 8. Decisions made on review (2026-12-27)

These win where they differ from the sections above.

- **Private people.** A person search may show self-published email addresses, each with where it was published. It does not show work hours or quiet stretches; quiet stretches may still count towards a match. Brand reports show everything.
- **Watchlist (Module F): brands only at first**, started from a brand report. For accounts that aren't the brand's it flags new lookalikes, but doesn't log a stranger's bio, name or photo changes.
- **The outside judge** has two parts. The invented set in git has 20 same-person and 40 different-person pairs, because with 15 negatives a precision of 0.95 allows no mistake at all. A second set of real organisations' accounts stays on the computer that collected it, with whole families of similar names held out and scored once, at the end.
- **crt.sh** often takes longer than 6 seconds or fails. It may finish late, and the last good answer is kept.
- **Reddit** refuses signed-out requests from some connections (403), so nothing may depend on it.
- **One account per site** is all a search can hold today. Accounts must be keyed by site *and* username before Phase 2 adds a second handle.
- **Terms of service.** No logins, no working around blocks, no password-reset or sign-up probing. Some sites restrict automated reading even of public pages, so "100% compliant" isn't claimed.
- One pull request per phase.

### Found while building Phase 1

- **Cropped photos.** The ImageHash package's own rule for `crop_resistant_hash` called 25 of 435 pairs of different (drawn) pictures a match. Requiring the closest part to be within 8 bits gave none, and still matched 28 of 30 framed copies but only 5 of 30 cropped ones. `phash` matched no framed or cropped copy within 14 bits. Phase 4 should use 8 bits and expect to miss most crops. Footprint runs it at half size, five times faster, with 1 of 300 different pairs matching at 8 bits.
- **socid-extractor** sends the username to a third party (`appsmail.ru`, over plain http) when it reads a My.Mail.ru page. Footprint switches that off.
- **Speed.** Several threads of heavy work starved the live results (a search went from 8 to 22 seconds). One worker does it all now, and searches take as long as before. Later phases should use it too (`pagedata.off_the_loop`).
- **YouTube.** socid-extractor also lists the links in video descriptions, sponsors included, so only the channel's own links are kept.
- **Structured data** often describes the platform rather than the person, so only the page's main subject is read. `mailto:` links on platform pages are ignored for the same reason.
- **Email addresses** that a page carries in its data without showing them are not collected: their owner didn't publish them.

### Found while building Phase 2

- **Whose page is it?** Following every link from every page fills the results with strangers: employers, friends, the link page's own menu. `pivot.py` follows a page only as far as it is shown to be theirs, and only from accounts that belong together when any do. On real names this took one search from 15 "discoveries", 13 of them noise, to 2, both right.
- **Links to posts aren't accounts.** Only a link to the account's own page counts, not a post, a video or a project under it.
- **`rel_me_bidirectional`** needs `rel="me"` on the page's side. An ordinary link back is not a proof, since team pages and blogs have them.
- **`handle_reuse`** edges go from one node for the searched name, not between every pair of accounts.
- **Edge weights** are for drawing. The score is untouched until Phase 4, which can use `verified_proofs` and `Pivot.mentions` (two accounts on one link page).
- **`_atproto`** edges come with Phase 3 and `contradiction` with Phase 4.
- **Personal pages** are read with the report's own link reader, which already covers JSON-LD `sameAs`, rather than `extruct`.
- **Blog dates** at exactly midnight are left out of the time-zone guess: the blog published a day, not an hour.

### Found while building Phase 3

- **crt.sh** gets 25 seconds and a second try, and the report doesn't wait for it. It answered live in about 16 seconds for one brand and not at all for another, so 6 seconds would mostly have shown nothing. A brand's list is kept and reused for a day. Look-ups of a person's address keep nothing.
- **Certificates can name people** (email certificates carry addresses). Those entries are dropped.
- **Shared hosts** (`brand.myshopify.com`) aren't asked about registration or certificates: the answers would be the host's.
- **A subdomain** has no registration of its own, so its parent is asked, and the report says which one answered.
- **Wayback** counts months with a copy, not copies. The limit is 1,000 months rather than 100, which would have cut off the latest years of an old page. X profiles are also looked for under twitter.com.
- **`techstack.py` runs in its own process**, not the shared worker: thousands of outside patterns against an outside page can hang, and only a separate process can be stopped. Signs that need a running browser (`js`, `dom`) are skipped, so some tools go unseen. Brand report only: Look up never opens the domain's home page.
- **Bluesky** counts as proven when the domain names the account *and* the account uses the domain as its name.
- **`done`** is now the brand report's last event, after `report`.

### Found while building Phase 4

**Scores.** "Before" is the scoring as it was when the judge was built. Precision is how
often "very likely the same" is right; recall is how many true pairs reach it.

| Judge | Pairs | Before: precision / recall | After: precision / recall | False joins |
|---|---|---|---|---|
| Invented pairs (the gate) | 60 | 0.50 / 0.15 | 1.00 / 0.85 | 3 → 0 |
| Real organisations, tuning half | 232 | 1.00 / 0.21 | 1.00 / 0.34 | 0 → 0 |
| Real organisations, held out | 69 | 1.00 / 0.32 | 1.00 / 0.52 | 0 → 0 |

- **The gate is met with nothing to spare** (17 of 20), on cases whose author also tuned the
  score. The held-out half is the fairer number, and its recall is well short of 0.85: big
  organisations' profiles often say too little to tie them together.
- **The held-out half was scored after the scoring was frozen.** The first run said 2 false joins
  among 75 pairs, before and after alike. Both came from the answer key: the Rust project and the
  Rust Foundation each list `github.com/rust-lang`, so it counted as two organisations. Pairs with
  an account both websites list are now left out. The scoring didn't change.
- **Different from Module E:** two different full names cost 30 points (new); a new account and one
  that says it isn't them are capped rather than docked; a shared page that isn't somebody's own is
  worth 20; same waking hours earn 5. A page that vouches for two accounts is proof only when the
  names go together, since couples and teams share pages.
- **Shared silences stay at 10.** 4 of 88 pairs of unrelated real accounts showed one, which is
  what the 5% chance test allows. Christmas and New Year don't count.
- **Cropped photos.** `dhash` of 183 windows of a picture found 93% of cropped drawings and matched
  none of 7,140 different pairs, against 32% and 59 of 7,140 for `crop_resistant_hash` (on another
  set of the same kind). On real logos the package finds more, so both are used.
- **A copied name and photo on an account of unknown age** reaches "possibly", on purpose.
- **Text the platform writes** ("has 5 repositories available") is not a bio.
- **YouTube and Bluesky** were asked with recipes for old kinds of address, so most real accounts came
  back "not found". The Watchlist would have called them dead links.
- **Watchlist** starts from a brand report only. A self-audit is a report on your own website.
- **The local model** is tested with made-up answers only; no real one has been tried.
