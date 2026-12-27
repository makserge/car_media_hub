"""Vehicle value export (POST /api/vehicle/samples), publishing, statistics payloads, retention, trip sensor fixes."""
import asyncio
import gzip
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import vehicle_export as ve
from car_media_hub.db import Database
from car_media_hub.sync import LibraryIndex, create_sync_app
from car_media_hub.trips import TripPublisher
from car_media_hub.vehicle_export import SPECS, VehicleService

TOKEN = "t" * 24
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class State:
    def get_state(self, key):
        return None


class FakeHA:
    def __init__(self):
        self.states = {}
        self.imports = []
        self.fail_styles = set()

    async def set_state(self, entity_id, state, attributes=None):
        self.states[entity_id] = (state, attributes)

    async def import_statistics(self, metadata, stats):
        style = "modern" if "mean_type" in metadata else "legacy"
        if style in self.fail_styles or "all" in self.fail_styles:
            raise RuntimeError("extra keys not allowed")
        self.imports.append((metadata, stats))


def rows(n=3, start=NOW - 600, **extra):
    return [{"t": iso(start + 10 * i), "soc": 60 + i, "hv_kw": -5.5 - i, "v12": 14.0, "e_in_wh": 1000 + i,
             "odo": 20000 + i, **extra} for i in range(n)]


def payload(rws, vehicle="ID.3"):
    return {"v": 1, "vehicle": vehicle, "batch": "6f1c9d0e-7b6e-4f6e-9d1a-2c3b4d5e6f70", "rows": rws}


