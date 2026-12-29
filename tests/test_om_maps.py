"""Organic Maps .mwm files: store, assignment, CDN import, upload, catalogue keys, serving, retention, device field."""
from __future__ import annotations

import asyncio
import hashlib
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import om_maps as om
from car_media_hub import regions as R
from car_media_hub import regions_import
from car_media_hub.regions_web import register_region_pages

from test_regions import ADMIN, AUTH, make_region, sync_client, wait_hashed

UP = "Germany_Free State of Bavaria_Upper Palatinate"
MF = "Germany_Free State of Bavaria_Middle Franconia"
FILES = {"World": b"w" * 3000, "WorldCoasts": b"c" * 2000, UP: b"u" * 5000, MF: b"m" * 4000}


def countries(version):
    leaf = lambda i: {"id": i, "s": len(FILES[i]), "h": "x", "affiliations": ["Bayern"] if i.startswith("Germany") else []}
    tree = [leaf("World"), leaf("WorldCoasts"), {"id": "Germany", "g": [leaf(UP), leaf(MF)]}]
    return json.dumps({"v": version, "id": "Countries", "g": tree}).encode()


class Cdn:
    def __init__(self):
        self.requests, self.broken, self.data = [], set(), dict(FILES)
        self.version = 261222

    async def handle(self, request):
        path = request.match_info["tail"]
        self.requests.append((path, request.headers.get("Range")))
        if path == "release":
            return web.json_response({"tag_name": "2026.12.26-2"})
        if path.startswith("tag/"):
            return web.Response(body=countries(self.version))
        version, name = path.split("/")
        if name == "countries.json":
            return web.Response(body=countries(int(version)))
        body = self.data[name.removesuffix(".mwm")]
        headers = {"ETag": '"abc"'}
        rng = request.headers.get("Range")
        if name in self.broken:  # half of it, then the connection ends
            self.broken.discard(name)
            resp = web.StreamResponse(headers=headers)
            resp.content_length = len(body)
            await resp.prepare(request)
            await resp.write(body[: len(body) // 2])
            await asyncio.sleep(0.3)
            request.transport.close()
            return resp
        if rng:
            start = int(rng[6:-1])
            headers["Content-Range"] = f"bytes {start}-{len(body) - 1}/{len(body)}"
            return web.Response(status=206, body=body[start:], headers=headers)
        return web.Response(body=body, headers=headers)


@pytest.fixture
async def cdn():
    fake = Cdn()
    app = web.Application()
    app.router.add_get("/{tail:.*}", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.base = str(server.make_url("")).rstrip("/")
    yield fake
    await server.close()


@pytest.fixture
def root(tmp_path):
    return tmp_path / "regions"


def use(manager, cdn):
    manager.om.cdn_base = cdn.base
    manager.om.release_url = cdn.base + "/release"
    manager.om.tag_url = cdn.base + "/tag/{tag}"


@pytest.fixture
async def mgr(root, cdn):
    policy = regions_import.ImportPolicy(require_https=False, check_hosts=False)
    m = R.RegionManager(root, 1024 * 1024, min_free=0, import_policy=policy, import_retry_delays=(0.01, 0.01))
    use(m, cdn)
    make_region(root)
    await m.start()
    await wait_hashed(m)
    yield m
    await m.stop()


@pytest.fixture
async def api(mgr, tmp_path):
    client = await sync_client(mgr, tmp_path)
    yield client
    await client.close()


@pytest.fixture
async def admin(mgr):
    app = web.Application()
    register_region_pages(app, mgr)
    client = TestClient(TestServer(app))
    await client.start_server()
    yield client
    await client.close()


async def settle(store):
    for _ in range(500):
        if not any(j["state"] in ("queued", "running") for j in store.jobs.values()):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("downloads did not finish")


async def fetch(mgr, version=261202, ids=(UP,)):
    await mgr.om.assign("oberpfalz", list(ids), version)
    await mgr.om.download(version)
    await settle(mgr.om)


async def catalogue(api, query=""):
    resp = await api.get("/api/regions/catalogue" + query, headers=AUTH)
    assert resp.status == 200
    return await resp.json()


async def test_import_verifies_and_resumes(mgr, cdn, root):
    cdn.broken.add(f"{UP}.mwm")
    await fetch(mgr)
    assert mgr.om.jobs == {}
    assert set(mgr.om.ready(261202)) == {"World", "WorldCoasts", UP}
    assert mgr.om.ready(261202)[UP]["sha256"] == hashlib.sha256(FILES[UP]).hexdigest()
    assert (root / ".om" / "261202" / f"{UP}.mwm").read_bytes() == FILES[UP]
    assert [r for p, r in cdn.requests if p.endswith(f"{UP}.mwm")] == [None, "bytes=2500-"]
    assert not list((root / ".om" / "261202").glob(".*.part*"))


async def test_wrong_size_on_the_server_is_refused(mgr, cdn):
    cdn.data[UP] = b"u" * 4999
    await fetch(mgr)
    assert UP not in mgr.om.ready(261202)
    assert mgr.om.jobs[(261202, UP)]["state"] == "failed"


async def test_catalogue_keys_only_for_a_new_app(mgr, api):
    before = await catalogue(api)
    await fetch(mgr)
    old = await catalogue(api)
    old.pop("generatedAt"), before.pop("generatedAt")
    assert old == before  # an old app sees no change at all
    doc = await catalogue(api, "?om=261202")
    assert [f["kind"] for f in doc["regions"][0]["files"]] == ["map"]
    block = doc["regions"][0]["om"]
    assert block["version"] == 261202 and block["files"] == [{
        "id": UP, "url": "/api/regions/om/261202/Germany_Free%20State%20of%20Bavaria_Upper%20Palatinate.mwm",
        "bytes": 5000, "sha256": hashlib.sha256(FILES[UP]).hexdigest()}]
    assert [f["id"] for f in doc["omWorld"]["files"]] == ["World", "WorldCoasts"]
    for bad in ("?om=abc", "?om=261101", "?om=1"):
        doc = await catalogue(api, bad)
        assert "omWorld" not in doc and "om" not in doc["regions"][0]


async def test_region_without_pmtiles_is_listed_for_its_om_files(mgr, api, root):
    make_region(root, "mittelfranken", map_=False, places=True)
    make_region(root, "nomap", map_=False, places=True)  # neither a map file nor om.json: not listed
    await wait_hashed(mgr)
    await mgr.om.assign("mittelfranken", [MF], 261202)
    await mgr.om.download(261202)
    await settle(mgr.om)
    doc = await catalogue(api, "?om=261202")
    by_id = {r["id"]: r for r in doc["regions"]}
    assert "nomap" not in by_id
    assert [f["kind"] for f in by_id["mittelfranken"]["files"]] == ["places"]  # an older app skips it: no "map"
    assert [f["id"] for f in by_id["mittelfranken"]["om"]["files"]] == [MF]
    assert (root / "oberpfalz" / "map.pmtiles").is_file()
    assert [f["kind"] for f in by_id["oberpfalz"]["files"]] == ["map"]  # older apps go on as before


async def test_older_version_is_served_never_a_newer_one(mgr, api):
    await fetch(mgr, 261102)
    await fetch(mgr, 261222)
    doc = await catalogue(api, "?om=261202")
    assert doc["omWorld"]["version"] == doc["regions"][0]["om"]["version"] == 261102
    await mgr.om.assign("oberpfalz", [UP, MF], 261222)  # not downloaded in any version: no "om"
    doc = await catalogue(api, "?om=261222")
    assert "om" not in doc["regions"][0] and doc["omWorld"]["version"] == 261222


async def test_serving(mgr, api, root):
    await fetch(mgr)
    url = (await catalogue(api, "?om=261202"))["regions"][0]["om"]["files"][0]["url"]
    from yarl import URL

    url = URL(url, encoded=True)
    resp = await api.get(url, headers=AUTH)
    assert resp.status == 200 and await resp.read() == FILES[UP]
    etag = resp.headers["ETag"]
    assert etag == f'"{hashlib.sha256(FILES[UP]).hexdigest()}"' and resp.headers["X-Max-Streams"]
    resp = await api.get(url, headers={**AUTH, "Range": "bytes=10-19", "If-Range": etag})
    assert resp.status == 206 and await resp.read() == FILES[UP][10:20]
    assert (await api.head(url, headers=AUTH)).headers["Content-Length"] == "5000"
    assert (await api.get(url)).status == 401
    for bad in ("261202/countries.json", "261202/index.json", "261202/%2E%2E%2Fom.json", "261202/..%2F..%2Fx.mwm",
                "261102/World.mwm", "261202/Nowhere.mwm", f"261202/{MF}.mwm"):
        assert (await api.get(URL("/api/regions/om/" + bad.replace(" ", "%20"), encoded=True), headers=AUTH)).status == 404, bad
    (root / ".om" / "261202" / f"{UP}.mwm").write_bytes(b"z" * 5000)  # changed behind the add-on's back
    assert (await api.get(url, headers=AUTH)).status == 404


async def test_page_api_assign_upload_delete(mgr, admin, cdn, root):
    post = lambda url, doc: admin.post(url, json=doc, headers=ADMIN)
    listed = await (await post("/regions/api/om/261202/countries", {})).json()
    assert [c["id"] for c in listed["countries"]] == [MF, UP, "World", "WorldCoasts"]
    assert (await post("/regions/api/oberpfalz/om", {"countries": ["Nowhere"]})).status == 400
    assert (await post("/regions/api/oberpfalz/om", {"countries": [UP, "World"]})).status == 200
    assert json.loads((root / "oberpfalz" / "om.json").read_text()) == {"countries": [UP]}
    head = {"X-Requested-With": "car-media-hub"}
    url = "/regions/api/om/261102/upload/"
    assert (await admin.put(url + "countries.json", data=countries(261202), headers=head)).status == 415
    assert (await admin.put(url + "countries.json", data=countries(261102), headers=head)).status == 200
    assert (await admin.put(url + "World.mwm", data=b"short", headers=head)).status == 415
    assert (await admin.put(url + "Other.mwm", data=b"x", headers=head)).status == 404
    assert (await admin.put(url + "World.mwm", data=FILES["World"], headers=head)).status == 200
    listing = await (await admin.get("/regions/api/list", headers=head)).json()
    assert listing["om"]["assignments"] == {"oberpfalz": [UP]}
    assert listing["om"]["versions"][0]["files"] == [{"id": "World", "bytes": 3000}]
    assert (await post("/regions/api/om/261102/delete", {})).status == 200
    assert not (root / ".om" / "261102").exists()
    assert (await post("/regions/api/oberpfalz/om", {"countries": []})).status == 200
    assert not (root / "oberpfalz" / "om.json").exists()


async def test_retention_and_device_field(mgr, api, root):
    for version in (261102, 261202, 261222):
        await fetch(mgr, version)
    report = {"deviceId": "abcdef0123456789", "regions": [
        {"id": "oberpfalz", "state": "installed", "om": {"version": 261202, "files": {UP: "0" * 16}}}]}
    post = lambda: api.post("/api/regions/devices/report", json=report, headers=AUTH)
    await catalogue(api, "?om=261202")
    assert (await post()).status == 200
    assert mgr.om.versions() == [261202, 261222]  # 261102 is used by nobody any more
    assert (await mgr.devices_public())[0]["regions"][0]["om"] == report["regions"][0]["om"]
    report["regions"][0]["om"] = "nonsense"
    assert (await post()).status == 200
    assert "om" not in (await mgr.devices_public())[0]["regions"][0]


async def test_queue_survives_a_restart(mgr, root, cdn):
    await mgr.om.assign("oberpfalz", [UP], 261202)
    mgr.om._kick = lambda: None
    await mgr.om.download(261202)
    again = om.OmStore(mgr)
    again.cdn_base = cdn.base
    await again.start()
    await settle(again)
    await again.stop()
    assert set(again.ready(261202)) == {"World", "WorldCoasts", UP}


async def test_newer_version_is_announced_once(mgr):
    said = []

    async def say(text):
        said.append(text)

    mgr.om.on_update = say
    await fetch(mgr)
    assert await mgr.om.check_newest() == 261222
    assert await mgr.om.check_newest() == 261222
    assert len(said) == 1 and (await mgr.om.overview())["newest"] == 261222


def test_cdn_address_is_https_on_the_organic_maps_host():
    assert om.CDN_BASE == "https://cdn.organicmaps.app/maps"
    assert regions_import.check_url_syntax(om.CDN_BASE + "/261202/World.mwm", regions_import.ImportPolicy())
