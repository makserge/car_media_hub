"""Fixes on the add-on side of the exchange with the car app (check of 2026-12)."""
from __future__ import annotations

import json
import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import regions as R
from car_media_hub import trips_web, vehicle_web
from car_media_hub import vehicle_export as ve
from car_media_hub.streams import MAX_STREAMS_HEADER

from test_regions import AUTH as REGION_AUTH, make_region, wait_hashed
from test_regions_want import DEV, api, body, clock, mgr, post_report, root  # noqa: F401
from test_vehicle_export import AUTH, NOW, env, iso, payload, post  # noqa: F401

P = "sensor.car_media_hub_vehicle_"
DAY = 86400
FULL = {"soc": 71, "soc_bms": 69, "range": 240, "odo": 20000, "e_in_wh": 5000, "e_out_wh": 7000, "v12": 12.6, "temp_out": 4,
        "hv_t_min": 10, "hv_t_max": 12, "speed": 50, "hv_kw": -9, "hv_a": -20, "chg_kw": 0, "charge_state": 0, "drive_state": 2}
MOMENTARY = {"speed", "hv_power", "hv_current", "charge_power", "charge_state", "drive_state"}


# -- vehicle sensors


async def test_late_batch_publishes_the_values_of_the_parked_car(env):
    client, _db, ha, service = env
    old = NOW - 8 * 3600
    await post(client, payload([{"t": iso(old), **FULL}]))
    await service.drain()
    assert ha.states[P + "soc"][0] == 71 and ha.states[P + "soc"][1]["last_sample"] == iso(old)
    assert ha.states[P + "energy_in"][0] == 5 and ha.states[P + "odometer"][0] == 20000 and ha.states[P + "v12"][0] == 12.6
    assert not {e[len(P):] for e in ha.states} & MOMENTARY
    await service.publish()  # the periodic one
    assert {e[len(P):] for e, (s, _) in ha.states.items() if s == "unavailable"} == MOMENTARY
    assert ha.states[P + "range"][0] == 240


async def test_an_older_batch_does_not_replace_the_newest_value(env):
    client, _db, ha, service = env
    await post(client, payload([{"t": iso(NOW - 3600), "soc": 40}]))
    await post(client, payload([{"t": iso(NOW - 7200), "soc": 90}]))
    await service.drain()
    assert ha.states[P + "soc"][0] == 40


async def test_last_value_survives_the_pruning_of_the_samples(env):
    client, db, _ha, service = env
    await post(client, payload([{"t": iso(NOW - 10), "soc": 55}]))
    service._clock = lambda: NOW + 200 * DAY
    service.prune()
    assert db.count_vehicle_samples() == 0
    assert {e: s for e, s, _ in service.sensors()}[P + "soc"] == 55


async def test_state_codes_are_published_as_text(env):
    client, _db, ha, service = env
    await post(client, payload([{"t": iso(NOW - 10), "charge_state": 3, "drive_state": 9}]))
    await service.drain()
    assert ha.states[P + "charge_state"][0] == "DC charging" and ha.states[P + "charge_state"][1]["code"] == 3
    assert ha.states[P + "drive_state"][0] == "code 9"
    assert await service.import_statistics() == 0  # a mean of codes says nothing


# -- rows the app may still hold


@pytest.mark.parametrize("days,stored", [(14, 1), (21, 1), (23, 0)])
async def test_short_raw_days_accepts_what_the_app_may_hold(env, days, stored):
    client, db, _ha, service = env
    service.raw_days = 7
    answer = await (await post(client, payload([{"t": iso(NOW - days * DAY), "soc": 50}]))).json()
    assert (answer["stored"], answer["rejected"]) == (stored, 1 - stored)


async def test_an_hour_that_arrives_in_two_parts_keeps_its_mean_over_a_prune(env):
    client, db, _ha, service = env
    service.raw_days = 7
    hour = (NOW - 14 * DAY) // 3600 * 3600
    await post(client, payload([{"t": iso(hour + 60), "soc": 10}]))
    service.prune()
    await post(client, payload([{"t": iso(hour + 120), "soc": 20}]))
    (row,) = db.vehicle_hourly_series("ID.3", "soc", 0, NOW)
    assert row["n"] == 2 and row["mean"] == 15
    service._clock = lambda: NOW + 9 * DAY
    assert service.prune() == 2


# -- a large batch


