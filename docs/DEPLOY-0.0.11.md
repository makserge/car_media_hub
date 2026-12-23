# Deploy note 0.0.11 (local add-on)

1. Copy the folder `car_media_hub-work` to `/addons/car_media_hub/` on the HA host (Samba or SSH).
   **Do not overwrite** `Dockerfile`, `build.yaml`, `requirements.txt` and `wheels/` of the offline variant on the box.
   Files that changed or are new: `app/car_media_hub/{vehicle_export.py, vehicle_web.py, db.py, ha.py, sync.py, trips.py,
   trips_web.py, web.py, config.py, main.py}`, `app/car_media_hub/static/lovelace-vehicle.yaml`, `config.yaml`,
   `translations/{en,de}.yaml`, `DOCS.md`, `CHANGELOG.md`, `docs/`.
2. Settings > Add-ons > Car Media and Trips: **Rebuild** (version 0.0.11 also shows as Update). Options and /data survive;
   the database gets its new tables and two trip columns automatically (the change is backward compatible).
3. Options: `vehicle_export_enabled` is on by default; `vehicle_statistics_import` is off (switch on after the first data
   arrived and check the add-on log for "Vehicle statistics import failed").
4. Dashboard: paste `/share/car_media_hub/lovelace-vehicle.yaml` (copied at start) into a dashboard's raw editor.
