"""What Instagram knows, and who you follow: read from a made-up download laid
out the way Meta's 2026 downloads are."""

import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from favorites import db, follows, known, watch
from favorites.app import app
from favorites.importers import instagram_dossier as dossier

T = 1764600000  # 2025-12-01


def lv(label, value):
    return {"label": label, "value": value}


def write(root, rel, data):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


@pytest.fixture
def download(tmp_path):
    """A folder like an unzipped Instagram download."""
    root = tmp_path / "instagram-me-2026-12-01-abc"
    act = "your_instagram_activity"
    write(root, f"{act}/likes/liked_posts.json", [
        {"timestamp": T + i, "label_values": [lv("URL", f"https://www.instagram.com/p/POST{i}/")]} for i in range(3)])
    write(root, f"{act}/saved/saved_posts.json", [])
    write(root, "personal_information/personal_information/personal_information.json",
          {"profile_user": [{"string_map_data": {"Username": {"value": "Me.Myself"}}}]})
    # Threads has a personal_information.json and a following.json of its own.
    write(root, f"{act}/threads/personal_information.json",
          {"profile_user": [{"string_map_data": {"Username": {"value": "someone_else"}}}]})
    write(root, f"{act}/threads/following.json", {"text_post_app_text_post_app_following": [
        {"title": "threads_only", "string_list_data": [{"href": "https://threads.net/@threads_only", "timestamp": T}]}]})
    write(root, "connections/followers_and_following/following.json", {"relationships_following": [
        {"title": "Cooks", "string_list_data": [{"href": "https://www.instagram.com/cooks", "timestamp": T - 10**8}]},
        {"title": "quiet_friend", "string_list_data": [{"href": "https://www.instagram.com/quiet_friend", "timestamp": T}]},
    ]})
    write(root, "connections/followers_and_following/followers_1.json", [
        {"string_list_data": [{"value": "a_follower", "timestamp": T}]}])
    write(root, "ads_information/instagram_ads_and_businesses/advertisers_using_your_activity_or_information.json",
          {"label_values": [
              {"label": "Advertisers that have uploaded an audience list containing entries that were matched to your Instagram profile",
               "vec": [{"value": v} for v in ("Acme", "Bolt", "100130874778177")]},
              {"label": "Advertisers who have uploaded an audience list that was matched to your profile based on interactions you may have had with the advertiser's website, app or store",
               "vec": [{"value": v} for v in ("Bolt", "Crate", "Dune")]},
              {"label": "Advertisers whose store you visited", "vec": []}]})
    write(root, "ads_information/instagram_ads_and_businesses/other_categories_used_to_reach_you.json",
          {"label_values": [{"label": "Name", "vec": [{"value": "Engaged Shoppers"},
                                                      {"value": "Facebook access (mobile): tablets"}]}]})
    write(root, f"{act}/ai/interest_categories.json", [
        {"timestamp": T, "label_values": [lv("Interest", "The user might be interested in pinball and arcade culture")]}])
    write(root, "personal_information/information_about_you/locations_of_interest.json",
          {"label_values": [{"label": "Locations of interest", "vec": [{"value": "Portland, Oregon"}]}]})
    write(root, "ads_information/instagram_ads_and_businesses/ad_preferences.json",
          {"timestamp": T, "label_values": [lv("Is opted out of third party data at the user level", "True")]})
    ad = lambda who, t: {"timestamp": t, "label_values": [
        lv("URL", "https://www.instagram.com/p/AD/"),
        {"title": "Owner", "dict": [{"dict": [lv("Username", who), lv("Name", who.title())]}]}]}
    write(root, "ads_information/ads_and_topics/ads_viewed.json", [ad("acme", T + 50), ad("acme", T + 60)])
    write(root, "ads_information/ads_and_topics/videos_watched.json", [ad("bolt", T + 70)])
    write(root, "security_and_login_information/login_and_profile_creation/login_activity.json",
          {"account_history_login_history": [
              {"string_map_data": {"IP Address": {"value": "203.0.113.9"}, "User Agent": {"value": "Mozilla (iPhone; CPU)"},
                                   "Time": {"timestamp": T}}},
              {"string_map_data": {"IP Address": {"value": "203.0.113.9"}, "User Agent": {"value": "(Macintosh; Intel Mac OS X)"},
                                   "Time": {"timestamp": T + 5}}}]})
    write(root, f"{act}/messages/inbox/friend_123/message_1.json",
          {"messages": [{"content": "secret one"}, {"content": "secret two"}]})
    return root


