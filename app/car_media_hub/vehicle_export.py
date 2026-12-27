"""Vehicle value export (docs/VEHICLE_API.md): the car app sends batches of sampled signals.

* ``POST /api/vehicle/samples`` validates and stores the rows in SQLite (idempotent by vehicle, time and key).
* :class:`VehicleService` publishes the newest values as ``sensor.car_media_hub_vehicle_*`` (REST states, republished
  periodically because Home Assistant forgets them), imports hourly statistics with their original timestamps
  (``recorder/import_statistics``, behind the option ``vehicle_statistics_import``) and prunes old raw samples.
* The Ingress page with the history charts is in :mod:`car_media_hub.vehicle_web`.

Values are stored as they arrive (the units of the signal catalogue); the unit conversion of a signal (Wh to kWh)
happens only when publishing, importing statistics or drawing.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from aiohttp import web

from .db import Database
from .ha import HAClient
from .trips import MAX_BODY_BYTES, Invalid, _json, _error, _body_json, _number, _text, parse_time

log = logging.getLogger(__name__)

MAX_ROWS = 5000
MAX_REASON_ITEMS = 100
STORE_CHUNK = 100  # rows validated or stored in one go; the event loop runs in between
APP_KEEPS_DAYS = 22  # the app holds unsent rows for 21 days (plus one of margin); it deletes them after any 200 answer
PAST_LIMIT_S = 400 * 86400  # a row older than this is a wrong clock
FUTURE_LIMIT_S = 86400  # ... and one newer than this too
FRESH_AFTER_BATCH_S = 300  # a batch publishes the live sensors only when its newest row is this young
UNAVAILABLE_AFTER_S = 900  # a momentary sensor whose newest sample is older than this becomes "unavailable"
REPUBLISH_S = 600
STATS_INTERVAL_S = 3600
STATS_FIRST_DELAY_S = 60
STATS_CHUNK = 500  # statistics per websocket command
STATS_MAX_FAILS = 3  # whole import rounds in a row that fail before it is switched off until the next start
ENTITY_PREFIX = "sensor.car_media_hub_vehicle_"
STATISTIC_SOURCE = "car_media_hub"
STATISTIC_PREFIX = "car_media_hub:vehicle_"
LOVELACE_NAME = "lovelace-vehicle.yaml"
LOVELACE_SOURCE = Path(__file__).parent / "static" / LOVELACE_NAME
DEGC = "°C"


@dataclass(frozen=True)
class Spec:
    key: str  # key in the payload
    suffix: str  # entity id suffix and statistic id suffix
    name: str
    unit: str | None
    device_class: str | None
    state_class: str | None  # measurement or total_increasing (None: plain state)
    lo: float
    hi: float
    scale: float = 1.0  # published value = stored value * scale
    unit_class: str | None = None  # Home Assistant unit converter class, for the statistics metadata
    digits: int = 3
    keep: bool = False  # still meaningful when the car is parked: the last value stays, whatever its age
    states: tuple[str, ...] = ()  # names of the codes 0, 1, 2 ... of a state signal (never averaged)

    @property
    def total(self) -> bool:
        return self.state_class == "total_increasing"


_SPEC_LIST = (
    Spec("soc", "soc", "SoC", "%", "battery", "measurement", 0, 100, keep=True),
    Spec("soc_bms", "soc_bms", "SoC (BMS)", "%", "battery", "measurement", 0, 100, keep=True),
    Spec("hv_kw", "hv_power", "HV battery power", "kW", "power", "measurement", -400, 400, unit_class="power"),
    Spec("hv_v", "hv_voltage", "HV battery voltage", "V", "voltage", "measurement", 0, 1000, unit_class="voltage"),
    Spec("hv_a", "hv_current", "HV battery current", "A", "current", "measurement", -1500, 1500,
         unit_class="electric_current"),
    Spec("hv_t_min", "hv_temp_min", "HV battery temperature min", DEGC, "temperature", "measurement", -60, 150,
         unit_class="temperature", keep=True),
    Spec("hv_t_max", "hv_temp_max", "HV battery temperature max", DEGC, "temperature", "measurement", -60, 150,
         unit_class="temperature", keep=True),
    Spec("cell_v_min", "cell_v_min", "Cell voltage min", "mV", "voltage", "measurement", 0, 6000,
         unit_class="voltage"),
    Spec("cell_v_max", "cell_v_max", "Cell voltage max", "mV", "voltage", "measurement", 0, 6000,
         unit_class="voltage"),
    Spec("cell_v_delta", "cell_v_delta", "Cell voltage spread", "mV", None, "measurement", 0, 6000),
    Spec("v12", "v12", "12 V battery voltage", "V", "voltage", "measurement", 0, 20, unit_class="voltage",
         keep=True),
    Spec("v12_soc", "v12_soc", "12 V battery charge", "%", "battery", "measurement", 0, 100, keep=True),
    Spec("speed", "speed", "Speed", "km/h", "speed", "measurement", 0, 300, unit_class="speed"),
    Spec("odo", "odometer", "Odometer", "km", "distance", "total_increasing", 0, 5_000_000,
         unit_class="distance", keep=True),
    Spec("temp_out", "outside_temp", "Outside temperature", DEGC, "temperature", "measurement", -60, 150,
         unit_class="temperature", keep=True),
    Spec("range", "range", "Range", "km", "distance", "measurement", 0, 2000, unit_class="distance", keep=True),
    Spec("chg_kw", "charge_power", "Charge power", "kW", "power", "measurement", -400, 400, unit_class="power"),
    Spec("e_in_wh", "energy_in", "Energy in", "kWh", "energy", "total_increasing", 0, 1e12, scale=0.001,
         unit_class="energy", keep=True),
    Spec("e_out_wh", "energy_out", "Energy out", "kWh", "energy", "total_increasing", 0, 1e12, scale=0.001,
         unit_class="energy", keep=True),
    # the codes of the app's ChargeState and DriveState (SignalCatalogue.kt)
    Spec("charge_state", "charge_state", "Charge state", None, None, None, 0, 255, digits=0,
         states=("unplugged", "plugged in", "AC charging", "DC charging", "charged", "fault")),
    Spec("drive_state", "drive_state", "Drive state", None, None, None, 0, 255, digits=0,
         states=("off", "accessory", "ready")),
)
SPECS: dict[str, Spec] = {s.key: s for s in _SPEC_LIST}


def slug(vehicle: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", vehicle.lower()).strip("_") or "vehicle"


def entity_id(spec: Spec, vehicle_slug: str = "") -> str:
    return ENTITY_PREFIX + (vehicle_slug + "_" if vehicle_slug else "") + spec.suffix


def statistic_id(spec: Spec, vehicle_slug: str = "") -> str:
    return STATISTIC_PREFIX + (vehicle_slug + "_" if vehicle_slug else "") + spec.suffix


def scaled(spec: Spec, value: float) -> float | int:
    out = round(value * spec.scale, spec.digits)
    return int(out) if spec.digits == 0 else out


def shown(spec: Spec, value: float) -> float | int | str:
    """The value as people see it: the scaled number, or the name of a state code (``code 9`` for an unknown one)."""
    out = scaled(spec, value)
    if not spec.states:
        return out
    return spec.states[int(out)] if 0 <= out < len(spec.states) else f"code {out}"


# -- validation ----------------------------------------------------------------------------------


def validate_row(raw: Any, now: float, oldest: float) -> tuple[float, dict[str, float]]:
    """``(t_ts, {key: value})`` of one row, or raises :class:`Invalid`. Unknown keys are ignored (newer app)."""
    if not isinstance(raw, dict):
        raise Invalid("row must be a JSON object")
    if raw.get("t") is None:
        raise Invalid("t is required")
    _, ts = parse_time(raw["t"], "t")
    if ts < now - PAST_LIMIT_S or ts > now + FUTURE_LIMIT_S:
        raise Invalid("t is outside the accepted window (400 days back, 1 day ahead)")
    if ts < oldest:
        raise Invalid("t is older than the retention period (vehicle_raw_days, at least 22 days)")
    values: dict[str, float] = {}
    for key, spec in SPECS.items():
        value = raw.get(key)
        if value is None:
            continue
        values[key] = _number(value, key, spec.lo, spec.hi)
    if not values:
        raise Invalid("row has no known signal")
    return ts, values


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# -- Home Assistant: live sensors ----------------------------------------------------------------


def build_sensor(spec: Spec, vehicle: str, vehicle_slug: str, t_ts: float, value: float, now: float,
                 after_batch: bool) -> tuple[str, Any, dict[str, Any]] | None:
    """``(entity_id, state, attributes)`` of one live sensor or None when nothing is to be published.

    A signal that stays meaningful when the car is parked (``Spec.keep``: SoC, range, odometer ...) is published with its
    last value whatever its age, ``last_sample`` tells when that was. A momentary one (speed, power, states ...) is
    published after a batch only when the sample is young (< 5 min), so a back-filled old batch never shows up as the
    current value; the periodic republish keeps it up to 15 min and then says ``unavailable``.
    """
    age = now - t_ts
    if after_batch and not spec.keep and age > FRESH_AFTER_BATCH_S:
        return None
    attrs: dict[str, Any] = {
        "friendly_name": f"Vehicle {spec.name}" if not vehicle_slug else f"Vehicle {vehicle} {spec.name}",
        "last_sample": iso(t_ts),
    }
    if spec.unit:
        attrs["unit_of_measurement"] = spec.unit
    if spec.device_class:
        attrs["device_class"] = spec.device_class
    if spec.state_class:
        attrs["state_class"] = spec.state_class
    state: Any = "unavailable" if not spec.keep and age > UNAVAILABLE_AFTER_S else shown(spec, value)
    if spec.states and state != "unavailable":
        attrs["code"] = scaled(spec, value)
    return entity_id(spec, vehicle_slug), state, attrs


# -- Home Assistant: statistics --------------------------------------------------------------------


def _hour_iso(hour_ts: float) -> str:
    return datetime.fromtimestamp(hour_ts, timezone.utc).isoformat(timespec="seconds")  # ...+00:00


def build_statistics(spec: Spec, vehicle: str, vehicle_slug: str, hours: Iterable[dict[str, float]],
                     baseline: float | None, style: str = "modern") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``(metadata, stats)`` for ``recorder/import_statistics`` from hourly aggregate rows.

    ``style``: ``modern`` (``mean_type`` and ``unit_class``, Home Assistant 2025.11 and later) or ``legacy``
    (``has_mean``). Measurement signals import mean/min/max; ``total_increasing`` signals import ``state`` and a
    ``sum`` counted from the first value ever stored (so it is the same whenever it is recomputed).
    """
    sid = statistic_id(spec, vehicle_slug)
    name = f"Vehicle {spec.name}" if not vehicle_slug else f"Vehicle {vehicle} {spec.name}"
    metadata: dict[str, Any] = {
        "source": STATISTIC_SOURCE,
        "statistic_id": sid,
        "name": name,
        "unit_of_measurement": spec.unit,
        "has_sum": spec.total,
    }
    if style == "legacy":
        metadata["has_mean"] = not spec.total
    else:
        metadata["mean_type"] = 0 if spec.total else 1
        metadata["unit_class"] = spec.unit_class
    stats: list[dict[str, Any]] = []
    for row in hours:
        start = _hour_iso(row["hour_ts"])
        if spec.total:
            base = baseline if baseline is not None else row["first"]
            stats.append({"start": start, "state": round(row["last"] * spec.scale, 6),
                          "sum": round((row["last"] - base) * spec.scale, 6)})
        else:
            stats.append({"start": start, "mean": round(row["mean"] * spec.scale, 6),
                          "min": round(row["min"] * spec.scale, 6), "max": round(row["max"] * spec.scale, 6)})
    return metadata, stats


