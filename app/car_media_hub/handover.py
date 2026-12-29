"""Hand the data of this add-on over to another copy of it (a local add-on to the one installed from GitHub).

Home Assistant treats the two as different add-ons with separate ``/data`` folders. The old copy writes its database and
the unfinished downloads to a folder of the share that both can reach; the new one takes them at its start, before it
opens its database. Nothing is ever removed from the old copy. The options (they hold tokens) and the browser profile
(it holds logins) are not handed over.

The folder has a dot name: whatever is configured as the inbox, it never imports (and deletes) it. ``manifest.json`` is
written before the folder gets its final name, so a folder under that name is complete.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from .browser_partial import PartialStore
from .config import Config
from .diskspace import free_bytes, human_bytes

log = logging.getLogger(__name__)

HANDOVER_DIR = Path("/share/car_media_hub/.handover")
FORMAT = 1
DB_NAME = "car_media_hub.db"
RESERVE_BYTES = 512 * 1024**2  # stays free on the disk whatever is copied
# both copies must use the same folders, else the database names music that the new one does not see
FOLDERS = ("inbox_dir", "staging_dir", "library_dir", "region_storage_dir")
CONTENT_TABLES = ("releases", "tracks", "trips", "vehicle_samples", "vehicle_hourly", "ev_settings")
_PART_RE = re.compile(r"[0-9A-Za-z-]{8,64}\.(part|json)")


class HandoverError(Exception):
    """Shown to the person as it is."""


def _counts(path: Path) -> dict[str, int]:
    """Rows per table (0 for a missing table); raises ``sqlite3.Error`` for a damaged database."""
    with closing(sqlite3.connect(str(path))) as conn:
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("the database is damaged")
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] if t in have else 0 for t in CONTENT_TABLES}


def _copy(source: Path, target: Path, size: int) -> None:
    """Copy exactly ``size`` bytes of a plain file (a download may still be growing) and keep its time."""
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise HandoverError(f"{source.name} is not a plain file")
        out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(out, "wb") as dst:
            left = size
            while left:
                block = src.read(min(left, 1 << 20))
                if not block:
                    raise HandoverError(f"{source.name} is shorter than expected")
                dst.write(block)
                left -= len(block)
            dst.flush()
            os.fsync(dst.fileno())
    os.utime(target, (info.st_atime, info.st_mtime))


def _need(path: Path, size: int) -> None:
    free = free_bytes(path)
    if free - size < RESERVE_BYTES:
        raise HandoverError(f"not enough free space: {human_bytes(size)} needed, {human_bytes(free)} free")


class Handover:
    """All methods block: run them off the event loop."""

    def __init__(self, cfg: Config, root: Path = HANDOVER_DIR) -> None:
        self.cfg = cfg
        self.root = Path(root)
        self._own = cfg.data_dir / "handover-prepared"  # id of what this copy prepared: it must not take that itself
        self._taken = cfg.data_dir / "handover-taken"  # id of what this copy has taken
        self._accept = cfg.data_dir / "handover-accept"  # id a person agreed to take in place of this copy's data
        self._lock = threading.Lock()
        self.message = ""  # why waiting data was not taken at the start, or what was taken

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _read(path: Path) -> str:
        try:
            return path.read_text("utf-8").strip()
        except (OSError, ValueError):
            return ""

    def _folders(self) -> dict[str, str]:
        return {name: str(getattr(self.cfg, name)) for name in FOLDERS}

    def _manifest(self) -> dict[str, Any] | None:
        """The description of the prepared data, or None when there is none."""
        try:
            if not stat.S_ISDIR(os.lstat(self.root).st_mode):
                return None
            data = json.loads((self.root / "manifest.json").read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("id"), str) \
                or not isinstance(data.get("files"), dict) or not isinstance(data.get("folders"), dict):
            return None
        for name, size in data["files"].items():
            if (name != DB_NAME and not _PART_RE.fullmatch(name)) or not isinstance(size, int) or size < 0:
                return None
        return data if DB_NAME in data["files"] else None

    def status(self) -> dict[str, Any]:
        """For the page: ``state`` is none, prepared (by this copy) or waiting (from another copy)."""
        data = self._manifest()
        if data is None or data["id"] == self._read(self._taken):
            return {"state": "none", "message": self.message}
        counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
        return {
            "state": "prepared" if data["id"] == self._read(self._own) else "waiting",
            "message": self.message,
            "accepted": data["id"] == self._read(self._accept),
            "createdAt": data.get("createdAt"),
            "bytes": sum(data["files"].values()),
            "trips": counts.get("trips", 0),
            "releases": counts.get("releases", 0),
            "downloads": sum(1 for name in data["files"] if name.endswith(".part")),
        }

    # ------------------------------------------------------------------ the old copy
    def prepare(self) -> dict[str, Any]:
        """Write this copy's database and unfinished downloads to the share."""
        if not self._lock.acquire(blocking=False):
            raise HandoverError("the data is being prepared already")
        temp = self.root.with_name(self.root.name + "-new")
        try:
            current = self._manifest()
            if current is not None and current["id"] not in (self._read(self._own), self._read(self._taken)):
                raise HandoverError("data of another copy is waiting there; delete it first")
            ready = self.cfg.browser_ready_dir
            if ready.is_dir() and any(not n.startswith(".") for n in os.listdir(ready)):
                raise HandoverError("a finished download is still being added to the library; try again when it is done")
            source = self.cfg.data_dir / DB_NAME
            store = PartialStore(self.cfg.browser_partial_dir)
            pieces = [p.name[:-5] for p in sorted(store.root.glob("*.part"))] if store.root.is_dir() else []
            _need(self.root, source.stat().st_size + sum(store.size(g) for g in pieces))
            if os.path.lexists(temp):
                shutil.rmtree(temp)
            temp.mkdir(parents=True)
            os.chmod(temp, 0o700)
            with closing(sqlite3.connect(str(source))) as src, closing(sqlite3.connect(str(temp / DB_NAME))) as dst:
                src.backup(dst)  # a consistent copy although the add-on goes on writing
                dst.execute("PRAGMA journal_mode=DELETE")
            os.chmod(temp / DB_NAME, 0o600)
            files = {DB_NAME: (temp / DB_NAME).stat().st_size}
            for guid in pieces:
                record, size = store.part(guid).with_suffix(".json"), store.size(guid)
                try:
                    record_size = record.stat().st_size
                    if not size:
                        continue
                    _copy(record, temp / record.name, record_size)
                    _copy(store.part(guid), temp / f"{guid}.part", size)
                except FileNotFoundError:  # finished or deleted meanwhile
                    for name in (record.name, f"{guid}.part"):
                        (temp / name).unlink(missing_ok=True)
                    continue
                files[record.name], files[f"{guid}.part"] = record_size, size
            manifest = {"format": FORMAT, "id": uuid.uuid4().hex, "files": files, "folders": self._folders(),
                        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "counts": _counts(temp / DB_NAME)}
            (temp / "manifest.json").write_text(json.dumps(manifest), "utf-8")
            self._own.write_text(manifest["id"], "utf-8")  # first: this copy must never take its own data
            if os.path.lexists(self.root):
                shutil.rmtree(self.root)
            os.rename(temp, self.root)
            log.info("Data prepared for another copy of the add-on: %d files", len(files))
            return self.status()
        except (OSError, sqlite3.Error) as exc:
            log.exception("Preparing the data failed")
            raise HandoverError(f"preparing the data failed: {exc}") from exc
        finally:
            shutil.rmtree(temp, ignore_errors=True)
            self._lock.release()

    def discard(self) -> dict[str, Any]:
        """Delete the prepared data (never the data of an add-on)."""
        with self._lock:
            try:
                if os.path.lexists(self.root):
                    shutil.rmtree(self.root)
            except OSError as exc:
                raise HandoverError(f"deleting the prepared data failed: {exc}") from exc
            self.message = ""
            return self.status()

    # ------------------------------------------------------------------ the new copy
    def accept(self) -> dict[str, Any]:
        """A person agrees that the waiting data replaces this copy's own at the next start."""
        data = self._manifest()
        if data is None or data["id"] in (self._read(self._own), self._read(self._taken)):
            raise HandoverError("there is no data of another copy")
        self._accept.write_text(data["id"], "utf-8")
        self.message = ""
        return self.status()

    def take(self) -> bool:
        """At the start, before the database is opened: take waiting data. Never raises; False = nothing was taken."""
        try:
            data = self._manifest()
            if data is None or data["id"] == self._read(self._own):
                return False
            if data["id"] == self._read(self._taken):  # taken before, only the clean-up failed
                shutil.rmtree(self.root, ignore_errors=True)
                return False
            self._take(data)
        except HandoverError as exc:
            self.message = f"Not taken over: {exc}."
        except (OSError, sqlite3.Error) as exc:
            log.exception("Taking over the data failed")
            self.message = f"Not taken over: {exc}."
        else:
            return True
        log.warning("Data of another copy of the add-on is waiting. %s", self.message)
        return False

    def _take(self, data: dict[str, Any]) -> None:
        mine = self._folders()
        other = [f"{n} is {mine[n]}, there {data['folders'].get(n)}" for n in FOLDERS if data["folders"].get(n) != mine[n]]
        if other:
            raise HandoverError("set the same folders in the options as in the other copy, then restart (" + "; ".join(other) + ")")
        target = self.cfg.data_dir / DB_NAME
        if target.exists() and any(_counts(target).values()) and data["id"] != self._read(self._accept):
            raise HandoverError("this copy has data of its own already; use the button if it may be replaced")
        for name, size in data["files"].items():
            info = os.lstat(self.root / name)
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise HandoverError(f"{name} is incomplete; prepare the data again")
        _need(self.cfg.data_dir, sum(data["files"].values()))
        moving = self.cfg.data_dir / (DB_NAME + ".new")
        try:
            _copy(self.root / DB_NAME, moving, data["files"][DB_NAME])
            counts = _counts(moving)
            self._take_downloads(data["files"])
            if target.exists():
                with closing(sqlite3.connect(str(target))) as conn:  # its log belongs to it, not to the new file
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("PRAGMA journal_mode=DELETE")
                os.replace(target, self.cfg.data_dir / (DB_NAME + ".replaced"))
            for suffix in ("-wal", "-shm"):
                Path(str(target) + suffix).unlink(missing_ok=True)
            os.replace(moving, target)
        finally:
            moving.unlink(missing_ok=True)
        self._taken.write_text(data["id"], "utf-8")
        self._accept.unlink(missing_ok=True)
        shutil.rmtree(self.root, ignore_errors=True)  # it holds positions of trips: not for longer than needed
        downloads = sum(1 for n in data["files"] if n.endswith(".part"))
        self.message = f"Taken over: {counts['trips']} trips, {counts['releases']} releases, {downloads} unfinished downloads."
        log.info("Data of another copy of the add-on. %s", self.message)

    def _take_downloads(self, files: dict[str, int]) -> None:
        root = self.cfg.browser_partial_dir
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        for name in sorted(files):  # .json before .part
            if name == DB_NAME or (root / name).exists():
                continue
            if name.endswith(".part") and name[:-5] + ".json" not in files:
                continue
            temp = root / (name + ".new")
            try:
                _copy(self.root / name, temp, files[name])
                os.replace(temp, root / name)
            finally:
                temp.unlink(missing_ok=True)
