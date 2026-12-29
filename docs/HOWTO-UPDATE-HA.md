# How to install and update the add-on on a Home Assistant

The add-on can be installed from its repository, `https://github.com/makserge/car_media_hub` (see `README.md`). This guide is about the other
way, a **local add-on** ("Car Media and Trips", slug `car_media_hub`) installed from a folder. Its code is copied into the image when the image is built (`COPY app/ /app/`), so a changed file only takes
effect after the add-on is **rebuilt** (a restart is not enough).

Two kinds of Home Assistant matter here:

| | the owner's box (aarch64, offline test build) | any other Home Assistant (normal internet access) |
|---|---|---|
| Docker build can reach Debian / PyPI | no | yes |
| `Dockerfile`, `build.yaml`, `requirements.txt`, `wheels/` | the **offline variant** (see section 6) | the files of this repository (Debian base, apt packages) |
| `.rar` / `.7z` releases and the browser option | not available in the offline variant | available |
| Everything else (`app/`, `config.yaml` options, `run.sh`, docs) | same | same |

## 1. Find the add-on folder

Home Assistant reads local add-ons from the `addons` share:

- Samba share add-on: `\\<ha-address>\addons\car_media_hub\`
- SSH / Terminal add-on: `/addons/car_media_hub/`

The folder name is the add-on slug (`car_media_hub`). Inside it: `config.yaml`, `Dockerfile`, `build.yaml`, `run.sh`,
`requirements.txt`, `app/`, `docs/`, `policy/`, `translations/` (the offline variant also has `wheels/`).

## 2. Update an existing install (same Home Assistant)

1. **Back up the deployed folder** (copy it somewhere, for example `ha-addon-backup-<date>\`).
2. **Compare** the deployed folder with the new one and list what differs (`diff -rq` or a folder compare tool).
   Ignore `__pycache__`, `tests/`, and on the owner's box `Dockerfile`, `build.yaml`, `requirements.txt`, `wheels/`,
   `*.shipped` (see section 6: those are the offline variant and must **not** be overwritten).
3. **Copy only the changed files** (normally `app/car_media_hub/*.py`, `CHANGELOG.md`, `DOCS.md`, sometimes
   `translations/` and `config.yaml`). Check that the copies are identical afterwards.
4. **Version label.**
   - If you change `version:` in `config.yaml` (for example 0.0.3 to 0.0.4), Home Assistant shows **Update** after
     *Settings → Add-ons → Add-on store → ⋮ → Check for updates*.
   - If you keep the label, there is no Update button: open the add-on and use **Rebuild** (on the add-on's Info page or in its ⋮ menu, depending on the Home Assistant version).
5. Wait until the build finishes and the add-on is **Running**.
6. **Verify the running code** (section 4).

Your options (`sync_token`, directories, RSS settings, ...) and the data in `/data` are kept by Home Assistant across
updates and rebuilds. Region files live in `/share/car_media_hub/regions` and are not touched.

From 0.0.4 the add-on has two more options, `charger_refresh_days` (default 7, 0 = off) and `charger_source_url` (empty). New options
need the updated `config.yaml` and `translations/` copied too (step 3), and the add-on **Update/Rebuild** so Home Assistant re-reads the
schema; the defaults apply without any change in the options tab. The add-on looks for a charger register about 2 minutes after the start;
press **Download** on the **Maps and data** page to build the database. No file has to be copied by hand.

## 3. Install on a different Home Assistant (first time)

1. Enable the Samba share or SSH add-on on that Home Assistant.
2. Copy the whole add-on folder as `addons/car_media_hub/`. On a Home Assistant with internet access use the
   `Dockerfile` / `build.yaml` of this repository (Debian base). On one without internet access use the offline
   variant (section 6).
3. *Settings → Add-ons → Add-on store → ⋮ → Check for updates* (or reload), open **Local add-ons**, select
   **Car Media and Trips**, **Install**.
4. **Configuration** tab: at least `sync_enabled: true` and a `sync_token` (the car app needs the same token),
   check `inbox_dir`, `library_dir`, `region_storage_dir` (default `/share/car_media_hub/regions`),
   `min_free_space_gb`. Save, then **Start** (enable *Start on boot* and *Show in sidebar* if wanted).
5. Port **8100** is the sync API for the car app and cyp. Only needed when `sync_enabled` is on; the ingress page
   (port 8099 inside the add-on) is opened from the add-on's **Open Web UI** / sidebar entry.
6. In the car app: *Settings → Home Assistant sync* needs the address `http://<ha-address>:8100` and the same token;
   *Settings → Offline data* needs the map server address (the same URL). The app starts to report its regions to
   the add-on, which lists the car under *Maps and data → Car app devices*.
7. Regions: copy the region folders into `/share/car_media_hub/regions/<id>/` (`map.pmtiles`, `places.sqlite`,
   `manifest.json`; a routing group such as `germany/routing.tar`) and press **Rescan**, or import from a URL on the
   Maps and data page. Files are offered to the car once they are hashed and unchanged for 30 seconds.

## 4. Check which code is running (build stamp)

The Maps and data page ends with a grey footer line: `build <id> · started <time> · v<version>`; the same data is in the
`build` key of `/regions/api/list` and `/api/regions/devices`. The id is the first 10 hex characters of a SHA-256 over
all `*.py` files of the add-on.

On the PC compute the id of the folder you deployed and compare:

```
python tools/addon_build_id.py \\<ha-address>\addons\car_media_hub\app\car_media_hub
```

- Same id: the running container has exactly this code.
- Different id or no footer: the container is older than the files. Rebuild the add-on and reload the page (Ctrl+F5).
- `v` stays empty when the image has no `config.yaml` (the offline variant does not copy it). That is harmless.

A request to port 8100 without the token answers `401 {"error":"unauthorized"}`: that is the normal state, not a fault.

## 5. Roll back

1. Stop the add-on.
2. Copy the backup folder from step 1 of section 2 over the add-on folder (the same files you changed).
3. **Rebuild**, then check the build id as in section 4.

The car app does not need a matching rollback: the new catalogue fields (`installOrder`, `cancel`, `cancelRevision`,
`updating`) are optional and ignored by older apps, and an older add-on simply lacks them (then a cancel on the
Home Assistant page does not reach a running download on the car, and the queue order is not shared).

## 6. The offline variant (a Home Assistant whose Docker build has no internet access)

The owner's box cannot reach the Debian, Alpine or PyPI servers while building. Its folder therefore differs from the
repository in five places; keep these when you update, and use them to set up a similar box:

- `Dockerfile`: no `apt-get`; installs the Python packages from `wheels/` (`pip install --no-index --find-links`),
  leaves out 7zip/bsdtar and Chromium.
- `build.yaml`: `build_from: aarch64: ghcr.io/home-assistant/aarch64-base-python:3.12-alpine3.20` (an image that is
  already on the box).
- `requirements.txt`: `aiohttp>=3.11,<4` and `mutagen>=1.47,<2`.
- `wheels/`: the wheels for Python 3.12 / musllinux / aarch64, 11 files, 3.3 MB (aiohttp, multidict, yarl,
  frozenlist, propcache, aiosignal, attrs, idna, aiohappyeyeballs, typing_extensions, mutagen).
- `Dockerfile.shipped`, `build.yaml.shipped`: copies of the repository files, for reference.

A copy of these files is in the handover archive under `car_media_hub/offline-variant/`. To rebuild the wheels
for another architecture, run on a PC with internet access:

```
pip download --only-binary=:all: --python-version 3.12 --platform musllinux_1_2_aarch64 -r requirements.txt -d wheels
```

(use `musllinux_1_2_x86_64` for amd64 and the matching `build_from` base image).

## 7. Troubleshooting

| symptom | cause / fix |
|---|---|
| The page still shows old wording after a copy | the add-on was not rebuilt, or the browser cached the page: Rebuild, then Ctrl+F5, then compare the build id |
| No Update button | the version in `config.yaml` is unchanged: use Rebuild, or change the label |
| Build fails with a network error | the Home Assistant has no internet access: use the offline variant (section 6) |
| `browser_enabled` is on, the Media page says "cannot run here: Chromium is not installed in this add-on image" | the offline variant (section 6) has no Chromium, no Xvfb and no `browser` user: the embedded browser cannot work there. Feed items open in your own browser; switch `browser_enabled` off, or build with the repository `Dockerfile` on a box with internet access |
| Build fails: "Dockerfile not found" / unknown add-on | the folder name or slug is wrong; the folder must be `addons/car_media_hub/` with `config.yaml` inside |
| A region shows "Wanted ... queue position" although installed | add-on older than 2026-11-18 (before the "done" display): update it |
| A region in the car app does not stop after Cancel on the Home Assistant page | the add-on is older than the cancel state, or the car app is older than 2026-11-18: update both |
| Car shows the regions as queued/paused for a long time | the box is asleep or its Wi-Fi is weak; the install continues by itself when it is awake and online |
