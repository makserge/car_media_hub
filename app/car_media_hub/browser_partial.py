"""Unfinished downloads of the embedded browser: the saved piece on disk and the HTTP request that continues it.

Chromium deletes the unfinished file when a download is cancelled or given up, and DevTools has no "resume". So the
add-on puts a hard link to the file into its own folder (``/data/browser-partial``, root only) as soon as data
arrives: whatever Chromium does afterwards, the piece stays. It is continued by the add-on itself with a ``Range``
request that carries the browser's cookies for that address.

A server is never trusted to still have the same file: the request starts a little before the end of the piece, and the
repeated bytes and the total size must match. Every address, also of a redirect, passes :mod:`car_media_hub.netguard`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import aiohttp

from . import netguard

log = logging.getLogger(__name__)

KEEP_SECONDS = 30 * 24 * 3600  # a piece that got no data for this long is deleted
LOW_SPACE_BYTES = 2 * 1024**3  # with less free space than this the oldest pieces go earlier
OVERLAP = 64 * 1024  # bytes asked for again and compared with the end of the piece
MAX_REDIRECTS = 8
CHUNK = 256 * 1024
_ID_RE = re.compile(r"[0-9A-Za-z-]{8,64}")


class ResumeRefused(Exception):
    """This address cannot continue the piece; asking again does not help."""


class ResumeLater(Exception):
    """The connection or the server failed for now."""


class PartialStore:
    """The saved pieces: ``<id>.part`` (the data) and ``<id>.json`` (where it came from). All methods block."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def part(self, guid: str) -> Path:
        if not _ID_RE.fullmatch(guid):
            raise ValueError("bad download id")
        return self.root / f"{guid}.part"

    def _meta(self, guid: str) -> Path:
        return self.part(guid).with_suffix(".json")

    def size(self, guid: str) -> int:
        try:
            info = os.lstat(self.part(guid))
        except (OSError, ValueError):
            return 0
        return info.st_size if stat.S_ISREG(info.st_mode) else 0

    def keep(self, record: dict[str, Any], incoming: Path, uid: int | None) -> bool:
        """Link the file Chromium is writing (below ``incoming``, owned by the browser user) into this folder."""
        part = self.part(record["id"])
        if os.path.lexists(part):
            return True
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        for name in (record["id"] + ".crdownload", record["id"]):
            try:
                os.link(incoming / name, part, follow_symlinks=False)
            except FileNotFoundError:
                continue
            info = os.lstat(part)  # nobody but root can change this entry any more
            # two names: Chromium's and this one. More, or another owner: something else was planted under the name
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 2 or (uid is not None and info.st_uid != uid):
                os.unlink(part)
                raise ValueError("the unfinished file is not a plain file of the browser user")
            self.save(record)
            return True
        return False

    def save(self, record: dict[str, Any]) -> None:
        path = self._meta(record["id"])
        temp = path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # the address may hold a token
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(temp, path)

    def delete(self, guid: str) -> None:
        for path in (self.part(guid), self._meta(guid)):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    def load(self) -> list[dict[str, Any]]:
        """The records of all saved pieces, oldest first; data without a record (and the reverse) is removed."""
        try:
            names = set(os.listdir(self.root))
        except OSError:
            return []
        records = []
        for name in sorted(names):
            guid, _, ext = name.rpartition(".")
            if not _ID_RE.fullmatch(guid):
                continue
            record: Any = None
            if ext == "part":
                try:
                    record = json.loads(self._meta(guid).read_text("utf-8"))
                except (OSError, ValueError):
                    pass
                if isinstance(record, dict) and record.get("id") == guid and isinstance(record.get("name"), str) \
                        and isinstance(record.get("url"), str) and self.size(guid):
                    records.append(record)
                    continue
            elif ext == "json" and f"{guid}.part" in names:
                continue
            try:
                os.unlink(self.root / name)
            except OSError:
                pass
        return sorted(records, key=lambda r: self.touched(r["id"]))

    def touched(self, guid: str) -> float:
        """When the piece last got data."""
        try:
            return os.lstat(self.part(guid)).st_mtime
        except OSError:
            return 0.0

    def tail(self, guid: str) -> tuple[int, bytes]:
        """(size, last bytes) of the piece."""
        fd = os.open(self.part(guid), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            handle.seek(max(0, size - OVERLAP))
            return size, handle.read(OVERLAP)

    def open_append(self, guid: str) -> Any:
        fd = os.open(self.part(guid), os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        return os.fdopen(fd, "ab", buffering=0)

    def outdated(self, idle: list[str], free: int, now: float | None = None) -> list[tuple[str, str]]:
        """Which of the pieces ``idle`` (nothing is running on them) must go, with the reason."""
        now = time.time() if now is None else now
        gone = []
        for guid in sorted(idle, key=self.touched):
            if now - self.touched(guid) > KEEP_SECONDS:
                gone.append((guid, f"no data for {KEEP_SECONDS // 86400} days"))
            elif free < LOW_SPACE_BYTES:
                gone.append((guid, "the disk is almost full"))
            else:
                continue
            free += self.size(guid)
        return gone


async def _public(host: str, port: int) -> str:
    return await netguard.resolve_public(host, port)


@dataclass
class Policy:
    """What a request may reach; tests relax it for a local server."""

    check: Callable[[str], str] = netguard.check_navigation_url
    resolve: Callable[[str, int], Awaitable[str]] = field(default=_public)
    connect_timeout: float = 30.0
    read_timeout: float = 60.0


class Rest:
    """An open answer of the server, positioned at the end of the piece."""

    def __init__(self, session: aiohttp.ClientSession, response: aiohttp.ClientResponse, size: int, total: int) -> None:
        self.session, self.response, self.size, self.total = session, response, size, total

    async def close(self) -> None:
        self.response.close()
        await self.session.close()


async def _get(url: str, headers: dict[str, str], cookies: Callable[[str], Awaitable[str]],
               policy: Policy) -> tuple[aiohttp.ClientSession, aiohttp.ClientResponse]:
    from .regions_import import _PinnedResolver  # connects to the address that was checked

    for _ in range(MAX_REDIRECTS + 1):
        policy.check(url)
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        ip = await policy.resolve(parts.hostname or "", port)
        cookie = await cookies(url)  # asked for every hop: a cookie never goes to another site
        session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=_PinnedResolver(ip), limit=1, force_close=True),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=policy.connect_timeout, sock_read=policy.read_timeout),
            auto_decompress=False, trust_env=False, cookie_jar=aiohttp.DummyCookieJar())
        try:
            response = await session.get(url, headers={**headers, **({"Cookie": cookie} if cookie else {})}, allow_redirects=False)
        except BaseException:
            await session.close()
            raise
        if response.status not in (301, 302, 303, 307, 308):
            return session, response
        target = response.headers.get("Location", "")
        response.close()
        await session.close()
        if not target:
            raise ResumeRefused("the server redirected without an address")
        url = urljoin(url, target)
    raise ResumeRefused("too many redirects")


