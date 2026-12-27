# Vehicle values API (add-on 0.0.11)

The car app sends sampled vehicle signals (state of charge, HV power, 12 V, temperatures ...) in batches to the
sync port of the add-on. They are stored in SQLite, published as live sensors in Home Assistant, optionally
imported as long-term statistics with their original time stamps, and drawn on the add-on's **Vehicle** page.

Same port (8100), same token and the same plain-HTTP caveat as `docs/TRIPS_API.md`. Needs `sync_enabled`,
`sync_token` and `vehicle_export_enabled` (default on; when off the endpoint answers `503 vehicle_export_disabled`).

## POST /api/vehicle/samples

Headers: `Authorization: Bearer <sync_token>`, `Content-Type: application/json; charset=utf-8`, optionally
`Content-Encoding: gzip`. Limits: at most **5 MB** body (measured after decompression) and at most **5000 rows**;
both answer **413**.

```json
{
  "v": 1,
  "vehicle": "ID.3",
  "batch": "6f1c9d0e-7b6e-4f6e-9d1a-2c3b4d5e6f70",
  "rows": [
    { "t": "2026-12-16T08:15:10Z",
      "soc": 63.4, "soc_bms": 61.0,
      "hv_v": 371.2, "hv_a": -18.4, "hv_kw": -6.83,
      "hv_t_min": 17.5, "hv_t_max": 19.0,
      "cell_v_min": 3841, "cell_v_max": 3855, "cell_v_delta": 14,
      "v12": 14.012, "v12_soc": 88,
      "speed": 83.5, "odo": 20314.2, "temp_out": 3.5,
      "range": 238, "chg_kw": 0.0,
      "e_in_wh": 1234567, "e_out_wh": 7654321,
      "charge_state": 0, "drive_state": 2 }
  ]
}
```

* `v`: format version, must be `1` (default 1 when absent; anything else: `400 unsupported_version`).
* `vehicle`: text, 1-64 characters, no control characters (the same string as `vehicle` of a trip).
* `batch`: optional text (uuid), only logged. Idempotency is **not** by batch but by `(vehicle, t, key)`.
* `t`: ISO 8601 with a time zone (`Z`), whole seconds. Accepted window: 400 days back to 1 day ahead, and not older
  than `vehicle_raw_days`, or 22 days when that is smaller (older rows are rejected individually).
* Omit a key when the signal is unknown, stale or mock; never send 0 as a placeholder (null is tolerated and
  skipped). Unknown keys are ignored (a newer app works with an older add-on). A row without any known key is
  rejected.

| key | unit | accepted range | HA entity (`sensor.car_media_hub_vehicle_` + ...) | statistic id (`car_media_hub:vehicle_` + ...) |
|---|---|---|---|---|
| soc | % | 0..100 | `soc` | `soc` |
| soc_bms | % | 0..100 | `soc_bms` | `soc_bms` |
| hv_kw | kW | -400..400 | `hv_power` | `hv_power` |
| hv_v | V | 0..1000 | `hv_voltage` | `hv_voltage` |
| hv_a | A | -1500..1500 | `hv_current` | `hv_current` |
| hv_t_min / hv_t_max | degC | -60..150 | `hv_temp_min` / `hv_temp_max` | same |
| cell_v_min / cell_v_max / cell_v_delta | mV | 0..6000 | `cell_v_min` / `cell_v_max` / `cell_v_delta` | same |
| v12 | V | 0..20 | `v12` | `v12` |
| v12_soc | % | 0..100 | `v12_soc` | `v12_soc` |
| speed | km/h | 0..300 | `speed` | `speed` |
| odo | km | 0..5 000 000 | `odometer` (total_increasing) | `odometer` |
| temp_out | degC | -60..150 | `outside_temp` | `outside_temp` |
| range | km | 0..2000 | `range` | `range` |
| chg_kw | kW | -400..400 | `charge_power` | `charge_power` |
| e_in_wh / e_out_wh | Wh (shown as kWh) | 0..1e12 | `energy_in` / `energy_out` (total_increasing) | same |
| charge_state / drive_state | code | 0..255 | `charge_state` / `drive_state` (text) | not imported |

`charge_state`: 0 unplugged, 1 plugged in, 2 AC charging, 3 DC charging, 4 charged, 5 fault. `drive_state`: 0 off, 1 accessory,
2 ready. The sensors and the Vehicle page show the text (`code N` for an unknown code; the sensor attribute `code` has the number);
buckets and hours of these two use the last value, never a mean. The GET below returns the code.

A value outside its range rejects that row (not the batch). Values are stored as sent; Wh is converted to kWh only
for the sensors, statistics and charts.

### Answer

`200`:

```json
{"stored": 118, "updated": 2, "rejected": 1,
 "errors": [{"index": 17, "reason": "soc out of range (0..100)"}],
 "newest": "2026-12-16T09:01:50Z"}
```

