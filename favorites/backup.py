"""A copy of the cloud library that you hold: one file a week, on the Mac.

    python -m favorites.backup            # make one now
    python -m favorites.backup --check F  # open a copy and count what's in it

Supabase keeps a week of its own daily backups, but only Supabase holds them,
and getting one back rolls the whole project back. This is the copy that is
yours: the whole library -- saves, notes, categories, topics, pictures, your
exports' history -- written to an ordinary Faves library file in
``~/Documents/Faves backups`` (``FAVES_BACKUP_DIR`` to change it).

Each copy is checked as soon as it is written: opened again, and every table
counted against the cloud. One that doesn't match is deleted, not kept.

Faves on the Mac makes one by itself when the newest is a week old, and keeps
the last eight. To look inside one, start Faves with ``FAVORITES_DB`` set to
its path (and no ``DATABASE_URL``). To put one back into the cloud:

    python -m favorites.cloud_move --from "~/Documents/Faves backups/faves-2026-12-01.db"

which fills in whatever the cloud is missing and never duplicates a save.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import db

#: How often Faves on the Mac makes a copy by itself, in seconds.
EVERY = 7 * 24 * 3600
#: How many copies to keep.
KEEP = 8
#: Copied in this many rows at a time, so the pictures never fill memory.
BATCH = 500
#: After a copy fails, how long before Faves on the Mac tries again, in seconds.
RETRY = 3600

_failed_at = 0.0


def folder() -> Path:
    return Path(os.environ.get("FAVES_BACKUP_DIR") or Path.home() / "Documents" / "Faves backups").expanduser()


def copies(where: Optional[Path] = None) -> list[Path]:
    """The copies in the folder, oldest first."""
    where = where or folder()
    return sorted(where.glob("faves-*.db")) if where.exists() else []


def _new_file(path: Path) -> sqlite3.Connection:
    out = sqlite3.connect(path)
    out.row_factory = sqlite3.Row
    out.executescript(db.SCHEMA)
    db.migrate(out)
    return out


def _tables(out: sqlite3.Connection) -> list[str]:
    return [r["name"] for r in out.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        " AND name NOT LIKE 'items_fts%' ORDER BY name")]


def _columns(out: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in out.execute(f"PRAGMA table_info({table})")]


def _key(out: sqlite3.Connection, table: str) -> list[str]:
    """A table's primary key, in order: what pages through it without
    skipping or repeating a row."""
    cols = [r for r in out.execute(f"PRAGMA table_info({table})") if r["pk"]]
    return [r["name"] for r in sorted(cols, key=lambda r: r["pk"])]


def _plain(value):
    return bytes(value) if isinstance(value, memoryview) else value


def _count(conn, table: str) -> int:
    row = conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()
    return int(row["n"] if hasattr(row, "keys") else row[0])


def copy(src, out: sqlite3.Connection, say: Callable[[str], None] = print) -> dict[str, int]:
    """Every table of ``src`` (the library) into ``out`` (a new file).
    Returns how many rows each table holds."""
    counts: dict[str, int] = {}
    for table in _tables(out):
        try:
            first = src.execute(f"SELECT * FROM {table} LIMIT 1").fetchone()
        except Exception:
            src.rollback()
            continue  # a table this library doesn't have yet
        if first is None:
            counts[table] = 0
            continue
        have = set(first.keys())
        cols = [c for c in _columns(out, table) if c in have]
        order = ", ".join(_key(out, table) or cols)
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        offset = 0
        while True:
            rows = src.execute(f"SELECT {names} FROM {table} ORDER BY {order} LIMIT ? OFFSET ?",
                               (BATCH, offset)).fetchall()
            if not rows:
                break
            out.executemany(f"INSERT INTO {table} ({names}) VALUES ({marks})",
                            [tuple(_plain(r[c]) for c in cols) for r in rows])
            offset += len(rows)
        out.commit()
        counts[table] = offset
        if offset:
            say(f"   {table}: {offset}")
    _reindex(out)
    return counts


def _reindex(out: sqlite3.Connection) -> None:
    """The copy's search index, rebuilt the way the museum writes it."""
    filed: dict[int, list[str]] = {}
    for c in out.execute("SELECT item_id, name FROM collections"):
        filed.setdefault(c["item_id"], []).append(c["name"])
    rows = out.execute("SELECT * FROM items").fetchall()
    out.execute("DELETE FROM items_fts")
    out.executemany(db.FTS_INSERT, [db.fts_row(r, filed.get(r["id"], ())) for r in rows])
    out.commit()


