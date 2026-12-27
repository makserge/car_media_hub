"""EV settings the app really sends, the size of the music listing, and passing trouble (DNS outage, busy server, disk read
error) that must not end an import or mark a stored file as damaged."""
from __future__ import annotations

import asyncio
import errno
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from car_media_hub import netguard
from car_media_hub import regions as R
from car_media_hub import regions_store as S
from car_media_hub.ev_settings import MAX_NAME, InvalidSettings, validate_settings
from car_media_hub.regions_import import ImportPolicy
from test_regions import pmtiles, root  # noqa: F401  (root is a fixture)
from test_regions_store import build_object, text_blob, write_folder
from test_sync_ranges import AUTH, start

LOCAL = ImportPolicy(require_https=False, check_hosts=False)


# ------------------------------------------------------------------ EV settings


@pytest.mark.parametrize("vehicle", ["id3_45", "id3_58", "id3_77"])  # EvVehicleChoice of the app
def test_every_vehicle_preset_of_the_app_is_accepted(vehicle):
    validate_settings({"vehicle": vehicle, "battery": {"choice": vehicle}})


def test_custom_battery_range_is_the_one_of_the_app():
    for kwh in (1, 1.0, 15, 200, 999):
        validate_settings({"battery": {"custom_kwh": kwh}})
    for kwh in (0, 0.5, 1000):
        with pytest.raises(InvalidSettings):
            validate_settings({"battery": {"custom_kwh": kwh}})


def test_removal_stamp_of_an_operator_with_a_long_name():
    validate_settings({"updated": {"del:Stadtwerke Schwäbisch Hall GmbH": 1, "del:" + "x" * MAX_NAME: 1}})
    with pytest.raises(InvalidSettings):
        validate_settings({"updated": {"del:" + "x" * (MAX_NAME + 1): 1}})


# ------------------------------------------------------------------ music listing


async def test_music_listing_is_utf8_not_escaped(tmp_path):
    name = "Кино/Группа крови \U0001f3b8.mp3"
    client, _, _ = await start(tmp_path, {name: b"x"})
    try:
        resp = await client.get("/api/v1/files", headers=AUTH)
        raw = await resp.read()
        assert resp.status == 200 and resp.charset == "utf-8"
        assert name.encode("utf-8") in raw and b"\\u" not in raw
        assert json.loads(raw)[0]["name"] == name
    finally:
        await client.close()


# ------------------------------------------------------------------ imports


@pytest.fixture
async def origin():
    """A server that answers with the queued ``statuses`` first, then with the file (Range is supported)."""
    data = pmtiles(200_000)
    state = {"statuses": [], "calls": 0}

    async def serve(request):
        state["calls"] += 1
        if state["statuses"]:
            return web.Response(status=state["statuses"].pop(0))
        begin = request.http_range.start or 0
        if begin >= len(data):
            return web.Response(status=416, headers={"Content-Range": f"bytes */{len(data)}"})
        headers = {"ETag": '"v1"'}
        if begin:
            headers["Content-Range"] = f"bytes {begin}-{len(data) - 1}/{len(data)}"
        return web.Response(status=206 if begin else 200, body=data[begin:], headers=headers)

    app = web.Application()
    app.router.add_get("/map", serve)
    server = TestServer(app)
    await server.start_server()
    yield server, data, state
    await server.close()


async def run_import(root, url, policy=LOCAL, delays=(0.0, 0.0)):
    m = R.RegionManager(root, 1 << 24, min_free=0, import_policy=policy, import_retry_delays=delays)
    await m.start()
    try:
        await m.create_region("imp-1", {"name": "x"})
        task = m.start_import("imp-1", "map", url)
        await asyncio.wait_for(asyncio.gather(task.job, return_exceptions=True), 15)
        return task
    finally:
        await m.stop()


async def test_import_survives_a_dns_outage(root, origin, monkeypatch):
    server, data, _ = origin
    calls = []

    async def resolver(host, port):
        calls.append(host)
        raise OSError("Temporary failure in name resolution")

    monkeypatch.setattr(netguard.resolve_public, "__defaults__", (resolver,))

    async def resolve(host, port):
        if len(calls) < 2:
            return await ImportPolicy().resolve(host, port)  # the production rule, DNS is down
        return "127.0.0.1"

    policy = ImportPolicy(require_https=False, resolve=resolve)
    task = await run_import(root, f"http://maps.example.com:{server.port}/map", policy)
    assert task.state == "done", task.error
    assert len(calls) == 2 and (root / "imp-1" / "map.pmtiles").read_bytes() == data


