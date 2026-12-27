#!/usr/bin/env python3
"""Make a small copy of your Faves library, for testing its topics.

    python3 export_slim.py                 # finds the library Faves uses
    python3 export_slim.py --from FILE.db  # or a file you name

It opens the library read-only and copies only the columns named below: what a
save says, who made it, its topics, and what you taught Faves about topics.
Pictures, history and settings stay behind -- and with them the Google sign-in
Faves keeps in its settings table, which is why this copy, and never the
library file itself, is the one to send anywhere.

Needs nothing installed: any Python 3.9 or newer runs it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path

#: Everything that may leave the library. A column not named here never does.
ITEM_COLUMNS = (
    "id", "canonical_url", "platform", "title", "description", "creator_name",
    "creator_handle", "note", "tags", "transcript", "labels", "themes",
    "saved_at", "imported_at", "source", "format", "duration", "resolve_status",
)
OTHER_TABLES = {
    "collections": ("item_id", "name"),
    "theme_rules": ("kind", "key", "theme", "action", "created_at"),
}
#: The only settings copied: which version of the rules filed the library.
META_KEYS = ("themes_version", "themes_generation")

#: A weekly backup older than this has missed one: better to make a new one.
STALE_DAYS = 8
#: Bigger than this, and the copy is zipped so it can be attached.
ZIP_OVER = 20_000_000


def settings(env_file: Path) -> dict[str, str]:
    """``~/.favorites.env``, as start.command would read it, plus this shell's own."""
    found: dict[str, str] = {}
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)$", line)
            if m:
                value = m.group(2).strip()
                if value[:1] in ("'", '"') and value[:1] in value[1:]:
                    value = value[1:value.index(value[0], 1)]
                found[m.group(1)] = os.path.expandvars(value)
    for name in ("DATABASE_URL", "FAVORITES_DB", "FAVES_BACKUP_DIR"):
        if os.environ.get(name):
            found[name] = os.environ[name]
    return found


def find_library(env: dict[str, str], home: Path) -> tuple[Path, str]:
    """(the file to copy, why that one). Raises SystemExit with what to do."""
    if env.get("DATABASE_URL"):
        folder = Path(env.get("FAVES_BACKUP_DIR") or home / "Documents" / "Faves backups").expanduser()
        copies = sorted(folder.glob("faves-*.db"))
        make_one = ("To make a fresh one, open Terminal in the TikTokAnalyzer folder and run:\n\n"
                    "    set -a; . ~/.favorites.env; set +a; favorites/.venv/bin/python -m favorites.backup\n\n"
                    "Then run this again.")
        if not copies:
            raise SystemExit(f"Your library is in the cloud, and there is no backup of it in {folder}.\n{make_one}")
        days = (time.time() - copies[-1].stat().st_mtime) / 86400
        if days > STALE_DAYS:
            raise SystemExit(f"Your library is in the cloud, and its newest backup is {days:.0f} days old.\n{make_one}")
        return copies[-1], f"your library is in the cloud, so this is its newest backup ({days:.0f} days old)"
    path = Path(env.get("FAVORITES_DB") or home / "favorites.db").expanduser()
    if not path.exists():
        raise SystemExit(f"No library at {path}. If it's somewhere else, run this again with:  --from PATH")
    return path, "the library file Faves uses on this Mac"


def read(path: Path) -> dict:
    """The allowed columns of the library at ``path``, opened so nothing can write to it."""
    conn = sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        def rows(table: str, wanted: tuple[str, ...], order: str) -> list[dict]:
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            cols = [c for c in wanted if c in have]
            if not cols:
                return []
            return [dict(r) for r in conn.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY {order}")]

        items = rows("items", ITEM_COLUMNS, "id")
        if not items:
            raise SystemExit(f"{path} has no saves in it. If your library is somewhere else, use --from PATH")
        out = {"format": 1, "items": items, "missing_columns": sorted(set(ITEM_COLUMNS) - set(items[0]))}
        out["collections"] = rows("collections", OTHER_TABLES["collections"], "item_id, name")
        out["theme_rules"] = rows("theme_rules", OTHER_TABLES["theme_rules"], "kind, key, theme")
        marks = ", ".join("?" * len(META_KEYS))
        has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'meta'").fetchone()
        out["meta"] = {r["key"]: r["value"] for r in conn.execute(
            f"SELECT key, value FROM meta WHERE key IN ({marks})", META_KEYS)} if has_meta else {}
        return out
    finally:
        conn.close()


def write(found: dict, to: Path) -> Path:
    text = json.dumps(found, ensure_ascii=False)
    if len(text.encode("utf-8")) <= ZIP_OVER:
        to.write_text(text, encoding="utf-8")
        return to
    zipped = to.with_suffix(".zip")
    with zipfile.ZipFile(zipped, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(to.name, text)
    return zipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="A small, picture-free copy of your Faves library.")
    ap.add_argument("--from", dest="source", type=Path, help="library file to copy (default: the one Faves uses)")
    ap.add_argument("--to", type=Path, help="where to put the copy (default: faves-slim.json on your Desktop)")
    args = ap.parse_args(argv)
    home = Path.home()
    if args.source:
        source, why = args.source.expanduser(), "the file you named"
        if not source.exists():
            raise SystemExit(f"No file at {source}.")
    else:
        source, why = find_library(settings(home / ".favorites.env"), home)
    found = read(source)
    desktop = home / "Desktop"
    made = write(found, args.to or (desktop if desktop.exists() else home) / "faves-slim.json")

    items = found["items"]
    print(f"Copied from: {source}\n             ({why})")
    print(f"Saves:       {len(items)}, the newest from {max((i.get('saved_at') or '' for i in items))[:10]}")
    print(f"Labels:      {sum(bool(i.get('labels')) for i in items)} saves have TikTok's or YouTube's own labels")
    print(f"Left out:    pictures, history, settings and sign-ins")
    print(f"\nMade: {made}  ({made.stat().st_size / 1e6:.1f} MB)\nAttach that file to the chat.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
