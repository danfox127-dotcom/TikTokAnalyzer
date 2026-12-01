"""What Instagram keeps about you, summarised -- and who you follow.

    python -m favorites.importers.instagram_dossier PATH   # the .zip or folder

Meta's download holds far more than your saves and likes. This reads the
parts worth knowing, the way What TikTok knows does for TikTok, and keeps a
summary only:

- **Advertisers with you on a list**: how many uploaded a customer list that
  matched your profile, how many matched you through your activity on their
  own websites, apps or stores -- and a few of their names.
- **The labels Meta uses** to reach you: its ad categories, the interests its
  AI assigned you, places it thinks you care about, where it thinks you live.
- **The ads of your last week**: Instagram keeps only about seven days of what
  you were shown; who showed you the most.
- **The file itself**: how many of each kind of record, and since when.
- **Logins**: how many, over what span, on what kinds of device. Internet
  addresses are counted, never kept.

Never kept: message text (messages are counted), comments, contacts, payment
or autofill details, followers' names, login addresses.

**Who you follow** is kept as a list -- each account and the date you
followed it -- so Faves can set it beside what you save and like.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Optional

from .. import db
from .instagram_export import COMMENT_LIKES_FILE, LIKES_FILE, SAVED_FILE, _iso, _list_in, _repair, _string_list

PLATFORM = "instagram"

#: Files read for the summary, by what they are.
ADVERTISERS_FILE = "advertisers_using_your_activity_or_information.json"
CATEGORIES_FILE = "other_categories_used_to_reach_you.json"
INTERESTS_FILE = "interest_categories.json"
LOCATIONS_FILE = "locations_of_interest.json"
BASED_IN_FILE = "profile_based_in.json"
PROFILE_FILE = "personal_information/personal_information/personal_information.json"
SEE_LESS_FILE = "see_less_topics.json"
AD_PREFS_FILE = "ad_preferences.json"
LOGINS_FILE = "login_activity.json"
FOLLOWING_FILE = "followers_and_following/following.json"
ADS_FILES = ("ads_viewed.json", "posts_viewed.json", "videos_watched.json")

#: The file's records, counted: (what to call them, file name, the key part
#: its list sits under when the file is a dict).
RECORDS = (
    ("Posts you liked", LIKES_FILE, "media_likes"),
    ("Comments you liked", COMMENT_LIKES_FILE, "comment_likes"),
    ("Posts you saved", SAVED_FILE, "saved_media"),
    ("Accounts you follow", FOLLOWING_FILE, "following"),
    ("Your followers", "followers_and_following/followers_1.json", ""),
    ("Stories you watched", "stories_viewed.json", ""),
    ("Stories you liked", "story_likes.json", ""),
    ("Comments you wrote", "post_comments_1.json", ""),
    ("Links you opened", "link_history.json", ""),
    ("Searches", "word_or_phrase_searches.json", "searches"),
    ("Profile searches", "profile_searches.json", "searches"),
    ("Your stories", "media/stories.json", "stories"),
    ("Threads you liked", "liked_threads.json", "likes"),
    ("Threads posts you saw", "threads_viewed.json", "posts_seen"),
    ("Logins", LOGINS_FILE, "login_history"),
)

#: How many advertiser names to keep from each list, for the page to show.
NAMES_KEPT = 40


def _file(path: Path, name: str) -> Any:
    """One file of the download, by the end of its path inside it: the
    download has several files of one name (two ``following.json``, for
    Instagram and for Threads), so a name with a folder picks the right one."""
    p = Path(path)
    want = "/" + name.lstrip("/")
    raw: Optional[bytes] = None
    try:
        if p.is_file() and p.suffix.lower() == ".zip":
            with zipfile.ZipFile(p) as z:
                found = sorted(n for n in z.namelist() if ("/" + n).endswith(want))
                raw = z.read(found[0]) if found else None
        elif p.is_dir():
            found = sorted(f for f in p.rglob(PurePosixPath(name).name) if ("/" + f.as_posix()).endswith(want))
            raw = found[0].read_bytes() if found else None
        elif p.is_file() and ("/" + p.as_posix()).endswith(want):
            raw = p.read_bytes()
        return _repair(json.loads(raw)) if raw is not None else None
    except (OSError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _labels(data: Any) -> list[dict]:
    """A file's ``label_values``, whether the file is one record or a list."""
    if isinstance(data, dict):
        return [v for v in data.get("label_values") or [] if isinstance(v, dict)]
    return []


def _vec(entry: dict) -> list[str]:
    return [str(v.get("value")).strip() for v in entry.get("vec") or []
            if isinstance(v, dict) and str(v.get("value") or "").strip()]