async def test_import_that_ends_in_a_dns_outage_is_kept_for_the_next_start(root, monkeypatch):
    async def resolver(host, port):
        raise OSError("down")

    monkeypatch.setattr(netguard.resolve_public, "__defaults__", (resolver,))
    task = await run_import(root, "https://maps.example.com/map", ImportPolicy(), delays=())
    assert task.state == "failed" and task.keep and "could not be resolved" in task.error


async def test_import_from_a_name_that_points_inside_is_still_final(root, monkeypatch):
    calls = []

    async def resolver(host, port):
        calls.append(host)
        return ["10.0.0.7"]

    monkeypatch.setattr(netguard.resolve_public, "__defaults__", (resolver,))
    task = await run_import(root, "https://maps.example.com/map", ImportPolicy())
    assert task.state == "failed" and not task.keep and "refused" in task.error and len(calls) == 1


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503])
async def test_import_retries_a_temporary_http_error(root, origin, status):
    server, data, state = origin
    state["statuses"] = [status, status]
    task = await run_import(root, str(server.make_url("/map")))
    assert task.state == "done", task.error
    assert state["calls"] == 3 and (root / "imp-1" / "map.pmtiles").read_bytes() == data


@pytest.mark.parametrize("status", [403, 404, 410])
async def test_import_does_not_retry_a_final_http_error(root, origin, status):
    server, _, state = origin
    state["statuses"] = [status]
    task = await run_import(root, str(server.make_url("/map")))
    assert task.state == "failed" and not task.keep and state["calls"] == 1


async def test_import_of_a_part_that_is_complete_already(root, origin):
    """The connection broke after the last byte: the server answers 416 to the resume request."""
    server, data, _ = origin
    url = str(server.make_url("/map"))
    m = R.RegionManager(root, 1 << 24, min_free=0, import_policy=LOCAL, import_retry_delays=())
    await m.start()
    try:
        await m.create_region("imp-1", {"name": "x"})
        d = root / "imp-1"
        (d / ".import-map.part").write_bytes(data)
        (d / ".import-map.json").write_text(json.dumps(
            {"url": R.hashlib.sha256(url.encode()).hexdigest(), "etag": '"v1"', "synced": len(data)}))
        task = m.start_import("imp-1", "map", url)
        await asyncio.wait_for(asyncio.gather(task.job, return_exceptions=True), 15)
        assert task.state == "done", task.error
        assert (d / "map.pmtiles").read_bytes() == data
        assert json.loads((d.parent / ".sources" / f"{d.name}.map.json").read_text())["etag"] == '"v1"'
    finally:
        await m.stop()


# ------------------------------------------------------------------ verification of stored files


async def verify_until_idle(mgr):
    mgr.invalidate()
    await mgr.rescan()
    while mgr._hasher.busy():
        await asyncio.sleep(0.02)
    mgr.invalidate()
    return (await mgr.rescan())[0]


async def test_read_error_during_verification_does_not_mark_the_file_damaged(root, monkeypatch):
    d = root / "copied-1"
    entry = build_object(d, "routing.tar", text_blob(4000), encoding="gzip")
    write_folder(d, [entry])
    real, reads = S.open_read, []

    def broken(path):
        reads.append(path)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(S, "open_read", broken)
    m = R.RegionManager(root, 1 << 24, min_free=0)
    await m.start()
    try:
        region = await verify_until_idle(m)
        assert region.problems == [] and region.files["routing"].sha256 is None  # not verified, not damaged
        assert S.read_cache(d)["stored"] == {}
        await verify_until_idle(m)
        assert len(reads) == 1  # a failing disk is not read again at once
        monkeypatch.setattr(S, "open_read", real)  # the disk is fine again and the pause is over
        m._hasher._retry_at.clear()
        region = await verify_until_idle(m)
        assert region.files["routing"].sha256 == entry.sha256
    finally:
        await m.stop()
