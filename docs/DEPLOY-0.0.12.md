# Deploy note 0.0.12 (local add-on)

1. Copy the changed files into `/addons/car_media_hub/` on the HA host. **Do not touch** `Dockerfile`, `build.yaml`, `requirements.txt`, `wheels/`.
   Changed: `app/car_media_hub/{session_guard.py, web.py, feed_web.py, trips_web.py}`, `config.yaml`, `CHANGELOG.md`, `docs/DEPLOY-0.0.12.md`.
2. Settings > Add-ons > Car Media and Trips: **Rebuild** (0.0.12). No option or database change.
3. Check in the Companion app: open Trips, wait until the session expires (or clear the app's webview cookies), tap a link: the
   "Reconnecting..." banner should appear and the page come back; CSV button saves the file; a feed item opens the real page.
