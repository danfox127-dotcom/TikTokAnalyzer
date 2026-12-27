"""The slim copy of a library (export_slim.py), as the topic rules read it.

Never opened through ``favorites.db.connect``: that re-files a library whose
rules have changed, and a test must not move what it is measuring.
"""

from __future__ import annotations

import json
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path

from favorites import themes as T

PLATFORMS = ("tiktok", "instagram", "youtube")


def _list(raw) -> list:
    return json.loads(raw) if isinstance(raw, str) and raw else list(raw or [])


@dataclass
class Library:
    rows: dict[int, dict]
    filed: dict[int, list[str]] = field(default_factory=dict)
    rules: T.Rules = field(default_factory=T.Rules)
    meta: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        self.by_url = {r["canonical_url"]: i for i, r in self.rows.items()}
        self.by_creator: dict[str, list[int]] = defaultdict(list)
        for i, r in self.rows.items():
            if self.creator(i):
                self.by_creator[self.creator(i)].append(i)

    def creator(self, i: int) -> str:
        r = self.rows[i]
        return T.creator_key(r.get("creator_handle"), r.get("creator_name"))

    def stored(self, i: int) -> list[str]:
        """The topics the app had filed it under when the copy was made."""
        return _list(self.rows[i].get("themes"))

    def judged(self) -> list[int]:
        """The saves this test is about: identified ones, from the three platforms."""
        return [i for i, r in self.rows.items()
                if r["platform"] in PLATFORMS and r.get("resolve_status", "ok") == "ok"]

    def without_your_choices(self, ids) -> "Library":
        """The same library, with your own one-off topic choices for ``ids``
        forgotten: they are answers, and the test is whether a method finds them."""
        ids = set(ids)
        rules = replace(self.rules,
                        item_add={k: v for k, v in self.rules.item_add.items() if k not in ids},
                        item_remove={k: v for k, v in self.rules.item_remove.items() if k not in ids})
        return Library(self.rows, self.filed, rules, self.meta)


def from_dict(raw: dict) -> Library:
    rows = {}
    for item in raw["items"]:
        # A library from before a column existed has no value for it.
        rows[item["id"]] = {"tags": "[]", "themes": "[]", "note": None, "labels": None, "transcript": None,
                            "title": None, "description": None, "creator_name": None,
                            "creator_handle": None, **item}
    filed: dict[int, list[str]] = defaultdict(list)
    for c in raw.get("collections", ()):
        filed[c["item_id"]].append(c["name"])
    rules = T.Rules.from_rows((r["kind"], r["key"], r["theme"], r["action"]) for r in raw.get("theme_rules", ()))
    return Library(rows, dict(filed), rules, raw.get("meta", {}))


def load(path) -> Library:
    path = Path(path)
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            raw = json.loads(z.read(z.namelist()[0]))
    else:
        raw = json.loads(path.read_text(encoding="utf-8"))
    return from_dict(raw)


def private(path) -> Path:
    """``path``, if it is safe to write saves there: never inside a git folder,
    because this project's is public."""
    path = Path(path).expanduser().resolve()
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            raise SystemExit(f"{path} is inside the git folder {folder}, which is public."
                             " Your saves don't go there: choose somewhere else.")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def dump(data, path) -> Path:
    path = private(path)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return path
