# Deploy note 0.0.13 (local add-on)

1. Copy the changed files into `/addons/car_media_hub/` on the HA host. **Do not touch** `Dockerfile`, `build.yaml`, `requirements.txt`, `wheels/`.
   Changed: `app/car_media_hub/{db.py, trips_web.py}`, `config.yaml`, `CHANGELOG.md`, `docs/TRIPS_API.md`, `docs/DEPLOY-0.0.13.md`.
2. Settings > Add-ons > Car Media and Trips: **Rebuild** (0.0.13). No option or database change (the SQL of the trip upsert only).
3. Check: Trips page, open a trip uploaded after the car app update: the route is a solid line with its bends, not a dashed
   start-to-end line. Trips stored earlier without a track stay dashed unless the car app still has their track (see the app notes).
