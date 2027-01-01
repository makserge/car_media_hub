"""The compact pages: what they show with no data, the range the Vehicle page picks, and the two status additions."""
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import regions_web, trips_web, vehicle_web, web as webmod
from car_media_hub.config import Config
from car_media_hub.db import Database, Release

NOW = 1_800_000_000.0
TID = "0f0e0d0c-0b0a-4908-8706-050403020100"


def _trip(tid=TID):
    return {"id": tid, "started_at": "2027-01-15T07:00:00Z", "ended_at": "2027-01-15T07:30:00Z", "start_lat": 49.0, "start_lon": 12.0,
            "end_lat": 49.2, "end_lon": 12.3, "distance_m": 30000.0, "duration_s": 1800, "energy_kwh": 5.0, "soc_start": 80.0,
            "soc_end": 70.0, "avg_consumption_kwh_per_100km": None, "ext_temp_c": 3.0, "shape": "", "source": "app",
            "vehicle": None, "end_estimated": None, "end_age_s": None}


async def _client(app):
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_release_rows_are_one_line_with_the_details_behind_it():
    waiting = Release("id1", "Artist - Album <x>", "h", "pending", NOW, report={"kept_tracks": ["a", "b"], "total_bytes": 2048})
    failed = Release("id2", "Other", "h2", "failed", NOW, error="archive is damaged")
    page = webmod.render_index([waiting], [failed])
    assert '<details class="rel" data-id="id1">' in page and "Artist - Album &lt;x&gt;" in page  # waiting: one line, Discard on it
    assert '<details class="rel" data-id="id2">' in page and "Error: archive is damaged</div></summary>" in page  # the problem shows closed
    assert page.count('class="ghost small danger discard"') == 1
    for box in ('id="waiting-box" open>', 'id="decided-box" open>', 'id="library-more"', 'id="feed-more"', 'id="feed-filter"'):
        assert box in page
    assert 'id="decided-box" open hidden>' in webmod.render_index([], [])  # nothing to show: no empty box


async def test_status_tells_the_page_when_a_release_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("CAR_MEDIA_HUB_ALLOW_ANY_IP", "1")
    db = Database(tmp_path / "t.db")
    cfg = Config(inbox_dir=tmp_path, staging_dir=tmp_path, library_dir=tmp_path)
    controller = SimpleNamespace(db=db, cfg=cfg, sources=[], status=lambda: {"activity": {"state": "idle"}})
    client = await _client(webmod.create_app(controller))
    try:
        first = (await (await client.get("/api/status")).json())["releases_rev"]
        db.create_release("r1", "A", "h", str(tmp_path / "r1"))
        second = (await (await client.get("/api/status")).json())["releases_rev"]
        db.update("r1", status="failed")  # came and went between two polls of an idle page
        third = (await (await client.get("/api/status")).json())["releases_rev"]
        assert len({first, second, third}) == 3
    finally:
        await client.close()


async def test_deleting_a_trip_on_the_page_publishes_the_sensors_again(tmp_path):
    db = Database(tmp_path / "t.db")
    db.upsert_trip(_trip(), NOW, NOW + 1800)
    calls = []
    app = web.Application()
    trips_web.register_trip_pages(app, lambda: db, on_change=lambda: calls.append(1))
    client = await _client(app)
    try:
        headers = {"Content-Type": "application/json", "X-Requested-With": "car-media-hub"}
        assert (await client.post(f"/trips/{TID}/delete", data="{}", headers=headers)).status == 200
        assert calls == [1]
        assert (await client.post(f"/trips/{TID}/delete", data="{}", headers=headers)).status == 404 and calls == [1]
        page = await (await client.get("/trips")).text()
        assert "No trips yet" in page and 'id="overview"' not in page and "<table" not in page  # one line, no empty map
    finally:
        await client.close()


def test_web_page_reaches_the_publisher_of_the_sync_server():
    published = []
    server = SimpleNamespace(publisher=SimpleNamespace(publish_soon=lambda: published.append(1)))

    class Sync:
        publisher = server.publisher

        def status(self):
            return {}

    webmod._publish_trips(SimpleNamespace(sync_status=Sync().status))
    webmod._publish_trips(SimpleNamespace(sync_status=None))  # sync API off: nothing to publish, no error
    assert published == [1]


def test_trip_hint_does_not_promise_a_second_upload(tmp_path):
    db = Database(tmp_path / "t.db")
    db.upsert_trip(_trip(), NOW, NOW + 1800)
    page = trips_web.render_trip(db.get_trip(TID), 0)
    assert "No track was uploaded" in page and "Include the driven route" in page and "future trips" in page
    assert "sends the track of this trip again" not in page


def test_vehicle_range():
    day = 86400
    assert vehicle_web.pick_range(None, 600) == "24h"
    assert vehicle_web.pick_range(None, 3 * day) == "7d"
    assert vehicle_web.pick_range("24h", 3 * day) == "7d"  # the asked range is empty: the one that has data
    assert vehicle_web.pick_range("90d", 600) == "90d"
    assert vehicle_web.pick_range("7d", 200 * day) is None


