#!/usr/bin/env python3
"""Refuses a commit that contains private data. This repo is public, and what
is pushed can't be taken back.

Git runs it before every commit once this has been set, once per clone:

    git config core.hooksPath .githooks

It looks at what is about to be committed, not at the folder, and stops on:

- files that hold private data by their name: databases, .env files, keys, data exports
- a database under any other name
- passwords and keys written into a file
- an exact copy of a file in a private folder: ~/.footprint, and any added with
  ``git config --add guard.privateFolder "/path/to/folder"``

It can't recognise private facts that were retyped or edited. ``--all`` checks
every file already in the repo instead; the tests run that.

Standard library only, and old Pythons too: it runs with whatever ``python3`` is.
"""

import fnmatch
import os
import re
import subprocess
import sys

NAMES = ("*.db", "*.db-*", "*.db.part", "*.sqlite", "*.sqlite3", "*.sqlite-*", "*.sqlite3-*", ".env", ".env.*",
         "*.pem", "*.p12", "id_rsa*", "id_ed25519*", "credentials*.json", "client_secret*.json",
         "user_data_tiktok*.json", "settings.local.json")
ALLOWED = (".env.example",)

SECRETS = (
    ("an Anthropic key", rb"sk-ant-[A-Za-z0-9_-]{24,}"),
    ("a Google API key", rb"AIza[A-Za-z0-9_-]{35}"),
    ("a Google sign-in secret", rb"GOCSPX-[A-Za-z0-9_-]{20,}"),
    ("a Google sign-in token", rb"\bya29\.[A-Za-z0-9_-]{30,}|\b1//0[A-Za-z0-9_-]{40,}"),
    ("a GitHub token", rb"\bgh[pousr]_[A-Za-z0-9]{36}|\bgithub_pat_[A-Za-z0-9_]{50,}"),
    ("a Supabase secret key", rb"\bsb_secret_[A-Za-z0-9_-]{20,}"),
    ("a private key", rb"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----\s+[A-Za-z0-9+/=]{40,}"),
    ("a database password",
     rb"postgres(?:ql)?://[^\s:@/]+:[^\s@/]{12,}@[\w.-]+\.(?:supabase\.(?:co|com)|neon\.tech)"),
)

#: Invented ones that Faves' own tests use, exactly as written there.
FAKES = (b"[YOUR-PASSWORD]", b"p%40ss%20w%27rd%2F%231", b"a-google-sign-in-that-must-not-leave")


def git(*args):
    return subprocess.run(("git",) + args, stdout=subprocess.PIPE, check=True).stdout


def staged(paths):
    """Each path with what git holds for it, asked for in one go: a git per file is slow."""
    wanted = set(paths)
    files = []
    for line in filter(None, os.fsdecode(git("ls-files", "-s", "-z", "--full-name", ":/")).split("\0")):
        about, path = line.split("\t", 1)
        mode, blob, stage = about.split()
        if path in wanted and mode != "160000" and stage == "0":  # 160000: a pointer to another repo, not a file
            files.append((path, blob))
    out = subprocess.run(("git", "cat-file", "--batch"), input="".join(b + "\n" for _, b in files).encode(),
                         stdout=subprocess.PIPE, check=True).stdout
    at = 0
    for path, _ in files:
        end = out.index(b"\n", at)
        size = int(out[at:end].split()[2])
        yield path, out[end + 1:end + 1 + size]
        at = end + 1 + size + 1


def private_files(folders):
    """The private folders' files by size, so only same-sized ones are read."""
    by_size = {}
    for folder in folders:
        for root, _, names in os.walk(os.path.expanduser(folder)):
            for name in names:
                path = os.path.join(root, name)
                try:
                    by_size.setdefault(os.path.getsize(path), []).append(path)
                except OSError:
                    pass
    by_size.pop(0, None)
    return by_size


def why_private(path, data, private):
    """What is private about this file, or None."""
    name = os.path.basename(path).lower()
    if name not in ALLOWED and any(fnmatch.fnmatch(name, p) for p in NAMES):
        return "files with this name hold private data"
    if data.startswith(b"SQLite format 3\x00"):
        return "it is a database"
    for what, pattern in SECRETS:
        if any(not any(fake in m.group() for fake in FAKES) for m in re.finditer(pattern, data)):
            return "it contains what looks like " + what
    for twin in private.get(len(data), ()):
        try:
            with open(twin, "rb") as f:
                if f.read() == data:
                    return "it is a copy of a file in a private folder"
        except OSError:
            pass
    return None


def main(argv):
    if "--all" in argv:
        listed = git("ls-files", "-z", "--full-name", ":/")
    else:
        listed = git("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=d", "-z")
    extra = subprocess.run(("git", "config", "--get-all", "guard.privateFolder"), stdout=subprocess.PIPE).stdout
    private = private_files(["~/.footprint"] + os.fsdecode(extra).splitlines())
    found = []
    for path, data in staged(filter(None, os.fsdecode(listed).split("\0"))):
        why = why_private(path, data, private)
        if why:
            found.append((path, why))
    if not found:
        return 0
    print("Commit stopped: this repo is public, and these look private.", file=sys.stderr)
    for path, why in found:
        print("  {}: {}".format(path, why), file=sys.stderr)
    print('Take a file out with: git restore --staged "<file>"\n'
          "Wrong about one? Change the rules in scripts/private_data_guard.py.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