def _judge(response: aiohttp.ClientResponse, start: int, total: int) -> int:
    """Check status and headers of the answer to a request from byte ``start``; returns the total size (0 = unknown)."""
    status = response.status
    if status in (408, 425, 429) or status >= 500:
        raise ResumeLater(f"the server answered {status}")
    if status in (401, 403, 404, 410):
        raise ResumeRefused(f"the link is no longer valid (the server answered {status}): start the download again on its "
                            "site, the saved piece is then used")
    html = response.headers.get("Content-Type", "").lower().startswith("text/html")
    if html:
        raise ResumeRefused("the server sent a web page instead of the file (the link is no longer valid): start the "
                            "download again on its site, the saved piece is then used")
    if status == 200:
        raise ResumeRefused("the server does not support continuing a download")
    if status == 416:
        raise ResumeRefused("the file on the server changed")
    if status != 206:
        raise ResumeRefused(f"the server answered {status}")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ResumeRefused("the server sent the file in another encoding")
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", response.headers.get("Content-Range", "").strip())
    if not match or int(match[1]) != start:
        raise ResumeRefused("the server answered with a different range")
    stated = int(match[3]) if match[3] != "*" else 0
    if total and stated and stated != total:
        raise ResumeRefused("the file on the server changed (another size)")
    return stated or total


async def open_rest(url: str, size: int, tail: bytes, total: int, headers: dict[str, str],
                    cookies: Callable[[str], Awaitable[str]], policy: Policy) -> Rest:
    """Ask for the rest of a file of which ``size`` bytes (ending with ``tail``) are here. Raises ResumeRefused or
    ResumeLater; else the answer is proven to belong to the same file."""
    start = size - len(tail)
    session = None
    try:
        session, response = await _get(url, {**headers, "Accept": "*/*", "Accept-Encoding": "identity", "Range": f"bytes={start}-"},
                                       cookies, policy)
        stated = _judge(response, start, total)
        if await response.content.readexactly(len(tail)) != tail:
            raise ResumeRefused("the file on the server changed")
        return Rest(session, response, size, stated)
    except BaseException as exc:
        if session is not None:
            await session.close()
        if isinstance(exc, netguard.UnresolvedHost):
            raise ResumeLater(str(exc)) from None
        if isinstance(exc, netguard.BlockedURL):
            raise ResumeRefused(f"the address is refused: {exc}") from None
        if isinstance(exc, aiohttp.InvalidURL):
            raise ResumeRefused("the address is not valid") from None
        if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, asyncio.IncompleteReadError, OSError)):
            raise ResumeLater(str(exc) or "the server did not answer in time") from None
        raise
