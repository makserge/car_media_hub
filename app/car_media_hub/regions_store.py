"""Stored form of the region files: the unified folder layout (``files.json`` layout 1), gzip-only storage, parts.

Every region folder holds, next to ``manifest.json``, a portable descriptor ``files.json`` and the *stored objects* of the
files it describes::

    <regionId>/manifest.json  files.json  map.pmtiles  routing.tar.gz  places.sqlite.gz   (or ...gz.001 .002 ... when split)

The same folder is what the car app reads from a USB stick (``carnav-update/<regionId>/...``), so the folders can be copied
between the HA share and a stick. ``files.json`` is written last and atomically; it holds, per plain file name, the plain
size and SHA-256 and a ``storage`` object (``encoding`` gzip or identity, the stored size and SHA-256 and the list of parts
with their own sizes and SHA-256). A stored object of at most ``FAT32_MAX`` is one file; a bigger one is cut into parts of
``PART_SIZE`` named ``<stored name>.001``, ``.002`` ... (a single file is never numbered). Manual recovery is
``cat routing.tar.gz.* | gunzip > routing.tar``.

This module holds the pure parts (descriptor, private cache, part writer, verification) and the two background workers:

* :class:`StoreWorker` turns a plain ``routing.tar`` / ``places.sqlite`` / ``map.pmtiles`` that was uploaded, imported, copied
  in or left by an older add-on into stored form (gzip for routing and places when it pays off) and adds its descriptor
  entry. One run of it over the existing plain files is the one-time conversion (an old sidecar ``routing.tar.gz`` with its
  ``transfer.json`` is reused as the stored object, nothing is compressed twice).
* :class:`PlainCache` unpacks a gzip stored file for an old car app that asks for the plain name (on demand, temporary).

The add-on private cache ``.store-cache.json`` (ignored when a folder is copied) holds the SHA-256 of pending plain files and
the "verified" record of stored objects, keyed by size, mtime, inode and ctime of every part, so a copy never inherits it.
"""
from __future__ import annotations

import gzip
import hashlib
import logging
import os
import queue
import re
import secrets
import stat
import sys
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .diskspace import NoSpaceError, ensure_free, human_bytes, is_no_space_error
from .regions import (
    FILE_NAMES, HASH_CHUNK, KINDS, SHA256_RE, _flags, _stat_regular, read_small_json, valid_region_id, write_json_atomic,
)

log = logging.getLogger(__name__)

LAYOUT = 1
DESCRIPTOR = "files.json"
CACHE_FILE = ".store-cache.json"
LEGACY_TRANSFER = "transfer.json"
FAT32_MAX = 4 * 1024 ** 3 - 1  # the largest file of a FAT32 stick
PART_SIZE = 2 * 1024 ** 3
MAX_PARTS = 999
MAX_UNPACKED_BYTES = 64 * 1024 ** 3
MAX_CHARGER_BYTES = 512 * 1024 * 1024
MIN_BYTES = 1024 * 1024  # a smaller file is stored as it is
WORTH = 0.95  # gzip is kept only when the result is at most this share of the plain size
LEVEL = 6
CHUNK = HASH_CHUNK
GZ_KINDS = ("routing", "places")
KIND_OF_PLAIN = {name: kind for kind, name in FILE_NAMES.items()}
GZ_NAMES = {kind: FILE_NAMES[kind] + ".gz" for kind in KINDS}  # the stored names of a gzip object ("map" included)
KIND_OF_STORED = {name: kind for kind, name in GZ_NAMES.items()}
CHARGER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\.sqlite")
STORE_TEMP_RE = re.compile(r"\.store-(map|routing|places)-[0-9a-f]{8}\.\d{3}\.part")
RETRY_S = 300.0
RETRY_MAX_S = 6 * 3600.0
STORE_LOCK = threading.RLock()  # every read-modify-write of files.json and .store-cache.json


class DescriptorError(ValueError):
    """One entry of ``files.json`` is unusable (the text says why)."""


class VerifyError(Exception):
    """A stored object does not match its descriptor entry (the text is shown as the problem of the file)."""


class ReadError(VerifyError):
    """The file could not be read (an I/O error of the disk or share): says nothing about its content, try again later."""


class _Aborted(Exception):
    """The worker was stopped, the file was deleted or it changed while it was read."""


Aborted = _Aborted


class _NotWorth(Exception):
    """The compressed output passed ``WORTH`` of the plain size."""


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _unlink(path: Path) -> bool:
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("Regions: cannot delete %s: %s", path.name, exc.strerror or exc)
        return False


def stamp(st: os.stat_result) -> tuple[int, int, int, int]:
    """What identifies the bytes of a file for the verified record: size, mtime, inode and ctime (not on Windows, where
    the ctime of a path and of a handle differ)."""
    return (st.st_size, st.st_mtime_ns, st.st_ino, 0 if sys.platform == "win32" else st.st_ctime_ns)


# ------------------------------------------------------------------ descriptor


@dataclass(frozen=True)
class Part:
    file: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class Entry:
    name: str  # the plain file name (the key in files.json)
    kind: str
    bytes: int  # plain size
    sha256: str  # plain SHA-256
    encoding: str  # gzip | identity
    storage_bytes: int
    storage_sha256: str
    parts: tuple[Part, ...]

    @property
    def stored_name(self) -> str:
        return stored_name(self.name, self.encoding)

    @property
    def in_place(self) -> bool:
        """The stored object is the plain file itself (identity, one part)."""
        return len(self.parts) == 1 and self.parts[0].file == self.name

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "bytes": self.bytes, "sha256": self.sha256,
            "storage": {
                "encoding": self.encoding, "bytes": self.storage_bytes, "sha256": self.storage_sha256,
                "parts": [{"file": p.file, "bytes": p.bytes, "sha256": p.sha256} for p in self.parts],
            },
        }


def stored_name(plain_name: str, encoding: str) -> str:
    return plain_name + ".gz" if encoding == "gzip" else plain_name


def part_names(stored: str, count: int) -> list[str]:
    """The file names of a stored object: itself when it is one file, else ``<stored>.001`` ... (never numbered alone)."""
    if count == 1:
        return [stored]
    return [f"{stored}.{i:03d}" for i in range(1, count + 1)]


