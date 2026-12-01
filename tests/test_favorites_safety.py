"""The safety fixes: which pages are counted, what a failed save says, and the
weekly copy of the library that the owner holds."""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from favorites import backup, counts, db, inbox, sessions
from favorites import app as app_module
from favorites.app import app

HTML = {"accept": "text/html"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("FAVORITES_TOKEN", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("FAVES_CLOUD", raising=False)
    sessions.forget()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def library():
    conn = db.connect()
    yield conn
    conn.close()


def a_save(conn, n=1, **extra) -> int:
    item_id, _ = db.upsert_item(conn, {"canonical_url": f"https://www.tiktok.com/@a/video/{n}", "shared_url": "x",
                                       "platform": "tiktok", "title": f"save {n}", "resolve_status": "ok", **extra})
    conn.commit()
    return item_id


class TestPageCounts:
    def opened(self, conn) -> dict[str, int]:
        return {r["page"]: r["n"] for r in conn.execute("SELECT page, n FROM page_counts")}

    def test_a_page_counts_by_its_kind_not_what_was_on_it(self, client, library):
        item = a_save(library)
        client.get("/", headers=HTML)
        client.get(f"/item/{item}", headers=HTML)
        client.get(f"/item/{item}", headers=HTML)
        client.get("/search?q=something+private", headers=HTML)
        got = self.opened(library)
        assert got["/"] == 1 and got["/item/{item_id}"] == 2 and got["/search"] == 1
        assert not any("private" in page or str(item) in page.replace("{item_id}", "") for page in got)

    def test_pictures_saves_and_background_requests_are_not_pages(self, client, library):
        item = a_save(library)
        client.get(f"/item/{item}")  # no Accept: text/html
        client.post("/save", json={"url": "https://example.com/not-a-video"})
        client.get("/healthz", headers=HTML)
        assert self.opened(library) == {}

    def test_the_counts_page(self, client, library):
        client.get("/", headers=HTML)
        page = client.get("/counts", headers=HTML).text
        assert "<code>/</code>" in page and "Counting began" in page
        # Looking at the counts isn't counted.
        assert "/counts" not in self.opened(library)

    def test_since_adds_up_days(self, library):
        today = counts.today()
        old = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%d")
        library.executemany("INSERT INTO page_counts (day, page, n) VALUES (?, ?, ?)",
                            [(today, "/", 3), (old, "/", 5), (old, "/rewind", 2)])
        library.commit()
        rows, first, active = counts.since(library, 28)
        assert rows == [{"page": "/", "opened": 3, "days": 1, "last": today}]
        assert first == old and active == 1


class TestWhenASaveFails:
    def test_without_an_inbox_it_says_what_to_do(self, monkeypatch):
        monkeypatch.setattr(inbox.STATUS, "found", False)
        words = app_module._save_failed_words()
        assert "inbox" not in words and "Keep page" in words

    def test_with_the_inbox_read_it_says_so(self, monkeypatch):
        monkeypatch.setattr(inbox.STATUS, "found", True)
        if db.on_postgres():  # the cloud copy goes by the Mac's last word
            conn = db.connect()
            db.set_meta(conn, app_module.INBOX_READ, db.now_iso())
            conn.close()
        assert "It's in your inbox" in app_module._save_failed_words()

    def test_the_cloud_trusts_the_mac_for_a_day(self, monkeypatch, library):
        monkeypatch.setattr(db, "on_postgres", lambda: True)
        now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        assert not app_module._inbox_is_read(library, now)
        db.set_meta(library, app_module.INBOX_READ, "2026-12-01T03:00:00Z")
        assert app_module._inbox_is_read(library, now)
        assert not app_module._inbox_is_read(library, now + timedelta(days=1))

    def test_a_refused_password_says_why_on_the_phone(self, monkeypatch):
        monkeypatch.setenv("FAVES_CLOUD", "1")
        monkeypatch.setenv("FAVORITES_TOKEN", "sesame")
        monkeypatch.setenv("DATABASE_URL", "postgresql://placeholder")
        with TestClient(app) as c:
            resp = c.post("/save", json={"url": "https://www.tiktok.com/@a/video/1"},
                          headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401
        assert resp.json()["said"].startswith("Faves didn't accept the password")


class TestSignIns:
    def test_a_sign_in_is_tied_to_the_password_and_the_round(self):
        cookie = sessions.new("sesame")
        assert sessions.valid(cookie, "sesame")
        assert not sessions.valid(cookie, "another")
        assert not sessions.valid(cookie.replace("v1.", "v2.", 1), "sesame")
        assert not sessions.valid(cookie + "0", "sesame")
        sessions.cancel_all()
        assert not sessions.valid(cookie, "sesame")
        assert sessions.valid(sessions.new("sesame"), "sesame")

    def test_a_sign_in_lasts_a_year(self):
        cookie = sessions.new("sesame", now=1_000_000)
        assert sessions.valid(cookie, "sesame", now=1_000_000 + sessions.LASTS - 1)
        assert not sessions.valid(cookie, "sesame", now=1_000_000 + sessions.LASTS + 1)


class TestBackup:
    def fill(self, conn):
        first = a_save(conn, 1, note="for later")
        a_save(conn, 2)
        conn.execute("INSERT INTO collections (item_id, name, added_at) VALUES (?, ?, ?)",
                     (first, "Recipes", db.now_iso()))
        conn.execute("INSERT INTO thumbnails (item_id, data, content_type, fetched_at) VALUES (?, ?, ?, ?)",
                     (first, b"\x89PNG not really", "image/png", db.now_iso()))
        conn.execute("INSERT INTO activity (platform, kind, at, ref) VALUES ('tiktok', 'like', '2026-03-01', '9')")
        db.set_meta(conn, "something", "kept")
        conn.commit()

    def test_a_copy_holds_everything_and_opens_as_a_library(self, library, tmp_path):
        self.fill(library)
        made = backup.make(tmp_path / "backups", say=lambda _: None)
        assert made.name.startswith("faves-") and made.suffix == ".db"
        got = backup.check(made)
        assert got["items"] == 2 and got["collections"] == 1 and got["thumbnails"] == 1 and got["activity"] == 1
        copy = sqlite3.connect(made)
        copy.row_factory = sqlite3.Row
        assert copy.execute("SELECT note FROM items WHERE note IS NOT NULL").fetchone()["note"] == "for later"
        assert copy.execute("SELECT data FROM thumbnails").fetchone()["data"] == b"\x89PNG not really"
        # Search works in the copy, as in the library.
        assert copy.execute("SELECT count(*) FROM items_fts WHERE items_fts MATCH 'later'").fetchone()[0] == 1
        copy.close()
        assert not list((tmp_path / "backups").glob(".*.part"))

    def test_only_the_last_eight_are_kept(self, library, tmp_path):
        a_save(library)
        where = tmp_path / "backups"
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for week in range(10):
            backup.make(where, say=lambda _: None, now=start + timedelta(weeks=week))
        kept = backup.copies(where)
        assert len(kept) == backup.KEEP and kept[0].name == "faves-2026-01-15-0000.db"

    def test_a_copy_that_does_not_match_is_not_kept(self, library, tmp_path, monkeypatch):
        a_save(library)
        monkeypatch.setattr(backup, "_failed_at", 0.0)
        real = backup.copy

        def loses_a_row(src, out, say):
            got = real(src, out, say)
            out.execute("DELETE FROM collections")
            out.execute("INSERT INTO meta (key, value) VALUES ('extra', 'row')")
            out.commit()
            return got

        library.execute("INSERT INTO collections (item_id, name) VALUES (1, 'Recipes')")
        library.commit()
        monkeypatch.setattr(backup, "copy", loses_a_row)
        with pytest.raises(RuntimeError, match="doesn't match"):
            backup.make(tmp_path / "backups", say=lambda _: None)
        assert backup.copies(tmp_path / "backups") == []
        assert not list((tmp_path / "backups").glob(".*"))

    def test_due_weekly_and_only_for_the_cloud(self, tmp_path, monkeypatch):
        monkeypatch.setattr(backup, "_failed_at", 0.0)
        where = tmp_path / "backups"
        monkeypatch.setattr(db, "on_postgres", lambda: False)
        assert not backup.due(where)
        monkeypatch.setattr(db, "on_postgres", lambda: True)
        assert backup.due(where)
        where.mkdir()
        (where / "faves-2026-12-01-1200.db").write_bytes(b"")
        assert not backup.due(where)
        assert backup.due(where, now=(where / "faves-2026-12-01-1200.db").stat().st_mtime + backup.EVERY)
        monkeypatch.setattr(backup, "_failed_at", backup.time.monotonic())
        assert not backup.due(where, now=10**12)  # an hour's rest after a failure
