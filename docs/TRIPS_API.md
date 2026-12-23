# Trips API (add-on 0.0.11)

Served on the sync port (8100, plain HTTP) together with the library sync. It needs `sync_enabled` and
`sync_token` in the add-on options; every request needs `Authorization: Bearer <sync_token>`, otherwise
the answer is `401 {"error":"unauthorized"}`. All answers are JSON (`Cache-Control: no-store`).
Bodies are limited to 5 MB (`413`). Times are ISO 8601 and must state a zone (`Z`); answers use UTC.

## Trip object

| field | type | required | rules |
|---|---|---|---|
| id | string | yes | uuid (stored lower case); the key: sending a trip again replaces it (except a missing `shape`, see below) |
| started_at, ended_at | string | yes | ISO 8601 with zone, years 2000..2100, `ended_at >= started_at` |
| start_lat, end_lat | number | yes | -90..90 |
| start_lon, end_lon | number | yes | -180..180 |
| distance_m | number | yes | 0..5 000 000 |
| duration_s | integer | yes | 0..604800 |
| energy_kwh | number | no | -100..1000 (negative = net regeneration) |
| soc_start, soc_end | number | no | 0..100 |
| avg_consumption_kwh_per_100km | number | no | -200..1000 |
| ext_temp_c | number | no | -90..70 |
| shape | string | no | polyline, precision 6 (ASCII 63..126), at most 500 000 characters. Since 0.0.13 a re-send of a known trip without `shape` (or with `""`) keeps the stored track |
| source | string | no | 1..64 characters, default `car-app` |
| vehicle | string | no | 1..64 characters |
| end_estimated | boolean | no | new in 0.0.11: the end values (soc_end, energy, consumption) are old values carried forward, not measured at the end. Stored; returned as `1`/`0`/`null`. Anything but true/false rejects the trip. |
| end_age_s | integer | no | new in 0.0.11: age in seconds of the end values when `end_estimated` is true (0..604800) |

Control characters in text fields are rejected. Unknown fields are ignored.

## POST /api/trips

Body: a JSON **list** of trips, at most 1000 items (`413 too_many_items`). Valid trips are stored even when
others are rejected.

```sh
curl -sS -X POST "$BASE/api/trips" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '[
 {"id":"6f1c9d0e-7b6e-4f6e-9d1a-2c3b4d5e6f70","started_at":"2026-12-01T08:00:00Z","ended_at":"2026-12-01T08:30:00Z",
  "start_lat":50.0,"start_lon":8.0,"end_lat":50.1,"end_lon":8.1,"distance_m":12000,"duration_s":1800,
  "energy_kwh":2.0,"soc_start":80,"soc_end":75,"ext_temp_c":4,"vehicle":"ID.3","end_estimated":true,"end_age_s":120}]'
```

Answer `200`: `{"inserted": 1, "updated": 0, "rejected": 0, "errors": []}`; an error item is
`{"index": 3, "id": "...", "reason": "distance_m out of range (0..5e+06)"}` (at most 100 listed, the counts
cover everything). `400 invalid_json` / `invalid_body` (not a list), `413` too large, `401`.

## GET /api/trips

`?since=<iso>&before=<iso>&limit=<1..1000, default 100>&shape=0|1`. Newest first by `started_at`; `since` is
exclusive. Answer `{"trips": [...], "count": n, "next_before": "<started_at of the last>" | null}`; pass
`next_before` as `before` for the next older page. `shape=0` leaves the polyline out. `400 invalid_parameter`.

## GET /api/trips/{id} and DELETE /api/trips/{id}

Return the trip, or delete it together with its samples (`{"deleted": "<id>"}`). `404 not_found` for a
malformed or unknown id.

## Samples of a trip

`POST /api/trips/{id}/samples`: a JSON list (at most 20 000) of `{t, soc, power_kw, speed_kmh, lat, lon}`
(all but `t` optional; `trip_id` is optional and must match the URL). A sample at the same instant replaces the
older one. Answer `{"stored": n, "rejected": n, "errors": [...]}`. `GET /api/trips/{id}/samples` returns
`{"trip_id", "samples", "count"}`. Samples are not removed automatically; deleting the trip removes them.

## GET /api/stats

`{"total": S, "last_30_days": S}` with `S = {"trips", "km", "kwh", "avg_kwh_per_100km"}`; the average is
kWh over the km of the trips that have a kWh value (null when none).

## EV settings

`GET /api/settings/ev` returns `{"revision": n, "updated_at": "<iso>|null", "settings": {...}}`.
`PUT /api/settings/ev` with `{"base_revision": n, "settings": {...}}` (at most 1 MB) stores the document when
`base_revision` equals the stored revision (0 = nothing stored yet) and answers the new document; a stale
revision answers `409` with the current document and `"error": "revision_conflict"`. Allowed keys of `settings`:
`operators`, `cards`, `default_tariff`, `battery`, `vehicle`, `restrict`, `updated` (validated in
`app/car_media_hub/ev_settings.py`; an unknown key or a wrong type is `400 invalid_settings` with the field).

## Home Assistant sensors

Published through the REST API (no `unique_id`), again after every upload or deletion, every 10 minutes and
when Home Assistant has started.

| entity | unit | state_class |
|---|---|---|
| `sensor.car_media_hub_last_trip_distance` | km | - (device_class distance) |
| `sensor.car_media_hub_last_trip_consumption` | kWh/100km | measurement |
| `sensor.car_media_hub_last_trip_end` | timestamp | - |
| `sensor.car_media_hub_total_distance` | km | measurement (it can fall when a trip is deleted; it is not an odometer) |
| `sensor.car_media_hub_month_energy` | kWh | total, with `last_reset` = start of the month (UTC) |
| `sensor.car_media_hub_average_consumption` | kWh/100km | measurement |

Vehicle signals: `docs/VEHICLE_API.md`.
