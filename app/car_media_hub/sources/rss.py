"""RSS / Atom source: downloads the enclosures of a feed.

Settings: ``feed_url`` (required) and the :class:`RemoteSource` settings. Only enclosures are used;
an item without one is skipped (item pages are never opened). The Media page lists every item; the
files of items without enclosures are downloaded by the person's own browser into the inbox folder.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator
from urllib.parse import unquote, urlparse

import aiohttp

from ..netguard import BlockedURL, host_problem, resolve_public, safe_http_url
from ..names import dedupe_name, name_key, safe_component
from ..rss.context import is_http_url
from ..rss.feed import FeedItem, item_fingerprint, parse_feed, split_id
from ..rss.state_keys import item_key, url_key
from .base import Candidate, Outcome
from .fetch import HttpClient, PermanentError, has_wanted_extension
from .registry import register_source
from .remote import RemoteFile, RemoteRelease, RemoteSource, is_wanted_file

log = logging.getLogger(__name__)


class _PublicResolver(aiohttp.ThreadedResolver):
    """Resolves like the default resolver, but refuses a name that has any private, local or internal address.
    The connection is made to the addresses checked here, so a DNS answer cannot change in between."""

    async def resolve(self, host: str, port: int = 0, family: Any = 0) -> list[Any]:
        found = await super().resolve(host, port, family)

        async def addresses(_host: str, _port: int) -> list[str]:
            return [entry["host"].split("%")[0] for entry in found]

        try:
            await resolve_public(host, port or 80, addresses)
        except BlockedURL as exc:
            raise PermanentError(f"not downloading from {host}: {exc}") from None
        return found


class _PublicConnector(aiohttp.TCPConnector):
    """Refuses local hosts before connecting. Runs for every request, so also for every redirect hop, and also
    for an address written as numbers, which aiohttp never passes to the resolver."""

    async def connect(self, req: Any, traces: Any, timeout: Any) -> Any:
        host = req.url.host or ""
        problem = host_problem(host)
        if problem:
            raise PermanentError(f"not downloading from {host}: {problem}")
        return await super().connect(req, traces, timeout)


@dataclass
class _Found:
    """A file URL found for an item, with the name to give it (if known)."""

    url: str
    hint: str | None = None


def _basename(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1], errors="replace")


def _last_segment(name: str) -> str:
    return name.replace("\\", "/").rsplit("/", 1)[-1]


@register_source("rss")
class RssSource(RemoteSource):
    """Feed items -> releases; an item's files are its enclosures."""

    name = "rss"
    default_poll_minutes = 1440
    default_max_items_per_scan = 10

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        feed_url = self.settings.get("feed_url")
        if not isinstance(feed_url, str) or not is_http_url(feed_url.strip()):
            raise ValueError(f"rss: 'feed_url' must be an http(s) URL, got {feed_url!r}")
        self.feed_url = feed_url.strip()
        self.allow_local_network = self.settings.get("allow_local_network", self.cfg.rss_allow_local_network) is True
        self._items: dict[str, FeedItem] = {}
        self._listed: dict[str, FeedItem] = {}  # what feed_items() returned last, for mark_handled()
        self._warned: set[str] = set()

    # ---- downloads
    @contextlib.asynccontextmanager
    async def download_client(self) -> AsyncIterator[HttpClient]:
        """File links come from the feed, so they must not reach the own network unless the owner allows it.
        The feed address itself is the owner's choice and is fetched with the ordinary client."""
        if self.allow_local_network:
            yield self.http
            return
        connector = _PublicConnector(resolver=_PublicResolver(), use_dns_cache=False)
        async with aiohttp.ClientSession(connector=connector) as session:
            yield HttpClient(session, self.http.user_agent, self.http.retries, self.http.retry_delay)

    # ---- poll lifecycle
    async def poll(self) -> list[Candidate]:
        self._warned = set()
        self._items = {}
        return await super().poll()

    def _warn_once(self, key: str, message: str, *args: Any) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(message, *args)

    async def feed_items(self) -> list[dict[str, Any]]:
        """The items of the feed as they stand now, for the Media page: id, title, the link to open
        (the item page, else its first file) and whether the item is handled (downloaded, or marked done)."""
        text, final_url = await self.http.get_text(self.feed_url, f"{self.name} feed")
        items = await asyncio.to_thread(parse_feed, text, final_url)
        self._listed = {item.id: item for item in items}
        return [
            {
                "id": item.id,
                "title": item.title or item.link or item.id,
                # only http(s) (or relative) links reach the page: a feed must not put javascript: or data: into an href
                "link": safe_http_url(item.link) or safe_http_url(item.enclosures[0] if item.enclosures else ""),
                "handled": bool(self._db.get_state(item_key(self._prefix, self._own_id(item)))),
                "visited": bool(self._db.get_state(self._visited_key(item.id))),
            }
            for item in items
        ]

    def mark_handled(self, item_id: str) -> None:
        """Mark a feed item as done by hand (its files were downloaded in the browser)."""
        item = self._listed.get(item_id)
        if item is None:
            self._db.set_state(item_key(self._prefix, item_id), "1")
        else:
            self._db.set_state(item_key(self._prefix, self._own_id(item)), self._handled_mark(item))

    def _own_id(self, item: FeedItem) -> str:
        """The id ``item`` is handled under: its own, unless another item was handled under that.

        An item without guid takes its page link as id, and a feed that lists one item at a time (or
        whose items share the home page) reuses it. Such an item gets its own release id (the one it
        would get if the feed listed several items, see feed._split_shared_ids).
        """
        handled = self._db.get_state(item_key(self._prefix, item.id))
        if handled and item.link_id and handled not in ("1", item_fingerprint(item)):
            return split_id(item)
        return item.id

    def mark_visited(self, item_id: str) -> None:
        """Remember that the person opened this item (shown in another colour on the Media page)."""
        self._db.set_state(self._visited_key(item_id), "1")

    def _visited_key(self, item_id: str) -> str:
        return "visited:" + item_key(self._prefix, item_id)

    # ---- RemoteSource template
    async def list_releases(self) -> list[RemoteRelease]:
        text, final_url = await self.http.get_text(self.feed_url, f"{self.name} feed")
        items = await asyncio.to_thread(parse_feed, text, final_url)
        releases: list[RemoteRelease] = []
        for item in items:
            if item.id in self._items:
                continue
            own_id = self._own_id(item)
            if own_id in self._items or self._db.get_state(item_key(self._prefix, own_id)):
                continue  # every file of this item is known already
            if own_id != item.id:
                item = FeedItem(own_id, item.title, item.link, item.enclosures)
            self._items[item.id] = item
            meta: dict[str, Any] = {"feed": self.feed_url}
            url = item.link or (item.enclosures[0] if item.enclosures else "")
            if url:
                meta["url"] = url
            releases.append(RemoteRelease(item.id, item.title or item.link or item.id, meta))
        log.debug("%s: %d feed items, %d not handled yet", self.name, len(items), len(releases))
        return releases

    async def list_files(self, release: RemoteRelease) -> list[RemoteFile]:
        item = self._items.get(release.id)
        if item is None:
            return []
        found = [_Found(url) for url in item.enclosures]
        if not found:
            return []
        # one entry per URL (the first hint wins); only http(s) is ever fetched (RSS-7)
        unique: dict[str, _Found] = {}
        for entry in found:
            if not is_http_url(entry.url):
                log.warning("%s: ignoring non-http(s) file URL %r", self.name, entry.url)
                continue
            unique.setdefault(entry.url, entry)
        if not unique:
            return []
        new = [e for e in unique.values() if not self._db.get_state(url_key(self._prefix, e.url))]
        if not new:
            log.debug("%s: every file of %r is known; marking the item as handled", self.name, release.id)
            self._db.set_state(item_key(self._prefix, release.id), self._handled_mark(item))
            return []
        release.meta["urls"] = list(unique)
        release.meta["item_id"] = release.id
        release.meta["item_mark"] = self._handled_mark(item)
        taken: set[str] = set()
        files: list[RemoteFile] = []
        for entry in new:
            hint = safe_component(_last_segment(entry.hint)) if entry.hint and _last_segment(entry.hint) else None
            name = hint or safe_component(_basename(entry.url), fallback="download")
            name = dedupe_name(name, taken)
            taken.add(name_key(name))
            files.append(
                RemoteFile(
                    name=name,
                    url=entry.url,
                    size=None,  # <enclosure length> is often wrong: never a size limit
                    name_from_response=hint is None and not has_wanted_extension(name),
                )
            )
        return files

    @staticmethod
    def _handled_mark(item: FeedItem) -> str:
        """The value of an item's "handled" key: its fingerprint when its id is a page link (which
        other items may share), else "1"."""
        return item_fingerprint(item) if item.link_id else "1"

    def select_file(self, f: RemoteFile) -> bool:
        return is_wanted_file(f.name) or f.name_from_response

    async def finalize(self, candidate: Candidate, outcome: Outcome) -> None:
        if outcome in ("done", "duplicate", "empty"):
            try:
                for url in candidate.meta.get("urls") or []:
                    self._db.set_state(url_key(self._prefix, url), "1")
                item_id = candidate.meta.get("item_id") or candidate.meta.get("identifier")
                if item_id:
                    self._db.set_state(item_key(self._prefix, item_id), candidate.meta.get("item_mark") or "1")
            except Exception:  # noqa: BLE001 - the base class must still clean up
                log.warning("%s: could not record handled URLs", self.name, exc_info=True)
        await super().finalize(candidate, outcome)
