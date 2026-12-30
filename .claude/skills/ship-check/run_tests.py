#!/usr/bin/env python3
"""Every test, split into parts that run side by side.

    python3.11 .claude/skills/ship-check/run_tests.py [parts, normally 4]

Finishes with one line per part and the totals. Exits with 1 if anything failed,
or if the Next.js tests should have run and couldn't.
"""

import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def split(files, parts):
    """Biggest files first, each to the part with the least so far."""
    groups = [[] for _ in range(parts)]
    for f in sorted(files, key=lambda f: -f.stat().st_size):
        min(groups, key=lambda g: sum(x.stat().st_size for x in g)).append(f)
    return [g for g in groups if g]


def frontend_changed():
    for args in (["diff", "--name-only", "origin/main...HEAD"], ["status", "--porcelain"]):
        out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
        if out.returncode or "algorithmic-mirror/" in out.stdout:
            return True  # when git can't say, test it
    return False


def main():
    parts = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    files = sorted((ROOT / "tests").rglob("test_*.py"))
    jobs = [(f"Python, part {i}", [sys.executable, "-m", "pytest", "-q", "--tb=short", *map(str, g)], ROOT)
            for i, g in enumerate(split(files, parts), 1)]
    mirror = ROOT / "algorithmic-mirror"
    notes = []
    if not frontend_changed():
        notes.append("Next.js tests not run: algorithmic-mirror/ didn't change")
    elif not (mirror / "node_modules").exists():
        notes.append("NEXT.JS TESTS NOT RUN: first run `npm ci` in algorithmic-mirror/")
    else:
        jobs.append(("Next.js", ["npm", "test", "--", "--ci"], mirror))

    started = time.time()
    running = [(name, subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       stdin=subprocess.DEVNULL)) for name, cmd, cwd in jobs]
    # Read them all at once: a part whose output isn't read would stop and wait.
    with ThreadPoolExecutor(len(running)) as pool:
        outputs = list(pool.map(lambda job: job[1].communicate()[0], running))

    failed, totals = False, {}
    for (name, proc), out in zip(running, outputs):
        lines = out.strip().splitlines() or ["no output"]
        if proc.returncode:
            failed = True
            print(f"\n===== {name} FAILED\n" + "\n".join(lines[-80:]))
        if name.startswith("Python"):
            for n, what in re.findall(r"(\d+) (passed|failed|errors?|skipped)", lines[-1]):
                totals[what] = totals.get(what, 0) + int(n)
    print()
    for (name, proc), out in zip(running, outputs):
        print(f"{'FAILED' if proc.returncode else 'ok':7}{name}: {(out.strip().splitlines() or ['no output'])[-1]}")
    print(f"Python total: {', '.join(f'{n} {what}' for what, n in totals.items())}, "
          f"from {len(files)} files, in {time.time() - started:.0f} s")
    for note in notes:
        print(note)
    return 1 if failed or any(n.startswith("NEXT") for n in notes) else 0


if __name__ == "__main__":
    sys.exit(main())
