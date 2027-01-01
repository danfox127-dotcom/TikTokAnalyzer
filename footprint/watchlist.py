"""What changed about a brand since last time. Opt-in, and brands only.

Nothing is watched until somebody presses **Track changes** on a brand report
(their employer's, a client's, or their own site and accounts). From then on,
each new report on that website is compared with the last one. Searches and
look-ups never come here.

**What is kept** (:func:`snapshot`) is deliberately little:

- the brand's *own* accounts: name, bio and a fingerprint of the photo;
- anybody else's account with the brand's handle: that it exists, and nothing
  about it. A new lookalike is worth an alert; a stranger's bio isn't ours to log;
- the list of public subdomains, whether email can be faked, and dead links.

**"Couldn't check" is never news.** Platforms block, and registries go down. What
couldn't be read this time is carried over from last time (:func:`carry_over`), so
a bad day neither raises alarms nor hides a change from the next report.
"""

from __future__ import annotations

import secrets
import sqlite3
from typing import Optional

from . import match, store
from .profile import Profile, account_key

OURS = ("confirmed", "probably")
MAIL_ORDER = ["protected", "partly", "watching", "open"]
MAIL_WORDS = {"protected": "protected", "partly": "only partly protected",
              "watching": "watched but not blocked", "open": "open to fakes"}
MAX_LISTED = 15


def snapshot(report: dict) -> Optional[dict]:
    """What to remember about a report, or None if its website couldn't be read:
    without it nobody can say whose accounts these are."""
    if report["website"].get("error"):
        return None
    accounts: dict[str, dict] = {}
    for status, keys in (report.get("checked") or {}).items():
        for key in keys:
            accounts[key] = {"status": status}
    for row in report["rows"]:
        if row["status"] not in OURS + ("possibly", "taken", "dead_link"):
            continue
        if row.get("named_only") and accounts.get(account_key(row["site"], row["username"])):
            continue  # the platform didn't say today, which is no news
        # "named": only somebody else calls it the brand's. It could have changed hands.
        entry = {"status": "named" if row.get("named_only") else "ours" if row["status"] in OURS else "gone" if row["status"] == "dead_link" else "others",
                 "name": row["name"], "username": row["username"], "url": row["url"]}
        p = row.get("profile")
        if entry["status"] == "ours" and p:  # anyone else's name, bio and photo aren't kept
            entry |= {"display_name": p.get("display_name"), "bio": p.get("bio"),
                      "photo": p.get("photo_hashes") or {}, "photo_hash": p.get("photo_hash")}
        accounts[account_key(row["site"], row["username"])] = entry
    subs = (report.get("domain") or {}).get("subdomains") or {}
    mail = report.get("mail") or {}
    return dict(accounts=accounts,
                subdomains=sorted(subs["every"]) if subs.get("checked") and "every" in subs else None,
                mail=dict(verdict=mail["verdict"], spf=bool(mail.get("spf")), dmarc=bool(mail.get("dmarc")))
                if mail.get("verdict") in MAIL_ORDER else None)


def carry_over(before: dict, now: dict) -> dict:
    """``now``, with what couldn't be read this time filled in from ``before``."""
    accounts = dict(before["accounts"])
    for key, entry in now["accounts"].items():
        old = accounts.get(key, {})
        if entry["status"] == "unknown" and old:
            continue
        if entry["status"] == "ours" and old.get("status") == "ours":
            entry = old | {k: v for k, v in entry.items() if v}
        accounts[key] = entry
    return dict(accounts=accounts, **{k: now[k] if now[k] is not None else before[k] for k in ("subdomains", "mail")})


def _photo(entry: dict) -> Profile:
    return Profile(site="", name="", username="", url="", photo_hash=entry.get("photo_hash"),
                   photo_hashes=entry.get("photo") or {})


