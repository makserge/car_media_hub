"""Looks for newer versions of imported map files; downloading them is left to the person.

Every file that was imported from an address has ``.sources/<region>.<kind>.json`` (written by regions_import). Every
``days`` days the address is asked for the file's ETag, Last-Modified and length; when they differ the record gets
``"update": true`` and the Maps and data page offers "Download update". Files that were uploaded or copied into the folder
have no address and cannot be checked.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp

from . import regions_import, regions_store
from .regions import FILE_NAMES, KINDS, RegionError, RegionManager, read_small_json, valid_region_id, write_json_atomic

log = logging.getLogger(__name__)

STARTUP_DELAY = 180.0
WAKE_EVERY = 15 * 60.0  # nothing is asked unless a file is due
RETRY_AFTER = (15 * 60.0, 6 * 3600.0)  # after a failed check: the first, then every further one


class MapUpdateChecker:
    def __init__(self, manager: RegionManager, days: int = 7, *, on_update: Callable[[str], Any] | None = None,
                 clock: Callable[[], float] = time.time, startup_delay: float = STARTUP_DELAY) -> None:
        self.manager = manager
        self.days = days
        self.on_update = on_update
        self._clock = clock
        self._startup_delay = startup_delay
        self._lock = asyncio.Lock()
        self.failed = 0  # addresses that could not be asked in the last check
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.days > 0 and self._task is None:
            self._task = asyncio.create_task(self._loop(), name="map-update-check")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        await asyncio.sleep(self._startup_delay)
        while True:
            try:
                await self.check(only_due=True)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never end the schedule
                log.exception("map update check failed")
            await asyncio.sleep(WAKE_EVERY)

    # ---- records
    def _records(self) -> list[tuple[str, str, Path, dict[str, Any]]]:
        """(region, kind, record file, record) of every file that still is what was imported (blocking)."""
        out = []
        try:
            folders = sorted(p for p in Path(self.manager.root).iterdir() if valid_region_id(p.name) and p.is_dir())
        except OSError:
            return out
        for folder in folders:
            for kind in KINDS:
                path = regions_import.source_path(folder, kind)
                record = _read(path)
                if not isinstance(record, dict) or not isinstance(record.get("address"), str):
                    continue
                try:  # a plain file of another size was copied over the imported one: the record is not about it
                    if (folder / FILE_NAMES[kind]).stat().st_size != record.get("size"):
                        continue
                except OSError:  # stored compressed: files.json says how large the plain content is
                    entry = regions_store.read_descriptor(folder).entries.get(FILE_NAMES[kind])
                    if (entry is None or entry.bytes != record.get("size")
                            or regions_store.stat_parts(folder, entry) is None):  # deleted by hand
                        continue
                out.append((folder.name, kind, path, record))
        return out

    async def state(self) -> dict[str, dict[str, dict[str, Any]]]:
        """``{region: {kind: {"update", "checkedAt", "error"}}}`` for the page."""
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for region, kind, _path, record in await asyncio.to_thread(self._records):
            out.setdefault(region, {})[kind] = {
                "update": bool(record.get("update")), "checkedAt": record.get("checkedAt"), "error": record.get("error") or ""}
        return out

    def address(self, region_id: str, kind: str) -> str:
        """The address a file was imported from (blocking); RegionError when there is none."""
        if not valid_region_id(region_id) or kind not in FILE_NAMES:
            raise RegionError("unknown file", 404)
        record = _read(regions_import.source_path(Path(self.manager.root) / region_id, kind))
        if not isinstance(record, dict) or not isinstance(record.get("address"), str):
            raise RegionError("this file was not imported from an address: import or upload a new one", 404)
        return record["address"]

    async def check(self, *, only_due: bool = False) -> int:
        """Ask the addresses; returns how many files have a newer version."""
        async with self._lock:
            available, new = 0, []
            policy = self.manager.import_policy()
            self.failed = 0
            for region, kind, path, record in await asyncio.to_thread(self._records):
                checked = record.get("checkedAt")
                wait = self.days * 86400
                if record.get("error"):
                    wait = min(wait, RETRY_AFTER[0] if record.get("fails", 1) <= 1 else RETRY_AFTER[1])
                if only_due and isinstance(checked, (int, float)) and checked <= self._clock() < checked + wait:
                    available += bool(record.get("update"))
                    continue
                try:
                    now = await regions_import.probe_source(policy, record["address"])
                except (RegionError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    record["error"] = str(exc) or type(exc).__name__
                    record["fails"] = record.get("fails", 0) + 1
                    self.failed += 1
                    log.warning("Regions: cannot check %s/%s for an update: %s", region, FILE_NAMES[kind], record["error"])
                else:
                    record["error"] = ""
                    record["fails"] = 0
                    newer = _differs(record, now)
                    if newer and not record.get("update"):
                        new.append(f"{region} ({kind})")
                    record["update"] = newer
                record["checkedAt"] = self._clock()
                available += bool(record.get("update"))
                # an import may have replaced the record meanwhile: then this answer is about the old file
                current = await asyncio.to_thread(_read, path)
                if isinstance(current, dict) and current.get("etag") == record.get("etag") and current.get("size") == record.get("size"):
                    await asyncio.to_thread(write_json_atomic, path, record)
        if new and self.on_update is not None:
            try:
                await self.on_update(f"Newer map files are available: {', '.join(new)}. Open Maps and data to download them.")
            except Exception:  # noqa: BLE001
                log.warning("could not announce the map updates", exc_info=True)
        return available


def _read(path: Path) -> Any:
    """The record, or None when there is none (or it cannot be read)."""
    try:
        return read_small_json(path)
    except (OSError, ValueError):
        return None


def _differs(old: dict[str, Any], now: dict[str, Any]) -> bool:
    for key in ("etag", "lastModified"):
        if old.get(key) and now.get(key):
            return old[key] != now[key]
    return now.get("size") is not None and old.get("size") is not None and now["size"] != old["size"]
