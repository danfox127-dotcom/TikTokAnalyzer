"""Optional settings, read from ``~/.footprint/.env`` (or ``$FOOTPRINT_HOME/.env``).

Everything works with no file at all. Three things can be switched on:

``GITHUB_TOKEN``
    A free GitHub token. GitHub then allows 5,000 requests an hour, not 60.
``FOOTPRINT_OLLAMA_URL`` (and ``FOOTPRINT_OLLAMA_MODEL``)
    A model running on this computer, for comparing bios by meaning. Any other
    address is refused (:mod:`footprint.semantic`).
``FOOTPRINT_CONTACT``
    A web address or email that Wikimedia can reach you at. It asks every automated
    tool for one, so Wikidata is only asked when this is set, and only Wikimedia
    gets it (:mod:`footprint.wikidata`).

A real environment variable wins over the file. Values are never logged.
"""

from __future__ import annotations

import os
import re
from typing import Optional

from . import manifest

DEFAULT_MODEL = "llama3.2"
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def parse(text: str) -> dict[str, str]:
    """``NAME=value`` lines. Quotes are removed; ``#`` starts a comment."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        name, value = m.groups()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1:value.index(value[0], 1)]
        else:
            value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip()
        out[name] = value
    return out


def get(name: str) -> Optional[str]:
    """One setting, or None when it isn't set (or is empty)."""
    if os.environ.get(name):
        return os.environ[name]
    try:
        text = (manifest.home() / ".env").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return parse(text).get(name) or None


def github_headers() -> dict[str, str]:
    """Headers for api.github.com only: they may carry the token."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Footprint"}
    token = get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def wikimedia_agent() -> Optional[str]:
    """How to introduce ourselves to Wikimedia, or None when there is no contact to give."""
    contact = re.sub(r"[^\x21-\x7e]|[()]", "", get("FOOTPRINT_CONTACT") or "")
    return f"{manifest.HONEST_AGENT} ({contact})" if contact else None


def ollama_config() -> Optional[tuple[str, str]]:
    """``(address, model)`` of the local model, or None when it's off."""
    url = get("FOOTPRINT_OLLAMA_URL")
    if not url:
        return None
    return url.rstrip("/"), get("FOOTPRINT_OLLAMA_MODEL") or DEFAULT_MODEL