async def test_large_batch_is_stored_in_chunks_without_an_open_transaction(env, monkeypatch):
    client, db, _ha, _service = env
    sizes, real_add, real_sleep = [], db.add_vehicle_rows, ve.asyncio.sleep
    breaks = []

    def add(vehicle, rows):
        sizes.append(len(rows))
        return real_add(vehicle, rows)

    async def pause(delay, *args):
        if delay == 0:
            assert not db._conn.in_transaction
            breaks.append(1)
        return await real_sleep(delay, *args)

    monkeypatch.setattr(db, "add_vehicle_rows", add)
    monkeypatch.setattr(ve.asyncio, "sleep", pause)
    start = NOW - 10 * 1050
    rows = [{"t": iso(start + 10 * i), "soc": i % 100, "v12": 12} for i in range(1050)]
    answer = await (await post(client, payload(rows))).json()
    assert answer["stored"] == 1050 and sum(sizes) == 1050 and max(sizes) <= ve.STORE_CHUNK
    assert len(breaks) >= 20  # validation and storage both let other tasks run
    again = await (await post(client, payload(rows))).json()
    assert again["stored"] == 0 and again["updated"] == 1050
    hours = db.vehicle_hourly_series("ID.3", "soc", 0, NOW)
    assert sum(h["n"] for h in hours) == 1050
    for h in hours:  # an hour that spans chunks has the values of all its rows
        want = [i % 100 for i in range(1050) if h["hour_ts"] <= start + 10 * i < h["hour_ts"] + 3600]
        assert h["mean"] == pytest.approx(sum(want) / len(want)) and h["last"] == want[-1]


# -- vehicle page


def _render(db, requested):
    return vehicle_web.render(db, "ID.3", ["ID.3"], requested, NOW)


async def test_chart_draws_isolated_points(env):
    _client, db, *_ = env
    midnight = NOW // DAY * DAY
    rows = [(midnight - d * DAY + h * 3600 + m * 60, {"soc": 50.0 + d}) for d in range(1, 30) for h in (6, 16) for m in range(0, 30, 5)]
    db.add_vehicle_rows("ID.3", sorted(rows))
    page = _render(db, "30d")
    dots = re.search(r'class="dots" d="([^"]+)"', page).group(1)
    assert dots.count("M") == dots.count("l0 0") >= 50
    svg = vehicle_web.chart_svg(ve.SPECS["soc"], [(0, 1), (10, 2), (99999, 3)], 0, 100000, 10)
    assert svg.count("<path") == 2 and svg.count("L") == 1 and svg.count("l0 0") == 1


async def test_states_are_text_and_never_averaged(env):
    _client, db, *_ = env
    start = (NOW - 5 * 3600) // 7200 * 7200
    db.add_vehicle_rows("ID.3", [(start + 60 * i, {"drive_state": float(0 if i < 30 else 2)}) for i in range(60)])
    for step in (7200, 3600):
        points, _ = vehicle_web.series(db, "ID.3", "drive_state", NOW - 30 * DAY, NOW, step)
        assert {v for _, v in points} == {2.0}
    db._conn.execute("DELETE FROM vehicle_samples")
    points, _ = vehicle_web.series(db, "ID.3", "drive_state", NOW - 30 * DAY, NOW, 7200)
    assert {v for _, v in points} == {2.0}  # from the hourly values too
    page = _render(db, "30d")
    assert '<span class="cur">ready ' in page and ">accessory</text>" in page and ">off</text>" in page


def test_empty_page_says_what_to_do():
    page = vehicle_web.render(None, None, [], None, NOW)
    for text in ("current build of the car app", "Send vehicle values to Home Assistant", "adapter", "<b>Vehicle</b> screen open",
                 "unmetered network", "sync_token", "8100"):
        assert text in page
    assert "<svg" not in page


# -- music


async def test_listing_tells_the_stream_limit(env):
    client, *_ = env
    resp = await client.get("/api/v1/files", headers=AUTH)
    assert resp.status == 200 and resp.headers[MAX_STREAMS_HEADER] == "8"


# -- trips


TRIP = {"id": "6f1c9d0e-7b6e-4f6e-9d1a-2c3b4d5e6f70", "started_at": "2026-12-01T08:00:00Z", "ended_at": "2026-12-01T08:30:00Z",
        "start_lat": 50.0, "start_lon": 8.0, "end_lat": 50.1, "end_lon": 8.1, "distance_m": 12000, "duration_s": 1800,
        "energy_kwh": 2.0, "soc_start": 80, "soc_end": 75}


