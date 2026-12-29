"""Organic Maps ``.mwm`` map files for the car app: a shared store, the region assignment, import and upload.

Layout below ``region_storage_dir`` (both hidden or ignored by older add-on versions)::

    .om/<version>/countries.json   the file list of that data version (sizes; "v" = version, yymmdd)
    .om/<version>/<Country>.mwm    shared by all regions (World and WorldCoasts too)
    .om/<version>/index.json       size, SHA-256 and mtime of the files that are complete and verified
    .om/requested.json  newest.json  queue.json
    <regionId>/om.json             {"countries": [...]}  which files belong to the region

A file is imported from the Organic Maps CDN (fixed address, :mod:`car_media_hub.netguard` rules) or uploaded; either way
its name and size must be those of ``countries.json``. Nothing is downloaded without a click. The ``h`` hash of
``countries.json`` is NOT checked (BLAKE3 is not available to the add-on); the SHA-256 served to the car app is computed
from the bytes received.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable
from urllib.parse import quote

import aiohttp

from . import regions_import
from .diskspace import NoSpaceError, ensure_free, is_no_space_error
from .regions import (
    HASH_CHUNK, OpenFile, RegionError, TransferInterrupted, read_small_json, valid_region_id, write_json_atomic,
)

if TYPE_CHECKING:
    from .regions import RegionManager

log = logging.getLogger(__name__)

OM_DIR = ".om"
ASSIGN_FILE = "om.json"
COUNTRIES = "countries.json"
INDEX = "index.json"
PINNED_VERSION = 261202  # the data version of the car app's engine (the default of the page)
CDN_BASE = "https://cdn.organicmaps.app/maps"
RELEASE_URL = "https://api.github.com/repos/organicmaps/organicmaps/releases/latest"
TAG_COUNTRIES_URL = "https://raw.githubusercontent.com/organicmaps/organicmaps/{tag}/data/countries.json"
FILES_URL = "/api/regions/om"
WORLD = ("World", "WorldCoasts")
MAX_COUNTRIES_BYTES = 8 * 1024 * 1024
MAX_PER_REGION = 100
REQUEST_KEEP_SECONDS = 90 * 24 * 3600
MAX_REQUESTED = 20
STARTUP_DELAY = 240.0
WAKE_EVERY = 3600.0
VERSION_RE = re.compile(r"[1-9][0-9]{5}")
TAG_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,79}")


def parse_version(value: object) -> int | None:
    """A data version (six digits, yymmdd) from a number or text, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value)
    return int(text) if VERSION_RE.fullmatch(text) else None


def valid_country(value: object) -> bool:
    """A country id that can safely be a file name (the real whitelist is ``countries.json``)."""
    return (isinstance(value, str) and 0 < len(value) <= 120 and not value.startswith(".") and value.isprintable()
            and "/" not in value and "\\" not in value)


def file_url(version: int, country: str) -> str:
    return f"{FILES_URL}/{version}/{quote(country + '.mwm', safe='')}"


def parse_countries(raw: bytes, version: int) -> dict[str, dict[str, Any]]:
    """``{id: {"size", "affiliations"}}`` of the leaves of a ``countries.json``; :class:`RegionError` if it is not one."""
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
        if parse_version(doc.get("v")) != version:
            raise RegionError(f"countries.json is not of version {version}", 415)
        out: dict[str, dict[str, Any]] = {}
        todo = list(doc["g"])
        while todo:
            node = todo.pop()
            if "g" in node:
                todo.extend(node["g"])
                continue
            country, size = node.get("id"), node.get("s")
            if valid_country(country) and isinstance(size, int) and not isinstance(size, bool) and size > 0:
                affiliations = node.get("affiliations")
                out[country] = {"size": size, "affiliations": [a for a in affiliations if isinstance(a, str)]
                                if isinstance(affiliations, list) else []}
    except RegionError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise RegionError("this is not a countries.json of Organic Maps", 415) from None
    if not all(name in out for name in WORLD):
        raise RegionError("countries.json has no World files", 415)
    return out


def read_assignment(directory: Path) -> list[str]:
    """The country ids of ``<region>/om.json`` (blocking); [] when there is none or it is unusable."""
    try:
        data = read_small_json(directory / ASSIGN_FILE)
    except (OSError, ValueError):
        return []
    ids = data.get("countries") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return []
    return [c for c in dict.fromkeys(x for x in ids if valid_country(x)) if c not in WORLD][:MAX_PER_REGION]


