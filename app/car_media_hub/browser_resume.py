"""Continuing, keeping and unpacking unfinished downloads of the embedded browser (part of ``EmbeddedBrowser``).

A download that gets no data for STALL_SECONDS is taken over: the add-on asks the server for the rest itself and, only
when that works, cancels Chromium's download. "Stop" keeps the piece ("paused"); it can be continued, unpacked as far
as it goes, or deleted. Pieces survive a restart of the browser and of the add-on.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .archive import ArchiveError, salvage
from .browser_partial import CHUNK, PartialStore, Policy, Rest, ResumeLater, ResumeRefused, open_rest
from .config import ARCHIVE_EXTS
from .diskspace import NoSpaceError, ensure_free, is_no_space_error
from .netguard import plain_url

log = logging.getLogger(__name__)

STALL_SECONDS = 120.0  # a download without new data for this long is taken over
BUSY_TRIES = 3  # so often the server may answer "not now" before Chromium's silent connection is given up anyway
BACKOFF = (10, 30, 60, 120, 300, 600)  # seconds between tries that brought no data; then the download is paused
RESERVE_BYTES = 1024**3  # free space a continued download leaves
HOUSEKEEPING_SECONDS = 3600.0
CANCEL_WAIT = 10.0


def _origin(url: str) -> str:
    """``https://host/`` of a web address, else ""."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not host:
        return ""
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme.lower()}://{host}{f':{port}' if port else ''}/"


def page_again(piece: dict[str, Any]) -> tuple[str, str]:
    """(address to open to start this download again, what it is). "page": the feed's link of the item the download
    belongs to, else the page it was started on. "site": only the start page of its site is known (pieces of older
    versions). ("", "") when there is no web address."""
    feed = str(piece.get("feed") or "")
    if _origin(feed):
        return feed, "page"
    if _origin(piece["page"]):
        return piece["page"], "page"
    referer = piece["referer"]
    if _origin(referer) and referer != _origin(referer) and referer != piece["url"].split("#")[0]:
        return referer, "page"  # before 0.0.19 the page was kept only as the referer, whole when the file is on the same site
    site = _origin(referer) or _origin(piece["url"])
    return site, "site" if site else ""


