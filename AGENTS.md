# Working in this repo

Notes for AI coding agents. Claude Code reads this through a `CLAUDE.md` holding the one line `@AGENTS.md`.

## What's here

| Folder | What it is | Details |
|---|---|---|
| `favorites/` | **Faves**: a searchable library of saved posts and videos. FastAPI, SQLite, or Postgres in the cloud (Vercel and Supabase) | `favorites/README.md` |
| `footprint/` | **Footprint**: where a username or brand exists, and which accounts belong together. FastAPI, runs on the owner's computer only | `footprint/README.md` |
| `api/`, `parsers/`, `exporters/`, `utils/`, `algorithmic-mirror/` | The original TikTok and Instagram export analyzer, with a Next.js front end | `GEMINI.md` |

Faves and Footprint are where the current work is. Their designs are in `docs/superpowers/specs/`. The Footprint v2
spec's review decisions (section 8) win over its earlier sections.

## Private data

**This repo is public.** What is pushed can't be taken back.

- Nothing from anyone's saves, exports or searches goes into code, tests, commits or pull requests. That includes
  counts and scores measured on them.
- Test data is invented. Accounts collected from real organisations stay in `~/.footprint/eval`.
- Each person hosts their own Faves with their own sign-ins. Never store someone else's data.
- `scripts/private_data_guard.py` checks every commit. Turn it on once per clone with
  `git config core.hooksPath .githooks`; Claude Code does so when a session starts. Never go around it with
  `--no-verify`. If it is wrong, fix its rules.

## Footprint's limits

- Read only what platforms show anyone. No signing in, no borrowed cookies, no sign-up or password-reset checks, no
  getting past bot walls, no data brokers.
- No paid services. Every optional key can be missing, and everything still works.
- Every fact and every point in a score says where it came from.
- Looking up a person saves nothing. Only brands can be tracked, and only when asked. A stranger's bio, name and photo
  changes are never logged.
- A person's emails are shown with their source. A person's working hours and quiet stretches are not shown.
- Addresses found on other people's pages are opened through `footprint/pagefetch.py`, which refuses private networks.
- On a page, text from outside is set with `textContent`, never as HTML.

## Tests

Python 3.11, as in the checks that run on every pull request.

```bash
pip install -r requirements.txt -r requirements-calibration.txt
pytest tests/test_footprint_*.py       # after any change to Footprint
pytest tests/test_favorites_*.py       # after any change to Faves
pytest tests/                          # everything: about two minutes, so split it and run the parts together
cd algorithmic-mirror && npm test      # the Next.js app
```

- Changed how Footprint matches accounts? Run `python -m tests.eval_footprint_benchmark` before and after. It must keep
  precision at 0.95 or more and recall at 0.85 or more.
- `python -m scripts.footprint_eval.real score` checks real organisations and can be run freely. `real final` is the
  held-out half: never tune on it. It was used in December 2026, so a fair new test needs new organisations.
- Writing style (`stylometry.py`) never adds points in `match.py`. It is meant as a lead to check, but missed its mark on
  the held-out half, so don't show it until it passes on newly collected people. Shared links may add points once
  `python -m tests.eval_footprint_depth` passes them. `--final` is the held-out half: never tune on it.
- Changed Faves' topic rules (`favorites/themes.py`)? `scripts/topics_eval/` holds the tools for judging them. Never tune
  on held-out saves or change the owner's labels.
- Changed a page? Look at it in a browser, wide and phone-sized, and check the console.

Faves usually runs on port 8000 and Footprint on 8010. Those are the owner's own copies: test on another port, with
`FOOTPRINT_HOME` set to a scratch folder for Footprint.

## Changes

- Work on a branch and open one pull request per piece of work. Merge only when the owner says so.
- In Claude Code, `/ship-check` takes finished work through the tests, a privacy review and a browser check to a pull
  request, then stops for the owner's yes.
- Report results as they are, including what failed, what wasn't tested, and what a test can't show.
- Write to the owner, and in the apps, in plain words. Explain any technical term you can't avoid.