def parse_entry(name: str, raw: Any, *, charger: bool = False) -> Entry:
    """The validated entry (strict, see the design); raises :class:`DescriptorError`."""
    if not isinstance(raw, dict):
        raise DescriptorError("the entry must be an object")
    kind = "chargers" if charger else KIND_OF_PLAIN.get(name)
    if kind is None or raw.get("kind") != kind:
        raise DescriptorError("the kind does not match the file name")
    limit = MAX_CHARGER_BYTES if charger else MAX_UNPACKED_BYTES
    size, sha = raw.get("bytes"), raw.get("sha256")
    if not _int(size) or not 1 <= size <= limit:
        raise DescriptorError("bytes must be a number from 1 to " + str(limit))
    if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
        raise DescriptorError("sha256 must be 64 lower-case hex digits")
    storage = raw.get("storage")
    if not isinstance(storage, dict):
        raise DescriptorError("storage is missing")
    encoding = storage.get("encoding")
    if encoding not in ("gzip", "identity") or (charger and encoding != "identity"):
        raise DescriptorError(f"unknown encoding {encoding!r}")
    parts_raw = storage.get("parts")
    if not isinstance(parts_raw, list) or not 1 <= len(parts_raw) <= MAX_PARTS:
        raise DescriptorError(f"parts must be a list of 1 to {MAX_PARTS} entries")
    wanted = part_names(stored_name(name, encoding), len(parts_raw))
    parts: list[Part] = []
    for expected, item in zip(wanted, parts_raw):
        if not isinstance(item, dict) or item.get("file") != expected:
            raise DescriptorError(f"part file names must be {expected} ...")
        psize, psha = item.get("bytes"), item.get("sha256")
        if not _int(psize) or not 1 <= psize <= FAT32_MAX:
            raise DescriptorError("part bytes must be a number from 1 to " + str(FAT32_MAX))
        if not isinstance(psha, str) or not SHA256_RE.fullmatch(psha):
            raise DescriptorError("part sha256 must be 64 lower-case hex digits")
        parts.append(Part(expected, psize, psha))
    total, ssha = storage.get("bytes"), storage.get("sha256")
    if not _int(total) or total != sum(p.bytes for p in parts) or total <= 0:
        raise DescriptorError("storage.bytes must be the sum of the part sizes")
    if not isinstance(ssha, str) or not SHA256_RE.fullmatch(ssha):
        raise DescriptorError("storage.sha256 must be 64 lower-case hex digits")
    if encoding == "identity" and (total != size or ssha != sha):
        raise DescriptorError("an identity file must have the same size and SHA-256 stored as plain")
    if len(parts) == 1 and parts[0].sha256 != ssha:
        raise DescriptorError("a single part must have the SHA-256 of the whole object")
    return Entry(name, kind, size, sha, encoding, total, ssha, tuple(parts))


@dataclass
class Descriptor:
    entries: dict[str, Entry] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    legacy: bool = False  # an old hash cache (no "layout"): no descriptor
    foreign: bool = False  # a layout this add-on does not know: the folder's files are ignored
    present: bool = False


def read_descriptor(directory: Path, *, charger: bool = False) -> Descriptor:
    """``<directory>/files.json`` (blocking). Bad entries become problems and are left out, never an exception."""
    desc = Descriptor()
    try:
        data = read_small_json(directory / DESCRIPTOR)
    except FileNotFoundError:
        return desc
    except (OSError, ValueError) as exc:
        desc.problems.append(f"files.json cannot be read ({str(exc) or type(exc).__name__}): the files of this folder are not used")
        desc.foreign = True
        return desc
    desc.present = True
    if not isinstance(data, dict):
        desc.problems.append("files.json is not a JSON object: the files of this folder are not used")
        desc.foreign = True
        return desc
    layout = data.get("layout")
    if layout is None:
        desc.legacy = True
        return desc
    if layout != LAYOUT or isinstance(layout, bool):
        desc.problems.append(f"files.json has layout {layout!r}: update the add-on to use these files")
        desc.foreign = True
        return desc
    files = data.get("files")
    if not isinstance(files, dict):
        desc.problems.append("files.json has no files object")
        desc.foreign = True
        return desc
    for name, raw in files.items():
        valid = (CHARGER_NAME.fullmatch(name) is not None) if charger else name in KIND_OF_PLAIN
        if not valid:
            continue  # unknown keys are ignored (forward compatible)
        try:
            desc.entries[name] = parse_entry(name, raw, charger=charger)
        except DescriptorError as exc:
            desc.problems.append(f"files.json entry {name}: {exc}")
    return desc


def write_descriptor(directory: Path, entries: dict[str, Entry], writer: str = "") -> None:
    """Write ``files.json`` atomically (temp, fsync, rename); no entries means no file (blocking, under STORE_LOCK)."""
    if not directory.is_dir():
        return
    if not entries:
        _unlink(directory / DESCRIPTOR)
        return
    from .build_info import read_version

    doc = {
        "layout": LAYOUT,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "writer": writer or f"car_media_hub {read_version() or '?'}",
        "files": {name: entries[name].to_json() for name in sorted(entries)},
    }
    write_json_atomic(directory / DESCRIPTOR, doc)


def stat_parts(directory: Path, entry: Entry) -> list[os.stat_result] | None:
    """The stats of every part when all are regular files of the recorded size, else None (blocking)."""
    out = []
    for part in entry.parts:
        st = _stat_regular(directory / part.file)
        if st is None or st.st_size != part.bytes:
            return None
        out.append(st)
    return out


# ------------------------------------------------------------------ private cache


def _empty_cache() -> dict[str, Any]:
    return {"version": 1, "plain": {}, "stored": {}}