async def test_vehicle_page_without_and_with_old_data(tmp_path):
    db = Database(tmp_path / "t.db")
    app = web.Application()
    vehicle_web.register_vehicle_pages(app, lambda: db, clock=lambda: NOW)
    client = await _client(app)
    try:
        empty = await (await client.get("/vehicle")).text()
        assert "No vehicle data yet" in empty and "vehicle export" in empty
        assert "<svg" not in empty and "range=7d" not in empty and "Send vehicle values" in empty
        db.add_vehicle_rows("ID.3 & co", [(NOW - 3 * 86400 - 60 * k, {"soc": 50.0 + k}) for k in range(5)])
        page = await (await client.get("/vehicle")).text()  # no range asked: 7d, where the data is
        assert "<svg" in page and "Last data:" in page and "3 days ago" in page and '"vehicle?range=7d" class=on' in page
        asked = await (await client.get("/vehicle?range=24h")).text()
        assert "No data in the last 24h: showing 7d." in asked and "<svg" in asked
        assert "No data in this period." not in asked
    finally:
        await client.close()


def test_regions_page_keeps_errors_uploads_and_polling():
    js, body = regions_web._JS, regions_web._BODY
    assert "if(!j.ok){fail(j.error||'error');return;}" in js and "function fail(text)" in js and "schedule(null);}" in js
    assert "function pinned(card)" in js and "data-def" in js  # a form with typed values is not drawn again
    assert "uploads[key]={frac:0,name:file.name}" in js and "x.onerror=x.onabort=" in js
    assert "innerHTML" not in js and "innerHTML" not in webmod._PAGE
    for needle in ('id="rfilter"', 'id="regions"', 'id="ch-refresh"', 'id="checkupd"', 'id="installall"', 'id="upfile"'):
        assert needle in body


def test_regions_page_is_a_sortable_table():
    js, body, css = regions_web._JS, regions_web._BODY, regions_web._REGION_CSS
    for needle in ('id="chips"', 'id="rtable"', 'id="rhead"', 'id="rbody"', 'id="rempty"'):
        assert needle in body
    for column in ("'Region'", "'Group'", "'Size'", "'Files'", "'Car'"):
        assert column in js
    assert "function drawHead()" in js and "function cmp(a,b)" in js and "aria-sort" in js
    assert "localStorage.getItem('cmh-map-sort')" in js and "localStorage.setItem('cmh-map-sort'" in js
    for key in ("'all'", "'car'", "'run'", "'upd'", "'att'", "'off'"):  # the chips and what info() tells about a region
        assert key in js
    assert "cards=Object.create(null)" in js  # a region may be called "constructor"
    assert "if(!ok&&!strict&&c.open&&c._ok)ok=true" in js  # a poll does not hide the row somebody works in
    # rows are moved, never rebuilt, and a poll does not sort while somebody types: open state, typed values and focus stay
    assert "if(body.children[k]!==n)body.insertBefore(n,body.children[k]||null)" in js
    assert "if(force||!all.some(function(c){return c.open&&c._drawn&&pinned(c);}))order=all.sort(cmp);" in js
    assert "function rowDone(c,j,key,okText){if(!j||!j.ok)toggle(c,true);" in js  # a refused quick action shows its message
    assert "reveal=j.manifest&&j.manifest.id" in js  # a new region is opened and scrolled to
    assert "body{max-width:940px}" in css and "overflow-x:auto" in css
    for badge in ("'problem: open the row'", "'Update'", "'working\\u2026'"):
        assert badge in js


def test_an_added_release_still_shows_where_it_came_from_and_what_is_in_it():
    # the review card is gone (releases are added by themselves): its details moved behind the row
    rel = Release("id3", "Album", "h", "approved", NOW, report={
        "kept_tracks": [["01 <a>.mp3", "d1"], ["02.mp3", "d2"]], "other_files": ["cover.jpg"], "total_bytes": 10,
        "url": "https://example.org/album?a=1&b=2", "license": "CC BY 4.0", "creator": "Somebody",
        "renamed": [["old.mp3", "new.mp3"]], "unsyncable": ["x.wma"]})
    row = webmod._render_row(rel)
    assert '<a href="https://example.org/album?a=1&amp;b=2" target="_blank" rel="noopener noreferrer nofollow">' in row
    assert "License: CC BY 4.0" in row and "by Somebody" in row
    assert "<summary>Files (3)</summary><ul><li>01 &lt;a&gt;.mp3</li><li>02.mp3</li><li>cover.jpg</li></ul>" in row
    assert "<summary>Renamed (1)</summary><ul><li>old.mp3 \u2192 new.mp3</li></ul>" in row
    assert "1 audio file(s) in a format the sync API does not serve" in row and "<summary>Not syncable (1)</summary>" in row
    unsafe = webmod._render_row(Release("id4", "B", "h", "approved", NOW, report={"url": "javascript:alert(1)"}))
    assert "javascript:" not in unsafe and "<details class=\"sub more\">" not in unsafe


def test_the_waiting_block_is_above_everything():
    page = webmod.render_index([], [])
    assert page.index('id="waiting-box"') < page.index('class="cols"') < page.index('id="statusbar"')