`stored` = rows that added at least one new `(t, key)`, `updated` = rows that only replaced existing values,
`rejected` = invalid rows (at most 100 reasons are listed). Valid rows are stored even when others are rejected.
Sending a batch again is safe: it changes nothing but `updated`. Two rows with the same second inside one request
are merged. `newest` is `null` when nothing was stored.

Other answers: `400 invalid_json` / `invalid_body` / `unsupported_version`, `401 unauthorized`,
`413` (`too_many_items`, or `request_entity_too_large` for the body size; the app halves the batch),
`503 vehicle_export_disabled`.

### curl

```sh
TOKEN='<sync_token>'; BASE=http://homeassistant.local:8100
curl -sS -X POST "$BASE/api/vehicle/samples" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"v":1,"vehicle":"ID.3","rows":[{"t":"2026-12-16T08:15:10Z","soc":63.4,"hv_kw":-6.83,"v12":14.01}]}'

# gzip
gzip -c batch.json | curl -sS -X POST "$BASE/api/vehicle/samples" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -H 'Content-Encoding: gzip' --data-binary @-
```

## GET /api/vehicle/samples (debugging)

`?key=soc&vehicle=ID.3&since=<iso>&until=<iso>&step=<seconds>`: `key` is required (one of the keys above), the
vehicle defaults to the first one seen, the period to the last 24 h, `step` > 0 averages into buckets (max 7 days).
Answer: `{"vehicle", "key", "unit", "count", "points": [{"t": "...Z", "v": 63.4}]}` (at most 20 000 points).

```sh
curl -sS -H "Authorization: Bearer $TOKEN" "$BASE/api/vehicle/samples?key=soc&step=300"
```

## What the add-on does with the rows

1. **Storage**: table `vehicle_samples(vehicle, t_ts, k, v)` (`WITHOUT ROWID`, primary key `(vehicle, t_ts, k)`),
   plus `vehicle_hourly` (count, mean, min, max, first, last per hour, recomputed for every touched hour).
2. **Retention**: raw samples older than `vehicle_raw_days` (default 90, 7..3650) are deleted daily (rounded down
   to the hour), but never before 22 days: the app holds unsent rows for 21 days and deletes them after any `200`, and an hour
   whose samples are gone could not be recomputed when more of its rows arrive; the hourly aggregates stay without limit. 20 signals sampled every 10 s for 3 h a day are about
   2 million rows (~100 MB) in 90 days.
3. **Live sensors** `sensor.car_media_hub_vehicle_*` (REST states, `device_class` / `state_class` /
   `unit_of_measurement` as in the table, `last_sample` attribute), published after a batch, every 10 minutes and on
   Home Assistant's `homeassistant_started` event. Values that stay meaningful when the car is parked (`soc`, `soc_bms`, `range`,
   `odo`, `e_in_wh`, `e_out_wh`, `v12`, `v12_soc`, `hv_t_min`, `hv_t_max`, `temp_out`) always show the newest stored value,
   also after a late batch; `last_sample` tells its age. The momentary ones (all others) are published after a batch only
   when the value is less than 5 minutes old (so a back-filled batch never shows as "now") and become `unavailable` after
   15 minutes. REST states have no `unique_id`, so they cannot be renamed in the UI.
   The first vehicle ever seen has the plain names; another vehicle gets its name in the entity id
   (`sensor.car_media_hub_vehicle_zoe_soc`).
4. **Statistics** (option `vehicle_statistics_import`, default **off**): hourly, every hour touched since the last
   success is imported with its original time stamp through the websocket command `recorder/import_statistics`
   (`source` `car_media_hub`, statistic ids `car_media_hub:vehicle_*`). Measurements import mean/min/max,
   `total_increasing` signals import `state` and a `sum` counted from the first value ever stored. Importing an
   hour again replaces it. The metadata is sent in the format of Home Assistant 2025.11+ (`mean_type`,
   `unit_class`); when that is refused the older format (`has_mean`) is tried and remembered. After 3 failed rounds
   in a row the import is switched off until the add-on restarts and the log says why (the Supervisor token may
   not be allowed to call it on your version; the Vehicle page and the live sensors are not affected).
5. **Vehicle page** in the Ingress UI: one SVG chart per signal for 24 h / 7 d / 30 d / 90 d.
6. **Dashboard**: `docs/lovelace-vehicle.yaml` (history-graph for the live sensors, statistics-graph for the
   imported statistics); the add-on also copies it to `/share/car_media_hub/lovelace-vehicle.yaml` at start.

The car is asked for values only while the Vehicle screen of the car app is open (or during an EV trip), so there is no data for a
parked car or a closed app. What to set up in the app: DOCS.md, *Vehicle values*.