def read_cache(directory: Path) -> dict[str, Any]:
    """The cache of one region folder: ``plain`` (size, mtime_ns, sha256 of pending plain files) and ``stored``
    (``parts`` stamps, ``verified``, ``problem``). Malformed entries are dropped (blocking)."""
    out = _empty_cache()
    try:
        data = read_small_json(directory / CACHE_FILE)
    except (OSError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    plain = data.get("plain")
    for name, e in (plain.items() if isinstance(plain, dict) else ()):
        if (name in KIND_OF_PLAIN and isinstance(e, dict) and _int(e.get("size")) and _int(e.get("mtime_ns"))
                and isinstance(e.get("sha256"), str) and SHA256_RE.fullmatch(e["sha256"])):
            out["plain"][name] = {"size": e["size"], "mtime_ns": e["mtime_ns"], "sha256": e["sha256"]}
    stored = data.get("stored")
    for name, e in (stored.items() if isinstance(stored, dict) else ()):
        parts = e.get("parts") if isinstance(e, dict) else None
        if (name in KIND_OF_PLAIN and isinstance(parts, list) and parts
                and all(isinstance(p, list) and len(p) == 4 and all(_int(v) for v in p) for p in parts)
                and isinstance(e.get("verified"), bool)):
            rec: dict[str, Any] = {"parts": parts, "verified": e["verified"]}
            if isinstance(e.get("problem"), str):
                rec["problem"] = e["problem"][:300]
            out["stored"][name] = rec
    return out


def update_cache(directory: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
    """Read, change and atomically write the cache under the lock (blocking)."""
    with STORE_LOCK:
        if not directory.is_dir():
            return
        doc = read_cache(directory)
        mutate(doc)
        if doc["plain"] or doc["stored"]:
            write_json_atomic(directory / CACHE_FILE, doc)
        else:
            _unlink(directory / CACHE_FILE)


def legacy_plain_hashes(directory: Path) -> dict[str, dict[str, Any]]:
    """The hashes of an old add-on's ``files.json`` (``{"version":1,"files":{name:{size,mtime_ns,sha256}}}``): only for the
    one-time conversion, only while the file is no layout-1 descriptor (blocking)."""
    try:
        data = read_small_json(directory / DESCRIPTOR)
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) and "layout" not in data else None
    out: dict[str, dict[str, Any]] = {}
    for name, e in (files.items() if isinstance(files, dict) else ()):
        if (name in KIND_OF_PLAIN and isinstance(e, dict) and _int(e.get("size")) and _int(e.get("mtime_ns"))
                and isinstance(e.get("sha256"), str) and SHA256_RE.fullmatch(e["sha256"])):
            out[name] = {"size": e["size"], "mtime_ns": e["mtime_ns"], "sha256": e["sha256"]}
    return out


def plain_hashes(directory: Path, cache: dict[str, Any], desc: Descriptor) -> dict[str, dict[str, Any]]:
    """Known hashes of plain files: the private cache first, else an old add-on's cache while no descriptor exists."""
    out = dict(legacy_plain_hashes(directory)) if desc.legacy else {}
    out.update(cache["plain"])
    return out


def verified_record(cache: dict[str, Any], name: str, stamps: tuple[tuple[int, ...], ...]) -> dict[str, Any] | None:
    """The cache record of a stored file when it describes exactly these part stamps."""
    rec = cache["stored"].get(name)
    if rec is not None and [list(s) for s in stamps] == rec["parts"]:
        return rec
    return None


def record_verified(directory: Path, name: str, stamps: list[tuple[int, ...]], problem: str = "") -> None:
    def mutate(doc: dict[str, Any]) -> None:
        rec: dict[str, Any] = {"parts": [list(s) for s in stamps], "verified": not problem}
        if problem:
            rec["problem"] = problem
        doc["stored"][name] = rec

    update_cache(directory, mutate)


def forget_cache(directory: Path, name: str) -> None:
    def mutate(doc: dict[str, Any]) -> None:
        doc["plain"].pop(name, None)
        doc["stored"].pop(name, None)

    update_cache(directory, mutate)


# ------------------------------------------------------------------ scanning, verifying


@dataclass
class Scan:
    sizes: list[int]
    part_shas: list[str]
    sha256: str  # of the whole stored stream
    size: int
    out_size: int  # unpacked (gzip) or the same as size
    out_sha256: str


def open_read(path: Path) -> Any:
    fd = os.open(path, _flags())
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise IsADirectoryError(str(path))
        return os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def scan_paths(
    paths: list[Path], *, gzip_mode: bool, max_out: int, progress: Callable[[float], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> Scan:
    """Read the parts in order in one pass: size and SHA-256 per part, the whole stream, and for gzip the unpacked size and
    SHA-256 (output capped at ``max_out + 1``: a decompression bomb ends here). Raises :class:`VerifyError`
    (:class:`ReadError` when the disk fails)."""
    whole = hashlib.sha256()
    out_digest = hashlib.sha256()
    out_size = 0
    sizes: list[int] = []
    shas: list[str] = []
    total = 0
    try:
        total_expected = sum(os.stat(p).st_size for p in paths)
    except OSError as exc:
        raise ReadError(f"cannot read the file ({exc.strerror or exc})") from None
    d = zlib.decompressobj(zlib.MAX_WBITS | 16) if gzip_mode else None
    try:
        for path in paths:
            part = hashlib.sha256()
            size = 0
            with open_read(path) as handle:
                while True:
                    if stop is not None and stop():
                        raise _Aborted("stopped")
                    chunk = handle.read(CHUNK)
                    if not chunk:
                        break
                    part.update(chunk)
                    whole.update(chunk)
                    size += len(chunk)
                    total += len(chunk)
                    if d is not None:
                        data = chunk
                        while data:
                            if d.eof:
                                raise VerifyError("data after the end of the gzip stream")
                            try:
                                out = d.decompress(data, 1 << 20)
                            except zlib.error as exc:
                                raise VerifyError(f"not a valid gzip stream ({exc})") from None
                            out_digest.update(out)
                            out_size += len(out)
                            if out_size > max_out:
                                raise VerifyError("unpacks to more bytes than recorded")
                            data = d.unconsumed_tail
                            if d.eof and d.unused_data:
                                raise VerifyError("data after the end of the gzip stream")
                    if progress is not None:
                        progress(min(0.999, total / max(1, total_expected)))
            sizes.append(size)
            shas.append(part.hexdigest())
    except OSError as exc:
        raise ReadError(f"cannot read the file ({exc.strerror or exc})") from None
    if d is not None:
        try:
            tail = d.flush()
        except zlib.error as exc:
            raise VerifyError(f"not a valid gzip stream ({exc})") from None
        out_digest.update(tail)
        out_size += len(tail)
        if out_size > max_out:
            raise VerifyError("unpacks to more bytes than recorded")
        if not d.eof:
            raise VerifyError("the gzip stream is cut off (incomplete)")
        if d.unused_data:
            raise VerifyError("data after the end of the gzip stream")
    else:
        out_size, out_digest = total, whole
    return Scan(sizes, shas, whole.hexdigest(), total, out_size, out_digest.hexdigest())


def verify_paths(
    paths: list[Path], entry: Entry, *, progress: Callable[[float], None] | None = None, stop: Callable[[], bool] | None = None,
) -> None:
    """Check files (the parts of ``entry``, possibly under temporary names) against the entry; raises :class:`VerifyError`."""
    scan = scan_paths(paths, gzip_mode=entry.encoding == "gzip", max_out=entry.bytes, progress=progress, stop=stop)
    for part, size, sha in zip(entry.parts, scan.sizes, scan.part_shas):
        if size != part.bytes:
            raise VerifyError(f"{part.file} has {size} bytes, the descriptor says {part.bytes}")
        if sha != part.sha256:
            raise VerifyError(f"{part.file} has a different SHA-256 than recorded (damaged copy?)")
    if scan.sha256 != entry.storage_sha256 or scan.size != entry.storage_bytes:
        raise VerifyError("the stored file as a whole has a different SHA-256 than recorded")
    if scan.out_size != entry.bytes:
        raise VerifyError(f"unpacks to {scan.out_size} bytes, the descriptor says {entry.bytes}")
    if scan.out_sha256 != entry.sha256:
        raise VerifyError("the unpacked file has a different SHA-256 than recorded")


def verify_entry(
    directory: Path, entry: Entry, *, progress: Callable[[float], None] | None = None, stop: Callable[[], bool] | None = None,
) -> list[tuple[int, ...]]:
    """Verify the stored parts of ``entry`` in ``directory``; returns the stamps of the parts when they did not change
    while they were read. Raises :class:`VerifyError` (damaged) or :class:`_Aborted` (changed meanwhile)."""
    sts = stat_parts(directory, entry)
    if sts is None:
        raise _Aborted("incomplete")
    before = [stamp(s) for s in sts]
    verify_paths([directory / p.file for p in entry.parts], entry, progress=progress, stop=stop)
    after = stat_parts(directory, entry)
    if after is None or [stamp(s) for s in after] != before:
        raise _Aborted("changed")
    return before


# ------------------------------------------------------------------ writing parts


class PartWriter:
    """Writes one stored byte stream into parts of ``part_size`` (temporary names), hashing every part and the whole.

    :meth:`finish` returns the parts under their final names (not renamed yet); a stream that fits ``FAT32_MAX`` ends up as
    one unnumbered file.
    """

    def __init__(self, directory: Path, kind: str, stored: str, part_size: int | None = None) -> None:
        self.directory = directory
        self.kind = kind
        self.stored = stored
        self.part_size = min(part_size or PART_SIZE, FAT32_MAX)
        self.token = secrets.token_hex(4)
        self.temps: list[Path] = []
        self.sizes: list[int] = []
        self.shas: list[Any] = []
        self.whole = hashlib.sha256()
        self.total = 0
        self._fd: Any = None

    def _temp(self, index: int) -> Path:
        return self.directory / f".store-{self.kind}-{self.token}.{index:03d}.part"

    def _next(self) -> None:
        self._close_current()
        if len(self.temps) >= MAX_PARTS:
            raise OSError("too many parts")
        path = self._temp(len(self.temps) + 1)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0), 0o644)
        self._fd = os.fdopen(fd, "wb")
        self.temps.append(path)
        self.sizes.append(0)
        self.shas.append(hashlib.sha256())

    def _close_current(self) -> None:
        if self._fd is not None:
            self._fd.flush()
            os.fsync(self._fd.fileno())
            self._fd.close()
            self._fd = None

    def write(self, data: Any) -> int:
        view = memoryview(data).cast("B")
        n = len(view)
        pos = 0
        while pos < n:
            if self._fd is None or self.sizes[-1] >= self.part_size:
                self._next()
            room = self.part_size - self.sizes[-1]
            chunk = view[pos: pos + room]
            self._fd.write(chunk)
            self.shas[-1].update(chunk)
            self.whole.update(chunk)
            self.sizes[-1] += len(chunk)
            self.total += len(chunk)
            pos += len(chunk)
        return n

    def flush(self) -> None:
        if self._fd is not None:
            self._fd.flush()

    def abort(self) -> None:
        try:
            if self._fd is not None:
                self._fd.close()
        except OSError:
            pass
        self._fd = None
        for path in self.temps:
            _unlink(path)
        self.temps, self.sizes, self.shas = [], [], []

    def finish(self) -> tuple[list[tuple[Path, Part]], str]:
        """([(temp path, Part with the final name)], SHA-256 of the whole stream). Merges the parts into one file when the
        whole fits ``FAT32_MAX`` (the stream never learned its size before)."""
        self._close_current()
        if not self.temps:
            raise OSError("nothing was written")
        whole = self.whole.hexdigest()
        if len(self.temps) > 1 and self.total <= FAT32_MAX:
            first = self.temps[0]
            with open(first, "ab") as out:
                for extra in self.temps[1:]:
                    with open(extra, "rb") as src:
                        while True:
                            chunk = src.read(CHUNK)
                            if not chunk:
                                break
                            out.write(chunk)
                    _unlink(extra)
                out.flush()
                os.fsync(out.fileno())
            self.temps, self.sizes, self.shas = [first], [self.total], [None]
            return [(first, Part(self.stored, self.total, whole))], whole
        names = part_names(self.stored, len(self.temps))
        return [(t, Part(n, s, h.hexdigest())) for t, n, s, h in zip(self.temps, names, self.sizes, self.shas)], whole


# ------------------------------------------------------------------ legacy sidecars (one-time conversion only)


def read_transfer_meta(directory: Path) -> dict[str, dict[str, Any]]:
    """The valid entries of an old add-on's ``transfer.json`` by sidecar name (blocking)."""
    try:
        data = read_small_json(directory / LEGACY_TRANSFER)
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) and data.get("version") == 1 else None
    good: dict[str, dict[str, Any]] = {}
    for name, e in (files.items() if isinstance(files, dict) else ()):
        if name not in KIND_OF_STORED or not isinstance(e, dict) or e.get("skipped") is True:
            continue
        keys = ("size", "mtime_ns", "sourceSize")
        if all(_int(e.get(k)) for k in keys) and all(
                isinstance(e.get(k), str) and SHA256_RE.fullmatch(e[k]) for k in ("sha256", "sourceSha256")):
            good[name] = e
    return good


