"""Open a web page that a stranger's profile links to, safely.

Everything else Footprint asks is a site from its lists. These addresses come
out of other people's bios, so one could point back at this computer or at the
router next to it. Three rules:

- plain web addresses only: ``http``/``https``, on their usual ports, with no
  username or password in them;
- the address must lead to the public internet. That is checked at the moment
  of connecting, on the exact address connected to, so neither a redirect nor a
  name that changes its answer gets round it;
- a page that refuses, or shows a bot check, is left alone.

Nothing is sent but the request itself: no cookies, no proxy settings, no token.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from .check import REFUSED, bot_wall
from .manifest import USER_AGENT

TIMEOUT = 6.0            # the whole page, redirects included
MAX_BYTES = 2_000_000
MAX_REDIRECTS = 5
NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public(address: str) -> bool:
    """Is this IP address on the public internet?"""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6:
        # An IPv6 address can wrap an IPv4 one, which is where it really leads.
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if ip in NAT64:
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public(str(inner))
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def allowed(url: str) -> bool:
    """Is this a plain web address? (Where it leads is checked on connecting.)"""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host or port not in (None, 80, 443):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "." in host.strip(".") and not host.endswith((".local", ".internal", ".localhost"))
    return is_public(host)


class PublicOnly(httpcore.AsyncNetworkBackend):
    """Looks the name up, refuses unless every answer is public, then connects to
    that same answer."""

    def __init__(self) -> None:
        self._net = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            found = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM), timeout)
        except asyncio.TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"no answer looking up {host}") from exc
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError(f"no such address: {host}") from exc
        addresses = list(dict.fromkeys(info[4][0] for info in found))
        if not addresses or not all(is_public(a) for a in addresses):
            raise httpcore.ConnectError(f"{host} isn't on the public internet")
        error: Exception = httpcore.ConnectError(host)
        for address in sorted(addresses, key=lambda a: ":" in a)[:3]:
            try:
                return await self._net.connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.ConnectError("not a web address")

    async def sleep(self, seconds: float) -> None:
        await self._net.sleep(seconds)


class _Transport(httpx.AsyncHTTPTransport):
    def __init__(self) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False), max_connections=20,
            max_keepalive_connections=0, network_backend=PublicOnly())


def client() -> httpx.AsyncClient:
    """A client that can only reach the public internet."""
    return httpx.AsyncClient(transport=_Transport(), trust_env=False)


@dataclass
class Page:
    url: str                       # where it ended up, after redirects
    text: str = ""
    error: Optional[str] = None    # why it couldn't be read, in plain words


async def _get(url: str, web: httpx.AsyncClient, kinds: tuple[str, ...], agent: str) -> Page:
    for _ in range(MAX_REDIRECTS + 1):
        if not allowed(url):
            return Page(url, error="Not a public web address, so it wasn't opened")
        async with web.stream("GET", url, timeout=TIMEOUT, follow_redirects=False, headers={
                "User-Agent": agent, "Accept-Language": "en-US,en;q=0.9"}) as resp:
            web.cookies.clear()
            if resp.is_redirect:
                url = urljoin(url, resp.headers["location"])
                continue
            if resp.status_code in REFUSED:
                return Page(url, error=f"The page refused to answer ({resp.status_code})")
            if resp.status_code >= 400:
                return Page(url, error=f"The page answered {resp.status_code}")
            kind = resp.headers.get("content-type", "html").lower()
            if not any(k in kind for k in kinds):
                return Page(url, error="Not a web page")
            text, size = [], 0
            async for chunk in resp.aiter_text():
                text.append(chunk)
                size += len(chunk)
                if size >= MAX_BYTES:
                    break
        page = "".join(text)
        wall = None if "json" in kind else bot_wall(page)  # a post may quote one
        return Page(url, error=f"Blocked by a {wall} bot check") if wall else Page(url, page)
    return Page(url, error="Too many redirects")


async def get(url: str, web: httpx.AsyncClient, kinds: tuple[str, ...] = ("html",), *,
              agent: str = USER_AGENT) -> Page:
    """The page at ``url``, or why not. Never raises for a page's own faults."""
    try:
        return await asyncio.wait_for(_get(url, web, kinds, agent), TIMEOUT)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return Page(url, error=f"No answer within {TIMEOUT:g} seconds")
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, ValueError) as exc:
        return Page(url, error=f"Couldn't open it ({type(exc).__name__})")