def check(path: Path, expected: Optional[dict[str, int]] = None) -> dict[str, int]:
    """Open a copy read-only and count every table. With ``expected``, raise
    if any count differs."""
    got_conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    got_conn.row_factory = sqlite3.Row
    try:
        got = {t: _count(got_conn, t) for t in _tables(got_conn)}
        found = got_conn.execute("SELECT count(*) FROM items_fts").fetchone()[0]
        if found != got.get("items", 0):
            raise RuntimeError(f"search index has {found} rows for {got.get('items', 0)} saves")
    finally:
        got_conn.close()
    if expected is not None:
        wrong = {t: (n, got.get(t)) for t, n in expected.items() if got.get(t) != n}
        if wrong:
            raise RuntimeError("copy doesn't match the library: " + ", ".join(
                f"{t} {a} vs {b}" for t, (a, b) in sorted(wrong.items())))
    return got


def make(where: Optional[Path] = None, say: Callable[[str], None] = print,
         now: Optional[datetime] = None) -> Path:
    """Copy the library into a new, checked file in ``where``; keep the last
    :data:`KEEP`. Returns the new file."""
    where = where or folder()
    where.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d-%H%M")
    final = where / f"faves-{stamp}.db"
    part = where / f".faves-{stamp}.db.part"
    part.unlink(missing_ok=True)
    try:
        return _make(where, final, part, say)
    except Exception:
        part.unlink(missing_ok=True)
        _note_failure()
        raise


def _note_failure() -> None:
    global _failed_at
    _failed_at = time.monotonic()


def _make(where: Path, final: Path, part: Path, say: Callable[[str], None]) -> Path:
    src = db.connect()
    if db.on_postgres():
        # One snapshot for every table and every count, so a save made while
        # copying can't make the copy look wrong.
        src.commit()
        src.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    try:
        out = _new_file(part)
        try:
            counts = copy(src, out, say)
        finally:
            out.close()
        live = {t: _count(src, t) for t in counts}
    finally:
        src.close()
    check(part, live)
    part.rename(final)
    for old in copies(where)[:-KEEP]:
        old.unlink(missing_ok=True)
    say(f"Backed up {live.get('items', 0)} saves to {final}")
    return final


def due(where: Optional[Path] = None, now: Optional[float] = None) -> bool:
    """Is a new copy due: the library in the cloud, and the newest copy a week old?"""
    if not db.on_postgres():
        return False
    if _failed_at and time.monotonic() - _failed_at < RETRY:
        return False
    have = copies(where)
    if not have:
        return True
    return (now or time.time()) - have[-1].stat().st_mtime >= EVERY


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m favorites.backup", description=__doc__.split("\n\n")[0])
    p.add_argument("--to", type=Path, help="folder for the copy (default: ~/Documents/Faves backups)")
    p.add_argument("--check", type=Path, metavar="FILE", help="count what's in a copy, without making one")
    args = p.parse_args(argv)
    if args.check:
        for table, n in check(args.check.expanduser()).items():
            print(f"{table:16} {n}")
        return 0
    if not db.on_postgres():
        print("The library is a file on this Mac, not in the cloud: copy that file to back it up.")
        return 1
    make(args.to)
    return 0


if __name__ == "__main__":
    sys.exit(main())