def _legacy_sidecar(directory: Path, kind: str, size: int, sha: str) -> Path | None:
    """The old gzip sidecar of the plain file ``sha`` when it can be reused as the stored object."""
    name = GZ_NAMES[kind]
    meta = read_transfer_meta(directory).get(name)
    st = _stat_regular(directory / name)
    if meta is None or st is None or st.st_size > FAT32_MAX:
        return None
    if meta["sourceSha256"] != sha or meta["sourceSize"] != size or meta["size"] != st.st_size or meta["mtime_ns"] != st.st_mtime_ns:
        return None
    return directory / name


# ------------------------------------------------------------------ the store worker


class StoreWorker:
    """One daemon thread that turns pending plain files into stored form, one after the other (see the module text).

    ``compress`` False (option ``region_store_compressed`` off): plain files only get a descriptor entry (identity),
    nothing is compressed. A plain file is deleted only after its stored object was verified and ``files.json`` was written.
    """

    def __init__(
        self, root: Path, on_done: Callable[[], None], *, compress: bool = False, min_free: int = 0,
        is_busy: Callable[[str, str], bool] = lambda region, kind: False, level: int = LEVEL, part_size: int | None = None,
    ) -> None:
        self._root = Path(root)
        self._on_done = on_done
        self.compress = compress
        self.min_free = min_free
        self._is_busy = is_busy
        self.level = level
        self.part_size = part_size
        self._queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._pending: set[tuple[str, str]] = set()
        self._failures: dict[tuple[str, str], tuple[int, float]] = {}
        self._cancelled: set[tuple[str, str]] = set()
        self._progress: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stopped = False
        self.after_chunk: Callable[[str, str], None] | None = None  # test hook, called after every chunk read
        self.builds = 0

    # -- queue
    def submit(self, region_id: str, kind: str) -> None:
        key = (region_id, kind)
        if kind not in FILE_NAMES or not valid_region_id(region_id):
            return
        with self._lock:
            if key in self._pending or self._stopped:
                return
            self._pending.add(key)
            self._progress[key] = 0.0
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="regions-store", daemon=True)
                self._thread.start()
        self._queue.put(key)

    def cancel(self, region_id: str, kind: str | None = None) -> None:
        with self._lock:
            for k in (KINDS if kind is None else (kind,)):
                if (region_id, k) in self._pending:
                    self._cancelled.add((region_id, k))

    def backing_off(self, region_id: str, kind: str) -> bool:
        with self._lock:
            count, last = self._failures.get((region_id, kind), (0, 0.0))
        return count > 0 and time.monotonic() - last < min(RETRY_MAX_S, RETRY_S * 2 ** (count - 1))

    def _note_failure(self, key: tuple[str, str]) -> None:
        with self._lock:
            count, _ = self._failures.get(key, (0, 0.0))
            self._failures[key] = (count + 1, time.monotonic())

    def progress(self, region_id: str, kind: str) -> float | None:
        with self._lock:
            return self._progress.get((region_id, kind))

    def busy(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        self._queue.put(None)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    def _should_stop(self, key: tuple[str, str]) -> bool:
        return self._stopped or key in self._cancelled

    def _run(self) -> None:
        while True:
            key = self._queue.get()
            if key is None or self._stopped:
                return
            changed = False
            try:
                changed = self._store(*key)
            except _Aborted:
                pass
            except Exception:  # noqa: BLE001 - one unreadable file must not stop the worker
                self._note_failure(key)
                log.warning("Regions: storing %s/%s failed", key[0], FILE_NAMES.get(key[1], key[1]), exc_info=True)
            finally:
                with self._lock:
                    self._pending.discard(key)
                    self._cancelled.discard(key)
                    self._progress.pop(key, None)
            if changed:
                try:
                    self._on_done()
                except Exception:  # noqa: BLE001
                    log.debug("Regions: after-store callback failed", exc_info=True)

    # -- the work
    def _store(self, region_id: str, kind: str) -> bool:
        """Store one pending plain file. Returns True when something changed on disk."""
        key = (region_id, kind)
        if self._stopped or key in self._cancelled or self._is_busy(region_id, kind):
            return False
        directory = self._root / region_id
        name = FILE_NAMES[kind]
        plain = directory / name
        try:
            fd = os.open(plain, _flags())
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                return False
            size = st.st_size
            desc = read_descriptor(directory)
            if desc.foreign:
                return False
            hashed = plain_hashes(directory, read_cache(directory), desc).get(name)
            if hashed is None or hashed["size"] != size or hashed["mtime_ns"] != st.st_mtime_ns:
                return False  # not hashed (yet): the next rescan asks again
            sha = hashed["sha256"]
            entry = desc.entries.get(name)
            leftover = False
            if entry is not None:
                if entry.in_place and entry.bytes == size and entry.sha256 == sha:
                    return False  # described already
                leftover = not entry.in_place and entry.bytes == size and entry.sha256 == sha
            built = None
            if not leftover:
                gzip_wanted = self.compress and kind in GZ_KINDS and size >= MIN_BYTES
                if gzip_wanted:
                    reuse = _legacy_sidecar(directory, kind, size, sha)
                    if reuse is not None:
                        os.close(fd)  # (Windows cannot delete an open file; the sidecar path never reads it)
                        fd = -1
                        if self._adopt_sidecar(directory, kind, name, reuse, size, sha, st):
                            return True
                        fd = os.open(plain, _flags())
                    built = self._build_gzip(region_id, kind, directory, fd, st, sha)
                if built is None and size > FAT32_MAX:
                    built = self._copy_parts(region_id, kind, directory, fd, st, sha)
        finally:
            if fd >= 0:
                os.close(fd)
        # the plain file is closed from here on: it may be deleted
        if leftover:
            return self._drop_leftover(directory, plain, entry, st)
        if built is not None:
            return self._publish(directory, kind, name, built, st)
        return self._adopt_in_place(directory, kind, name, size, sha, st)

    # -- pieces
    def _same(self, plain: Path, st: os.stat_result) -> bool:
        now = _stat_regular(plain)
        return now is not None and now.st_size == st.st_size and now.st_mtime_ns == st.st_mtime_ns

    def _drop_leftover(self, directory: Path, plain: Path, entry: Entry, st: os.stat_result) -> bool:
        """A plain file that equals the stored object next to it (left after a crash): delete it once the stored object is
        verified."""
        sts = stat_parts(directory, entry)
        if sts is None:
            return False
        rec = verified_record(read_cache(directory), entry.name, tuple(stamp(s) for s in sts))
        if rec is None or not rec["verified"]:
            return False
        with STORE_LOCK:
            if self._same(plain, st) and _unlink(plain):
                log.info("Regions: removed the plain %s/%s (its stored copy is verified)", directory.name, plain.name)
                update = lambda doc: doc["plain"].pop(entry.name, None)  # noqa: E731
                update_cache(directory, update)
                return True
        return False

    def _adopt_in_place(self, directory: Path, kind: str, name: str, size: int, sha: str, st: os.stat_result) -> bool:
        entry = Entry(name, kind, size, sha, "identity", size, sha, (Part(name, size, sha),))
        with STORE_LOCK:
            if not self._same(directory / name, st):
                return False
            desc = read_descriptor(directory)
            if desc.foreign:
                return False
            entries = dict(desc.entries)
            old = entries.get(name)
            entries[name] = entry
            record_verified(directory, name, [stamp(st)])  # first: a scan that sees the entry also sees it verified
            write_descriptor(directory, entries)
            if old is not None:
                self._delete_old(directory, old, keep={name})
            update_cache(directory, lambda doc: doc["plain"].pop(name, None))
            self._clean_legacy(directory, kind)
        self.builds += 1
        return True

    def _adopt_sidecar(self, directory: Path, kind: str, name: str, sidecar: Path, size: int, sha: str, st: os.stat_result) -> bool:
        """Reuse an old gzip sidecar as the stored object (it must unpack to exactly the plain file)."""
        key = (directory.name, kind)
        try:
            sst = os.stat(sidecar)
            paths = [sidecar]
            scan = scan_paths(paths, gzip_mode=True, max_out=size, stop=lambda: self._should_stop(key),
                              progress=lambda f: self._set_progress(key, f))
        except (VerifyError, OSError):
            return False
        if scan.out_size != size or scan.out_sha256 != sha or scan.size != sst.st_size:
            return False
        entry = Entry(name, kind, size, sha, "gzip", scan.size, scan.sha256, (Part(sidecar.name, scan.size, scan.sha256),))
        again = os.stat(sidecar)
        if (again.st_size, again.st_mtime_ns) != (sst.st_size, sst.st_mtime_ns):
            return False
        with STORE_LOCK:
            if not self._same(directory / name, st):
                return False
            desc = read_descriptor(directory)
            if desc.foreign:
                return False
            entries = dict(desc.entries)
            old = entries.get(name)
            entries[name] = entry
            record_verified(directory, name, [stamp(again)])
            write_descriptor(directory, entries)
            if old is not None:
                self._delete_old(directory, old, keep={sidecar.name})
            _unlink(directory / name)
            update_cache(directory, lambda doc: doc["plain"].pop(name, None))
            self._clean_legacy(directory, kind)
        self.builds += 1
        log.info("Regions: %s/%s: the existing compressed copy is now the stored file (%s -> %s)", directory.name, name,
                 human_bytes(size), human_bytes(scan.size))
        return True

    def _set_progress(self, key: tuple[str, str], value: float) -> None:
        with self._lock:
            if key in self._pending:
                self._progress[key] = value

    def _build_gzip(self, region_id: str, kind: str, directory: Path, fd: int, st: os.stat_result, sha: str) -> tuple[Entry, list[tuple[Path, Part]]] | None:
        """Compress the open plain file into temporary parts; None when gzip does not pay off."""
        key = (region_id, kind)
        name = FILE_NAMES[kind]
        try:
            ensure_free(directory, int(st.st_size * 0.6), self.min_free)
        except NoSpaceError as exc:
            log.info("Regions: %s/%s is not stored now: %s", region_id, name, exc)
            raise _Aborted("no space") from None
        os.lseek(fd, 0, os.SEEK_SET)
        writer = PartWriter(directory, kind, stored_name(name, "gzip"), self.part_size)
        limit = int(st.st_size * WORTH)
        digest = hashlib.sha256()
        done = 0

        class Sink:
            def write(self_, data: Any) -> int:  # noqa: N805
                if writer.total + len(data) > limit:
                    raise _NotWorth()
                return writer.write(data)

            def flush(self_) -> None:  # noqa: N805
                writer.flush()

        try:
            with os.fdopen(os.dup(fd), "rb", buffering=0) as src:
                try:
                    with gzip.GzipFile(filename="", mode="wb", compresslevel=self.level, fileobj=Sink(), mtime=0) as gz:
                        while True:
                            if self._should_stop(key):
                                raise _Aborted("stopped")
                            chunk = src.read(CHUNK)
                            if not chunk:
                                break
                            digest.update(chunk)
                            gz.write(chunk)
                            done += len(chunk)
                            self._set_progress(key, min(0.999, done / max(1, st.st_size)))
                            if self.after_chunk is not None:
                                self.after_chunk(region_id, kind)
                except _NotWorth:
                    writer.abort()
                    if self._should_stop(key):
                        raise _Aborted("stopped") from None
                    log.info("Regions: %s/%s does not compress well: stored as it is", region_id, name)
                    return None
            after = os.fstat(fd)
            if (done != st.st_size or digest.hexdigest() != sha or after.st_size != st.st_size
                    or after.st_mtime_ns != st.st_mtime_ns or not self._same(directory / name, st)):
                writer.abort()
                log.info("Regions: %s/%s changed while it was compressed: not used", region_id, name)
                self._note_failure(key)
                raise _Aborted("changed")
            temps, whole = writer.finish()
            if sum(p.bytes for _, p in temps) > limit:
                for path, _ in temps:
                    _unlink(path)
                return None
            entry = Entry(name, kind, st.st_size, sha, "gzip", writer.total, whole, tuple(p for _, p in temps))
            try:
                verify_paths([t for t, _ in temps], entry, stop=lambda: self._should_stop(key))
            except VerifyError as exc:
                for path, _ in temps:
                    _unlink(path)
                self._note_failure(key)
                log.warning("Regions: %s/%s: the compressed copy failed its check (%s): not used", region_id, name, exc)
                raise _Aborted("verify") from None
            return entry, temps
        except OSError as exc:
            writer.abort()
            if is_no_space_error(exc):
                log.info("Regions: %s/%s is not stored now: the disk is full", region_id, name)
                self._note_failure(key)
                raise _Aborted("no space") from None
            raise
        except BaseException:
            writer.abort()
            raise

    def _copy_parts(self, region_id: str, kind: str, directory: Path, fd: int, st: os.stat_result, sha: str) -> tuple[Entry, list[tuple[Path, Part]]]:
        """Split a plain file bigger than ``FAT32_MAX`` into identity parts (a copy)."""
        key = (region_id, kind)
        name = FILE_NAMES[kind]
        try:
            ensure_free(directory, st.st_size, self.min_free)
        except NoSpaceError as exc:
            log.info("Regions: %s/%s is not split now: %s", region_id, name, exc)
            raise _Aborted("no space") from None
        os.lseek(fd, 0, os.SEEK_SET)
        writer = PartWriter(directory, kind, name, self.part_size)
        done = 0
        try:
            with os.fdopen(os.dup(fd), "rb", buffering=0) as src:
                while True:
                    if self._should_stop(key):
                        raise _Aborted("stopped")
                    chunk = src.read(CHUNK)
                    if not chunk:
                        break
                    writer.write(chunk)
                    done += len(chunk)
                    self._set_progress(key, min(0.999, done / max(1, st.st_size)))
                    if self.after_chunk is not None:
                        self.after_chunk(region_id, kind)
            if done != st.st_size or not self._same(directory / name, st):
                raise _Aborted("changed")
            temps, whole = writer.finish()
            if whole != sha:
                raise _Aborted("the file does not match its recorded hash")
            entry = Entry(name, kind, st.st_size, sha, "identity", writer.total, whole, tuple(p for _, p in temps))
            verify_paths([t for t, _ in temps], entry, stop=lambda: self._should_stop(key))
            return entry, temps
        except VerifyError as exc:
            writer.abort()
            self._note_failure(key)
            log.warning("Regions: %s/%s: the split copy failed its check (%s)", region_id, name, exc)
            raise _Aborted("verify") from None
        except OSError as exc:
            writer.abort()
            if is_no_space_error(exc):
                self._note_failure(key)
                raise _Aborted("no space") from None
            raise
        except BaseException:
            writer.abort()
            raise

    def _delete_old(self, directory: Path, old: Entry, keep: set[str]) -> None:
        for part in old.parts:
            if part.file not in keep:
                _unlink(directory / part.file)

    def _clean_legacy(self, directory: Path, kind: str) -> None:
        """Drop the old transfer.json once no old gzip sidecar is left to reuse."""
        if not (directory / LEGACY_TRANSFER).exists():
            return
        pending = [k for k in GZ_KINDS if _stat_regular(directory / FILE_NAMES[k]) is not None
                   and _stat_regular(directory / GZ_NAMES[k]) is not None]
        if not pending:
            _unlink(directory / LEGACY_TRANSFER)

    def _publish(self, directory: Path, kind: str, name: str, built: tuple[Entry, list[tuple[Path, Part]]], st: os.stat_result) -> bool:
        """The verified temporary parts become the stored object: old stored files go, the parts are renamed, the
        descriptor is written, then the plain file is deleted."""
        entry, temps = built
        plain = directory / name
        try:
            with STORE_LOCK:
                if not self._same(plain, st):
                    raise _Aborted("changed")
                desc = read_descriptor(directory)
                if desc.foreign:
                    raise _Aborted("foreign")
                entries = dict(desc.entries)
                old = entries.pop(name, None)
                if old is not None:
                    write_descriptor(directory, entries)  # the old object is no longer described, then deleted
                    self._delete_old(directory, old, keep={name})
                for path, part in temps:
                    os.replace(path, directory / part.file)
                temps = []
                entries[name] = entry
                sts = stat_parts(directory, entry)
                if sts is not None:
                    record_verified(directory, name, [stamp(s) for s in sts])
                write_descriptor(directory, entries)
                _unlink(plain)
                update_cache(directory, lambda doc: doc["plain"].pop(name, None))
                self._clean_legacy(directory, kind)
        finally:
            for path, _ in temps:
                _unlink(path)
        with self._lock:
            self._failures.pop((directory.name, kind), None)
        self.builds += 1
        log.info("Regions: stored %s/%s: %s -> %s (%s, %d part(s))", directory.name, name, human_bytes(entry.bytes),
                 human_bytes(entry.storage_bytes), entry.encoding, len(entry.parts))
        return True


# ------------------------------------------------------------------ maintenance helpers


def delete_stored(directory: Path, kind: str | None = None) -> int:
    """Delete the stored objects, plain files and descriptor entries of one kind (all kinds with None); blocking.

    Returns the number of files removed. The descriptor is rewritten first, the files follow.
    """
    removed = 0
    kinds = KINDS if kind is None else (kind,)
    with STORE_LOCK:
        desc = read_descriptor(directory)
        entries = dict(desc.entries)
        doomed: list[str] = []
        for k in kinds:
            old = entries.pop(FILE_NAMES[k], None)
            if old is not None:
                doomed.extend(p.file for p in old.parts)
            doomed.extend((FILE_NAMES[k], GZ_NAMES[k]))  # the plain file and an old sidecar too
        if desc.present and not desc.legacy and not desc.foreign:
            write_descriptor(directory, entries)
        for file in dict.fromkeys(doomed):
            if _unlink(directory / file):
                removed += 1
        for k in kinds:
            forget_cache(directory, FILE_NAMES[k])
        if kind is None:
            _unlink(directory / LEGACY_TRANSFER)
    return removed


def cleanup_legacy(directory: Path, pending_kinds: set[str]) -> int:
    """Remove ``transfer.json`` and the old sidecars nobody describes, unless a pending plain file may still reuse them
    (blocking). Returns the number of files removed."""
    if not (directory / LEGACY_TRANSFER).exists() or pending_kinds:
        return 0
    removed = 0
    with STORE_LOCK:
        desc = read_descriptor(directory)
        if desc.foreign:
            return 0
        listed = {p.file for e in desc.entries.values() for p in e.parts}
        for kind in GZ_KINDS:
            if GZ_NAMES[kind] not in listed:
                removed += _unlink(directory / GZ_NAMES[kind])
        removed += _unlink(directory / LEGACY_TRANSFER)
    return removed


# ------------------------------------------------------------------ plain copies on demand (for old apps)


class PlainCache:
    """Temporary plain copies of gzip stored files, for car apps that ask for the plain name.

    ``<root>/../plain-cache/<region>/<name>``; at most one unpack runs at a time; a copy is deleted ``ttl_s`` after its last
    request, when the file is replaced or deleted, at the add-on start, and oldest first when the cache would pass
    ``max_bytes``. The copy is checked against the descriptor's plain size and SHA-256 before it is used.
    """

    FAIL_S = 300.0

    def __init__(
        self, directory: Path, region_root: Path, *, enabled: bool = True, ttl_s: float = 3600.0, max_bytes: int = 12 * 1024 ** 3,
        min_free: int = 0, clock: Callable[[], float] = time.time, on_change: Callable[[], None] = lambda: None,
    ) -> None:
        self.directory = Path(directory)
        self.region_root = Path(region_root)
        self.enabled = enabled
        self.ttl_s = ttl_s
        self.max_bytes = max_bytes
        self.min_free = min_free
        self._clock = clock
        self._on_change = on_change
        self._lock = threading.Lock()
        self._ready: dict[tuple[str, str], dict[str, Any]] = {}
        self._pending: set[tuple[str, str]] = set()
        self._failed: dict[tuple[str, str], tuple[float, str]] = {}
        self._progress: dict[tuple[str, str], float] = {}
        self._queue: queue.Queue[tuple[str, str, Entry] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stopped = False

    def clear_all(self) -> None:
        """Delete everything (the add-on start: nothing is trusted across a restart); blocking."""
        import shutil

        with self._lock:
            self._ready.clear()
        try:
            shutil.rmtree(self.directory)
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("Regions: cannot clear the plain cache %s", self.directory, exc_info=True)

    def path(self, region_id: str, name: str) -> Path:
        return self.directory / region_id / name

    def lookup(self, region_id: str, name: str, entry: Entry) -> tuple[str, Any]:
        """('ready', path) | ('preparing', None) | ('unavailable', reason). Starts the unpack when it can."""
        key = (region_id, name)
        if not self.enabled:
            return "unavailable", "plain files on demand are off"
        with self._lock:
            rec = self._ready.get(key)
            if rec is not None:
                if rec["sha256"] == entry.sha256 and rec["storage"] == entry.storage_sha256 and _stat_ok(self.path(*key), entry.bytes):
                    rec["last"] = self._clock()
                    return "ready", self.path(*key)
                self._ready.pop(key, None)
                _unlink(self.path(*key))
            if key in self._pending:
                return "preparing", None
            failed = self._failed.get(key)
            if failed is not None and self._clock() - failed[0] < self.FAIL_S:
                return "unavailable", failed[1]
            if entry.bytes > self.max_bytes:
                return "unavailable", f"the file ({human_bytes(entry.bytes)}) is larger than the plain cache"
            if self._stopped:
                return "unavailable", "stopping"
            self._pending.add(key)
            self._progress[key] = 0.0
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="regions-plain", daemon=True)
                self._thread.start()
        self._queue.put((region_id, name, entry))
        return "preparing", None

    def state(self, region_id: str, name: str) -> dict[str, Any] | None:
        key = (region_id, name)
        with self._lock:
            if key in self._pending:
                return {"state": "preparing", "progress": round(self._progress.get(key, 0.0), 3)}
            if key in self._ready:
                return {"state": "ready", "size": self._ready[key]["size"]}
        return None

    def busy(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        self._queue.put(None)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    def evict(self, region_id: str, name: str | None = None) -> None:
        """Delete the copies of a region (or one file); blocking."""
        with self._lock:
            keys = [k for k in self._ready if k[0] == region_id and (name is None or k[1] == name)]
            for k in keys:
                self._ready.pop(k, None)
        folder = self.directory / region_id
        if name is None:
            import shutil

            shutil.rmtree(folder, ignore_errors=True)
        else:
            _unlink(folder / name)
            try:
                folder.rmdir()
            except OSError:
                pass

    def sweep(self) -> None:
        """Delete copies not asked for within the TTL (blocking)."""
        now = self._clock()
        with self._lock:
            old = [k for k, rec in self._ready.items() if now - rec["last"] > self.ttl_s]
            for k in old:
                self._ready.pop(k, None)
        for region_id, name in old:
            _unlink(self.path(region_id, name))
            try:
                (self.directory / region_id).rmdir()
            except OSError:
                pass

    def _make_room(self, need: int) -> None:
        with self._lock:
            total = sum(r["size"] for r in self._ready.values())
            order = sorted(self._ready.items(), key=lambda kv: kv[1]["last"])
            gone = []
            for key, rec in order:
                if total + need <= self.max_bytes:
                    break
                total -= rec["size"]
                gone.append(key)
            for key in gone:
                self._ready.pop(key, None)
        for region_id, name in gone:
            _unlink(self.path(region_id, name))

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None or self._stopped:
                return
            region_id, name, entry = item
            key = (region_id, name)
            try:
                self._unpack(region_id, name, entry)
            except Exception as exc:  # noqa: BLE001
                reason = "the disk is full" if is_no_space_error(exc) or isinstance(exc, NoSpaceError) else f"{type(exc).__name__}: {exc}"
                with self._lock:
                    self._failed[key] = (self._clock(), reason)
                log.warning("Regions: the plain copy of %s/%s failed: %s", region_id, name, reason)
            finally:
                with self._lock:
                    self._pending.discard(key)
                    self._progress.pop(key, None)
            try:
                self._on_change()
            except Exception:  # noqa: BLE001
                pass

    def _unpack(self, region_id: str, name: str, entry: Entry) -> None:
        key = (region_id, name)
        directory = self.region_root / region_id
        ensure_free(self.directory, entry.bytes, self.min_free)
        self._make_room(entry.bytes)
        folder = self.directory / region_id
        folder.mkdir(parents=True, exist_ok=True)
        final = folder / name
        tmp = folder / f".{name}.{secrets.token_hex(4)}.part"
        d = zlib.decompressobj(zlib.MAX_WBITS | 16)
        digest = hashlib.sha256()
        out_size = 0
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0), 0o644)
        try:
            with os.fdopen(fd, "wb") as out:
                read = 0
                for part in entry.parts:
                    with open_read(directory / part.file) as src:
                        while True:
                            if self._stopped:
                                raise _Aborted("stopped")
                            chunk = src.read(CHUNK)
                            if not chunk:
                                break
                            read += len(chunk)
                            data = chunk
                            while data:
                                piece = d.decompress(data, 1 << 20)
                                digest.update(piece)
                                out_size += len(piece)
                                if out_size > entry.bytes:
                                    raise VerifyError("unpacks to more bytes than recorded")
                                out.write(piece)
                                data = d.unconsumed_tail
                            with self._lock:
                                self._progress[key] = min(0.999, read / max(1, entry.storage_bytes))
                tail = d.flush()
                digest.update(tail)
                out_size += len(tail)
                out.write(tail)
                out.flush()
                os.fsync(out.fileno())
            if not d.eof or out_size != entry.bytes or digest.hexdigest() != entry.sha256:
                raise VerifyError("the unpacked file does not match the descriptor")
            os.replace(tmp, final)
        except BaseException:
            _unlink(tmp)
            raise
        with self._lock:
            self._ready[key] = {"sha256": entry.sha256, "storage": entry.storage_sha256, "size": entry.bytes, "last": self._clock()}
            self._failed.pop(key, None)
        log.info("Regions: unpacked %s/%s for an older car app (%s)", region_id, name, human_bytes(entry.bytes))


def _stat_ok(path: Path, size: int) -> bool:
    st = _stat_regular(path)
    return st is not None and st.st_size == size