class ResumeMixin:
    """Needs of the host class: cfg, downloads, _ids, _agent, _cmd, _spawn, _alive, _broadcast, _status, _hand_over,
    _item_done, ensure_started."""

    def _init_resume(self) -> None:
        self._pieces: dict[str, dict[str, Any]] = {}  # guid -> where a download came from (never sent to a viewer)
        self._live: dict[str, dict[str, Any]] = {}  # guid -> state of Chromium's download: moved, mode, ended ...
        self._jobs: dict[str, asyncio.Task] = {}  # guid -> the add-on's own transfer
        self._store = PartialStore(self.cfg.browser_partial_dir)
        self._store_lock = asyncio.Lock()
        self._policy = Policy()
        self._agent = ""
        self._session_cookies: dict[str, str] = {}  # address of a piece -> its cookies (memory only: session cookies die with Chromium)
        self._closing = False

    def rows(self) -> list[dict[str, Any]]:
        """Every download that runs or is kept, and the last eight that ended."""
        ended = [g for g, d in self.downloads.items() if d.get("state") in ("done", "canceled", "blocked", "failed")]
        hidden = set(ended[:-8])
        return [d for g, d in self.downloads.items() if g not in hidden]

    def _prune_rows(self) -> None:
        if len(self.downloads) > 50:  # the list of old rows must not grow for ever
            shown = {d.get("id") for d in self.rows()}
            for old in [g for g in self.downloads if g not in shown]:
                self.downloads.pop(old, None)

    def _changed(self) -> None:
        self._broadcast(self._status())

    # ---- what Chromium's own download does
    def _track(self, guid: str, name: str, url: str, source: str = "") -> None:
        """``source``: the page the download was started on."""
        page = self.url or ""
        referer = ""
        if urlsplit(page).scheme in ("http", "https"):  # as a browser sends it: the whole address only to the same site
            a, b = urlsplit(page), urlsplit(url)
            referer = page.split("#")[0] if (a.scheme, a.netloc) == (b.scheme, b.netloc) else f"{a.scheme}://{a.netloc}/"
        self._pieces[guid] = {"id": guid, "name": name, "url": url, "referer": referer, "page": source, "total": 0,
                              "item": list(self._item) if self._item else None,
                              "feed": self._item_url if self._item else ""}
        self._live[guid] = {"moved": time.time(), "received": 0, "ended": asyncio.Event(), "tries": 0}

    def _moved(self, guid: str, received: int, total: int) -> None:
        """Chromium reported progress."""
        live, piece = self._live.get(guid), self._pieces.get(guid)
        if live is None or piece is None:
            return
        if total:
            piece["total"] = total
        if received and received != live["received"]:
            live["received"], live["moved"], live["tries"] = received, time.time(), 0
            live.pop("refused", None)
            row = self.downloads.get(guid)
            if row:
                row["note"] = ""
            if not live.get("kept") and not live.get("keeping"):
                live["keeping"] = True
                self._spawn(self._keep(guid))
        if (total or received) and not live.get("matched"):
            live["matched"] = True
            same = [g for g, row in self.downloads.items() if g != guid and row["state"] == "paused" and g not in self._jobs
                    and (row["total"] == total if row["total"] else row["name"] == piece["name"])]
            if same:  # of several files of this size the one with the same name
                self._spawn(self._continue_with(min(same, key=lambda g: self.downloads[g]["name"] != piece["name"]), guid))

    async def _keep(self, guid: str) -> bool:
        """Make sure Chromium cannot delete the unfinished file any more."""
        live, piece = self._live.get(guid), self._pieces.get(guid)
        if live is None or piece is None:
            return False
        async with self._store_lock:
            try:
                if not live.get("kept") and not live.get("released"):
                    live["kept"] = await asyncio.to_thread(
                        self._store.keep, piece, Path(self.cfg.browser_incoming_dir), self._ids[0] if self._ids else None)
            except (OSError, ValueError) as exc:
                log.warning("browser: the unfinished file of %s cannot be kept: %s", piece["name"], exc)
            finally:
                live["keeping"] = False
        if live.get("kept") and piece["url"] not in self._session_cookies:
            self._session_cookies[piece["url"]] = ""
            try:
                self._session_cookies[piece["url"]] = await self._cookies(piece["url"])
            except Exception as exc:  # noqa: BLE001  (only a help for later)
                log.debug("browser: no cookies for %s: %s", piece["name"], exc)
        return bool(live.get("kept"))

    async def _release(self, guid: str) -> None:
        """Chromium finished the file: only its own copy counts (the extra link would make the hand-over refuse it)."""
        live = self._live.pop(guid, None)
        if live is not None:
            live["released"] = True
        async with self._store_lock:
            piece = self._pieces.pop(guid, None)
            if piece is not None:
                self._session_cookies.pop(piece["url"], None)
            try:
                await asyncio.to_thread(self._store.delete, guid)
            except (OSError, ValueError):
                pass

    def _chromium_ended(self, guid: str) -> None:
        """Chromium cancelled the download or gave it up. ``mode`` says who wanted that."""
        live = self._live.pop(guid, None)
        row = self.downloads[guid]
        mode = live.get("mode", "lost") if live else "drop"
        if live is not None:
            live["ended"].set()
        for name in (guid + ".crdownload", guid):  # after a failure Chromium leaves its file: only the kept link may stay
            try:
                os.unlink(Path(self.cfg.browser_incoming_dir) / name)
            except OSError:
                pass
        if mode == "resume":
            return  # the add-on goes on with it
        size = self._store.size(guid) if live and live.get("kept") else 0
        if mode == "drop" or not size:
            row["state"], row["ended"] = "canceled", time.time()
            self._spawn(self._release(guid))
        elif mode == "stop":
            self._pause(guid, "")
        else:
            log.info("browser: Chromium gave up the download %s at %d bytes; the add-on continues it", row["name"], size)
            self._start_job(guid)

    def _pause(self, guid: str, note: str) -> None:
        row = self.downloads.get(guid)
        if row is None:
            return
        row.update(state="paused", note=note, speed=0.0, received=self._store.size(guid) or row["received"])
        piece = self._pieces.get(guid)
        if piece is not None:
            piece["total"] = row["total"] or piece["total"]
            self._note_page(row, piece)
            self._spawn(self._save(piece))
        log.info("browser: download %s paused at %d bytes%s", row["name"], row["received"], f" ({note})" if note else "")
        self._changed()

    @staticmethod
    def _note_page(row: dict[str, Any], piece: dict[str, Any]) -> None:
        """What the viewer may know of the page: which kind it is and its host, not the address (it may hold a token)."""
        url, row["again"] = page_again(piece)
        row["site"] = urlsplit(url).hostname or ""

    async def _save(self, piece: dict[str, Any]) -> None:
        async with self._store_lock:
            if piece["id"] in self._pieces:
                try:
                    await asyncio.to_thread(self._store.save, piece)
                except OSError as exc:
                    log.warning("browser: cannot note the state of %s: %s", piece["name"], exc)

    def _chromium_gone(self, resume: bool = False) -> None:
        """The browser was stopped or died: its running downloads are kept as far as they got."""
        for guid, row in list(self.downloads.items()):
            if row["state"] == "running" and guid not in self._jobs:
                live = self._live.setdefault(guid, {"ended": asyncio.Event()})
                if resume and not self._closing:
                    live["mode"] = "lost"
                    self._chromium_ended(guid)
                    continue
                live["mode"] = "stop"
                self._chromium_ended(guid)
                if row["state"] == "paused":
                    row["note"] = "the browser was stopped"

    def _check_stalls(self) -> None:
        now = time.time()
        for guid, live in list(self._live.items()):
            row = self.downloads.get(guid)
            if row and row["state"] == "running" and not live.get("probing") and not live.get("refused") and not live.get("mode") \
                    and now - live["moved"] >= STALL_SECONDS and now >= live.get("next", 0):
                live["probing"] = True
                self._spawn(self._take_over(guid))

    async def _cancel_and_wait(self, guid: str, mode: str) -> bool:
        """End Chromium's download, so that nobody else writes to the file. False: it ended by itself meanwhile."""
        live = self._live.get(guid)
        if live is None or self.downloads[guid]["state"] != "running":
            return False
        from .browser import BrowserError  # (browser.py imports this module)

        live["mode"] = mode
        try:
            await self._cmd("Browser.cancelDownload", {"guid": guid}, page=False)
            await asyncio.wait_for(live["ended"].wait(), CANCEL_WAIT)
        except (BrowserError, asyncio.TimeoutError):
            live.pop("mode", None)
            return False
        return True

    async def _take_over(self, guid: str) -> None:
        """No data for a while: continue the download with a connection of the add-on's own. Chromium's one is given up
        only when that works (or the server kept saying "not now", perhaps because the old connection is still open)."""
        live, row = self._live[guid], self.downloads[guid]
        rest: Rest | None = None
        try:
            if not await self._keep(guid) or not self._store.size(guid):
                live["next"] = time.time() + STALL_SECONDS
                return
            seen = live["received"]
            try:
                rest = await self._open(guid)
            except ResumeRefused as exc:
                live["refused"] = True
                row["note"] = f"no data for a while; it cannot be continued by itself: {exc}"
                log.info("browser: download %s is stuck and cannot be continued: %s", row["name"], exc)
                self._changed()
                return
            except ResumeLater as exc:
                live["tries"] += 1
                if live["tries"] < BUSY_TRIES:
                    live["next"] = time.time() + STALL_SECONDS
                    log.info("browser: download %s is stuck, not continued yet: %s", row["name"], exc)
                    return
            if live["received"] != seen:
                return  # it moves again by itself
            if await self._cancel_and_wait(guid, "resume"):
                log.info("browser: download %s got no data for %d s; the add-on continues it", row["name"], STALL_SECONDS)
                self._start_job(guid, rest)
                rest = None
        finally:
            live["probing"] = False
            if rest is not None:
                await rest.close()

    async def _continue_with(self, old: str, new: str) -> None:
        """The viewer started a download of the same size as a paused one: when its address serves the same bytes, the
        paused one goes on with that address and the new one is dropped."""
        piece, fresh = self._pieces.get(old), self._pieces.get(new)
        if piece is None or fresh is None:
            return
        row = self.downloads[old]
        before = dict(piece)
        piece.update(url=fresh["url"], referer=fresh["referer"], page=fresh["page"],
                     feed=fresh.get("feed") or piece.get("feed", ""))
        rest: Rest | None = None
        taken = False
        row["state"] = "checking"
        try:
            rest = await self._open(old)
            taken = await self._cancel_and_wait(new, "drop")
        except (ResumeRefused, ResumeLater) as exc:
            log.info("browser: the paused download %s is not continued with the new link: %s", row["name"], exc)
        finally:
            row["state"] = "paused"
            if taken:
                self.downloads.pop(new, None)
                self._start_job(old, rest)
                self._spawn(self._save(piece))
            else:
                piece.update(before)
                if rest is not None:
                    await rest.close()
            self._changed()

    # ---- the add-on's own transfer
    async def _cookies(self, url: str) -> str:
        found = (await self._cmd("Network.getCookies", {"urls": [url]})).get("cookies", [])
        return "; ".join(f"{c['name']}={c['value']}" for c in found) or self._session_cookies.get(url, "")

    async def _open(self, guid: str) -> Rest:
        from .browser import BrowserError  # (browser.py imports this module)

        piece = self._pieces[guid]
        if urlsplit(piece["url"]).scheme not in ("http", "https"):
            raise ResumeRefused("it does not come from a web address")
        try:
            await self.ensure_started()  # the cookies of the site are in the browser's profile
            size, tail = await asyncio.to_thread(self._store.tail, guid)
            if piece["total"] and size > piece["total"]:
                raise ResumeRefused("the saved piece is longer than the file")
            headers = {"User-Agent": self._agent, "Accept-Language": "en-US,en;q=0.9"}
            if piece["referer"]:
                headers["Referer"] = piece["referer"]
            return await open_rest(piece["url"], size, tail, piece["total"], headers, self._cookies, self._policy)
        except (BrowserError, asyncio.TimeoutError) as exc:
            raise ResumeLater(f"the browser is not available: {exc}") from None

    def _start_job(self, guid: str, rest: Rest | None = None) -> None:
        row = self.downloads[guid]
        now = time.time()
        row.update(state="running", note="", speed=0.0, t=now, r=self._store.size(guid), received=self._store.size(guid))
        task = asyncio.ensure_future(self._transfer(guid, rest))
        self._jobs[guid] = task

        def ended(t: asyncio.Task) -> None:
            if self._jobs.get(guid) is t:
                del self._jobs[guid]
            if not t.cancelled() and t.exception():
                log.error("browser: continuing %s failed", row["name"], exc_info=t.exception())
                self._pause(guid, f"failed: {t.exception()}")

        task.add_done_callback(ended)
        self._changed()

    async def _transfer(self, guid: str, rest: Rest | None) -> None:
        row, piece = self.downloads[guid], self._pieces[guid]
        idle = 0  # tries in a row that brought no data
        try:
            while True:
                before = self._store.size(guid)
                try:
                    if not piece["total"] or before != piece["total"]:
                        if rest is None:
                            rest = await self._open(guid)
                        row["note"] = ""
                        await self._receive(guid, rest)
                    break
                except ResumeLater as exc:
                    problem = str(exc)
                finally:
                    if rest is not None:
                        await rest.close()
                        rest = None
                idle = 0 if self._store.size(guid) > before else idle + 1
                if idle >= len(BACKOFF):
                    self._pause(guid, f"no connection ({problem}); open the page and start it again")
                    return
                wait = BACKOFF[max(0, idle - 1)]
                row["note"], row["speed"] = f"connection lost ({problem}); next try in {wait} s", 0.0
                self._changed()
                await asyncio.sleep(wait)
        except ResumeRefused as exc:
            self._pause(guid, str(exc))
            return
        except NoSpaceError as exc:
            self._pause(guid, str(exc))
            return
        except OSError as exc:
            self._pause(guid, "the disk is full" if is_no_space_error(exc) else f"failed: {exc}")
            return
        await self._complete(guid)

    async def _receive(self, guid: str, rest: Rest) -> None:
        """Append the open answer to the piece until the file is complete."""
        import aiohttp

        row, piece = self.downloads[guid], self._pieces[guid]
        limit = int(self.cfg.max_release_size_mb) * 1024 * 1024
        size = await asyncio.to_thread(self._store.size, guid)
        if size != rest.size:
            raise ResumeLater("the file grew meanwhile")
        if rest.total:
            row["total"] = piece["total"] = rest.total
        if rest.total > limit:
            raise ResumeRefused(f"larger than max_release_size_mb ({self.cfg.max_release_size_mb} MB)")
        await asyncio.to_thread(ensure_free, self._store.root, max(0, rest.total - size), RESERVE_BYTES)
        handle = await asyncio.to_thread(self._store.open_append, guid)
        shown = time.time()
        try:
            async for chunk in rest.response.content.iter_chunked(CHUNK):
                if (rest.total and size + len(chunk) > rest.total) or size + len(chunk) > limit:
                    raise ResumeRefused("the server sent more data than announced")
                await asyncio.to_thread(_write_all, handle, chunk)
                size += len(chunk)
                now = time.time()
                row["received"] = size
                if now - row["t"] >= 1.0:
                    instant = (size - row["r"]) / (now - row["t"])
                    row["speed"] = instant if not row["speed"] else 0.7 * row["speed"] + 0.3 * instant
                    row["t"], row["r"] = now, size
                if now - shown >= 1.0:
                    shown = now
                    self._changed()
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as exc:
            raise ResumeLater(str(exc) or "no data for a while") from None
        finally:
            await asyncio.to_thread(handle.close)
        if rest.total and size < rest.total:
            raise ResumeLater("the server closed the connection")

    async def _complete(self, guid: str) -> None:
        row, piece = self.downloads[guid], self._pieces[guid]
        row["state"], row["note"] = "moving", ""
        try:
            dest = await asyncio.to_thread(self._hand_over, guid, piece["name"], self._store.part(guid))
        except (OSError, ValueError) as exc:
            self._pause(guid, f"complete, but it could not be handed over: {exc}")
            return
        await self._release(guid)
        row.update(state="done", ended=time.time())
        log.info("browser: continued download %s finished (%d bytes), in %s, to be checked and added to the library",
                 piece["name"], row["received"], dest.parent)
        if piece.get("item"):
            self._item_done(tuple(piece["item"]))
        self._changed()

    # ---- what the viewer can do with a download
    async def cancel_download(self, guid: str) -> bool:
        """Stop a running download. What was downloaded is kept (state "paused")."""
        row = self.downloads.get(guid)
        if not row or row["state"] != "running":
            return False
        job = self._jobs.pop(guid, None)
        if job is not None:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            if row["state"] == "running":  # (it may have finished at this very moment)
                self._pause(guid, "")
            return True
        if not self._alive():
            self._chromium_gone()
            return True
        await self._keep(guid)
        live = self._live.get(guid)
        if live is not None:
            live["mode"] = "stop"
        await self._cmd("Browser.cancelDownload", {"guid": guid}, page=False)
        return True

    def resume_download(self, guid: str) -> bool:
        row = self.downloads.get(guid)
        if not row or row["state"] != "paused" or guid in self._jobs or guid not in self._pieces:
            return False
        self._start_job(guid)
        return True

    def _again(self, guid: str) -> str:
        """The address to open to start a kept download again; its feed item becomes the opened one."""
        from .browser import BrowserError  # (browser.py imports this module)

        piece = self._pieces.get(guid)
        url = page_again(piece)[0] if piece else ""
        if not url:
            raise BrowserError("The page of this download is not known any more (the download ended or was deleted).")
        self._intended = ""  # not a feed link: no advertising guard
        self._item = tuple(piece["item"]) if piece.get("item") else None
        self._item_url = str(piece.get("feed") or "") if self._item else ""
        log.info("browser: opening the page of the download %s again: %s", piece["name"], plain_url(url))
        return url

    async def delete_download(self, guid: str) -> bool:
        """Delete the saved piece of a paused download."""
        row = self.downloads.get(guid)
        if not row or row["state"] != "paused" or guid in self._jobs:
            return False
        self.downloads.pop(guid)
        await self._release(guid)
        log.info("browser: the unfinished download %s was deleted", row["name"])
        self._changed()
        return True

    def unpack_download(self, guid: str) -> bool:
        """Take the complete files out of a paused download, as a release marked "(incomplete)"."""
        row = self.downloads.get(guid)
        if not row or row["state"] != "paused" or guid in self._jobs:
            return False
        row["state"], row["note"] = "unpacking", ""
        self._spawn(self._unpack(guid))
        self._changed()
        return True

    async def _unpack(self, guid: str) -> None:
        row = self.downloads[guid]
        note = "unpacking failed"
        try:
            count = await asyncio.to_thread(self._salvage, guid, row["name"])
            note = (f"{count} complete file{'s' if count != 1 else ''} unpacked; they are checked now, and those you do not have "
                    "yet are added as an incomplete release. The piece is still here")
        except (ArchiveError, OSError) as exc:
            note = f"not unpacked: {exc}"
        finally:
            self._pause(guid, note)

    def _salvage(self, guid: str, name: str) -> int:
        """Blocking."""
        root = Path(self.cfg.browser_salvage_dir)
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o711)  # the extract user must reach the folder it unpacks into
        work = root / guid
        shutil.rmtree(work, ignore_errors=True)
        try:
            count = salvage(self._store.part(guid), name, work)
            ext = next(x for x in sorted(ARCHIVE_EXTS, key=len, reverse=True) if name.lower().endswith(x))
            ready = Path(self.cfg.browser_ready_dir)
            ready.mkdir(parents=True, exist_ok=True)
            title = f"{name[:len(name) - len(ext)]} (incomplete)"
            final, n = ready / title, 1
            while os.path.lexists(final):
                n += 1
                final = ready / f"{title} ({n})"
            os.rename(work, final)
            return count
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ---- pieces of earlier runs
    async def load_pieces(self) -> None:
        """Show the pieces that an earlier run of the add-on left."""
        def load() -> list[dict[str, Any]]:
            shutil.rmtree(self.cfg.browser_salvage_dir, ignore_errors=True)
            return self._store.load()

        async with self._store_lock:
            records = await asyncio.to_thread(load)
        for record in records:
            guid = record["id"]
            if guid in self.downloads:
                continue
            total = record.get("total") if isinstance(record.get("total"), int) else 0
            item = record.get("item")
            self._pieces[guid] = {"id": guid, "name": record["name"], "url": record["url"], "referer": str(record.get("referer") or ""),
                                  "page": str(record.get("page") or ""), "feed": str(record.get("feed") or ""), "total": total, "item": item if isinstance(item, list) and len(item) == 2 else None}
            size = self._store.size(guid)
            self.downloads[guid] = {"id": guid, "name": record["name"], "state": "paused", "received": size, "total": total,
                                    "speed": 0.0, "t": time.time(), "r": size, "note": "from before the restart", "tab": 0}
            self._note_page(self.downloads[guid], self._pieces[guid])

    async def housekeep(self) -> None:
        """Delete pieces that are too old, and the oldest ones when the disk is almost full. A complete piece whose hand-over
        failed or was interrupted is handed over again first: no link is needed for that."""
        for guid, row in list(self.downloads.items()):
            if row["state"] == "paused" and guid not in self._jobs and row["total"] and self._store.size(guid) == row["total"]:
                await self._complete(guid)
        idle = [g for g, row in self.downloads.items() if row["state"] == "paused" and g not in self._jobs]
        if not idle:
            return
        free = (await asyncio.to_thread(shutil.disk_usage, self._store.root)).free
        for guid, why in await asyncio.to_thread(self._store.outdated, idle, free):
            log.info("browser: deleting an unfinished download: %s", why)
            await self.delete_download(guid)

    async def run_housekeeping(self) -> None:
        while True:
            try:
                await self.housekeep()
            except Exception:  # noqa: BLE001  (must go on: it keeps the disk from filling up)
                log.exception("browser: cleaning up unfinished downloads failed")
            await asyncio.sleep(HOUSEKEEPING_SECONDS)

    async def close(self) -> None:
        """The add-on ends: stop everything, keep the pieces."""
        self._closing = True
        jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await self.stop()


def _write_all(handle: Any, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[handle.write(view):]