def _stamps(node: Any, out: list[int]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("timestamp", "timestamp_value") and isinstance(v, (int, float)) and v > 0:
                out.append(int(v))
            else:
                _stamps(v, out)
    elif isinstance(node, list):
        for v in node:
            _stamps(v, out)


def _span(node: Any) -> tuple[Optional[str], Optional[str]]:
    found: list[int] = []
    _stamps(node, found)
    return (_iso(min(found)), _iso(max(found))) if found else (None, None)


def _rows(data: Any, key_part: str) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and key_part:
        return _list_in(data, key_part)
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list)]
        return lists[0] if len(lists) == 1 else []
    return []


def _advertisers(path: Path) -> dict:
    lists, activity, stores = [], [], []
    for entry in _labels(_file(path, ADVERTISERS_FILE)):
        label = str(entry.get("label") or "").lower()
        names = _vec(entry)
        if "store you visited" in label:
            stores = names
        elif "interactions" in label or "website, app or store" in label:
            activity = names
        elif "audience list" in label:
            lists = names
    named = lambda names: [n for n in names if not n.isdigit()]   # some are only an account number
    in_both = set(activity)
    both = [n for n in lists if n in in_both]
    return {"lists": len(lists), "activity": len(activity), "stores": len(stores), "both": len(both),
            "names": {"both": named(both)[:NAMES_KEPT], "lists": named(lists)[:NAMES_KEPT],
                      "activity": named(activity)[:NAMES_KEPT], "stores": named(stores)[:NAMES_KEPT]}}


def _ad_owner(entry: dict) -> Optional[str]:
    for group in entry.get("label_values") or []:
        if isinstance(group, dict) and group.get("title") == "Owner":
            for part in group.get("dict") or []:
                for field in (part.get("dict") or []) if isinstance(part, dict) else []:
                    if field.get("label") in ("Username", "Name") and field.get("value"):
                        return str(field["value"]).strip()
    return None


def _ads(path: Path) -> dict:
    shown = [e for name in ADS_FILES for e in _rows(_file(path, name), "") if isinstance(e, dict)]
    owners = Counter(o for o in (_ad_owner(e) for e in shown) if o)
    first, last = _span(shown)
    return {"count": len(shown), "first": first, "last": last, "advertisers": len(owners),
            "top": owners.most_common(10)}


#: A login's device, from its browser's description, in a word or two.
DEVICES = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android phone"),
           ("Macintosh", "Mac"), ("Mac OS", "Mac"), ("Windows", "Windows PC"), ("CrOS", "Chromebook"),
           ("Linux", "Linux"))


def _device(agent: str) -> str:
    for marker, name in DEVICES:
        if marker in agent:
            return name
    return "Something else"


def _logins(path: Path) -> dict:
    rows = [r for r in _rows(_file(path, LOGINS_FILE), "login_history") if isinstance(r, dict)]
    devices: Counter[str] = Counter()
    addresses: set[str] = set()
    for r in rows:
        fields = r.get("string_map_data") or {}
        devices[_device(str((fields.get("User Agent") or {}).get("value") or ""))] += 1
        ip = (fields.get("IP Address") or {}).get("value")
        if ip:
            addresses.add(ip)       # counted here, and only the count is kept
    first, last = _span(rows)
    return {"count": len(rows), "first": first, "last": last, "addresses": len(addresses),
            "devices": devices.most_common(5)}


def _messages(path: Path) -> dict:
    """How many conversations and messages: counted, never read."""
    p = Path(path)
    threads: set[str] = set()
    messages = 0

    def count(name: str, raw: bytes) -> None:
        nonlocal messages
        parts = PurePosixPath(name).parts
        if "inbox" not in parts or not re.fullmatch(r"message_\d+\.json", parts[-1]):
            return
        threads.add(parts[parts.index("inbox") + 1])
        try:
            messages += len(json.loads(raw).get("messages") or [])
        except (ValueError, AttributeError):
            pass

    if p.is_file() and p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as z:
            for name in z.namelist():
                if "/messages/inbox/" in name and name.endswith(".json"):
                    count(name, z.read(name))
    elif p.is_dir():
        for f in p.rglob("message_*.json"):
            count(f.relative_to(p).as_posix(), f.read_bytes())
    return {"conversations": len(threads), "messages": messages}


def _interest(text: str) -> str:
    """"The user might be interested in pinball and arcade culture" -> "Pinball and arcade culture"."""
    text = re.sub(r"^(the )?user (might|may|is likely to) be interested in\s+", "", text.strip(), flags=re.I)
    return text[:1].upper() + text[1:]


def _username(path: Path) -> Optional[str]:
    """Your own handle, so your own posts aren't counted as someone else's."""
    data = _file(path, PROFILE_FILE)
    entries = data.get("profile_user") if isinstance(data, dict) else None
    for entry in entries or []:
        found = ((entry or {}).get("string_map_data") or {}).get("Username") if isinstance(entry, dict) else None
        if isinstance(found, dict) and found.get("value"):
            return str(found["value"]).strip().lstrip("@").lower()
    return None