def _short(text: str, limit: int = 140) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def diff(before: dict, now: dict) -> list[dict]:
    """What changed, in plain words: ``{level, kind, title, detail}``, worst first."""
    out: list[dict] = []

    def add(level: str, kind: str, title: str, detail: str = "") -> None:
        out.append(dict(level=level, kind=kind, title=title, detail=detail))

    for key, new in now["accounts"].items():
        old = before["accounts"].get(key, {"status": "unknown"})
        was, is_ = old["status"], new["status"]
        who = f"{new.get('name') or old.get('name') or key.split('/')[0]} @{new.get('username') or old.get('username') or key.split('/', 1)[1]}"
        url = new.get("url") or old.get("url") or ""
        if is_ == "gone" and was != "gone":
            add("warn", "dead_link", f"Your website now links to a profile that doesn't exist: {who}", url)
        elif is_ == "others" and was in ("missing", "gone"):
            add("warn", "new_account", f"New account with your handle: {who}",
                f"It didn't exist last time, and nothing shows it's yours. {url}")
        elif is_ == "named" and was in ("missing", "gone"):
            add("warn", "new_account", f"New account with your handle: {who}",
                f"It didn't exist last time. It is listed as yours, but nothing on it shows that. {url}")
        elif is_ in ("others", "named") and was == "ours":
            add("warn", "not_ours", f"Nothing ties {who} to your website any more",
                f"Last time your website linked to it, or it linked back. {url}")
        elif is_ == "missing" and was in ("ours", "named"):
            add("warn", "account_gone", f"Your account is gone: {who}", url)
        elif is_ == "missing" and was == "others":
            add("good", "lookalike_gone", f"An account with your handle is gone: {who}", url)
        elif is_ == "ours" and was in ("missing", "gone"):
            add("good", "own_account", f"New account of yours: {who}", url)
        elif is_ == "ours" and was == "ours":
            for field, word in (("display_name", "name"), ("bio", "bio")):
                a, b = old.get(field), new.get(field)
                if a and b and match.fold(a) != match.fold(b):
                    add("info", field, f"{who} has a new {word}", f"Was “{_short(a)}”. Now “{_short(b)}”.")
            if old.get("photo_hash") and new.get("photo_hash") and not match.same_photo(_photo(old), _photo(new)):
                add("info", "photo", f"{who} has a new photo", url)

    if before["subdomains"] is not None and now["subdomains"] is not None:
        fresh = sorted(set(now["subdomains"]) - set(before["subdomains"]))
        if fresh:
            more = f" and {len(fresh) - MAX_LISTED} more" if len(fresh) > MAX_LISTED else ""
            add("info", "subdomain", f"{len(fresh)} new public subdomain{'s' if len(fresh) != 1 else ''}",
                ", ".join(fresh[:MAX_LISTED]) + more + ". If nobody recognises one, ask who set it up.")

    a, b = before["mail"], now["mail"]
    if a and b:
        change = MAIL_ORDER.index(b["verdict"]) - MAIL_ORDER.index(a["verdict"])
        said = f"Was {MAIL_WORDS[a['verdict']]}, now {MAIL_WORDS[b['verdict']]}."
        lost = [name for key, name in (("spf", "SPF"), ("dmarc", "DMARC")) if a[key] and not b[key]]
        if lost:
            said += f" The {' and '.join(lost)} record{'s are' if len(lost) > 1 else ' is'} gone."
        if change > 0 or lost:
            add("warn", "mail", "Email from your domain is easier to fake than last time", said)
        elif change < 0:
            add("good", "mail", "Email from your domain is better protected than last time", said)
    return sorted(out, key=lambda c: ["warn", "info", "good"].index(c["level"]))


# ------------------------------------------------------------------ keeping --

def track(conn: sqlite3.Connection, report: dict) -> Optional[str]:
    """Start watching a report's brand. None if the report can't be a starting point."""
    domain = report["brand"]["domain"]
    existing = store.watched(conn, domain)
    if existing:
        return existing["id"]
    first = snapshot(report)
    if not domain or first is None:
        return None
    watch = secrets.token_urlsafe(8)
    brand = report["brand"]
    store.add_watch(conn, watch, domain, dict(name=brand["name"], site=brand["website"], handles=brand["handles"],
                                              scope=report.get("scope", "big")))
    store.save_snapshot(conn, watch, report["id"], report.get("created_at") or store.now_iso(), first, [])
    return watch


def after_report(conn: sqlite3.Connection, report: dict) -> Optional[dict]:
    """Compare a fresh report with the last look, if its website is being tracked.
    ``{watch, since, changes, error}``, or None for everything else."""
    watch = store.watched(conn, report["brand"]["domain"])
    if not watch:
        return None
    last = store.last_snapshot(conn, watch["id"])
    now = snapshot(report)
    out = dict(watch=watch["id"], since=last["at"] if last else None, changes=[], error=None)
    if now is None:
        return out | {"error": "Couldn't read the website, so there is nothing to compare. "
                               "The last look is kept for next time."}
    if last and last["report"] == report["id"]:  # tracking began on this very report: complete its first look
        store.save_snapshot(conn, watch["id"], report["id"], report["created_at"], now, [])
        return None
    if last:
        out["changes"] = diff(last["data"], now)
        now = carry_over(last["data"], now)
    store.save_snapshot(conn, watch["id"], report["id"], report["created_at"], now, out["changes"])
    return out