# -- service -----------------------------------------------------------------------------------------


class VehicleService:
    """Publishing, statistics import and pruning for the stored vehicle samples (never raises)."""

    def __init__(self, db: Database, ha: HAClient | None, *, enabled: bool = True, raw_days: int = 90,
                 stats_import: bool = False, clock: Callable[[], float] = time.time) -> None:
        self.db = db
        self.ha = ha
        self.enabled = enabled
        self.raw_days = raw_days
        self.stats_import = stats_import
        self._clock = clock
        self._tasks: set[asyncio.Task[None]] = set()
        self._style = "modern"
        self._import_fails = 0
        self.import_disabled = False

    # -- naming
    def primary(self, vehicle: str | None = None) -> str | None:
        """The first vehicle ever seen is the primary one (plain entity names); others get a name suffix."""
        value = self.db.get_state("vehicle_primary")
        if value is None and vehicle is not None:
            self.db.set_state("vehicle_primary", vehicle)
            return vehicle
        return value

    def vehicle_slug(self, vehicle: str) -> str:
        return "" if vehicle == self.primary(vehicle) else slug(vehicle)

    @property
    def keep_days(self) -> int:
        """Days raw samples are kept: ``vehicle_raw_days``, but not less than the app may hold unsent rows. An hour whose
        samples are pruned while more of its rows can still arrive would get a wrong hourly value for ever."""
        return max(self.raw_days, APP_KEEPS_DAYS)

    def oldest_accepted(self, now: float) -> float:
        return float(int((now - self.keep_days * 86400) // 3600) * 3600)

    # -- live sensors
    def sensors(self, after_batch: bool = False) -> list[tuple[str, Any, dict[str, Any]]]:
        now = self._clock()
        out: list[tuple[str, Any, dict[str, Any]]] = []
        for vehicle in self.db.vehicles():
            vs = self.vehicle_slug(vehicle)
            for key, (t_ts, value) in self.db.latest_vehicle_values(vehicle).items():
                spec = SPECS.get(key)
                if spec is None:
                    continue
                item = build_sensor(spec, vehicle, vs, t_ts, value, now, after_batch)
                if item is not None:
                    out.append(item)
        return out

    async def publish(self, after_batch: bool = False) -> None:
        if not self.enabled or self.ha is None:
            return
        try:
            states = self.sensors(after_batch)
        except Exception:
            log.exception("Vehicle sensors: reading the database failed")
            return
        for entity, state, attributes in states:
            try:
                await self.ha.set_state(entity, state, attributes)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Vehicle sensors: publishing %s failed", entity)

    def publish_soon(self, after_batch: bool = True) -> None:
        try:
            task = asyncio.get_running_loop().create_task(self.publish(after_batch))
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- statistics
    async def _import_one(self, metadata_stats: Callable[[str], tuple[dict[str, Any], list[dict[str, Any]]]]) -> None:
        """Import one statistic id with the remembered metadata style, trying the other one once on an error."""
        assert self.ha is not None
        order = [self._style] + [s for s in ("modern", "legacy") if s != self._style]
        last: Exception | None = None
        for style in order:
            metadata, stats = metadata_stats(style)
            try:
                for i in range(0, len(stats), STATS_CHUNK):
                    await self.ha.import_statistics(metadata, stats[i:i + STATS_CHUNK])
                if style != self._style:
                    log.info("Vehicle statistics: using the %s metadata style", style)
                    self._style = style
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last = exc
        assert last is not None
        raise last

    async def import_statistics(self) -> int:
        """Import the hourly aggregates changed since the last successful import; returns the statistics sent.

        The mark of the last success is stored in the database, so a failed round is simply repeated (importing
        an hour again replaces it). Never raises.
        """
        if not (self.enabled and self.stats_import and self.ha is not None) or self.import_disabled:
            return 0
        sent = 0
        try:
            while True:
                mark = float(self.db.get_state("vehicle_stats_mark") or 0)
                changed = self.db.vehicle_hourly_updated_since(mark)
                if not changed:
                    return sent
                groups: dict[tuple[str, str], list[dict[str, float]]] = {}
                for vehicle, key, row in changed:
                    groups.setdefault((vehicle, key), []).append(row)
                for (vehicle, key), rows in groups.items():
                    spec = SPECS.get(key)
                    if spec is None or spec.states:  # the mean of state codes says nothing
                        continue
                    baseline = self.db.vehicle_baseline(vehicle, key) if spec.total else None
                    vs = self.vehicle_slug(vehicle)
                    await self._import_one(
                        lambda style, spec=spec, vehicle=vehicle, vs=vs, rows=rows, baseline=baseline:
                        build_statistics(spec, vehicle, vs, rows, baseline, style))
                    sent += len(rows)
                self.db.set_state("vehicle_stats_mark", repr(max(r["updated"] for _, _, r in changed)))
                self._import_fails = 0
                if len(changed) < 5000:
                    return sent
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._import_fails += 1
            log.warning("Vehicle statistics import failed (%d): %s", self._import_fails, exc)
            if self._import_fails >= STATS_MAX_FAILS:
                self.import_disabled = True
                log.warning("Vehicle statistics import switched off until the add-on restarts; the Vehicle page "
                            "and the live sensors keep working (see docs/VEHICLE_API.md)")
            return sent

    def prune(self) -> int:
        """Drop raw samples older than :attr:`keep_days`; the hourly aggregates stay."""
        try:
            return self.db.prune_vehicle_samples(self._clock() - self.keep_days * 86400)
        except Exception:
            log.exception("Vehicle samples: pruning failed")
            return 0

    # -- loops
    async def run_maintenance(self, stop: asyncio.Event) -> None:
        """Hourly statistics import and daily pruning until ``stop``."""
        delay = STATS_FIRST_DELAY_S
        last_prune = 0.0
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                pass
            delay = STATS_INTERVAL_S
            await self.import_statistics()
            if self._clock() - last_prune > 86400:
                last_prune = self._clock()
                self.prune()


def install_lovelace(target_dir: Path, source: Path = LOVELACE_SOURCE) -> bool:
    """Copy the ready-made dashboard to ``target_dir`` (e.g. /share/car_media_hub) when it differs; never raises."""
    try:
        if not source.is_file():
            return False
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / LOVELACE_NAME
        if target.is_file() and target.read_bytes() == source.read_bytes():
            return False
        shutil.copyfile(source, target)
        return True
    except OSError as exc:
        log.warning("Could not copy %s to %s: %s", LOVELACE_NAME, target_dir, exc)
        return False


async def republish_loop(publish: Callable[[], Any], stop: asyncio.Event, kick: asyncio.Event,
                         interval: float = REPUBLISH_S) -> None:
    """Call ``publish`` (a coroutine function) every ``interval`` seconds and whenever ``kick`` is set.

    ``kick`` is set on Home Assistant's ``homeassistant_started`` event: it forgot all REST states.
    """
    while not stop.is_set():
        waiter = asyncio.ensure_future(kick.wait())
        stopper = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait([waiter, stopper], timeout=interval, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
            stopper.cancel()
        if stop.is_set():
            return
        kick.clear()
        try:
            await publish()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Republishing the sensors failed")


# -- HTTP ----------------------------------------------------------------------------------------

_DB = web.AppKey("vehicle_db", object)
_SERVICE = web.AppKey("vehicle_service", object)


def is_vehicle_path(path: str) -> bool:
    return path == "/api/vehicle/samples"


async def store_rows(db: Database, vehicle: str, rows: list[tuple[float, dict[str, float]]]) -> tuple[int, int]:
    """``db.add_vehicle_rows`` in chunks, so a long backlog does not stall music, map transfers and the web page.

    Everything stays on the event-loop thread (the connection belongs to it) and no transaction is open while other tasks
    run. Every chunk leaves correct hourly values; after an interruption the app sends the batch again, which is idempotent.
    """
    stored = updated = 0
    for i in range(0, len(rows), STORE_CHUNK):
        new, old = db.add_vehicle_rows(vehicle, rows[i:i + STORE_CHUNK])
        stored, updated = stored + new, updated + old
        await asyncio.sleep(0)
    return stored, updated


async def _post_samples(request: web.Request) -> web.StreamResponse:
    service: VehicleService = request.app[_SERVICE]
    if not service.enabled:
        return _error(503, "vehicle_export_disabled", "switch on vehicle_export_enabled in the add-on options")
    data = await _body_json(request)
    if isinstance(data, web.Response):
        return data
    if not isinstance(data, dict):
        return _error(400, "invalid_body", "the body must be a JSON object with vehicle and rows")
    version = data.get("v", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        return _error(400, "unsupported_version", "only v 1 is supported")
    try:
        vehicle = _text(data.get("vehicle"), "vehicle", False)
        assert vehicle is not None
        batch = data.get("batch")
        if batch is not None:
            batch = _text(batch, "batch", False)
    except Invalid as exc:
        return _error(400, "invalid_body", str(exc))
    rows = data.get("rows")
    if not isinstance(rows, list):
        return _error(400, "invalid_body", "rows must be a JSON list")
    if len(rows) > MAX_ROWS:
        return _error(413, "too_many_items", f"at most {MAX_ROWS} rows per request")
    now = service._clock()
    oldest = service.oldest_accepted(now)
    good: dict[float, dict[str, float]] = {}
    errors: list[dict[str, Any]] = []
    rejected = 0
    for index, item in enumerate(rows):
        if index % STORE_CHUNK == STORE_CHUNK - 1:
            await asyncio.sleep(0)
        try:
            ts, values = validate_row(item, now, oldest)
        except Invalid as exc:
            rejected += 1
            if len(errors) < MAX_REASON_ITEMS:
                errors.append({"index": index, "reason": str(exc)})
            continue
        good.setdefault(ts, {}).update(values)  # two rows of one second in a request are merged
    stored = updated = 0
    newest: float | None = None
    if good:
        service.primary(vehicle)
        stored, updated = await store_rows(service.db, vehicle, sorted(good.items()))
        newest = max(good)
        service.publish_soon(after_batch=True)
        log.info("Vehicle samples (%s): %d stored, %d updated, %d rejected, batch %s",
                 vehicle, stored, updated, rejected, batch)
    return _json(200, {"stored": stored, "updated": updated, "rejected": rejected, "errors": errors,
                       "newest": None if newest is None else iso(newest)})


async def _get_samples(request: web.Request) -> web.StreamResponse:
    service: VehicleService = request.app[_SERVICE]
    db = service.db
    q = request.query
    try:
        key = q.get("key", "")
        if key not in SPECS:
            raise Invalid("key must be one of: " + ", ".join(SPECS))
        vehicle = q.get("vehicle") or (db.vehicles() or [None])[0]
        now = service._clock()
        since = parse_time(q["since"], "since")[1] if q.get("since") else now - 86400
        until = parse_time(q["until"], "until")[1] if q.get("until") else now
        step = int(q.get("step", "0") or 0)
        if not 0 <= step <= 86400 * 7:
            raise Invalid("step must be 0..604800 seconds")
    except (Invalid, ValueError) as exc:
        return _error(400, "invalid_parameter", str(exc))
    if vehicle is None:
        return _json(200, {"vehicle": None, "key": key, "points": []})
    spec = SPECS[key]
    points = db.vehicle_series(vehicle, key, since, until, step, last=bool(spec.states))
    return _json(200, {"vehicle": vehicle, "key": key, "unit": spec.unit, "count": len(points),
                       "points": [{"t": iso(t), "v": scaled(spec, v)} for t, v in points]})


def register_vehicle_routes(app: web.Application, service: VehicleService) -> None:
    app[_DB] = service.db
    app[_SERVICE] = service
    app.router.add_post("/api/vehicle/samples", _post_samples)
    app.router.add_get("/api/vehicle/samples", _get_samples)


__all__ = ["MAX_BODY_BYTES", "MAX_ROWS", "SPECS", "VehicleService", "build_sensor", "build_statistics",
           "install_lovelace", "is_vehicle_path", "register_vehicle_routes", "republish_loop", "shown", "store_rows",
           "validate_row"]