@pytest.fixture
async def env(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    db = Database(tmp_path / "t.db")
    ha = FakeHA()
    service = VehicleService(db, ha, raw_days=90, stats_import=True, clock=lambda: NOW)
    app = create_sync_app(LibraryIndex(lib, State(), settle=0.0), TOKEN, db, TripPublisher(db, ha), None, True, service)
    client = TestClient(TestServer(app))
    await client.start_server()
    yield client, db, ha, service
    await client.close()
    db.close()


async def post(client, body, headers=AUTH, raw=None, extra=None):
    data = raw if raw is not None else json.dumps(body).encode()
    h = {**headers, "Content-Type": "application/json", **(extra or {})}
    return await client.post("/api/vehicle/samples", data=data, headers=h)


async def test_requires_token(env):
    client, *_ = env
    assert (await post(client, payload(rows()), headers={})).status == 401
    assert (await post(client, payload(rows()), headers={"Authorization": "Bearer nope"})).status == 401


async def test_post_stores_and_answers(env):
    client, db, ha, service = env
    resp = await post(client, payload(rows(3)))
    assert resp.status == 200
    body = await resp.json()
    assert body["stored"] == 3 and body["updated"] == 0 and body["rejected"] == 0
    assert body["newest"] == iso(NOW - 600 + 20)
    assert db.count_vehicle_samples("ID.3") == 3 * 5
    await service.drain()
    assert ha.states["sensor.car_media_hub_vehicle_soc"][0] == 62  # the last SoC counts for a parked car
    assert "sensor.car_media_hub_vehicle_hv_power" not in ha.states  # newest row is 9.6 minutes old: not live


async def test_idempotent_by_vehicle_time_key(env):
    client, db, *_ = env
    body = payload(rows(3))
    first = await (await post(client, body)).json()
    second = await (await post(client, body)).json()
    assert first["stored"] == 3 and second["stored"] == 0 and second["updated"] == 3
    assert db.count_vehicle_samples() == 15
    # a changed value replaces, a new key at an old time counts as stored
    body["rows"][0]["soc"] = 99
    body["rows"][1]["speed"] = 50
    third = await (await post(client, body)).json()
    assert third["stored"] == 1 and third["updated"] == 2
    assert db.count_vehicle_samples() == 16
    assert db.vehicle_series("ID.3", "soc", 0, NOW + 10)[0][1] == 99
    # another vehicle does not collide
    other = await (await post(client, payload(rows(3), vehicle="Other"))).json()
    assert other["stored"] == 3 and db.count_vehicle_samples() == 31


async def test_row_validation_reports_each_item(env):
    client, db, *_ = env
    bad = [
        {"t": iso(NOW - 10)},  # no signal
        {"t": iso(NOW - 10), "soc": 101},  # range
        {"t": iso(NOW - 10), "soc": "x"},
        {"t": "2026-12-16 12:00:00", "soc": 5},  # no zone
        {"t": iso(NOW + 3 * 86400), "soc": 5},  # future clock
        {"t": iso(NOW - 500 * 86400), "soc": 5},  # too old
        "nope",
        {"t": iso(NOW - 5), "soc": 50, "future_signal": 7},  # unknown keys are ignored
    ]
    body = await (await post(client, payload(bad))).json()
    assert body["stored"] == 1 and body["rejected"] == 7
    assert [e["index"] for e in body["errors"]] == [0, 1, 2, 3, 4, 5, 6]
    assert db.count_vehicle_samples() == 1


async def test_envelope_errors(env):
    client, *_ = env
    assert (await post(client, None, raw=b"{not json")).status == 400
    assert (await post(client, [1, 2])).status == 400
    assert (await post(client, {"v": 2, "vehicle": "x", "rows": []})).status == 400
    assert (await post(client, {"v": 1, "rows": []})).status == 400
    assert (await post(client, {"v": 1, "vehicle": "x", "rows": "a"})).status == 400
    ok = await post(client, {"v": 1, "vehicle": "x", "rows": []})
    assert ok.status == 200 and (await ok.json())["newest"] is None


async def test_too_many_rows_413(env):
    client, db, *_ = env
    many = [{"t": iso(NOW - 5000 + i), "soc": 50} for i in range(ve.MAX_ROWS + 1)]
    resp = await post(client, payload(many))
    assert resp.status == 413
    assert db.count_vehicle_samples() == 0
    exact = await post(client, payload(many[:ve.MAX_ROWS]))
    assert exact.status == 200 and (await exact.json())["stored"] == ve.MAX_ROWS


async def test_body_over_5_mb_413(env):
    client, db, *_ = env
    huge = payload(rows(1)) | {"pad": "x" * (5 * 1024 * 1024 + 10)}
    resp = await post(client, huge)
    assert resp.status == 413
    assert db.count_vehicle_samples() == 0


async def test_gzip_body(env):
    client, *_ = env
    resp = await post(client, None, raw=gzip.compress(json.dumps(payload(rows(2))).encode()),
                      extra={"Content-Encoding": "gzip"})
    assert resp.status == 200 and (await resp.json())["stored"] == 2


async def test_disabled_answers_503(env):
    client, _, _, service = env
    service.enabled = False
    assert (await post(client, payload(rows()))).status == 503


async def test_get_series(env):
    client, *_ = env
    await post(client, payload(rows(3)))
    resp = await client.get("/api/vehicle/samples?key=e_in_wh", headers=AUTH)
    body = await resp.json()
    assert body["unit"] == "kWh" and [p["v"] for p in body["points"]] == [1.0, 1.001, 1.002]
    assert (await client.get("/api/vehicle/samples?key=bogus", headers=AUTH)).status == 400
    assert (await client.get("/api/vehicle/samples?key=soc")).status == 401


async def test_post_is_not_allowed_on_other_paths(env):
    client, *_ = env
    resp = await client.post("/api/vehicle/other", data=b"{}", headers=AUTH)
    assert resp.status in (404, 405)


# -- live sensors / naming -------------------------------------------------------------------------


async def test_live_sensors_after_fresh_batch(env):
    client, db, ha, service = env
    await post(client, payload(rows(3, start=NOW - 60)))
    await service.drain()
    state, attrs = ha.states["sensor.car_media_hub_vehicle_soc"]
    assert state == 62 and attrs["unit_of_measurement"] == "%" and attrs["device_class"] == "battery"
    assert attrs["state_class"] == "measurement" and attrs["last_sample"] == iso(NOW - 60 + 20)
    assert ha.states["sensor.car_media_hub_vehicle_hv_power"][0] == -7.5
    assert ha.states["sensor.car_media_hub_vehicle_hv_power"][1]["device_class"] == "power"
    assert ha.states["sensor.car_media_hub_vehicle_energy_in"][0] == 1.002  # Wh -> kWh
    odo = ha.states["sensor.car_media_hub_vehicle_odometer"][1]
    assert odo["state_class"] == "total_increasing" and odo["device_class"] == "distance"


def test_entity_naming_and_classes():
    for spec in SPECS.values():
        ent = ve.entity_id(spec)
        assert ent == "sensor.car_media_hub_vehicle_" + spec.suffix and ent.islower()
        assert ve.statistic_id(spec) == "car_media_hub:vehicle_" + spec.suffix
        if spec.unit is not None and spec.state_class:
            assert spec.state_class in ("measurement", "total_increasing")
        if spec.device_class == "energy":
            assert spec.unit == "kWh" and spec.state_class == "total_increasing"
    assert ve.entity_id(SPECS["temp_out"]) == "sensor.car_media_hub_vehicle_outside_temp"
    assert ve.entity_id(SPECS["hv_kw"], "other") == "sensor.car_media_hub_vehicle_other_hv_power"
    assert ve.slug("ID.3 Pro!") == "id_3_pro"


async def test_republish_rules_and_unavailable(env):
    client, db, ha, service = env
    await post(client, payload(rows(1, start=NOW - 60)))
    await service.drain()
    power, soc = "sensor.car_media_hub_vehicle_hv_power", "sensor.car_media_hub_vehicle_soc"
    sensors = {e: s for e, s, _ in service.sensors()}
    assert sensors[soc] == 60 and sensors[power] == -5.5
    # 20 minutes later: a momentary signal is unavailable by the periodic republish, a batch publish skips it
    service._clock = lambda: NOW + 20 * 60
    sensors = {e: s for e, s, _ in service.sensors()}
    assert sensors[power] == "unavailable" and sensors[soc] == 60
    assert power not in {e for e, _, _ in service.sensors(after_batch=True)}
    # between 5 and 15 minutes the value stays for the periodic republish
    service._clock = lambda: NOW + 8 * 60
    assert {e: s for e, s, _ in service.sensors()}[power] == -5.5
    assert power not in {e for e, _, _ in service.sensors(after_batch=True)}


async def test_second_vehicle_gets_a_name_suffix(env):
    client, db, ha, service = env
    await post(client, payload(rows(1, start=NOW - 30)))
    await post(client, payload(rows(1, start=NOW - 30), vehicle="Zoe"))
    await service.drain()
    assert "sensor.car_media_hub_vehicle_soc" in ha.states
    assert "sensor.car_media_hub_vehicle_zoe_soc" in ha.states


async def test_republish_loop_runs_on_kick_and_timer():
    stop, kick = asyncio.Event(), asyncio.Event()
    calls = []

    async def publish():
        calls.append(1)

    task = asyncio.create_task(ve.republish_loop(publish, stop, kick, interval=0.4))
    await asyncio.sleep(0.6)
    assert len(calls) == 1  # timer
    kick.set()  # homeassistant_started
    await asyncio.sleep(0.15)
    assert len(calls) == 2  # published at once, well before the next timer tick
    stop.set()
    await asyncio.wait_for(task, 1)


# -- statistics ----------------------------------------------------------------------------------------


def hour(h, mean=50.0, lo=40.0, hi=60.0, first=45.0, last=55.0):
    return {"hour_ts": NOW - NOW % 3600 + h * 3600, "n": 10, "mean": mean, "min": lo, "max": hi, "first": first,
            "last": last}


def test_statistics_payload_measurement_modern_and_legacy():
    spec = SPECS["soc"]
    meta, stats = ve.build_statistics(spec, "ID.3", "", [hour(-1), hour(0)], None, "modern")
    assert meta == {"source": "car_media_hub", "statistic_id": "car_media_hub:vehicle_soc", "name": "Vehicle SoC",
                    "unit_of_measurement": "%", "has_sum": False, "mean_type": 1, "unit_class": None}
    assert stats[0] == {"start": "2026-12-16T11:00:00+00:00", "mean": 50.0, "min": 40.0, "max": 60.0}
    assert len(stats) == 2
    legacy, _ = ve.build_statistics(spec, "ID.3", "", [hour(0)], None, "legacy")
    assert legacy["has_mean"] is True and legacy["has_sum"] is False and "mean_type" not in legacy
    power, _ = ve.build_statistics(SPECS["hv_kw"], "ID.3", "", [hour(0)], None)
    assert power["unit_class"] == "power" and power["unit_of_measurement"] == "kW"


def test_statistics_payload_total_uses_sum_from_baseline_and_converts_units():
    spec = SPECS["e_in_wh"]
    meta, stats = ve.build_statistics(spec, "ID.3", "", [hour(0, first=10_000, last=12_500)], 10_000, "modern")
    assert meta["statistic_id"] == "car_media_hub:vehicle_energy_in" and meta["has_sum"] is True
    assert meta["mean_type"] == 0 and meta["unit_of_measurement"] == "kWh" and meta["unit_class"] == "energy"
    assert stats == [{"start": "2026-12-16T12:00:00+00:00", "state": 12.5, "sum": 2.5}]
    legacy, _ = ve.build_statistics(spec, "ID.3", "", [hour(0)], 0, "legacy")
    assert legacy["has_mean"] is False and legacy["has_sum"] is True
    other, _ = ve.build_statistics(SPECS["odo"], "Zoe", "zoe", [hour(0)], None)
    assert other["statistic_id"] == "car_media_hub:vehicle_zoe_odometer" and other["name"] == "Vehicle Zoe Odometer"


async def test_import_statistics_sends_hours_with_original_timestamps(env):
    client, db, ha, service = env
    old = NOW - 3 * 86400
    await post(client, payload(rows(3, start=old)))
    sent = await service.import_statistics()
    assert sent == 5  # soc, hv_kw, v12, e_in_wh, odo: one hour each
    by_id = {m["statistic_id"]: (m, s) for m, s in ha.imports}
    assert by_id["car_media_hub:vehicle_soc"][1][0]["start"] == iso(old - old % 3600).replace("Z", "+00:00")
    assert by_id["car_media_hub:vehicle_soc"][1][0]["mean"] == 61.0
    assert by_id["car_media_hub:vehicle_odometer"][1][0]["sum"] == 2.0  # km above the first value
    assert "mean_type" in by_id["car_media_hub:vehicle_soc"][0]
    # nothing new: nothing sent; a late batch for the same hour re-imports only that hour
    ha.imports.clear()
    assert await service.import_statistics() == 0 and ha.imports == []
    await post(client, payload([{"t": iso(old + 100), "soc": 80}]))
    assert await service.import_statistics() == 1
    assert ha.imports[0][1][0]["max"] == 80.0


async def test_import_falls_back_to_legacy_metadata_and_remembers(env):
    client, db, ha, service = env
    ha.fail_styles = {"modern"}
    await post(client, payload(rows(2, start=NOW - 86400)))
    assert await service.import_statistics() == 5
    assert all("has_mean" in m for m, _ in ha.imports) and service._style == "legacy"


async def test_import_gives_up_after_repeated_failures_without_raising(env):
    client, db, ha, service = env
    ha.fail_styles = {"all"}
    await post(client, payload(rows(2, start=NOW - 86400)))
    for _ in range(ve.STATS_MAX_FAILS):
        assert await service.import_statistics() == 0
    assert service.import_disabled is True
    ha.fail_styles = set()
    assert await service.import_statistics() == 0 and ha.imports == []
    assert db.get_state("vehicle_stats_mark") is None  # nothing was marked as done


async def test_import_off_by_option(env):
    client, db, ha, service = env
    service.stats_import = False
    await post(client, payload(rows(2, start=NOW - 86400)))
    assert await service.import_statistics() == 0 and ha.imports == []


# -- retention -------------------------------------------------------------------------------------------


async def test_retention_prunes_raw_but_keeps_hourly_and_rejects_older_rows(env):
    client, db, ha, service = env
    old = NOW - 100 * 86400  # older than 90 days: rejected
    body = await (await post(client, payload([{"t": iso(old), "soc": 10}]))).json()
    assert body["rejected"] == 1 and "retention" in body["errors"][0]["reason"]
    # store a row inside the window, then move the clock so it falls out
    await post(client, payload([{"t": iso(NOW - 80 * 86400), "soc": 10}, {"t": iso(NOW - 5), "soc": 70}]))
    assert db.count_vehicle_samples() == 2
    service._clock = lambda: NOW + 20 * 86400
    removed = service.prune()
    assert removed == 1 and db.count_vehicle_samples() == 1
    assert db.vehicle_hourly_series("ID.3", "soc", 0, NOW + 1)[0]["mean"] == 10  # the aggregate stays
    assert db.vehicle_baseline("ID.3", "soc") == 10


# -- trips fixes -----------------------------------------------------------------------------------------


def trip(**extra):
    return {"id": "6f1c9d0e-7b6e-4f6e-9d1a-2c3b4d5e6f70", "started_at": "2026-12-01T08:00:00Z",
            "ended_at": "2026-12-01T08:30:00Z", "start_lat": 50.0, "start_lon": 8.0, "end_lat": 50.1, "end_lon": 8.1,
            "distance_m": 12000, "duration_s": 1800, "energy_kwh": 2.0, **extra}


async def test_trip_end_estimated_is_stored(env):
    client, db, *_ = env
    resp = await client.post("/api/trips", data=json.dumps([trip(end_estimated=True, end_age_s=120)]),
                             headers={**AUTH, "Content-Type": "application/json"})
    assert (await resp.json())["inserted"] == 1
    got = db.get_trip(trip()["id"])
    assert got["end_estimated"] == 1 and got["end_age_s"] == 120
    resp = await client.post("/api/trips", data=json.dumps([trip(end_estimated=False)]),
                             headers={**AUTH, "Content-Type": "application/json"})
    assert (await resp.json())["updated"] == 1 and db.get_trip(trip()["id"])["end_estimated"] == 0
    bad = await client.post("/api/trips", data=json.dumps([trip(end_estimated="yes"), trip(end_age_s=-1)]),
                            headers={**AUTH, "Content-Type": "application/json"})
    assert (await bad.json())["rejected"] == 2
    # absent: null
    db.delete_trip(trip()["id"])
    await client.post("/api/trips", data=json.dumps([trip()]), headers={**AUTH, "Content-Type": "application/json"})
    assert db.get_trip(trip()["id"])["end_estimated"] is None


def test_trip_sensor_state_classes(tmp_path):
    db = Database(tmp_path / "t.db")
    pub = TripPublisher(db, FakeHA(), clock=lambda: NOW)
    sensors = {e: a for e, _, a in pub.sensors()}
    p = "sensor.car_media_hub_"
    assert sensors[p + "month_energy"]["state_class"] == "total"
    assert sensors[p + "month_energy"]["last_reset"] == "2026-12-01T00:00:00+00:00"
    assert sensors[p + "total_distance"]["state_class"] == "measurement"
    assert sensors[p + "last_trip_consumption"]["state_class"] == "measurement"
    assert sensors[p + "average_consumption"]["state_class"] == "measurement"
    db.close()


def test_old_trips_table_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE trips (id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT NOT NULL, "
                "started_ts REAL NOT NULL, ended_ts REAL NOT NULL, start_lat REAL NOT NULL, start_lon REAL NOT NULL, "
                "end_lat REAL NOT NULL, end_lon REAL NOT NULL, distance_m REAL NOT NULL, duration_s INTEGER NOT NULL, "
                "energy_kwh REAL, soc_start REAL, soc_end REAL, avg_consumption_kwh_per_100km REAL, ext_temp_c REAL, "
                "shape TEXT, source TEXT NOT NULL DEFAULT 'car-app', vehicle TEXT, created_at REAL NOT NULL, "
                "updated_at REAL NOT NULL)")
    con.commit()
    con.close()
    db = Database(path)
    assert db.get_trip("none") is None
    db.close()


# -- dashboard file and page ---------------------------------------------------------------------------


def test_lovelace_file_is_installed_and_identical_to_docs(tmp_path):
    docs = Path(__file__).resolve().parents[1] / "docs" / "lovelace-vehicle.yaml"
    assert docs.read_bytes() == ve.LOVELACE_SOURCE.read_bytes()
    target = tmp_path / "share" / "car_media_hub"
    assert ve.install_lovelace(target) is True
    assert (target / "lovelace-vehicle.yaml").read_bytes() == docs.read_bytes()
    assert ve.install_lovelace(target) is False  # unchanged
    assert "car_media_hub:vehicle_soc" in docs.read_text(encoding="utf-8")


async def test_vehicle_page_renders_charts(env):
    from aiohttp import web
    from car_media_hub.vehicle_web import register_vehicle_pages
    client, db, *_ = env
    await post(client, payload(rows(5, start=NOW - 600)))
    app = web.Application()
    register_vehicle_pages(app, lambda: db, clock=lambda: NOW)
    page_client = TestClient(TestServer(app))
    await page_client.start_server()
    try:
        text = await (await page_client.get("/vehicle?range=24h")).text()
        assert "<svg" in text and "SoC" in text and "Energy in" in text and "<path" in text
        empty = await (await page_client.get("/vehicle?range=bogus")).text()
        assert "Vehicle" in empty
    finally:
        await page_client.close()
