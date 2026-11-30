"""Instagram likes from a Meta download: kept as your Instagram history for
Stats, not as saves -- with each post's author and topics beside it, and
never a caption, a comment, or who wrote one.

The fixtures mirror a real 2026 download (values invented): liked_posts.json
in the same layout as saved_posts.json, and liked_comments.json in Meta's
older ``string_list_data`` layout.
"""

import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from favorites import db, watch
from favorites.app import app
from favorites.importers import instagram_export as ig
from test_favorites_instagram import T_2019, T_2024, mangle, post

COMMENT_TEXT = "this is the comment nobody should store"


def comment_like(code, ts, author="someone_else", value="ð\u009f\u0091\u008d"):
    url = f"https://www.instagram.com/p/{code}/"
    return {"title": author, "string_list_data": [{"href": url, "value": value, "timestamp": ts}]}


def older_like(code, ts, username):
    url = f"https://www.instagram.com/p/{code}/"
    return {"title": username, "string_list_data": [{"href": url, "value": "ð\u009f\u0091\u008d", "timestamp": ts}]}


def download(tmp_path, likes=None, comments=None, saved=None):
    """An unzipped download's likes folder."""
    folder = tmp_path / "meta-2026-Sep-23" / "your_instagram_activity" / "likes"
    folder.mkdir(parents=True)
    if likes is not None:
        (folder / "liked_posts.json").write_text(json.dumps(likes), encoding="utf-8")
    if comments is not None:
        (folder / "liked_comments.json").write_text(json.dumps({"likes_comment_likes": comments}), encoding="utf-8")
    if saved is not None:
        saved_dir = folder.parent / "saved"
        saved_dir.mkdir()
        (saved_dir / "saved_posts.json").write_text(json.dumps(saved), encoding="utf-8")
    return tmp_path / "meta-2026-Sep-23"


@pytest.fixture
def conn(tmp_path):
    c = db.connect(str(tmp_path / "lib.db"))
    yield c
    c.close()


def likes(conn):
    return conn.execute("SELECT kind, at, ref FROM activity WHERE platform = 'instagram' ORDER BY kind, at").fetchall()


class TestReading:
    def test_the_current_layout(self, tmp_path):
        found = ig.read_likes(download(tmp_path, [post("DdmQdGoKuvP", "reel", T_2024, caption=mangle("I 👏 WISH"),
                                                       name="Yasi Salek", username="yasisalek")]))
        assert found == [{"url": "https://www.instagram.com/reel/DdmQdGoKuvP/", "at": "2024-06-01T12:00:00+00:00",
                          "caption": "I 👏 WISH", "owner_name": "Yasi Salek", "owner_username": "yasisalek",
                          "hashtags": ["dumplings", "cooking"]}]

    def test_the_older_layout(self, tmp_path):
        path = tmp_path / "liked_posts.json"
        path.write_text(json.dumps({"likes_media_likes": [older_like("Cold1", T_2019, "oldfriend")]}))
        found = ig.read_likes(path)
        assert [(f["url"], f["at"], f["owner_username"], f["caption"]) for f in found] == [
            ("https://www.instagram.com/p/Cold1/", "2019-06-01T12:00:00+00:00", "oldfriend", None)]

    def test_undated_likes_are_left_out(self, tmp_path):
        assert ig.read_likes(download(tmp_path, [post("A", ts=None), post("B")])) == ig.read_likes(
            download(tmp_path / "again", [post("B")]))

    def test_comment_likes_are_only_when_and_where(self, tmp_path):
        found = ig.read_comment_likes(download(tmp_path, comments=[comment_like("P1", T_2024)]))
        assert found == [("2024-06-01T12:00:00+00:00", "https://www.instagram.com/p/P1/")]

    def test_from_the_zip(self, tmp_path):
        z = tmp_path / "meta-2026-Sep-23.zip"
        with zipfile.ZipFile(z, "w") as f:
            f.writestr("your_instagram_activity/likes/liked_posts.json", json.dumps([post("Z1")]))
            f.writestr("your_instagram_activity/likes/liked_comments.json",
                       json.dumps({"likes_comment_likes": [comment_like("Z1", T_2024)]}))
        assert len(ig.read_likes(z)) == 1 and len(ig.read_comment_likes(z)) == 1

    def test_a_download_with_no_likes_has_none(self, tmp_path):
        folder = download(tmp_path, saved=[post("S1")])
        assert ig.read_likes(folder) == [] and ig.read_comment_likes(folder) == []


