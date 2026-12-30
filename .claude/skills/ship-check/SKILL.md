---
name: ship-check
description: Takes finished work to a pull request - runs every test, reviews it for privacy, tries it in a browser, opens the PR, waits for its checks, then stops for the owner's yes.
argument-hint: "[what the change is, optional]"
disable-model-invocation: true
---

# Ship check

Take the current work to a pull request that is ready for the owner to approve. **Never merge it.** The owner's yes comes
after the report, not before.

What the change is, if the owner said: $ARGUMENTS

## 1. Know the change

- `git fetch origin`, then look at `git status --short`, `git diff HEAD` and `git diff origin/main...HEAD`.
- On `main`? Make a branch: `claude/<two-or-three-words>`.
- Files you didn't make or change in this work stay out of the commit. Name them in the report.
- Nothing to ship? Say so and stop.

## 2. Check it

Run the tests and the review at the same time.

**Tests**, all of them:

```bash
python3.11 .claude/skills/ship-check/run_tests.py
```

It splits the Python tests into parts that run side by side, and adds the Next.js ones when `algorithmic-mirror/`
changed. Did the change touch how Footprint matches accounts? Also run `python3.11 -m tests.eval_footprint_benchmark`, on
`origin/main` (in a separate worktree) and on the change, and report both.

**Privacy:** start the `privacy-reviewer` agent on the change.

**In a browser**, if a page or anything it shows changed. The owner's own copies run on ports 8000 (Faves) and 8010
(Footprint): leave them alone. Use another port and scratch data, for example:

```bash
FOOTPRINT_HOME=<scratch folder> python3.11 -m uvicorn footprint.app:app --port 8031
```

For Faves, find out from `favorites/README.md` how to point it at an empty library, and never open the real one. Use the
changed page as a person would, at desktop width and at 380 pixels, look at the screenshots, and read the console. Stop the
servers you started.

## 3. Fix what's wrong

Fix failures and broken rules, then run the checks they touch again. Don't change a test just to make it pass. If a
failure was already there on `origin/main`, leave it and say so. If a fix would change what the owner asked for, stop and
ask.

## 4. Open the pull request

- Add files by name, commit, push the branch. The private data guard runs on commit. If it stops something, take that file
  out, or fix the guard if it is wrong. Never use `--no-verify`.
- Open one PR into `main`: what changed and why, in plain words, with what was checked and what wasn't. The repo is public,
  so nothing from anyone's data goes in it.
- If the branch already has an open PR, update that one.
- Wait for its checks: `gh pr checks <number> --watch --interval 30`. If one fails, read its log, fix it and wait again.

## 5. Report and stop

In plain words, short:

- what changed, as the owner will notice it
- the results: tests, privacy, browser, the PR's checks
- anything that failed, was skipped or couldn't be tested
- the link to the PR

End by asking whether to merge it. Merge only after a yes that comes after this report.
