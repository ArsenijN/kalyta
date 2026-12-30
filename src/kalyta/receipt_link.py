"""Receipts sent as a link: some services give no file, only an address of one.

The server is inside the owner's network, so a link must not lead it to other machines
there: only https and only public addresses, checked again after each redirect.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import ThreadedResolver

from kalyta import pdf

log = logging.getLogger(__name__)

TIMEOUT = 30
MAX_REDIRECTS = 3
_LINK = re.compile(r"https://\S+", re.I)


class LinkError(Exception):
    """There is no receipt to take at this address."""


class PublicOnly(AbstractResolver):
    """Resolves names, but not to addresses of the local network."""

    def __init__(self) -> None:
        self._resolver = ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        found = await self._resolver.resolve(host, port, family)
        public = [r for r in found if _is_public(r["host"])]
        if not public:
            raise OSError("not a public address")
        return public

    async def close(self) -> None:
        await self._resolver.close()


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return False
    return ip.is_global and not ip.is_multicast


def is_link(text: str | None) -> bool:
    """The message is a link and nothing else."""
    return _LINK.fullmatch((text or "").strip()) is not None


def _allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return False
    # An address in digits would go past the resolver, and a receipt never has one.
    named = re.search(r"\.[^\W\d][\w-]*$", host) is not None
    return parts.scheme == "https" and named and port in (None, 443) and "@" not in parts.netloc


async def fetch(url: str, *, limit: int) -> bytes:
    """The PDF or the picture at this address."""
    url = url.strip()
    connector = aiohttp.TCPConnector(resolver=PublicOnly())
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as http:
            for _ in range(MAX_REDIRECTS + 1):
                if not _allowed(url):
                    raise LinkError("not an address to go to")
                async with http.get(url, allow_redirects=False) as answer:
                    if answer.status in (301, 302, 303, 307, 308):
                        url = urljoin(url, answer.headers.get("Location", ""))
                        continue
                    return await _file(answer, limit)
    except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
        # The address itself is not logged: it may be all one needs to see the receipt.
        log.warning("a receipt's link did not open: %s", type(exc).__name__)
        raise LinkError("the address does not open") from exc
    raise LinkError("too many redirects")


async def _file(answer: aiohttp.ClientResponse, limit: int) -> bytes:
    if answer.status != 200:
        raise LinkError(f"HTTP {answer.status}")
    data = bytearray()
    async for chunk in answer.content.iter_chunked(64 * 1024):
        data += chunk
        if len(data) > limit:
            raise LinkError("too large")
    if not pdf.is_pdf(bytes(data)) and not answer.content_type.startswith("image/"):
        raise LinkError("not a PDF or a picture")
    return bytes(data)
