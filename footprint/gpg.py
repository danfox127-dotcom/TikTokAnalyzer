"""The names and email addresses in a public PGP key, as its owner wrote them.

GitHub publishes the keys people upload at ``github.com/<name>.gpg``. A key
carries *User IDs*, usually ``Name <email>``. This reads just those from the
packet format (RFC 4880, section 4), so no ``gpg`` program is needed. It checks
no signatures: what comes out is what the key *says*.
"""

from __future__ import annotations

import base64
import binascii
import re
from typing import Iterator

SIGNATURE, PUBLIC_KEY, USER_ID, USER_ATTRIBUTE = 2, 6, 13, 17
REVOKES_USER_ID = 0x30
_BLOCK = re.compile(r"-----BEGIN PGP PUBLIC KEY BLOCK-----(.*?)-----END PGP PUBLIC KEY BLOCK-----", re.S)
_EMAIL = re.compile(r"<\s*([^<>\s@]+@[^<>\s@]+\.[^<>\s@]+)\s*>|^([^<>\s@]+@[^<>\s@]+\.[^<>\s@]+)$")


def dearmor(text: str) -> list[bytes]:
    """The binary inside each armoured block. Unreadable blocks are skipped."""
    out = []
    for body in _BLOCK.findall(text):
        lines = [line.strip() for line in body.strip("\r\n").splitlines()]
        # Headers ("Comment: ...") end at the first blank line.
        if any(":" in line for line in lines[:1]) and "" in lines:
            lines = lines[lines.index("") + 1:]
        data = "".join(line for line in lines if line and not line.startswith("=") and ":" not in line)
        try:
            out.append(base64.b64decode(data, validate=True))
        except (binascii.Error, ValueError):
            continue
    return out


def packets(data: bytes) -> Iterator[tuple[int, bytes]]:
    """``(tag, body)`` for each packet, stopping quietly where the data stops making sense."""
    i, n = 0, len(data)
    while i < n:
        head = data[i]
        i += 1
        if not head & 0x80:
            return
        if head & 0x40:  # new format
            tag, body, more = head & 0x3F, b"", True
            while more:
                if i >= n:
                    return
                first, more = data[i], False
                i += 1
                if first < 192:
                    size = first
                elif first < 224:
                    if i >= n:
                        return
                    size = ((first - 192) << 8) + data[i] + 192
                    i += 1
                elif first == 255:
                    size = int.from_bytes(data[i:i + 4], "big")
                    i += 4
                else:  # a piece, with more to come
                    size, more = 1 << (first & 0x1F), True
                if i + size > n:
                    return
                body += data[i:i + size]
                i += size
        else:
            tag, kind = (head >> 2) & 0x0F, head & 0x03
            if kind == 3:
                size = n - i
            else:
                width = 1 << kind
                size = int.from_bytes(data[i:i + width], "big")
                i += width
            if i + size > n:
                return
            body = data[i:i + size]
            i += size
        yield tag, body


def _signature_type(body: bytes) -> int:
    if len(body) > 2 and body[0] == 3:
        return body[2]
    return body[1] if len(body) > 1 else -1


def user_ids(text: str) -> list[str]:
    """Every User ID in the keys, except ones the owner has since withdrawn."""
    out: list[str] = []
    for block in dearmor(text):
        current = None
        for tag, body in packets(block):
            if tag == USER_ID:
                current = body.decode("utf-8", errors="replace").strip()
                if current and current not in out:
                    out.append(current)
            elif tag == SIGNATURE:
                if _signature_type(body) == REVOKES_USER_ID and current in out:
                    out.remove(current)
            else:
                current = None
    return out


def emails(text: str) -> list[str]:
    """The addresses in those User IDs. GitHub's own no-reply addresses reach nobody."""
    out = []
    for uid in user_ids(text):
        m = _EMAIL.search(uid)
        address = (m.group(1) or m.group(2)).lower() if m else ""
        if address and address not in out and not address.endswith("noreply.github.com"):
            out.append(address)
    return out
