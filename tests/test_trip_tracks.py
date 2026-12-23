"""0.0.13: a trip's track survives the whole chain (POST -> SQLite -> API -> trip page / overview) and a re-send without it."""
import html
import json
import re

import pytest
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import trips_web
from car_media_hub.db import Database
from car_media_hub.sync import LibraryIndex, create_sync_app

TOKEN = "t" * 24
AUTH = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
TID = "6f1c9d0e-7b6e-4f6e-9d1a-2c3b4d5e6f70"


class State:
    def get_state(self, key):
        return None


def track(n=300):
    # a bent route: north, then east (a straight line would hide a lost middle)
    pts = [(50.0 + i * 0.0003, 8.0) for i in range(n // 2)]
    pts += [(pts[-1][0], 8.0 + i * 0.0004) for i in range(1, n - n // 2 + 1)]
    return pts


def trip(shape=None, **extra):
    pts = track()
    t = {"id": TID, "started_at": "2026-12-01T08:00:00Z", "ended_at": "2026-12-01T08:30:00Z",
         "start_lat": pts[0][0], "start_lon": pts[0][1], "end_lat": pts[-1][0], "end_lon": pts[-1][1],
         "distance_m": 12000, "duration_s": 1800, "source": "car-app", "vehicle": "ID.3", **extra}
    if shape is not None:
        t["shape"] = shape
    return t


@pytest.fixture
async def env(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    db = Database(tmp_path / "t.db")
    app = create_sync_app(LibraryIndex(lib, State(), settle=0.0), TOKEN, db, None, None, True)
    client = TestClient(TestServer(app))
    await client.start_server()
    yield client, db
    await client.close()
    db.close()


async def post(client, items):
    r = await client.post("/api/trips", data=json.dumps(items).encode(), headers=AUTH)
    assert r.status == 200
    return await r.json()


async def test_every_track_point_reaches_the_api_the_trip_page_and_the_overview(env):
    client, db = env
    shape = trips_web.encode_polyline(track())
    assert (await post(client, [trip(shape)]))["inserted"] == 1
    # API
    got = await (await client.get(f"/api/trips/{TID}", headers=AUTH)).json()
    assert got["shape"] == shape
    assert len(trips_web.decode_polyline(got["shape"])) == 300
    # trip page: the whole polyline is in the map's data attribute
    page = trips_web.render_trip(db.get_trip(TID), 0)
    m = re.search(r'data-shape="([^"]*)"', page)
    assert m and html.unescape(m.group(1)) == shape
    assert "No track was uploaded" not in page
    # overview: the newest trips keep their full track
    data = trips_web.overview_data(db.query_trips(None, None, 10, 0, with_shape=True))
    assert len(trips_web.decode_polyline(data["trips"][0]["p"])) == 300


async def test_a_resend_without_the_track_keeps_the_stored_track(env):
    client, db = env
    shape = trips_web.encode_polyline(track())
    await post(client, [trip(shape)])
    answer = await post(client, [trip(None, soc_end=40.0)])
    assert answer == {"inserted": 0, "updated": 1, "rejected": 0, "errors": []}
    stored = db.get_trip(TID)
    assert stored["shape"] == shape
    assert stored["soc_end"] == 40.0  # the other fields are still replaced
    answer = await post(client, [trip("")])
    assert answer["updated"] == 1
    assert db.get_trip(TID)["shape"] == shape


async def test_a_later_resend_with_the_track_fills_in_a_trip_stored_without_it(env):
    client, db = env
    await post(client, [trip(None)])
    assert db.get_trip(TID)["shape"] is None
    assert "No track was uploaded" in trips_web.render_trip(db.get_trip(TID), 0)
    shape = trips_web.encode_polyline(track())
    assert (await post(client, [trip(shape)]))["updated"] == 1
    assert db.get_trip(TID)["shape"] == shape
    # and a new track replaces an old one
    other = trips_web.encode_polyline(track(50))
    await post(client, [trip(other)])
    assert db.get_trip(TID)["shape"] == other


def test_overview_thinning_keeps_the_middle_of_old_tracks():
    pts = track(2000)
    thin = trips_web.decode_polyline(trips_web.thin_shape(trips_web.encode_polyline(pts)))
    assert 30 <= len(thin) <= 45
    assert thin[0] == pytest.approx(pts[0]) and thin[-1] == pytest.approx(pts[-1])