async def _trip_pages(env, **extra):
    client, db, *_ = env
    await client.post("/api/trips", data=json.dumps([{**TRIP, **extra}]), headers={**AUTH, "Content-Type": "application/json"})
    app = web.Application()
    trips_web.register_trip_pages(app, lambda: db, clock=lambda: NOW)
    pages = TestClient(TestServer(app))
    await pages.start_server()
    try:
        return [await (await pages.get(p)).text() for p in ("/trips", f"/trips/{TRIP['id']}", "/trips.csv")]
    finally:
        await pages.close()


async def test_estimated_end_values_are_marked(env):
    listing, page, csv = await _trip_pages(env, end_estimated=True, end_age_s=7200)
    assert page.count(">est.</span>") == 3 and "are 2 h 00 min old" in page
    assert ">est.</span>" in listing and "~2.00 kWh" in listing
    head, row = [line.split(";") for line in csv.strip().splitlines()]
    assert dict(zip(head, row))["end_estimated"] == "yes" and dict(zip(head, row))["end_age_s"] == "7200"


async def test_measured_trip_is_not_marked_and_track_note_is_right(env):
    listing, page, csv = await _trip_pages(env)
    assert "est.</span>" not in listing + page and "~" not in listing.split("<tbody>")[1].split("</tbody>")[0]
    assert "Include the driven route" in page and "up to 200 trips" in page and "does not send them again" not in page
    assert csv.strip().splitlines()[1].endswith(";no;;")


# -- region reports


def _many(n, **extra):
    return [{"id": f"region-{i:03d}", "state": "installed", "version": "2026-11", "progress": 100, "bytesDone": 1 << 30,
             "bytesTotal": 1 << 30, "files": {k: "ab" * 8 for k in ("map", "routing", "places")}, **extra} for i in range(n)]


async def test_report_above_8_kb_is_accepted(root, api):
    doc = body(regions=_many(90))
    assert len(json.dumps(doc)) > 16 * 1024
    assert (await post_report(api, doc)).status == 200
    stored = json.loads((root / ".devices" / f"{DEV}.json").read_text())["regions"]
    assert len(stored) == 90 and stored["region-089"]["files"]["map"] == "ab" * 8


async def test_truncated_report_keeps_the_missing_regions(mgr, api, clock):
    async def ids():
        (dev,) = await mgr.devices_public()
        return {r["id"]: r for r in dev["regions"]}

    await post_report(api, body(regions=_many(5)))
    clock.t += 600
    await post_report(api, body(regions=[{"id": "region-000", "state": "queued"}], truncated=True))
    got = await ids()
    assert len(got) == 5 and got["region-000"]["state"] == "queued"
    assert got["region-004"]["state"] == "installed" and got["region-004"]["ageSeconds"] == 600
    await post_report(api, body(regions=[{"id": "region-000", "state": "queued"}], truncated="yes"))
    assert len(await ids()) == 1  # a complete report replaces everything


async def test_entry_kept_from_before_does_not_confirm_a_removal(root, mgr, api, clock):
    make_region(root, "beta")
    await wait_hashed(mgr)
    await post_report(api, body(regions=[{"id": "beta", "state": "absent"}]))
    clock.t += 60
    await mgr.request_remove("beta")
    clock.t += 60
    await post_report(api, body(regions=[], truncated=True))
    assert (await mgr.snapshot())[0].want["removeRequested"]


async def test_absent_does_not_settle_a_removal_while_no_files_are_offered(root, mgr, api, clock):
    make_region(root, "beta")
    await wait_hashed(mgr)
    clock.t += 60
    await mgr.request_remove("beta")
    clock.t += 60

    async def pending(state):
        assert (await post_report(api, body(regions=[{"id": "beta", "state": state}]))).status == 200
        return (await mgr.snapshot())[0].want["removeRequested"]

    async def offered():
        doc = await (await api.get("/api/regions/catalogue", headers=REGION_AUTH)).json()
        return bool(doc["regions"][0]["files"])

    mgr._active.add(("beta", "places"))
    assert not await offered()
    assert await pending("absent")
    mgr._active.clear()  # the file is in place, but the app still works with the catalogue it got before
    assert await pending("absent")
    assert await offered()
    assert not await pending("absent")


async def test_removed_settles_a_removal_at_once(root, mgr, api, clock):
    make_region(root, "beta")
    await wait_hashed(mgr)
    await mgr.request_remove("beta")
    clock.t += 60
    mgr._sent_empty = frozenset({"beta"})
    await post_report(api, body(regions=[{"id": "beta", "state": "removed"}]))
    assert not (await mgr.snapshot())[0].want["removeRequested"]
