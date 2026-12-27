"""The slim copy: only the named columns leave the library, and nothing touches it."""

import hashlib
import json
import os
import sqlite3
import time
import zipfile

import pytest

from favorites import db
from scripts.topics_eval import export_slim as slim

TOKEN = "ya29.a-google-sign-in-that-must-not-leave"

pytestmark = pytest.mark.skipif(bool(os.environ.get("FAVES_TEST_DATABASE_URL")),
                                reason="about SQLite library files on disk")


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "home" / "favorites.db"
    conn = db.connect(path)
    item, _ = db.upsert_item(conn, {
        "canonical_url": "https://www.tiktok.com/@a/video/1", "shared_url": "https://vm.tiktok.com/x",
        "platform": "tiktok", "title": "My dog #dogs", "tags": ["dogs"], "creator_handle": "@a",
        "resolve_status": "ok", "raw": {"secret": TOKEN}, "saved_at": "2026-12-01T00:00:00+00:00"})
    db.file_under(conn, item, "Puppies")
    db.teach_tag(conn, "weirdtag", "Dogs")
    db.set_meta(conn, "google_oauth_token", TOKEN)
    conn.execute("INSERT INTO thumbnails VALUES (?, 'image/webp', ?, NULL, 'now')", (item, TOKEN.encode()))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return path


def _sum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_only_the_named_columns_leave(library, tmp_path, capsys):
    before = _sum(library)
    out = tmp_path / "slim.json"
    assert slim.main(["--from", str(library), "--to", str(out)]) == 0
    assert _sum(library) == before                       # byte for byte as it was
    text = out.read_text()
    assert TOKEN not in text and "shared_url" not in text
    got = json.loads(text)
    assert set(got["items"][0]) == set(slim.ITEM_COLUMNS)
    assert got["items"][0]["themes"] == '["Dogs"]'
    assert got["collections"][0]["name"] == "Puppies"
    assert got["theme_rules"][0]["key"] == "weirdtag"
    assert set(got["meta"]) <= set(slim.META_KEYS)
    assert "1, the newest from 2026-12-01" in capsys.readouterr().out


def test_an_older_library_says_what_it_lacks(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE items (id INTEGER, canonical_url TEXT, platform TEXT, title TEXT)")
    conn.execute("INSERT INTO items VALUES (1, 'u', 'tiktok', 't')")
    conn.commit()
    conn.close()
    got = slim.read(path)
    assert "labels" in got["missing_columns"] and got["collections"] == [] and got["meta"] == {}


def test_settings_are_read_the_way_start_command_reads_them(tmp_path, monkeypatch):
    for name in ("DATABASE_URL", "FAVORITES_DB", "FAVES_BACKUP_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", "/Users/someone")
    env = tmp_path / ".favorites.env"
    env.write_text('# DATABASE_URL="off"\nFAVORITES_DB="$HOME/lib.db"  # mine\nexport FAVORITES_TOKEN=\'x\'\n')
    got = slim.settings(env)
    assert "DATABASE_URL" not in got and got["FAVORITES_DB"] == "/Users/someone/lib.db"


class TestWhichLibrary:
    def test_the_file_on_the_mac(self, library):
        assert slim.find_library({}, library.parent)[0] == library

    def test_in_the_cloud_the_newest_backup_not_the_frozen_file(self, library):
        folder = library.parent / "Documents" / "Faves backups"
        folder.mkdir(parents=True)
        for day in ("01", "08"):
            (folder / f"faves-2026-12-{day}-0900.db").write_bytes(b"x")
        found, why = slim.find_library({"DATABASE_URL": "postgresql://u:pw@h/db"}, library.parent)
        assert found.name == "faves-2026-12-08-0900.db" and "cloud" in why

    def test_a_stale_or_missing_backup_says_how_to_make_one(self, library):
        cloud = {"DATABASE_URL": "postgresql://u:pw@h/db"}
        with pytest.raises(SystemExit, match="favorites.backup") as stop:
            slim.find_library(cloud, library.parent)
        assert "pw" not in str(stop.value)
        folder = library.parent / "Documents" / "Faves backups"
        folder.mkdir(parents=True)
        old = folder / "faves-2026-11-01-0900.db"
        old.write_bytes(b"x")
        os.utime(old, (time.time() - 30 * 86400,) * 2)
        with pytest.raises(SystemExit, match="30 days old"):
            slim.find_library(cloud, library.parent)


def test_a_big_copy_is_zipped(tmp_path, monkeypatch):
    monkeypatch.setattr(slim, "ZIP_OVER", 10)
    made = slim.write({"items": ["x" * 50]}, tmp_path / "faves-slim.json")
    assert made.suffix == ".zip"
    assert json.loads(zipfile.ZipFile(made).read("faves-slim.json"))["items"] == ["x" * 50]