def read_dossier(path: str | Path) -> dict:
    """The summary of what an Instagram download says Meta keeps about you."""
    path = Path(path).expanduser()
    records, newest = [], []
    for kind, name, key in RECORDS:
        rows = _rows(_file(path, name), key)
        if not rows:
            continue
        first, last = _span(rows)
        records.append({"kind": kind, "count": len(rows), "since": first})
        newest.append(last)
    messages = _messages(path)
    if messages["messages"]:
        records.append({"kind": "Messages", "count": messages["messages"], "since": None})

    categories = [v for e in _labels(_file(path, CATEGORIES_FILE)) for v in _vec(e)]
    interests = []
    for entry in _rows(_file(path, INTERESTS_FILE), ""):
        for field in entry.get("label_values") or [] if isinstance(entry, dict) else []:
            if field.get("label") == "Interest" and field.get("value"):
                interests.append(_interest(str(field["value"])))
    locations = [v for e in _labels(_file(path, LOCATIONS_FILE))
                 if str(e.get("label") or "").lower().startswith("locations") for v in _vec(e)]
    based_in = next((str(e.get("value")).strip() for e in _labels(_file(path, BASED_IN_FILE))
                     if e.get("label") == "Location" and e.get("value")), None)
    prefs = {str(e.get("label")): e.get("value") for e in _labels(_file(path, AD_PREFS_FILE)) if e.get("label")}
    opted_out = str(prefs.get("Is opted out of third party data at the user level") or "").lower() == "true"
    see_less = len(_rows(_file(path, SEE_LESS_FILE), ""))

    ads = _ads(path)
    newest.append(ads["last"])
    return {
        "latest": max((d for d in newest if d), default=None),
        "username": _username(path),
        "records": records,
        "advertisers": _advertisers(path),
        "categories": list(dict.fromkeys(categories)),
        "interests": list(dict.fromkeys(interests)),
        "locations": list(dict.fromkeys(locations)),
        "based_in": based_in,
        "see_less": see_less,
        "third_party_off": opted_out,
        "ads": ads,
        "logins": _logins(path),
        "messages": messages,
    }


def store_dossier(conn: sqlite3.Connection, dossier: dict) -> Optional[str]:
    """Keep a download's summary, once per download (by its newest record)."""
    made_at = dossier.get("latest")
    if not made_at:
        return None
    conn.execute(
        "INSERT INTO dossiers (platform, made_at, read_at, data) VALUES (?, ?, ?, ?)"
        " ON CONFLICT (platform, made_at) DO UPDATE SET read_at = excluded.read_at, data = excluded.data",
        (PLATFORM, made_at, db.now_iso(), json.dumps(dossier)))
    conn.commit()
    return made_at


# --- who you follow -----------------------------------------------------------

def read_follows(path: str | Path) -> list[tuple[str, Optional[str]]]:
    """``[(handle, followed_at)]`` for every account you follow; [] when the
    download doesn't say."""
    out: dict[str, Optional[str]] = {}
    for entry in _rows(_file(Path(path).expanduser(), FOLLOWING_FILE), "following"):
        if not isinstance(entry, dict):
            continue
        found = _string_list(entry)
        handle = (entry.get("title") or "").strip().lstrip("@")
        if not handle and found:
            handle = found["href"].rstrip("/").rsplit("/", 1)[-1]
        if handle:
            out[handle.lower()] = _iso(found.get("timestamp")) if found else None
    return sorted(out.items())


def import_follows(conn: sqlite3.Connection, follows: Iterable[tuple[str, Optional[str]]]) -> int:
    """Replace who you follow with this download's list -- an account you've
    unfollowed since drops out. Returns how many you follow. A download with
    no list leaves the last one alone."""
    follows = list(follows)
    if not follows:
        return 0
    conn.execute("DELETE FROM follows WHERE platform = ?", (PLATFORM,))
    conn.executemany("INSERT INTO follows (platform, handle, followed_at) VALUES (?, ?, ?)",
                     [(PLATFORM, h, at) for h, at in follows])
    conn.commit()
    return len(follows)


def read_everything(conn: sqlite3.Connection, path: str | Path) -> dict:
    """The summary and the follows, kept. What the watcher runs."""
    made = store_dossier(conn, read_dossier(path))
    return {"dossier": made, "follows": import_follows(conn, read_follows(path))}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m favorites.importers.instagram_dossier",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("path", help="the Instagram download: its .zip or folder")
    args = ap.parse_args(argv)
    conn, line = db.connect_announced()
    print(line)
    try:
        got = read_everything(conn, args.path)
    finally:
        conn.close()
    print(f"what Instagram knows: {'kept' if got['dossier'] else 'nothing to summarise'};"
          f" accounts you follow: {got['follows']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