class TestImporting:
    def test_likes_become_history_not_saves(self, conn, tmp_path):
        folder = download(tmp_path, [post("L1", ts=T_2024), post("L2", "reel", T_2019, username="other")],
                          [comment_like("L1", T_2024)])
        r = ig.import_likes(conn, ig.read_likes(folder), ig.read_comment_likes(folder))
        assert r == {"likes": 2, "comment_likes": 1, "posts": 2}
        assert [tuple(row) for row in likes(conn)] == [
            ("comment_like", "2024-06-01T12:00:00+00:00", "L1"),
            ("like", "2019-06-01T12:00:00+00:00", "L2"), ("like", "2024-06-01T12:00:00+00:00", "L1")]
        assert db.count(conn) == 0                                   # nothing became a save

    def test_each_post_keeps_its_author_and_topics_not_its_caption(self, conn):
        ig.import_likes(conn, [{"url": "https://www.instagram.com/p/L1/", "at": "2024-06-01T12:00:00+00:00",
                                "caption": "Folding dumplings for dinner #dumplings #recipe", "owner_name": "Kitchen Desk",
                                "owner_username": "kitchendesk", "hashtags": ["dumplings", "recipe"]}])
        row = conn.execute("SELECT * FROM videos WHERE platform = 'instagram'").fetchone()
        assert (row["external_id"], row["creator_handle"], row["creator_name"], row["status"]) == (
            "L1", "@kitchendesk", "Kitchen Desk", "ok")
        assert row["title"] is None and "Food & cooking" in json.loads(row["themes"])
        stored = json.dumps([dict(r) for r in conn.execute("SELECT * FROM videos")])
        assert "Folding" not in stored

    def test_never_a_comment_or_who_wrote_it(self, conn, tmp_path):
        folder = download(tmp_path, comments=[comment_like("P1", T_2024, author="commenter_name", value=COMMENT_TEXT)])
        assert COMMENT_TEXT in (folder / "your_instagram_activity" / "likes" / "liked_comments.json").read_text()
        ig.import_likes(conn, [], ig.read_comment_likes(folder))
        stored = json.dumps([dict(r) for r in conn.execute("SELECT * FROM activity")])
        assert "commenter_name" not in stored and COMMENT_TEXT not in stored
        assert conn.execute("SELECT count(*) FROM videos").fetchone()[0] == 0

    def test_importing_twice_adds_nothing(self, conn, tmp_path):
        folder = download(tmp_path, [post("L1"), post("L2")], [comment_like("L1", T_2024)])
        ig.import_likes(conn, ig.read_likes(folder), ig.read_comment_likes(folder))
        again = ig.import_likes(conn, ig.read_likes(folder), ig.read_comment_likes(folder))
        assert again["likes"] == 0 and again["comment_likes"] == 0 and len(likes(conn)) == 3

    def test_links_that_arent_instagram_are_skipped(self, conn):
        r = ig.import_likes(conn, [{"url": "https://example.com/x", "at": "2024-06-01T12:00:00+00:00",
                                    "caption": None, "owner_name": None, "owner_username": None, "hashtags": []}])
        assert r["likes"] == 0 and likes(conn) == []


class TestTheWatchedFolder:
    def test_a_download_with_likes_is_instagram(self, tmp_path):
        assert watch.detect(download(tmp_path, [post("L1")])) == "instagram"
        assert watch.detect(download(tmp_path / "b", [post("L1")]) / "your_instagram_activity" / "likes"
                            / "liked_posts.json") == "instagram"

    def test_saves_and_likes_together(self, conn, tmp_path):
        folder = download(tmp_path, [post("L1"), post("L2")], [comment_like("L1", T_2024)], saved=[post("S1")])
        r = watch.import_one(conn, folder, "instagram")
        assert r["added"] == 1 and r["likes"] == 2 and db.count(conn) == 1

    def test_likes_alone(self, conn, tmp_path):
        r = watch.import_one(conn, download(tmp_path, [post("L1")]), "instagram")
        assert r["added"] == 0 and r["likes"] == 1

    def test_downloads_already_read_are_read_once_more(self):
        assert watch.import_key("abc", "instagram") == "abc:v2"


class TestStats:
    @pytest.fixture
    def client(self, monkeypatch):
        monkeypatch.delenv("FAVORITES_TOKEN", raising=False)
        with TestClient(app) as c:
            yield c

    def test_the_instagram_band_fills_in(self, client, tmp_path):
        c = db.connect()
        try:
            folder = download(tmp_path, [post("L1", ts=T_2024, username="kitchendesk", name="Kitchen Desk"),
                                         post("L2", ts=T_2024 + 60, username="kitchendesk", name="Kitchen Desk"),
                                         post("L3", ts=T_2024 + 120, username="painter", name="A Painter",
                                              caption="oil on canvas #painting", hashtags=("painting",))],
                              [comment_like("L1", T_2024)], saved=[post("S1")])
            watch.import_one(c, folder, "instagram")
        finally:
            c.close()
        page = client.get("/stats?range=2024&source=instagram").text
        assert "From your Instagram download" in page and "What your Instagram download adds" not in page
        assert "Whose posts you like" in page and "Kitchen Desk" in page and "A Painter" in page
        assert "And 1 comment liked" in page
        assert "Instagram history · Jun 2024 to Jun 2024" in page
        assert "kitchendesk" not in page.split('id="known"')[1]          # nothing about them under What they know