def _regular_size(path: Path) -> int | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _unlink(*paths: Path) -> None:
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


def _strong_etag(path: Path) -> str:
    try:
        etag = read_small_json(path).get("etag", "")
    except (OSError, ValueError, AttributeError):
        return ""
    return etag if isinstance(etag, str) and not etag.startswith("W/") else ""


class OmStore:
    """The ``.om`` folder. Public coroutines run on the event loop; downloads run one at a time."""

    def __init__(self, manager: "RegionManager") -> None:
        self.manager = manager
        self.root = manager.root / OM_DIR
        self.cdn_base = CDN_BASE
        self.release_url = RELEASE_URL
        self.tag_url = TAG_COUNTRIES_URL
        self.on_update: Callable[[str], Any] | None = None
        self.jobs: dict[tuple[int, str], dict[str, Any]] = {}
        self._worker: asyncio.Task[None] | None = None
        self._current: tuple[tuple[int, str], asyncio.Task[None]] | None = None
        self._checks: asyncio.Task[None] | None = None
        self._lock = threading.Lock()  # index.json and requested.json
        self._countries_lock = asyncio.Lock()
        self._countries_cache: dict[int, tuple[int, dict[str, dict[str, Any]]]] = {}
        self._stopping = False

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Queue again what a restart interrupted."""
        self._stopping = False
        await asyncio.to_thread(self._remove_leftovers)
        try:
            saved = await asyncio.to_thread(read_small_json, self.root / "queue.json")
        except (OSError, ValueError):
            return
        for item in saved if isinstance(saved, list) else []:
            if isinstance(item, list) and len(item) == 2 and parse_version(item[0]) and valid_country(item[1]):
                self._add_job(parse_version(item[0]), item[1])
        self._kick()

    def _remove_leftovers(self) -> None:
        """Uploads a restart cut off (a partial download stays: it resumes)."""
        _unlink(*self.root.glob("*/.upload-*.part"), *self.root.glob("*/.countries-*.part"))

    async def start_checks(self, days: int) -> None:
        """Look for a newer data version every ``days`` days (0: only on the button)."""
        if days > 0 and self._checks is None:
            self._checks = asyncio.create_task(self._check_loop(days), name="om-version-check")

    async def stop(self) -> None:
        self._stopping = True  # the queue file keeps what is waiting
        tasks = [t for t in (self._checks, self._worker, self._current[1] if self._current else None) if t is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._checks = self._worker = None

    # ------------------------------------------------------------------ reading the store (blocking)
    def _dir(self, version: int) -> Path:
        return self.root / str(version)

    def versions(self) -> list[int]:
        try:
            entries = list(os.scandir(self.root))
        except OSError:
            return []
        return sorted(int(e.name) for e in entries if VERSION_RE.fullmatch(e.name) and e.is_dir(follow_symlinks=False))

    def countries(self, version: int) -> dict[str, dict[str, Any]]:
        """The stored ``countries.json`` of a version, or {}."""
        path = self._dir(version) / COUNTRIES
        try:
            mtime = os.lstat(path).st_mtime_ns
            cached = self._countries_cache.get(version)
            if cached is None or cached[0] != mtime:
                with open(path, "rb") as handle:
                    cached = (mtime, parse_countries(handle.read(MAX_COUNTRIES_BYTES), version))
                self._countries_cache[version] = cached
            return cached[1]
        except (OSError, ValueError):
            return {}

    def _index(self, version: int) -> dict[str, Any]:
        try:
            files = read_small_json(self._dir(version) / INDEX).get("files")
        except (OSError, ValueError, AttributeError):
            return {}
        return files if isinstance(files, dict) else {}

    def _set_index(self, version: int, country: str, sha: str | None) -> None:
        with self._lock:
            files = self._index(version)
            if sha is None:
                files.pop(country + ".mwm", None)
            else:
                st = os.lstat(self._dir(version) / (country + ".mwm"))
                files[country + ".mwm"] = {"bytes": st.st_size, "mtimeNs": st.st_mtime_ns, "sha256": sha}
            write_json_atomic(self._dir(version) / INDEX, {"files": files})

    def ready(self, version: int) -> dict[str, dict[str, Any]]:
        """``{id: {"bytes", "sha256", "mtimeNs"}}`` of the files that are complete, verified and unchanged since."""
        known = self.countries(version)
        out = {}
        for name, rec in self._index(version).items():
            country = name.removesuffix(".mwm")
            if country not in known or not isinstance(rec, dict):
                continue
            try:
                st = os.lstat(self._dir(version) / name)
            except OSError:
                continue
            if (stat.S_ISREG(st.st_mode) and st.st_size == rec.get("bytes") == known[country]["size"]
                    and st.st_mtime_ns == rec.get("mtimeNs") and isinstance(rec.get("sha256"), str)):
                out[country] = rec
        return out

    def _serving(self, requested: int, ids: Iterable[str], ready: dict[int, dict[str, Any]]) -> int | None:
        """The requested version, else the newest older one, that has all of ``ids`` (never a newer one)."""
        for version in sorted(ready, reverse=True):
            if version <= requested and all(c in ready[version] for c in ids):
                return version
        return None

    def assignments(self) -> dict[str, list[str]]:
        try:
            entries = list(os.scandir(self.manager.root))
        except OSError:
            return {}
        out = {e.name: read_assignment(Path(e.path)) for e in entries
               if valid_region_id(e.name) and e.is_dir(follow_symlinks=False)}
        return {k: v for k, v in sorted(out.items()) if v}

    def requested(self) -> dict[int, float]:
        """Versions car apps asked for in the last 90 days -> time of the last request."""
        try:
            data = read_small_json(self.root / "requested.json")
        except (OSError, ValueError):
            return {}
        now = self.manager._clock()
        return {parse_version(k): float(v) for k, v in (data.items() if isinstance(data, dict) else ())
                if parse_version(k) and isinstance(v, (int, float)) and now - v < REQUEST_KEEP_SECONDS}

    def _note_request(self, version: int) -> None:
        with self._lock:
            seen = self.requested()
            now = self.manager._clock()
            if now - seen.get(version, 0.0) < 3600:
                return
            seen[version] = now
            keep = sorted(seen.items(), key=lambda kv: -kv[1])[:MAX_REQUESTED]
            self.root.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self.root / "requested.json", {str(k): v for k, v in keep})

    def _newest(self) -> dict[str, Any]:
        try:
            data = read_small_json(self.root / "newest.json")
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------ catalogue
    def _augment(self, body: bytes, requested: int) -> bytes:
        try:
            self._note_request(requested)
        except OSError:
            log.warning("Organic Maps: cannot note the requested version", exc_info=True)
        ready = {v: self.ready(v) for v in self.versions()}
        world = self._serving(requested, WORLD, ready)
        if world is None:
            return body

        def block(version: int, ids: Iterable[str]) -> dict[str, Any]:
            return {"version": version, "files": [
                {"id": c, "url": file_url(version, c), "bytes": ready[version][c]["bytes"],
                 "sha256": ready[version][c]["sha256"]} for c in ids]}

        doc = json.loads(body)
        doc["omWorld"] = block(world, WORLD)
        for entry in doc["regions"]:
            if entry["state"] != "ready":
                continue
            ids = read_assignment(self.manager.root / entry["id"])
            version = self._serving(requested, ids, ready) if ids else None
            if version is not None:
                entry["om"] = block(version, ids)
        return json.dumps(doc, separators=(",", ":"), ensure_ascii=True).encode("ascii")

    async def augment_catalogue(self, body: bytes, requested: int) -> bytes:
        """The catalogue for a car app that sent ``?om=<engine version>``: adds ``omWorld`` and per region ``om``."""
        return await asyncio.to_thread(self._augment, body, requested)

    # ------------------------------------------------------------------ serving
    def _open(self, version: int, name: str) -> OpenFile:
        country = name.removesuffix(".mwm")
        if not name.endswith(".mwm") or country not in self.countries(version):
            raise FileNotFoundError(name)
        rec = self.ready(version).get(country)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        if rec is None:
            raise FileNotFoundError(name)
        fd = os.open(self._dir(version) / name, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size != rec["bytes"] or st.st_mtime_ns != rec["mtimeNs"]:
            os.close(fd)
            raise FileNotFoundError(name)
        handle = os.fdopen(fd, "rb", buffering=0)
        return OpenFile(handle, [handle], st.st_size, f'"{rec["sha256"]}"', st.st_mtime, st.st_mtime_ns)

    async def open_file(self, version: int, name: str) -> OpenFile:
        return await asyncio.to_thread(self._open, version, name)

    # ------------------------------------------------------------------ fetching
    async def _get(self, url: str, headers: dict[str, str], total: float | None = None) -> tuple[Any, Any]:
        """A checked GET (https, public host, every redirect checked again): (session, response)."""
        policy = self.manager.import_policy()
        url = regions_import.check_url_syntax(url, policy)

        def make_session(ip: str) -> aiohttp.ClientSession:
            kwargs = {"resolver": regions_import._PinnedResolver(ip)} if ip else {}
            timeout = aiohttp.ClientTimeout(total=total, sock_connect=policy.connect_timeout, sock_read=policy.read_timeout)
            return aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1, force_close=True, **kwargs),
                                         timeout=timeout, auto_decompress=False,
                                         headers={"User-Agent": regions_import.USER_AGENT})

        session, response, _final = await regions_import._hop(
            make_session, policy, url, {"Accept-Encoding": "identity", **headers})
        return session, response

    async def _get_bytes(self, url: str, limit: int) -> bytes:
        session, response = await self._get(url, {}, total=120)
        try:
            if response.status != 200:
                raise RegionError(f"the server answered {response.status} for {regions_import.display_url(url)}", 502)
            raw = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                raw += chunk
                if len(raw) > limit:
                    raise RegionError("the answer is too large", 502)
            return bytes(raw)
        finally:
            response.close()
            await session.close()

    def _write_countries(self, version: int, raw: bytes) -> None:
        directory = self._dir(version)
        directory.mkdir(parents=True, exist_ok=True)
        tmp = directory / f".countries-{secrets.token_hex(4)}.part"
        try:
            tmp.write_bytes(raw)
            os.replace(tmp, directory / COUNTRIES)
        finally:
            _unlink(tmp)

    async def ensure_countries(self, version: int) -> dict[str, dict[str, Any]]:
        """The file list of a version, fetched from the CDN when it is not stored yet."""
        async with self._countries_lock:
            known = await asyncio.to_thread(self.countries, version)
            if known:
                return known
            try:
                raw = await self._get_bytes(f"{self.cdn_base}/{version}/{COUNTRIES}", MAX_COUNTRIES_BYTES)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise RegionError(f"cannot fetch the file list of version {version}: {type(exc).__name__}", 502) from None
            parse_countries(raw, version)
            await asyncio.to_thread(self._write_countries, version, raw)
            return await asyncio.to_thread(self.countries, version)

    # ------------------------------------------------------------------ downloads
    def _add_job(self, version: int, country: str) -> bool:
        job = self.jobs.get((version, country))
        if job is not None and job["state"] in ("queued", "running"):
            return False
        self.jobs.pop((version, country), None)  # a failed one goes to the end
        self.jobs[(version, country)] = {"state": "queued", "downloaded": 0, "total": 0, "error": ""}
        return True

    def _save_queue(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with self._lock:
            write_json_atomic(self.root / "queue.json",
                              [list(k) for k, j in list(self.jobs.items()) if j["state"] in ("queued", "running")])

    def _kick(self) -> None:
        if not self._stopping and (self._worker is None or self._worker.done()):
            self._worker = asyncio.create_task(self._work(), name="om-download")

    async def download(self, version: int, region_id: str | None = None) -> list[str]:
        """Queue World, WorldCoasts and the files of one region (None: of every region); returns the queued ids."""
        known = await self.ensure_countries(version)
        assigned = await asyncio.to_thread(self.assignments)
        if region_id is not None:
            if region_id not in assigned:
                raise RegionError("no Organic Maps files are chosen for this region", 409)
            assigned = {region_id: assigned[region_id]}
        ids = list(dict.fromkeys([*WORLD, *(c for v in assigned.values() for c in v)]))
        missing = [c for c in ids if c not in known]
        have = await asyncio.to_thread(self.ready, version)
        queued = [c for c in ids if c in known and c not in have and self._add_job(version, c)]
        await asyncio.to_thread(self._save_queue)
        self._kick()
        if missing:
            raise RegionError(f"not part of version {version}: {', '.join(missing)} (the others are queued)", 409)
        return queued

    async def cancel(self) -> int:
        """Drop the waiting and running downloads (the partial files stay and resume later)."""
        keys = [k for k, j in self.jobs.items() if j["state"] in ("queued", "running")]
        for key in keys:
            self.jobs.pop(key, None)
        current = self._current
        if current is not None and current[0] in keys:
            current[1].cancel()
            await asyncio.gather(current[1], return_exceptions=True)
        await asyncio.to_thread(self._save_queue)
        return len(keys)

    async def _work(self) -> None:
        while True:
            key = next((k for k, j in self.jobs.items() if j["state"] == "queued"), None)
            if key is None:
                return
            job = self.jobs[key]
            job["state"] = "running"
            task = asyncio.create_task(self._run_job(key, job))
            self._current = (key, task)
            try:
                await asyncio.wait([task])
            finally:
                self._current = None
            if self.jobs.get(key) is job and job["state"] == "done":
                del self.jobs[key]
            try:
                await asyncio.to_thread(self._save_queue)
            except OSError:
                log.warning("Organic Maps: cannot store the download queue", exc_info=True)

    async def _run_job(self, key: tuple[int, str], job: dict[str, Any]) -> None:
        version, country = key
        delays = list(self.manager.import_retry_delays)
        try:
            known = await self.ensure_countries(version)
            if country not in known:
                raise RegionError(f"not part of version {version}", 404)
            while True:
                try:
                    await self._fetch(version, country, known[country]["size"], job)
                    break
                except (TransferInterrupted, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    if not delays:
                        raise
                    job["error"] = str(exc) or type(exc).__name__
                    await asyncio.sleep(delays.pop(0))
            job["state"], job["error"] = "done", ""
            log.info("Organic Maps: stored %s of version %s", country, version)
        except Exception as exc:  # noqa: BLE001 - shown on the page; one file must not stop the queue
            job["state"] = "failed"
            job["error"] = "the disk is full" if isinstance(exc, OSError) and is_no_space_error(exc) else str(exc) or type(exc).__name__
            log.warning("Organic Maps: download of %s (%s) failed: %s", country, version, job["error"])

    async def _fetch(self, version: int, country: str, size: int, job: dict[str, Any]) -> None:
        directory = self._dir(version)
        final = directory / f"{country}.mwm"
        part, meta = directory / f".{country}.mwm.part", directory / f".{country}.mwm.part.json"
        job["total"] = size
        if await asyncio.to_thread(_regular_size, final) == size:  # copied by hand, or the index was lost
            await asyncio.to_thread(self._set_index, version, country, await asyncio.to_thread(_sha256, final))
            return
        have = await asyncio.to_thread(_regular_size, part) or 0
        etag = await asyncio.to_thread(_strong_etag, meta)
        if not (0 < have < size and etag):
            have = 0
            await asyncio.to_thread(_unlink, part, meta)
        await asyncio.to_thread(ensure_free, directory, size - have, self.manager.min_free)
        headers = {"Range": f"bytes={have}-", "If-Range": etag} if have else {}
        session, response = await self._get(f"{self.cdn_base}/{version}/{quote(country + '.mwm', safe='')}", headers)
        try:
            status = response.status
            if status in (408, 429) or status >= 500:
                raise TransferInterrupted(f"the server answered {status}")
            if status == 206 and have:
                if not response.headers.get("Content-Range", "").startswith(f"bytes {have}-"):
                    await asyncio.to_thread(_unlink, part, meta)
                    raise TransferInterrupted("the server answered with a different range")
            elif status == 200:
                have = 0
            else:
                raise RegionError(f"the server answered {status}", 502)
            if response.content_length is not None and response.content_length != size - have:
                await asyncio.to_thread(_unlink, part, meta)
                raise RegionError("the size on the server is not the size in countries.json", 502)
            await asyncio.to_thread(write_json_atomic, meta, {"etag": response.headers.get("ETag", "")})
            digest = hashlib.sha256()
            if have:
                await asyncio.to_thread(regions_import._hash_prefix, part, digest)
            handle = await asyncio.to_thread(regions_import._open_part, part, have == 0)
            try:
                async for chunk in response.content.iter_chunked(HASH_CHUNK):
                    have += len(chunk)
                    if have > size:
                        await asyncio.to_thread(_unlink, part, meta)
                        raise RegionError("the server sent more than countries.json says", 502)
                    digest.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
                    job["downloaded"] = have
                await asyncio.to_thread(handle.flush)
                await asyncio.to_thread(os.fsync, handle.fileno())
            finally:
                await asyncio.to_thread(handle.close)
        finally:
            response.close()
            await session.close()
        if have != size:
            raise TransferInterrupted("the download ended early")
        await asyncio.to_thread(os.replace, part, final)
        await asyncio.to_thread(_unlink, meta)
        await asyncio.to_thread(self._set_index, version, country, digest.hexdigest())

    # ------------------------------------------------------------------ upload
    async def save_upload(self, version: int, name: str, chunks: Any, declared: int | None) -> int:
        """A ``.mwm`` (name and size as in countries.json) or the ``countries.json`` of the version, for offline hosts."""
        if name == COUNTRIES:
            raw = bytearray()
            async for chunk in chunks:
                raw += chunk
                if len(raw) > MAX_COUNTRIES_BYTES:
                    raise RegionError("the file is too large", 413)
            parse_countries(bytes(raw), version)
            await asyncio.to_thread(self._write_countries, version, bytes(raw))
            return len(raw)
        country = name.removesuffix(".mwm")
        known = await self.ensure_countries(version)
        if not name.endswith(".mwm") or country not in known:
            raise RegionError(f"{name} is not a map file of version {version}", 404)
        size = known[country]["size"]
        if declared is not None and declared != size:
            raise RegionError(f"{name} of version {version} has {size} bytes, this file has {declared}", 415)
        if self.jobs.get((version, country), {}).get("state") in ("queued", "running"):
            raise RegionError("this file is being downloaded: cancel first", 409)
        directory = self._dir(version)
        try:
            await asyncio.to_thread(ensure_free, directory, size, self.manager.min_free)
        except NoSpaceError as exc:
            raise RegionError(str(exc), 507) from None
        tmp = directory / f".upload-{secrets.token_hex(4)}.part"
        digest = hashlib.sha256()
        done = 0
        try:
            handle = await asyncio.to_thread(regions_import._open_part, tmp, True)
            try:
                async for chunk in chunks:
                    done += len(chunk)
                    if done > size:
                        break
                    digest.update(chunk)
                    await asyncio.to_thread(handle.write, chunk)
                await asyncio.to_thread(handle.flush)
                await asyncio.to_thread(os.fsync, handle.fileno())
            finally:
                await asyncio.to_thread(handle.close)
            if done != size:
                raise RegionError(f"{name} of version {version} must have {size} bytes", 415)
            await asyncio.to_thread(os.replace, tmp, directory / name)
            await asyncio.to_thread(self._set_index, version, country, digest.hexdigest())
        finally:
            await asyncio.to_thread(_unlink, tmp)
        self.jobs.pop((version, country), None)
        return done

    # ------------------------------------------------------------------ assignment, deletion, retention
    async def assign(self, region_id: str, countries: Any, version: int | None = None) -> list[str]:
        """Write ``<region>/om.json`` ([] removes it). New ids must be in ``countries.json`` of ``version``."""
        directory = self.manager.root / region_id
        if not valid_region_id(region_id) or not await asyncio.to_thread(directory.is_dir):
            raise RegionError("unknown region", 404)
        if not isinstance(countries, list) or len(countries) > MAX_PER_REGION or not all(valid_country(c) for c in countries):
            raise RegionError(f"countries must be a list of at most {MAX_PER_REGION} names")
        ids = [c for c in dict.fromkeys(countries) if c not in WORLD]
        new = set(ids) - set(await asyncio.to_thread(read_assignment, directory))
        if new:
            known = await self.ensure_countries(version or PINNED_VERSION)
            unknown = sorted(new - set(known))
            if unknown:
                raise RegionError(f"unknown map file: {', '.join(unknown)}")
        if ids:
            await asyncio.to_thread(write_json_atomic, directory / ASSIGN_FILE, {"countries": ids})
        else:
            await asyncio.to_thread(_unlink, directory / ASSIGN_FILE)
        self.manager.invalidate()  # a region with these files is listed even without map.pmtiles
        return ids

    async def delete_version(self, version: int) -> None:
        if any(v == version and j["state"] in ("queued", "running") for (v, _), j in self.jobs.items()):
            raise RegionError("downloads of this version are running: cancel them first", 409)
        if version not in await asyncio.to_thread(self.versions):
            raise RegionError("this version is not stored", 404)
        await asyncio.to_thread(shutil.rmtree, self._dir(version))
        self._countries_cache.pop(version, None)
        for key in [k for k in self.jobs if k[0] == version]:
            self.jobs.pop(key)

    def _retain(self, devices: list[dict[str, Any]], busy: set[int]) -> list[int]:
        stored = self.versions()
        if len(stored) < 2:
            return []
        ready = {v: self.ready(v) for v in stored}
        used: set[int] = set()
        wanted = [list(WORLD), *self.assignments().values()]
        for requested in self.requested():
            used.update(v for v in (self._serving(requested, ids, ready) for ids in wanted) if v)
        for device in devices:
            used.update(r["om"]["version"] for r in device["regions"].values() if r.get("om"))
        if not used:
            return []
        floor = min(used)
        removed = [v for v in stored[:-1] if v < floor and v not in busy]  # the newest one always stays
        for version in removed:
            shutil.rmtree(self._dir(version))
            log.info("Organic Maps: removed version %s (no car uses it any more)", version)
        return removed

    async def retain(self) -> list[int]:
        """After a device report: delete the versions older than every version a car is served or has installed."""
        devices = await self.manager.devices.load()
        busy = {v for (v, _), j in self.jobs.items() if j["state"] in ("queued", "running")}
        return await asyncio.to_thread(self._retain, devices, busy)

    # ------------------------------------------------------------------ newer version
    async def check_newest(self) -> int | None:
        """The data version of the latest Organic Maps release (informational; nothing is downloaded)."""
        record = await asyncio.to_thread(self._newest)
        record["checkedAt"] = self.manager._clock()
        try:
            release = json.loads(await self._get_bytes(self.release_url, 2 * 1024 * 1024))
            tag = release.get("tag_name") if isinstance(release, dict) else None
            if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
                raise RegionError("the latest release has no usable tag")
            doc = json.loads(await self._get_bytes(self.tag_url.format(tag=tag), MAX_COUNTRIES_BYTES))
            version = parse_version(doc.get("v") if isinstance(doc, dict) else None)
            if version is None:
                raise RegionError("the release has no data version")
        except (RegionError, ValueError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            record["error"] = str(exc) or type(exc).__name__
            version = None
        else:
            record.update(version=version, error="")
            stored = await asyncio.to_thread(self.versions)
            if stored and version > max(stored) and record.get("notified") != version and self.on_update is not None:
                try:
                    await self.on_update(f"Organic Maps data {version} is available (stored: {max(stored)}). "
                                         "The car app decides which version it can use; see Maps and data.")
                    record["notified"] = version
                except Exception:  # noqa: BLE001
                    log.warning("could not announce the new Organic Maps version", exc_info=True)
        await asyncio.to_thread(self.root.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(write_json_atomic, self.root / "newest.json", record)
        return version

    def used(self) -> bool:
        """True when Organic Maps is in use here (else no version is looked for)."""
        return bool(self.versions() or self.assignments())

    async def _check_loop(self, days: int) -> None:
        await asyncio.sleep(STARTUP_DELAY)
        while True:
            try:
                last = (await asyncio.to_thread(self._newest)).get("checkedAt", 0)
                if await asyncio.to_thread(self.used) and self.manager._clock() - last >= days * 86400:
                    await self.check_newest()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("Organic Maps version check failed", exc_info=True)
            await asyncio.sleep(WAKE_EVERY)

    # ------------------------------------------------------------------ page
    def _overview(self) -> dict[str, Any]:
        versions = []
        for version in self.versions():
            known = self.countries(version)
            ready = self.ready(version)
            versions.append({"version": version, "hasList": bool(known), "bytes": sum(r["bytes"] for r in ready.values()),
                             "files": [{"id": c, "bytes": r["bytes"]} for c, r in sorted(ready.items())]})
        requested = sorted(self.requested(), reverse=True)
        newest = self._newest()
        return {
            "versions": versions, "requested": requested, "assignments": self.assignments(),
            "defaultVersion": requested[0] if requested else PINNED_VERSION,
            "newest": newest.get("version"), "newestError": newest.get("error") or "",
        }

    async def overview(self) -> dict[str, Any]:
        data = await asyncio.to_thread(self._overview)
        data["jobs"] = [{"version": v, "id": c, **j} for (v, c), j in self.jobs.items()]
        return data