def test_the_summary(download):
    d = dossier.read_dossier(download)
    kinds = {r["kind"]: r["count"] for r in d["records"]}
    assert kinds["Posts you liked"] == 3 and kinds["Accounts you follow"] == 2 and kinds["Messages"] == 2
    adv = d["advertisers"]
    assert (adv["lists"], adv["activity"], adv["both"]) == (3, 3, 1)
    assert adv["names"]["both"] == ["Bolt"] and "100130874778177" not in adv["names"]["lists"]
    assert d["interests"] == ["Pinball and arcade culture"]
    assert d["locations"] == ["Portland, Oregon"] and d["third_party_off"] is True
    assert d["ads"]["count"] == 3 and d["ads"]["top"][0] == ["acme", 2] or d["ads"]["top"][0] == ("acme", 2)
    assert d["logins"]["count"] == 2 and d["logins"]["addresses"] == 1
    assert dict(d["logins"]["devices"]) == {"iPhone": 1, "Mac": 1}
    assert d["username"] == "me.myself"
    text = json.dumps(d)
    # Counted, never kept: message text, internet addresses.
    assert "secret" not in text and "203.0.113.9" not in text


def test_it_reads_the_zip_too(download, tmp_path):
    z = tmp_path / "meta-2026-Dec-01.zip"
    with zipfile.ZipFile(z, "w") as out:
        for f in download.rglob("*.json"):
            out.write(f, "meta-2026-Dec-01/" + f.relative_to(download.parent).as_posix())
    assert dossier.read_dossier(z)["advertisers"]["both"] == 1
    assert [h for h, _ in dossier.read_follows(z)] == ["cooks", "quiet_friend"]


def test_follows_against_saves_and_likes(download):
    conn = db.connect()
    dossier.read_everything(conn, download)
    # Saved from @cooks (followed), from @baker (not followed), and from yourself.
    for n, who in enumerate(("@Cooks", "baker", "baker", "me.myself")):
        db.upsert_item(conn, {"canonical_url": f"https://www.instagram.com/p/S{n}/", "shared_url": "x",
                              "platform": "instagram", "creator_handle": who, "creator_name": who.title(),
                              "title": "a post", "resolve_status": "ok"})
    conn.commit()
    s = follows.summary(conn)
    assert s["count"] == 2 and s["saved_from"] == 1 and s["quiet_count"] == 1
    assert [r["handle"] for r in s["quiet"]] == ["quiet_friend"]
    assert [(r["handle"], r["saves"]) for r in s["not_followed"]] == [("baker", 2)]
    assert follows.since(conn, "@Cooks").startswith("2022") and follows.since(conn, "baker") is None
    # A newer download replaces the list.
    dossier.import_follows(conn, [("cooks", None)])
    assert follows.summary(conn)["count"] == 1 and follows.since(conn, "cooks") == ""
    conn.close()


def test_the_watcher_reads_it(download):
    conn = db.connect()
    r = watch.import_one(conn, download, "instagram")
    assert r["follows"] == 2
    assert known.page(conn, "instagram")["advertisers"]["lists"] == 3
    conn.close()


def test_the_pages(download, monkeypatch):
    monkeypatch.delenv("FAVORITES_TOKEN", raising=False)
    conn = db.connect()
    dossier.read_everything(conn, download)
    db.upsert_item(conn, {"canonical_url": "https://www.instagram.com/p/S1/", "shared_url": "x", "platform": "instagram",
                          "creator_handle": "cooks", "title": "a post", "resolve_status": "ok"})
    conn.commit()
    conn.close()
    with TestClient(app) as c:
        stats = c.get("/stats").text
        assert "Advertisers with you on a list" in stats and "Pinball and arcade culture" in stats
        assert "Engaged Shoppers" in stats and "Facebook access" not in stats
        assert "Who you follow" in stats and 'href="/follows"' in stats
        page = c.get("/follows").text
        assert "quiet_friend" in page and "You follow <b>2</b> accounts" in page
        assert "followed them on Instagram since" in c.get("/creator/cooks").text


def test_before_any_download(monkeypatch):
    monkeypatch.delenv("FAVORITES_TOKEN", raising=False)
    with TestClient(app) as c:
        assert "This needs your Instagram download" in c.get("/follows").text
        assert "all here once your full Instagram download arrives" in c.get("/stats").text
