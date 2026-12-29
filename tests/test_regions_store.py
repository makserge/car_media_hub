"""Unified region folder (files.json layout 1) and compressed-only storage: descriptor validation, parts (FAT32 split at a
tiny limit), the store worker and the one-time conversion of plain files (reused sidecar, crash leftovers), copy-in of a
folder built elsewhere (the USB / tool layout), verification failures, serving the stored stream with ranges across parts,
plain files on demand for older apps (503 -> 200, off, eviction), the catalogue ``transfer`` and chargers' descriptor."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import shutil
import time
import zlib

import pytest

from car_media_hub import regions as R
from car_media_hub import regions_store as S

from test_regions import AUTH, ADMIN, app_parse, make_region, old, pmtiles, sqlite_bytes, sync_client, tar_bytes  # noqa: F401


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_blob(size: int, seed: int = 1) -> bytes:
    """Compressible (about 2:1) but not trivially repetitive data."""
    import random

    rnd = random.Random(seed)
    return bytes(rnd.choice(b"abcdefghijklmnop") for _ in range(size))


@pytest.fixture
def root(tmp_path):
    return tmp_path / "regions"


@pytest.fixture(autouse=True)
def small_files(monkeypatch):
    monkeypatch.setattr(S, "MIN_BYTES", 0)  # the test files are a few KB


async def new_mgr(root, **kw):
    kw.setdefault("store_compressed", True)
    m = R.RegionManager(root, 64 * 1024 * 1024, min_free=0, **kw)
    await m.start()
    return m


@pytest.fixture
async def smgr(root):
    m = await new_mgr(root)
    yield m
    await m.stop()


async def settle(mgr, timeout=20):
    """Rescan until every file is hashed/verified, described and the workers are idle."""
    end = time.time() + timeout
    while time.time() < end:
        mgr.invalidate()
        regions = await mgr.rescan()
        if (all(f.sha256 and f.entry is not None and not f.leftover for r in regions for f in r.files.values())
                and not mgr._hasher.busy() and not mgr._storer.busy() and not mgr._plain.busy()):
            return regions
        await asyncio.sleep(0.05)
    raise AssertionError("hashing, verifying or storing did not finish")


async def catalogue(mgr):
    return json.loads(await mgr.catalogue_body())


def files_of(doc, region_id):
    return {f["kind"]: f for f in next(r for r in doc["regions"] if r["id"] == region_id)["files"]}


def descriptor(directory):
    return json.loads((directory / "files.json").read_text())


def build_object(directory, name, data, *, encoding, part_size=None, fat32=None, monkeypatch=None):
    """What a tool (or another add-on) writes: the stored object of ``data`` under its final names. Returns the entry."""
    directory.mkdir(parents=True, exist_ok=True)
    kind = S.KIND_OF_PLAIN[name]
    raw = gzip.compress(data, 6, mtime=0) if encoding == "gzip" else data
    writer = S.PartWriter(directory, kind, S.stored_name(name, encoding), part_size)
    writer.write(raw)
    temps, whole = writer.finish()
    for path, part in temps:
        os.replace(path, directory / part.file)
    return S.Entry(name, kind, len(data), sha(data), encoding, len(raw), whole, tuple(p for _, p in temps))


def write_folder(directory, entries, manifest=True, rid="copied-1"):
    directory.mkdir(parents=True, exist_ok=True)
    if manifest:
        (directory / "manifest.json").write_text(json.dumps(
            {"id": directory.name, "name": {"de": "Kopie", "en": "Copy"}, "version": "2026-11", "created": "2026-11-16T10:00:00Z"}))
    S.write_descriptor(directory, {e.name: e for e in entries})
    for p in directory.iterdir():
        old(p)


# ------------------------------------------------------------------ descriptor


def good_entry(**over):
    data = tar_bytes()
    gz = gzip.compress(data, 6, mtime=0)
    e = {"kind": "routing", "bytes": len(data), "sha256": sha(data),
         "storage": {"encoding": "gzip", "bytes": len(gz), "sha256": sha(gz),
                     "parts": [{"file": "routing.tar.gz", "bytes": len(gz), "sha256": sha(gz)}]}}
    e.update(over)
    return e


def test_descriptor_entry_validation():
    entry = S.parse_entry("routing.tar", good_entry())
    assert entry.encoding == "gzip" and entry.stored_name == "routing.tar.gz" and not entry.in_place
    bad = [
        good_entry(kind="map"), good_entry(bytes=0), good_entry(bytes="5"), good_entry(sha256="AB" * 32),
        good_entry(storage=None), {**good_entry(), "storage": {**good_entry()["storage"], "encoding": "zstd"}},
        {**good_entry(), "storage": {**good_entry()["storage"], "bytes": 1}},  # not the sum of the parts
        {**good_entry(), "storage": {**good_entry()["storage"], "parts": []}},
        {**good_entry(), "storage": {**good_entry()["storage"], "parts": [{"file": "routing.tar.gz.001", "bytes": 5, "sha256": "0" * 64}]}},
    ]
    for raw in bad:
        with pytest.raises(S.DescriptorError):
            S.parse_entry("routing.tar", raw)
    ident = {"kind": "map", "bytes": 10, "sha256": "a" * 64,
             "storage": {"encoding": "identity", "bytes": 11, "sha256": "a" * 64,
                         "parts": [{"file": "map.pmtiles", "bytes": 11, "sha256": "a" * 64}]}}
    with pytest.raises(S.DescriptorError):  # identity must store exactly the plain bytes
        S.parse_entry("map.pmtiles", ident)
    two = {**good_entry(), "storage": {"encoding": "gzip", "bytes": 10, "sha256": "b" * 64, "parts": [
        {"file": "routing.tar.gz.001", "bytes": 4, "sha256": "c" * 64}, {"file": "routing.tar.gz.002", "bytes": 6, "sha256": "d" * 64}]}}
    assert len(S.parse_entry("routing.tar", two).parts) == 2
    two["storage"]["parts"][1]["file"] = "routing.tar.gz.003"  # names are consecutive from .001
    with pytest.raises(S.DescriptorError):
        S.parse_entry("routing.tar", two)


def test_read_descriptor_kinds_of_files(tmp_path):
    d = tmp_path / "r"
    d.mkdir()
    assert S.read_descriptor(d).entries == {} and not S.read_descriptor(d).present
    (d / "files.json").write_text(json.dumps({"version": 1, "files": {"map.pmtiles": {"size": 1, "mtime_ns": 1, "sha256": "a" * 64}}}))
    legacy = S.read_descriptor(d)
    assert legacy.legacy and not legacy.foreign and legacy.entries == {}
    assert S.legacy_plain_hashes(d)["map.pmtiles"]["sha256"] == "a" * 64
    (d / "files.json").write_text(json.dumps({"layout": 2, "files": {}}))
    foreign = S.read_descriptor(d)
    assert foreign.foreign and "layout 2" in foreign.problems[0]
    (d / "files.json").write_text(json.dumps({"layout": 1, "files": {"routing.tar": good_entry(), "places.sqlite": {"kind": "x"},
                                                                       "other.bin": {}, "future": 1}}))
    mixed = S.read_descriptor(d)
    assert list(mixed.entries) == ["routing.tar"] and len(mixed.problems) == 1  # the bad entry only; unknown keys ignored
    (d / "files.json").write_bytes(b"x" * (S.MAX_UNPACKED_BYTES and (1 << 20) + 5))
    assert S.read_descriptor(d).foreign  # larger than 1 MiB: unusable, never a crash


def test_part_writer_splits_and_merges_at_the_fat32_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "FAT32_MAX", 100)
    data = bytes(range(256)) * 2  # 512 bytes
    w = S.PartWriter(tmp_path, "routing", "routing.tar.gz", 40)
    for i in range(0, len(data), 77):
        w.write(data[i:i + 77])
    parts, whole = w.finish()
    assert [p.file for _, p in parts][:3] == ["routing.tar.gz.001", "routing.tar.gz.002", "routing.tar.gz.003"]
    assert len(parts) == 13 and all(p.bytes == 40 for _, p in parts[:-1]) and parts[-1][1].bytes == 512 - 12 * 40
    assert b"".join(path.read_bytes() for path, _ in parts) == data and whole == sha(data)
    assert all(p.sha256 == sha(path.read_bytes()) for path, p in parts)
    # a stream that fits the limit ends up as ONE unnumbered file, never as "x.001" alone
    w2 = S.PartWriter(tmp_path, "places", "places.sqlite.gz", 40)
    w2.write(data[:90])
    parts2, whole2 = w2.finish()
    assert len(parts2) == 1 and parts2[0][1].file == "places.sqlite.gz" and parts2[0][0].read_bytes() == data[:90]
    assert parts2[0][1].sha256 == whole2 == sha(data[:90])


def test_verify_paths_failures(tmp_path):
    d = tmp_path
    data = text_blob(4000)
    entry = build_object(d, "routing.tar", data, encoding="gzip")
    S.verify_entry(d, entry)  # fine
    raw = (d / "routing.tar.gz").read_bytes()
    (d / "routing.tar.gz").write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(S.VerifyError):
        S.verify_entry(d, entry)  # same size, different bytes
    # a gzip stream that unpacks to more than recorded (bomb guard), with a matching stored hash
    big = gzip.compress(b"\0" * 1_000_000, 6, mtime=0)
    (d / "routing.tar.gz").write_bytes(big)
    bomb = S.Entry("routing.tar", "routing", 1000, sha(b"\0" * 1000), "gzip", len(big), sha(big),
                   (S.Part("routing.tar.gz", len(big), sha(big)),))
    with pytest.raises(S.VerifyError, match="more bytes"):
        S.verify_entry(d, bomb)
    # trailing garbage after the member, and a cut-off stream
    ok = gzip.compress(data, 6, mtime=0)
    (d / "routing.tar.gz").write_bytes(ok + b"junk")
    e2 = S.Entry("routing.tar", "routing", len(data), sha(data), "gzip", len(ok) + 4, sha(ok + b"junk"),
                 (S.Part("routing.tar.gz", len(ok) + 4, sha(ok + b"junk")),))
    with pytest.raises(S.VerifyError, match="after the end"):
        S.verify_entry(d, e2)
    (d / "routing.tar.gz").write_bytes(ok[:-10])
    e3 = S.Entry("routing.tar", "routing", len(data), sha(data), "gzip", len(ok) - 10, sha(ok[:-10]),
                 (S.Part("routing.tar.gz", len(ok) - 10, sha(ok[:-10])),))
    with pytest.raises(S.VerifyError, match="cut off|incomplete"):
        S.verify_entry(d, e3)


# ------------------------------------------------------------------ conversion of plain files (store worker)


async def test_plain_files_are_stored_gzip_only_and_offered_with_transfer(root, smgr):
    d = make_region(root, "oberpfalz", routing=True, places=True)
    plain = {n: (d / n).read_bytes() for n in ("map.pmtiles", "routing.tar", "places.sqlite")}
    await settle(smgr)
    assert not (d / "routing.tar").exists() and not (d / "places.sqlite").exists()  # compressed-only
    assert (d / "map.pmtiles").read_bytes() == plain["map.pmtiles"]  # maps stay identity, in place
    assert not list(d.glob(".store-*.part")) and not (d / "transfer.json").exists()
    doc = descriptor(d)
    assert doc["layout"] == 1 and doc["writer"].startswith("car_media_hub") and set(doc["files"]) == set(plain)
    for name, entry in doc["files"].items():
        assert entry["sha256"] == sha(plain[name]) and entry["bytes"] == len(plain[name])
    for name, stored in (("routing.tar", "routing.tar.gz"), ("places.sqlite", "places.sqlite.gz")):
        raw = (d / stored).read_bytes()
        st = doc["files"][name]["storage"]
        assert gzip.decompress(raw) == plain[name] and st["encoding"] == "gzip" and st["sha256"] == sha(raw) and st["bytes"] == len(raw)
        assert st["parts"] == [{"file": stored, "bytes": len(raw), "sha256": sha(raw)}]
        assert raw[3] == 0 and raw[4:8] == b"\0\0\0\0"  # no file name, mtime 0
    assert doc["files"]["map.pmtiles"]["storage"]["encoding"] == "identity"
    cat = await catalogue(smgr)
    assert [r["id"] for r in app_parse(cat)] == ["oberpfalz"]  # an old app still sees plain url/bytes/sha256
    files = files_of(cat, "oberpfalz")
    assert "transfer" not in files["map"]
    for kind, name in (("routing", "routing.tar"), ("places", "places.sqlite")):
        raw = (d / f"{name}.gz").read_bytes()
        f = files[kind]
        assert (f["url"], f["bytes"], f["sha256"]) == (f"/api/regions/files/oberpfalz/{name}", len(plain[name]), sha(plain[name]))
        assert f["transfer"] == {"encoding": "gzip", "url": f"/api/regions/files/oberpfalz/{name}.gz", "bytes": len(raw), "sha256": sha(raw)}
    over = (await smgr.overview())["regions"][0]
    assert over["storedBytes"] < over["totalBytes"]
    states = {f["kind"]: f["transfer"] for f in over["files"]}
    assert states["map"]["state"] == "plain" and states["routing"]["state"] == "ready" and states["routing"]["parts"] == 1


async def test_option_off_describes_plain_files_without_compressing(root):
    make_region(root, "plain-1", routing=True, places=True)
    m = await new_mgr(root, store_compressed=False)
    try:
        await settle(m)
        d = root / "plain-1"
        assert (d / "routing.tar").is_file() and not list(d.glob("*.gz"))
        assert all(e["storage"]["encoding"] == "identity" for e in descriptor(d)["files"].values())
        assert all("transfer" not in f for f in files_of(await catalogue(m), "plain-1").values())
    finally:
        await m.stop()


async def test_a_file_that_does_not_compress_is_stored_as_it_is(root, smgr):
    d = make_region(root, "rand-1", routing=True)
    noise = tar_bytes(512) + os.urandom(20000)  # random bytes: gzip keeps >95 %
    (d / "routing.tar").write_bytes(noise)
    old(d / "routing.tar")
    await settle(smgr)
    assert (d / "routing.tar").read_bytes() == noise and not (d / "routing.tar.gz").exists()
    assert descriptor(d)["files"]["routing.tar"]["storage"]["encoding"] == "identity"
    assert "transfer" not in files_of(await catalogue(smgr), "rand-1")["routing"]


async def test_split_at_the_fat32_limit_gzip_and_identity(root, monkeypatch):
    monkeypatch.setattr(S, "FAT32_MAX", 3000)
    d = make_region(root, "big-1")
    routing = tar_bytes(512) + text_blob(20000)
    (d / "routing.tar").write_bytes(routing)
    (d / "map.pmtiles").write_bytes(b"PMTiles\x03" + os.urandom(7000))  # more than FAT32_MAX: split by copy
    mp = (d / "map.pmtiles").read_bytes()
    for n in ("routing.tar", "map.pmtiles"):
        old(d / n)
    m = await new_mgr(root)
    m._storer.part_size = 2048
    try:
        await settle(m)
        doc = descriptor(d)["files"]
        st = doc["routing.tar"]["storage"]
        assert st["encoding"] == "gzip" and len(st["parts"]) >= 3
        assert [p["file"] for p in st["parts"]] == [f"routing.tar.gz.{i:03d}" for i in range(1, len(st["parts"]) + 1)]
        assert all(p["bytes"] <= 2048 for p in st["parts"]) and not (d / "routing.tar.gz").exists()
        assert gzip.decompress(b"".join((d / p["file"]).read_bytes() for p in st["parts"])) == routing  # cat parts | gunzip
        ms = doc["map.pmtiles"]["storage"]
        assert ms["encoding"] == "identity" and [p["file"] for p in ms["parts"]][:2] == ["map.pmtiles.001", "map.pmtiles.002"]
        assert not (d / "map.pmtiles").exists() and b"".join((d / p["file"]).read_bytes() for p in ms["parts"]) == mp
        files = files_of(await catalogue(m), "big-1")
        assert files["routing"]["transfer"]["bytes"] == st["bytes"] and files["map"]["bytes"] == len(mp)
        assert "transfer" not in files["map"]
    finally:
        await m.stop()


async def test_replacing_a_stored_file_by_an_upload_replaces_its_description(root, smgr, tmp_path):
    d = make_region(root, "oberpfalz", routing=True)
    await settle(smgr)
    first = descriptor(d)["files"]["routing.tar"]["sha256"]
    new = tar_bytes(4096, b"new.bin")

    async def chunks():
        yield new

    await smgr.save_upload("oberpfalz", "routing", chunks(), len(new))
    await settle(smgr)
    doc = descriptor(d)["files"]["routing.tar"]
    assert doc["sha256"] == sha(new) != first and doc["storage"]["encoding"] == "gzip" and not (d / "routing.tar").exists()
    assert gzip.decompress((d / "routing.tar.gz").read_bytes()) == new
    # a new map over the identity file in place: its in-place description is dropped before the rename
    big = pmtiles(6000, b"z")

    async def chunks2():
        yield big

    await smgr.save_upload("oberpfalz", "map", chunks2(), len(big))
    await settle(smgr)
    assert descriptor(d)["files"]["map.pmtiles"]["sha256"] == sha(big) and (d / "map.pmtiles").read_bytes() == big


async def test_delete_file_and_region_remove_all_parts_and_the_entry(root, smgr):
    d = make_region(root, "oberpfalz", routing=True, places=True)
    await settle(smgr)
    await smgr.delete_file("oberpfalz", "routing")
    assert not list(d.glob("routing*")) and "routing.tar" not in descriptor(d)["files"]
    with pytest.raises(R.RegionError):
        await smgr.delete_file("oberpfalz", "routing")
    await smgr.delete_region("oberpfalz")
    assert not d.exists()


# ------------------------------------------------------------------ the one-time conversion of what exists today


def legacy_folder(root, rid="old-1", *, sidecar=True):
    """A folder as the previous add-on left it: plain files, the hash cache files.json, sidecar + transfer.json."""
    d = make_region(root, rid, routing=True, places=True)
    names = ("map.pmtiles", "routing.tar", "places.sqlite")
    cache = {n: {"size": (d / n).stat().st_size, "mtime_ns": (d / n).stat().st_mtime_ns, "sha256": sha((d / n).read_bytes())} for n in names}
    (d / "files.json").write_text(json.dumps({"version": 1, "files": cache}))
    if sidecar:
        meta = {}
        for n in ("routing.tar", "places.sqlite"):
            raw = gzip.compress((d / n).read_bytes(), 6, mtime=0)
            (d / f"{n}.gz").write_bytes(raw)
            old(d / f"{n}.gz")
            st = (d / f"{n}.gz").stat()
            meta[f"{n}.gz"] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha(raw), "sourceSha256": cache[n]["sha256"],
                               "sourceSize": cache[n]["size"]}
        (d / "transfer.json").write_text(json.dumps({"version": 1, "files": meta}))
    return d


async def test_conversion_reuses_the_old_sidecar_without_recompressing(root, monkeypatch):
    d = legacy_folder(root)
    before = {n: (d / n).read_bytes() for n in ("routing.tar.gz", "places.sqlite.gz")}
    plain = {n: (d / n).read_bytes() for n in ("routing.tar", "places.sqlite")}
    monkeypatch.setattr(gzip, "GzipFile", lambda *a, **k: pytest.fail("nothing may be compressed again"))
    m = await new_mgr(root)
    try:
        await settle(m)
    finally:
        await m.stop()
    assert not (d / "routing.tar").exists() and not (d / "places.sqlite").exists() and not (d / "transfer.json").exists()
    assert {n: (d / n).read_bytes() for n in before} == before
    doc = descriptor(d)
    assert doc["layout"] == 1 and set(doc["files"]) == {"map.pmtiles", "routing.tar", "places.sqlite"}  # replaced the old cache
    assert doc["files"]["routing.tar"]["sha256"] == sha(plain["routing.tar"])
    assert doc["files"]["routing.tar"]["storage"]["sha256"] == sha(before["routing.tar.gz"])


async def test_conversion_without_sidecars_compresses_and_is_idempotent(root):
    d = legacy_folder(root, sidecar=False)
    plain = (d / "routing.tar").read_bytes()
    m = await new_mgr(root)
    try:
        await settle(m)
        first = (d / "files.json").read_bytes()
        assert gzip.decompress((d / "routing.tar.gz").read_bytes()) == plain and not (d / "routing.tar").exists()
    finally:
        await m.stop()
    m2 = await new_mgr(root)
    m2._hasher.submit = lambda *a: pytest.fail("a converted folder is not hashed or verified again")
    try:
        await settle(m2)
        assert (d / "files.json").read_bytes() == first  # nothing rewritten by a second start
    finally:
        await m2.stop()


async def test_a_sidecar_that_does_not_fit_the_plain_file_is_not_reused(root):
    d = legacy_folder(root)
    other = gzip.compress(tar_bytes(2048, b"zzz"), 6, mtime=0)  # a valid gzip, but not of this routing.tar
    (d / "routing.tar.gz").write_bytes(other)
    meta = json.loads((d / "transfer.json").read_text())
    st = (d / "routing.tar.gz").stat()
    meta["files"]["routing.tar.gz"].update(size=st.st_size, mtime_ns=st.st_mtime_ns, sha256=sha(other))
    (d / "transfer.json").write_text(json.dumps(meta))
    plain = (d / "routing.tar").read_bytes()
    m = await new_mgr(root)
    try:
        await settle(m)
    finally:
        await m.stop()
    assert gzip.decompress((d / "routing.tar.gz").read_bytes()) == plain  # compressed from the plain file instead


async def test_crash_leftovers_a_plain_file_next_to_its_verified_copy_and_temps(root):
    d = make_region(root, "crash-1", routing=True)
    m = await new_mgr(root)
    try:
        await settle(m)
        plain = gzip.decompress((d / "routing.tar.gz").read_bytes())
    finally:
        await m.stop()
    (d / "routing.tar").write_bytes(plain)  # crash after the descriptor, before the plain file was deleted
    old(d / "routing.tar")
    (d / ".store-routing-deadbeef.001.part").write_bytes(b"half")  # a temp of an interrupted build
    m2 = await new_mgr(root)
    try:
        assert not (d / ".store-routing-deadbeef.001.part").exists()  # removed at the start
        await settle(m2)
        assert not (d / "routing.tar").exists() and (d / "routing.tar.gz").is_file()
        assert "transfer" in files_of(await catalogue(m2), "crash-1")["routing"]
    finally:
        await m2.stop()


async def test_the_plain_file_stays_when_the_stored_copy_fails_its_check(root, monkeypatch):
    d = make_region(root, "safe-1", routing=True)
    plain = (d / "routing.tar").read_bytes()
    real = S.verify_paths

    def broken(paths, entry, **kw):
        raise S.VerifyError("simulated")

    monkeypatch.setattr(S, "verify_paths", broken)
    m = await new_mgr(root)
    try:
        for _ in range(40):
            m.invalidate()
            await m.rescan()
            await asyncio.sleep(0.05)
        assert (d / "routing.tar").read_bytes() == plain  # never deleted unless the stored copy was verified
        assert not (d / "routing.tar.gz").exists() and not list(d.glob(".store-*.part"))
    finally:
        await m.stop()
    monkeypatch.setattr(S, "verify_paths", real)


# ------------------------------------------------------------------ a folder built elsewhere (tool / USB / other add-on)


async def test_copied_in_folder_is_verified_then_offered_and_served(root, tmp_path, monkeypatch):
    monkeypatch.setattr(S, "FAT32_MAX", 4000)
    src = tmp_path / "stick" / "copied-1"
    routing, places = tar_bytes(8192) + text_blob(9000), sqlite_bytes(4096)
    entries = [build_object(src, "map.pmtiles", pmtiles(6000, b"m"), encoding="identity"),
               build_object(src, "routing.tar", routing, encoding="gzip", part_size=2000),  # split on purpose: readers take any size
               build_object(src, "places.sqlite", places, encoding="gzip")]
    write_folder(src, entries)
    shutil.copytree(src, root / "copied-1")  # copy-paste into the share
    for p in (root / "copied-1").iterdir():
        old(p)
    m = await new_mgr(root)
    client = await sync_client(m, tmp_path)
    try:
        await settle(m)
        cat = await catalogue(m)
        files = files_of(cat, "copied-1")
        assert files["routing"]["transfer"]["bytes"] == entries[1].storage_bytes and files["routing"]["sha256"] == sha(routing)
        # the stored stream: all parts as one, ETag = stored sha, a range across a part boundary
        url = "/api/regions/files/copied-1/routing.tar.gz"
        full = await client.get(url, headers=AUTH)
        raw = await full.read()
        assert full.status == 200 and gzip.decompress(raw) == routing and full.headers["ETag"] == f'"{entries[1].storage_sha256}"'
        assert len(entries[1].parts) >= 2 and len(raw) == entries[1].storage_bytes
        cut = entries[1].parts[0].bytes
        rng = await client.get(url, headers={**AUTH, "Range": f"bytes={cut - 5}-{cut + 9}", "If-Range": full.headers["ETag"]})
        assert rng.status == 206 and await rng.read() == raw[cut - 5: cut + 10]
        assert rng.headers["Content-Range"] == f"bytes {cut - 5}-{cut + 9}/{len(raw)}"
        tail = await client.get(url, headers={**AUTH, "Range": "bytes=-7"})
        assert tail.status == 206 and await tail.read() == raw[-7:]
        head = await client.head(url, headers=AUTH)
        assert head.status == 200 and int(head.headers["Content-Length"]) == len(raw)
        # the identity map and parts / descriptor names are not served
        mp = await client.get("/api/regions/files/copied-1/map.pmtiles", headers=AUTH)
        assert mp.status == 200 and await mp.read() == pmtiles(6000, b"m")
        for bad in ("routing.tar.gz.001", "files.json", "map.pmtiles.gz", "places.sqlite.001"):
            assert (await client.get(f"/api/regions/files/copied-1/{bad}", headers=AUTH)).status == 404
    finally:
        await client.close()
        await m.stop()


async def test_split_identity_map_is_served_as_one_plain_file(root, tmp_path, monkeypatch):
    monkeypatch.setattr(S, "FAT32_MAX", 4000)
    src = root / "split-1"
    data = b"PMTiles\x03" + os.urandom(5000)
    entries = [build_object(src, "map.pmtiles", data, encoding="identity", part_size=1500)]
    assert len(entries[0].parts) == 4 and entries[0].parts[0].file == "map.pmtiles.001"
    write_folder(src, entries)
    m = await new_mgr(root)
    client = await sync_client(m, tmp_path)
    try:
        await settle(m)
        resp = await client.get("/api/regions/files/split-1/map.pmtiles", headers=AUTH)
        assert resp.status == 200 and await resp.read() == data and resp.headers["ETag"] == f'"{sha(data)}"'
        rng = await client.get("/api/regions/files/split-1/map.pmtiles", headers={**AUTH, "Range": "bytes=1400-4600"})
        assert rng.status == 206 and await rng.read() == data[1400:4601]
        assert files_of(await catalogue(m), "split-1")["map"]["bytes"] == len(data)
    finally:
        await client.close()
        await m.stop()


async def test_a_copy_in_progress_is_not_offered_and_a_damaged_one_is_reported_not_deleted(root, tmp_path, monkeypatch):
    monkeypatch.setattr(S, "FAT32_MAX", 3000)
    src = root / "dmg-1"
    routing = tar_bytes(8192) + text_blob(6000)
    e_map = build_object(src, "map.pmtiles", pmtiles(), encoding="identity")
    e_rt = build_object(src, "routing.tar", routing, encoding="gzip", part_size=1500)
    write_folder(src, [e_map, e_rt])
    # (1) a missing part: incomplete, not offered, the region (its map) is still fine
    part2 = src / e_rt.parts[1].file
    saved = part2.read_bytes()
    part2.unlink()
    m = await new_mgr(root)
    try:
        regions = await m.rescan()
        assert "routing" not in regions[0].files and any("incomplete" in p for p in regions[0].problems)
        # (2) same size, flipped byte: verified as damaged, never offered or served, nothing deleted
        part2.write_bytes(saved[:-1] + bytes([saved[-1] ^ 0xFF]))
        old(part2)
        for _ in range(60):
            m.invalidate()
            regions = await m.rescan()
            if any("damaged" in p for p in regions[0].problems):
                break
            await asyncio.sleep(0.05)
        assert any("routing.tar" in p and "damaged" in p for p in regions[0].problems)
        assert "routing" not in files_of(await catalogue(m), "dmg-1") or "transfer" not in files_of(await catalogue(m), "dmg-1")["routing"]
        client = await sync_client(m, tmp_path)
        try:
            assert (await client.get("/api/regions/files/dmg-1/routing.tar.gz", headers=AUTH)).status in (404, 503)
        finally:
            await client.close()
        assert all((src / p.file).exists() for p in e_rt.parts)  # nothing was deleted
        assert (await m.overview())["regions"][0]["problems"]
    finally:
        await m.stop()


async def test_a_wrong_plain_hash_in_the_descriptor_marks_the_file_damaged(root):
    src = root / "lie-1"
    data = tar_bytes(4096)
    e = build_object(src, "routing.tar", data, encoding="gzip")
    e = S.Entry(e.name, e.kind, e.bytes, sha(b"other"), e.encoding, e.storage_bytes, e.storage_sha256, e.parts)  # the unpacked data differs
    write_folder(src, [e, build_object(src, "map.pmtiles", pmtiles(), encoding="identity")])
    m = await new_mgr(root)
    try:
        for _ in range(60):
            m.invalidate()
            regions = await m.rescan()
            if any("damaged" in p for p in regions[0].problems):
                break
            await asyncio.sleep(0.05)
        assert any("damaged" in p for p in regions[0].problems) and "routing" not in regions[0].files
    finally:
        await m.stop()


async def test_a_copied_cache_does_not_vouch_for_a_copied_folder(root, tmp_path, monkeypatch):
    first = tmp_path / "share1"
    make_region(first, "dup-1", routing=True)
    m = await new_mgr(first)
    try:
        await settle(m)
    finally:
        await m.stop()
    shutil.copytree(first / "dup-1", root / "dup-1")  # includes .store-cache.json: new inodes, so it does not match
    for p in (root / "dup-1").iterdir():
        old(p)
    monkeypatch.setattr(R.HashWorker, "submit", lambda *a: None)  # no worker: the files stay unverified
    m2 = await new_mgr(root)
    try:
        regions = await m2.rescan()
        assert all(f.sha256 is None for f in regions[0].files.values())
        assert json.loads(await m2.catalogue_body())["regions"][0]["state"] == "hashing"
    finally:
        await m2.stop()


async def test_foreign_layout_ignores_the_folders_files(root):
    d = make_region(root, "future-1")
    (d / "files.json").write_text(json.dumps({"layout": 9, "files": {}}))
    m = await new_mgr(root)
    try:
        regions = await m.rescan()
        assert regions[0].files == {} and any("layout 9" in p for p in regions[0].problems)
        assert (d / "map.pmtiles").exists() and json.loads((d / "files.json").read_text())["layout"] == 9  # untouched
    finally:
        await m.stop()


# ------------------------------------------------------------------ grouped routing in the folder


async def test_grouped_routing_is_served_from_the_provider_folder_with_transfer(root, smgr):
    make_region(root, "a-north", routing=True, group="nord")
    make_region(root, "b-south", routing=False, group="nord")
    await settle(smgr)
    by = {r["id"]: r for r in (await catalogue(smgr))["regions"]}
    a, b = by["a-north"]["files"][1], by["b-south"]["files"][1]
    assert a["name"] == b["name"] == f"nord-{a['sha256'][:8]}-tiles.tar"
    assert a["transfer"] == b["transfer"] and a["transfer"]["url"] == "/api/regions/files/a-north/routing.tar.gz"
    assert (await smgr.overview())["regions"][1]["files"][1]["present"] is False  # the member has no routing file of its own


# ------------------------------------------------------------------ plain files on demand for older apps


async def test_old_app_asks_for_the_plain_file_503_then_200(root, tmp_path):
    d = make_region(root, "oberpfalz", routing=True)
    plain = (d / "routing.tar").read_bytes()
    m = await new_mgr(root)
    client = await sync_client(m, tmp_path)
    url = "/api/regions/files/oberpfalz/routing.tar"
    try:
        await settle(m)
        assert not (d / "routing.tar").exists() and not (root.parent / "plain-cache" / "oberpfalz").exists()
        first = await client.get(url, headers={**AUTH, "Accept-Encoding": "identity"})
        assert first.status == 503 and first.headers["Retry-After"] == "30" and (await first.json())["error"] == "plain_preparing"
        for _ in range(100):
            await asyncio.sleep(0.05)
            resp = await client.get(url, headers=AUTH)
            if resp.status == 200:
                break
        assert resp.status == 200 and await resp.read() == plain and resp.headers["ETag"] == f'"{sha(plain)}"'
        rng = await client.get(url, headers={**AUTH, "Range": "bytes=100-199", "If-Range": resp.headers["ETag"]})
        assert rng.status == 206 and await rng.read() == plain[100:200]
        assert (root.parent / "plain-cache" / "oberpfalz" / "routing.tar").is_file()
        assert not (d / "routing.tar").exists()  # the share still holds only the compressed form
        # the catalogue is the same for the old app: plain url/bytes/sha256
        f = files_of(await catalogue(m), "oberpfalz")["routing"]
        assert f["url"] == url and f["sha256"] == sha(plain)
    finally:
        await client.close()
        await m.stop()
    m2 = await new_mgr(root)  # the cache does not survive a restart
    await m2.stop()
    assert not (root.parent / "plain-cache").exists()


async def test_plain_on_demand_off_is_a_clean_error(root, tmp_path):
    make_region(root, "oberpfalz", routing=True)
    m = await new_mgr(root, plain_on_demand=False)
    client = await sync_client(m, tmp_path)
    try:
        await settle(m)
        resp = await client.get("/api/regions/files/oberpfalz/routing.tar", headers=AUTH)
        body = await resp.json()
        assert resp.status == 503 and body["error"] == "plain_unavailable" and "Retry-After" not in resp.headers
        gz = await client.get("/api/regions/files/oberpfalz/routing.tar.gz", headers=AUTH)
        assert gz.status == 200  # the new app is not affected
    finally:
        await client.close()
        await m.stop()


async def test_plain_cache_eviction_ttl_replace_and_size(root, tmp_path):
    clock = {"t": time.time()}
    d = make_region(root, "oberpfalz", routing=True, places=True)
    m = await new_mgr(root, plain_ttl_s=100.0)
    m._plain._clock = lambda: clock["t"]
    try:
        await settle(m)
        entry = S.read_descriptor(d).entries["routing.tar"]
        for _ in range(100):
            state, path = m._plain.lookup("oberpfalz", "routing.tar", entry)
            if state == "ready":
                break
            await asyncio.sleep(0.05)
        assert state == "ready" and path.is_file()
        clock["t"] += 50
        m._plain.sweep()
        assert path.is_file()  # within the TTL
        clock["t"] += 200
        m._plain.sweep()
        assert not path.exists() and not (root.parent / "plain-cache" / "oberpfalz").exists()
        # unpack again, then delete the file: the copy goes with it
        for _ in range(100):
            state, path = m._plain.lookup("oberpfalz", "routing.tar", entry)
            if state == "ready":
                break
            await asyncio.sleep(0.05)
        await m.delete_file("oberpfalz", "routing")
        assert not path.exists()
        # a cache smaller than the file: unavailable, nothing is written
        m._plain.max_bytes = 10
        e2 = S.read_descriptor(d).entries["places.sqlite"]
        assert m._plain.lookup("oberpfalz", "places.sqlite", e2)[0] == "unavailable"
    finally:
        await m.stop()


# ------------------------------------------------------------------ chargers descriptor


def test_charger_descriptor_is_written_and_valid(tmp_path):
    from car_media_hub import resources_api as RA

    folder = tmp_path / ".resources" / "chargers"
    folder.mkdir(parents=True)
    data = b"SQLite format 3\0" + b"x" * 300
    (folder / "chargers-de.sqlite").write_bytes(data)
    RA.build_manifest(tmp_path, {})
    doc = json.loads((folder / "files.json").read_text())
    entry = doc["files"]["chargers-de.sqlite"]
    assert doc["layout"] == 1 and entry["kind"] == "chargers" and entry["sha256"] == sha(data) and entry["storage"]["encoding"] == "identity"
    desc = S.read_descriptor(folder, charger=True)
    assert desc.entries["chargers-de.sqlite"].bytes == len(data) and not desc.problems
    mtime = (folder / "files.json").stat().st_mtime_ns
    RA.build_manifest(tmp_path, {})
    assert (folder / "files.json").stat().st_mtime_ns == mtime  # rewritten only when it changes
