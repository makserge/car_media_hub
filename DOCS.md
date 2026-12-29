# Car Media and Trips

## Installation

1. In Home Assistant open **Settings -> Add-ons -> Add-on Store**.
2. Open the menu (three dots) -> **Repositories** and add the URL of the repository that hosts this add-on (the `url` in `repository.yaml`, for example `https://github.com/example/ha-car-media-hub`).
3. Install **Car Media and Trips**, review the options, and start it. A **Car Media and Trips** entry appears in the sidebar (Ingress).

## How it works

1. **Sources** deliver candidate releases: the inbox folder (also where your own browser saves files, see [Download in the add-on browser](#download-in-the-add-on-browser)), [RSS feeds](#rss-source)
   and any [plugins](#writing-a-source-plugin) you add.
2. Each candidate is hashed; one that was imported or declined before is skipped as a duplicate
   (a persistent notification names the earlier release, so a re-added inbox entry never disappears
   silently); one that failed is retried (an inbox entry when it changes or the add-on restarts,
   feeds a limited number of times). An archive that brought nothing new (all its
   tracks were already known) is skipped too, until something is deleted in the Library section. A
   release you deleted in the [Library section](#status-bar-and-library) is forgotten, so it can be
   imported again. A release folder deleted outside the Library section (Samba, File editor) is not:
   the release and its tracks stay known, so the same archive stays a duplicate.
   An inbox entry is left where it is while it is not ready: a new empty folder, a zero-byte archive or one with a
   `.part`, `.crdownload` or `.tmp` file beside it. When files are added to it during the import, it is not deleted
   afterwards but looked at again.
3. It is extracted/copied into the staging directory and cleaned:
   - hidden files and folders (names starting with `.`) and `__MACOSX` folders are removed; names with two or more leading
     dots (`...And Justice for All`) and audio files with one (`.38 Special.mp3`) are kept;
   - files with Cyrillic in the file name (and, optionally, directory name) are removed;
   - audio files with Cyrillic in text tags are removed;
   - if any FLAC remains, all MP3 files are removed;
   - optionally all tags are stripped;
   - empty folders inside a release are removed and a single wrapper folder (`Album/Album/...`) is collapsed;
   - file and folder names are made safe for phones and FAT/exFAT cards (no `" * : < > ? |`,
     backslash or control characters, no leading/trailing dots or spaces, at most 240 bytes,
     names that differ only in case get ` (2)`); renames are listed in the notification;
   - tracks already in your library, or repeated inside the release, are removed.
4. If audio remains, the cleaned release is moved to `library_dir` at once; nothing has to be approved. Every file gets that
   time as its modification time, so the car app sees it as the newest music. Without audio the release is marked empty.
5. When it cannot be moved now (not enough space, the library folder missing or unexpectedly empty), it stays in the list
   **Waiting to be added** with the reason and is tried again after every scan; **Discard** deletes it. A folder name that was
   used before is never handed out again, even after you deleted that release (the new one becomes `Album (2)`): sync
   clients keep files under an old path and would not pick up the new content.

Archives: zip and tar are extracted by the add-on itself, `.rar` with `bsdtar`
(`libarchive-tools`) and `.7z` with `7z`. Every archive is checked first: no absolute paths, no
`..`, no links or device files, and the total size must fit into the free space; `bsdtar` and `7z`
are also watched while they run and stopped when they write more than that. Hidden entries and
`__MACOSX` companions (such as `__MACOSX/._CD1.zip`) are never treated as nested archives.

**Free space.** Before every download, staging copy and extraction the add-on checks that at least
`min_free_space_gb` stays free on the disk. When it would not, the work stops without counting as
a failure, the status bar shows *waiting for free space*, and the release is tried again on a later
check. This includes an archive whose extracted size does not fit yet: it waits (it is not
hashed or downloaded again until that much is free, or for at most 2 days) instead of failing,
and the status bar names it and the space it needs. Other releases go on meanwhile, also from the
same source. Only an archive that could never fit on the disk fails. Downloads, staging and the library usually share the Home Assistant data
disk (database, backups), so keep a comfortable margin. Adding a release **copies** it when staging
and library are on different mounts (for example staging in `/share`; the
default keeps both in `/media`, see [Folders](#folders)): it then briefly needs the release's size
free a second time, until the staging copy is removed. The copy is
refused when it would leave less than 1 GiB free (the release waits; the panel says
*not enough free space*).

## Options

| Option | Default | Description |
|---|---|---|
| `inbox_enabled` | true | Watch the inbox folder. |
| `inbox_dir` | /share/car_media_hub/inbox | Drop archives or folders here. A folder of its own: everything in it is imported and then deleted (or moved to `_processed/`). Never `/share` or `/media` itself, and never a folder that contains or lies inside `library_dir` or `staging_dir` (the add-on refuses to start). |
| `staging_dir` | /media/.car_media_hub/staging | Working area for downloads and releases being checked or waiting. Not `library_dir` itself; inside the library only under a hidden (dot) folder. The default sits on the same storage as the default library, so adding is an instant move (see [Folders](#folders)). |
| `library_dir` | /media/music | Destination of the releases; the folder the sync API serves. |
| `scan_interval` | 60 | Seconds between scans (10-86400). |
| `settle_seconds` | 30 | Entry must be unchanged this long before processing. |
| `duplicate_action` | delete | `delete` or `keep` an inbox entry that was already imported. |
| `delete_source` | true | Delete processed inbox entries; otherwise move them to `_processed/`. |
| `dedupe_tracks` | true | Remove tracks already in the library. |
| `strip_all_tags` | false | Remove all tags from remaining audio files. |
| `check_directory_names` | false | Also remove files under directories with Cyrillic names. |
| `notify_service` | empty | Mobile notify service, e.g. `mobile_app_pixel_8` (without `notify.`). |
| `log_level` | info | `debug`, `info`, `warning`, `error`. |
| `max_release_size_mb` | 5000 | Largest release any download source (RSS, plugins) may fetch; larger ones are skipped or stopped. |
| `min_free_space_gb` | 50 | Keep at least this much space free (decimals allowed, `0` = no check). See *Free space*. |
| `sync_enabled` | false | Serve `library_dir` to the car app on port 8100 (cyp can use it too). See [Sync API](#sync-api). |
| `sync_token` | empty | Secret the clients send; at least 16 printable ASCII characters, no spaces. |
| `sync_dscp` | true | Mark the sync API's file and probe traffic with DSCP CS1 ("background"), so routers and Wi-Fi access points that honour it keep the sync from slowing down other traffic. Turn it off if the sync is slow on a Wi-Fi that puts such traffic into a very slow queue (some access points map CS1 to their background queue, which waits longer under contention). |
| `rss_feed_url` | empty | RSS or Atom feed (http/https). Empty = no RSS source. |
| `rss_check_time` | "03:00" | Check the feed once a day at this local time (`HH:MM`). Enter `interval` to check every `rss_poll_minutes` instead (an empty field cannot be saved in the form: it brings back `03:00`; `""` in YAML mode works too). |
| `rss_poll_minutes` | 1440 | Minutes between feed checks when `rss_check_time` is `interval` (5-10080). |
| `rss_run_on_start` | true | Also check the feed right after the add-on starts. |
| `rss_max_items_per_scan` | 10 | Feed items (releases) downloaded per check (1-1000); the rest wait for the next check. |
| `rss_allow_local_network` | false | Allow file links of the feed, and their redirects, to point into your own network. When off, such downloads are refused. `feed_url` itself may always be local. |
| `browser_enabled` | false | Switch on the embedded browser (Chromium) of the Media page. **Off by default**: with it off, nothing browser-related starts (no Chromium, Xvfb or proxy) and feed items open in your own browser. See [Download in the add-on browser](#download-in-the-add-on-browser). |
| `browser_allow_unsandboxed` | false | **Dangerous.** Without it the browser starts only when Chromium's own sandbox works in the container (on Home Assistant OS it usually does not, so the browser then stays off and says why). With it on, Chromium also runs without the sandbox: a browser exploit then reaches Home Assistant, other add-ons and your LAN directly, and the filter below does not stop it. See *Security of the browser*. |
| `region_storage_dir` | /share/car_media_hub/regions | Folder of the offline map regions (one sub-folder per region). Must be below `/share`, `/media`, `/config` or `/data/regions` (`/data` otherwise and `/addon_config` are refused: `/data` is part of every add-on backup, `/addon_config` is not a mount inside the container; `regions/**` is excluded from add-on backups), not a mount root, and never the library, staging or inbox folder nor contain or lie inside one (the add-on refuses to start). See [Offline map regions](#offline-map-regions). |
| `region_max_file_mb` | 8192 | Largest single region file for an upload or an import from a URL on the Maps and data page (1-200000). Uploads and imports also keep `min_free_space_gb` free (checked before, and every 64 MiB while streaming, also when the size is not stated) and are aborted below it. |
| `region_import_max_hours` | 6 | Overall time limit of one import from a URL, in hours (0-720, 0 = no limit). The partial download is kept and resumes. |
| `region_store_compressed` | true | Store `routing.tar` and `places.sqlite` on the share only as gzip (`routing.tar.gz`, `places.sqlite.gz` in the region folder, described by `files.json`) and offer the stream in the catalogue as `transfer`, so the car app downloads the compressed file and unpacks it (the installed file is the same). Maps stay as they are; a file that gzip does not shrink below 95 % stays as it is. Plain files exist only briefly (upload, import, conversion). Off: files get a description but are not compressed. See [Unified region folder](#unified-region-folder-compressed-only-storage). |
| `region_plain_on_demand` | true | An older car app asks for the plain `routing.tar` / `places.sqlite`: the add-on unpacks the stored file once into a temporary plain copy (`/share/car_media_hub/plain-cache/`) and serves it (`503 plain_preparing` + `Retry-After: 30` until it is ready). Off: such an app gets `503 plain_unavailable` ("update the app"). |
| `region_plain_ttl_min` | 60 | A plain copy is deleted this many minutes after its last request (1-10080); also when the file is replaced or deleted and at every add-on start. |
| `region_plain_cache_gb` | 12 | Upper limit of all plain copies together (1-10000 GB); the oldest go first, a file larger than the limit is not unpacked. |
| `charger_refresh_days` | 7 | How often the add-on looks for a newer charger register, newer imported map files and, when [Organic Maps files](#organic-maps-files) are used, a newer data version (1-365 days). It only looks: you download with **Download update** on the **Maps and data** page. 0 = no automatic check (the **Check for updates** button still works). See [Charger database](#charger-database). |
| `vehicle_export_enabled` | true | Accept the vehicle values the car app sends to `POST /api/vehicle/samples` (needs `sync_enabled`), publish them as `sensor.car_media_hub_vehicle_*` and show them on the **Vehicle** page. See [Vehicle values](#vehicle-values). |
| `vehicle_raw_days` | 90 | Raw vehicle samples are kept this many days (7-3650, but always at least 22 days, because the car app may still send rows it held back for up to 21 days); hourly minimum/mean/maximum are kept without limit. |
| `vehicle_statistics_import` | false | Import the stored vehicle history hourly into Home Assistant's long-term statistics (`car_media_hub:vehicle_*`) with the original time stamps, for `statistics-graph` cards. Needs a Home Assistant version that lets add-ons call `recorder/import_statistics`; if it is refused the log says so and the add-on stops trying until its next start. |
| `charger_source_url` | (empty) | Optional direct address of the Bundesnetzagentur Ladesaeulenregister CSV. Empty = the add-on finds the newest CSV link on the Bundesnetzagentur page. Set it when the Maps and data page says the landing page cannot be read or has changed (see *Troubleshooting the charger download*). |
| `mpd_host` | (empty) | Empty = the add-on looks for a running MPD add-on by itself. Otherwise the address of an MPD server whose music folder contains `library_dir`; `off` = never. After music was added or deleted MPD is sent `update`. |
| `mpd_port` | 6600 | Port of the MPD server. |
| `mpd_password` | (empty) | MPD password, if the server asks for one (it needs the `control` permission). |

## Status bar and library

The **Media** page is compact: one line per entry, details (files, source, license, what was removed) behind an expander,
long lists with **Show more**. At the very top, only when something waits, is **Waiting to be added** with the reason and
**Discard**. Below it the status, browser downloads, **Recently added** and the **Library**, and beside them (first on a
narrow screen) the **RSS feed**: opened items in violet, downloaded ones in green, the date of the last check, a title
filter and All / New / Viewed / Downloaded.

The status bar shows:

- **Activity**: idle, checking a source, downloading (with a progress bar and **Stop**),
  processing or indexing. **Stop** ends the current download; the release is not counted as a
  failure and is fetched again on the next check.
- **Sources**: per source the last and next check, the result of the last check (for example
  `2 new, 5 unchanged, 1 failed`) and **Check now**.
- **Disk**: free space against `min_free_space_gb`, with a warning while waiting for space.
- **Sync API**: listening or why not, the number of files served, and names it had to leave out
  (empty files and symbolic links are skipped silently and are not shown). While the API answers
  `503` (library missing, unreadable or unexpectedly empty) a warning says why, with **Confirm**.

The **Library** section has a name filter and **Refresh**; it lists the top level of `library_dir` (it is listed again by itself when a release is
added or something is deleted) and lets you delete a release folder or file (after a confirmation). The car app then removes its copy on the next sync; cyp
keeps its copies. Deleting also makes Car Media and Trips forget that release (or just the deleted
tracks), so the same archive can be imported again and its tracks no longer count as known. RSS
still never downloads a known URL again.

## Notifications and events

Every added release creates a persistent notification with what was removed; with `notify_service` set (for example
`mobile_app_pixel_8`) a short mobile notification is sent too. A release that has to wait is announced once with the reason.

The custom event `car_media_hub_decision` with data `{"id": "<release id>", "decision": "approve" | "decline"}` still works for a
waiting release: `decline` discards it, `approve` tries to add it now.

## RSS source

Set `rss_feed_url` to an RSS 2.0 or Atom feed (http or https) and every new feed item becomes one
release: its files are downloaded into `staging_dir/_downloads/rss/`, extracted and cleaned like
any other release, and then go to the library. The release is named after the item title, so items land in
`library_dir/<item title>/`.

When the feed is checked:

- once a day at `rss_check_time` (local time of the add-on), or every `rss_poll_minutes` when
  `rss_check_time` is `interval` (or `""` in YAML mode; the Configuration form cannot save an empty
  value);
- right after start when `rss_run_on_start` is on;
- when you press **Check now** in the status bar.

When the feed cannot be read, it is tried again after 5, 15 and then every 60 minutes (never later than the normal
schedule). An item that does not fit on the disk waits without blocking the items after it.

Each item is one release, identified by its `guid` (Atom: `id`), else its link, else its first
enclosure. Some feeds give every item the same link (the show's home page) and no guid: items that
share an id but point to different files (compared by their full enclosure URLs, so
`download.php?id=1` and `?id=2` differ) are then told apart, and the id becomes `<id>#<hash>`, a hash
of the item title and its enclosure URLs without the query string (a rotating token in the query
does not make an item new). Only items with exactly the same URLs count as one. Feeds that list just
their latest item under the shared link work too: a later item whose title or files differ from the
one handled before is downloaded under its own id. So every episode is downloaded. One limit: items
with the same title whose URLs differ only in a query that also carries a rotating token look like one
item. A malformed URL in one item is ignored (and logged)
instead of breaking the whole feed. A feed served without a charset is decoded with the encoding its
`<?xml ... encoding="..."?>` declaration names.

At most `rss_max_items_per_scan` items are downloaded per check; the rest wait for the next one.
URLs that were downloaded before are never fetched again, and tracks that are already in the
library are removed by the duplicate filter, so a re-published item only brings new tracks.
A failing item is retried on the next checks; after 3 failures it is parked and retried once a
day. A release larger than `max_release_size_mb` is not downloaded: feeds rarely declare sizes, so
the download stops when the limit is reached.

More feeds: add RSS sources to `/config/sources.json` (each with its own `name`; see
[Writing a source plugin](#writing-a-source-plugin)):

```json
[
  {"type": "rss", "name": "psy", "feed_url": "https://example.com/psy/feed/",
   "check_time": "04:30"}
]
```

Settings of an `rss` source: `feed_url` (required), plus the common `name`, `check_time`, `poll_minutes` (1440),
`run_on_start` (true), `max_items_per_scan` (10).

### Which links are downloaded

Only the files a feed item declares itself: `<enclosure>` links (RSS) and `rel="enclosure"` links
(Atom). The add-on never opens an item's page and never looks for file links on it, so an item
without an enclosure is skipped by the automatic check. For those items, open them from the **RSS feed**
block on the **Media** page and download the file yourself, see [Download in the add-on browser](#download-in-the-add-on-browser).

File names come from the URL or from the server's `Content-Disposition` header (for links like
`download.php?id=5`). Only http and https links are followed.

## Download in the add-on browser

Some sites hide the file behind several pages (a button, a form, a waiting page, a captcha). The add-on does
not click through them by itself; it gives you a browser of its own for that. It is **off by default**: set
`browser_enabled: true` and restart the add-on first. Read *Security of the browser* below before you do.

1. On the **Media** page open the **RSS feed** block (every item of the feed; opened ones are violet, the ones whose download is complete are green and marked **downloaded**) and
   click an item's title. The page opens in a live Chromium that runs inside the add-on: you see it as a picture
   and click and type into it. The arrow next to a title opens the same page in your own browser instead.
2. Do the steps of the site. A download is accepted only right after your own click, key press or opened address
   (up to 5 seconds) and only **one** download per click, only if it is an archive and only if the page itself (not an
   embedded frame such as an advertisement) starts it; a file that a page starts by itself is cancelled and listed as
   *blocked*. Opening a feed item or reloading is not a click. Accepted files are saved in a private folder, not in your inbox.
3. When the download is complete the add-on copies it to its own *browser* inbox (`/data/browser-downloads`, not
   shared), which picks it up after `settle_seconds`, extracts it, cleans it and
   adds it to the library like any other release. Only files whose download you started are accepted (see above), and only
   audio survives the cleaning. The downloads of the open page are listed
   under the picture, and the item is marked **downloaded** by itself when a file has arrived (opening an item does not mark it).
   **Unfinished downloads.** A download that gets no data for two minutes is continued by the add-on itself from where it
   stopped, with the cookies of the embedded browser; after a lost connection it tries again with growing pauses. This needs a server
   that supports it: the add-on asks for a little of what it already has and compares it, and when the server cannot
   continue or serves another file, the download is left as it is and its line says why. **Stop** keeps what was
   downloaded, also over a restart of the add-on (it is then listed as *paused*):
   - **Resume** continues it. When the link is no longer valid, start the download again on its site: a download of the
     same size with the same content continues the paused one instead of starting at zero. After a restart of the
     add-on a site may ask you to log in again first.
   - **Open the page** opens the page the download was started on in the embedded browser again, to start it there. For a
     download of an add-on version before 0.0.19 the page may not be known: **Open the site** then opens the start page of the
     site (or of the server the file came from). The address is kept with the piece in `/data/browser-partial` and never shown.
     The saved part can only be used when the server lets the add-on ask for the new link a second time; with a link that
     works once, or a server that allows one connection, the new download starts at zero.
   - **Unpack what is there** adds the complete files of an unfinished zip, rar or tar archive to the library as
     `<name> (incomplete)`; the file at the cut is left out. A 7z archive has its table of contents at the end and cannot
     be unpacked in part. The piece stays until you delete it.
   - **Delete** removes the piece. A piece that got no data for **30 days** is deleted by itself; with less than 2 GB of free disk
     space the oldest ones go earlier. Pieces are in `/data/browser-partial` and not part of backups.
4. The browser stops by itself ten minutes after you leave the page (not while a download runs). Cookies are kept
   in `/data/browser-profile`, so a site you logged in to remembers you. Every click on a feed item or typed address
   empties the cache first, so the page is loaded again; links followed inside a site may reuse what was just loaded.

**Links through trackers and ads.** Feed links that go through click trackers, ad redirectors, feed proxies or consent pages are
resolved by the add-on itself before the browser opens them (it follows the chain through the same network filter, up to 15 hops,
and recognises loops), so the browser goes straight to the article; the page's own canonical address is preferred. If an advertising
page still appears, the browser goes to the real address again; if that fails too, the message names the reason and the link
below it opens the real page in your own browser.

**Three tabs.** The browser has at most three tabs. A link, form or `window.open` that wants a new tab opens it in
another one, when you clicked or pressed a key during the last 3 seconds; the tab you came from keeps its page. One click
opens one tab. Switch with the buttons above the picture; &times; closes the shown tab (the first one stays). With three
tabs open, a further new tab is shown in the third one (in the second one when you are in the third). The add-on opens the
address itself, so a page that needs a connection to the window that opened it (or a form posted into a new tab) does not
get it. Windows that nobody asked for, and addresses of known advertising services, are closed at once.

**Downloads from all tabs.** Each tab can start downloads (one per click, three running at once in total). The list below
the picture names the tab a download came from and has a *Cancel* button.

**When the browser cannot show a page** it says so in the middle of the viewer, in place of the picture, with a link
that opens the item in your own browser and a way back to the Media page; the viewer is never just empty:

- *The embedded browser could not start*: the reason follows. *Chromium is not installed in this add-on image* means the
  image was built without it (an offline test build that uses its own Dockerfile has no Chromium, no Xvfb and no `browser`
  user): `browser_enabled` cannot work there until the add-on is rebuilt with the shipped Dockerfile. *The Chromium
  sandbox cannot work in this container* is explained under *Security of the browser*. While such a reason holds, the
  Media page shows it above the feed and the item titles open in your own browser again, as with the option off; the
  add-on also logs it at its start (`browser: browser_enabled is on, but the browser cannot run: ...`).
- *The browser could not show this page*: the address was refused (a private, local or Home Assistant address, more
  than 12 redirects after one click, a redirect loop, a link that only leads to an advertising page), did not answer, or is a
  file and not a page. **Close this message** shows what is behind it.
  Reloading the viewer page asks for the item again.
- *Chromium exited at start ... belongs to another user*: files in the browser's profile `/data/browser-profile` were
  written by another user than `browser`, so Chromium cannot use it. Stop the add-on, delete that folder (the logins
  saved in the embedded browser are lost) and start it again; the add-on does not change the owner of files itself.
- *The browser is running but gives no picture*: Chromium sent neither frames nor a screenshot for six seconds; use
  Reload, and look for the lines starting with `browser:` in the log.
- *No connection to the add-on*: the page loaded but its WebSocket closes at once (the add-on restarts, or a proxy in
  front of Home Assistant does not pass WebSockets).

Smaller notes (a blocked frame, a refused redirect, a refused download) appear in a bar under the picture; a click on
the bar removes it.

Limits: the inbox takes archives (`.zip .rar .7z .tar .tar.gz .tgz .tar.bz2 .tar.xz`) and folders. Other files are
cancelled (the list under the picture says so). The size limit is `max_release_size_mb`. It is Chromium without sound or
video playback. Some sites block automated browsers.

### Security of the browser

The browser opens untrusted, ad-heavy sites. **What is protected, and what is not:**

- The filter below (the proxy) refuses private addresses for everything an *honest, uncompromised* Chromium requests. It
  is **not** a boundary against a compromised renderer: code that runs inside Chromium can open network connections
  by itself, without the proxy. What stops that is Chromium's **sandbox** plus the unprivileged user. Therefore the
  browser **does not start** when the sandbox cannot work in the container (the usual case on Home Assistant OS)
  unless you set `browser_allow_unsandboxed`. With that option on, a single browser exploit gives an attacker
  network access from inside the add-on (the Supervisor and other add-ons on 172.30.32.0/23, your LAN) as the user
  `browser`; it cannot read the Supervisor token, the add-on's files or write outside the browser's folders, but
  that network access is real. If you cannot accept it, leave the browser off.
- Every folder the browser user can write to is treated as hostile by the add-on (which runs as root): it never follows
  links there. The download folder is outside the browser's profile, below a root-owned parent
  (`/data/browser-incoming`).

Measures:

- Chromium and Xvfb run as the unprivileged user `browser` (no shell, home = `/data/browser-profile`), never as root,
  with an explicit minimal environment: no `SUPERVISOR_TOKEN`, no Home Assistant or sync token. `run.sh` also makes
  the s6 environment folder root-only, and the add-on's `options.json` and database are mode 0600.
- The Chromium sandbox is required (checked at the first start). Most Home Assistant containers do not allow user
  namespaces; then the browser is not started and the viewer shows why. Only `browser_allow_unsandboxed: true` starts
  it with `--no-sandbox` (still as the unprivileged user, with the clean environment, behind the filter below, but
  see above: that does not contain an exploit).
- WebRTC may only use the proxy (`--force-webrtc-ip-handling-policy=disable_non_proxied_udp`, also set as a Chromium
  managed policy), so a page cannot send UDP/STUN/TURN to your LAN directly. The proxy forwards one plain-http request
  per connection (`Connection: close`, no pipelining) so each request is checked.
- All browser traffic goes through a small filtering proxy inside the add-on. Only http and https are allowed; names
  are resolved by the proxy, and a name that resolves to loopback, link-local, private (including Home Assistant's
  172.30.32.0/23 network), carrier-grade NAT or other non-public addresses is refused, as are single-label names such as
  `supervisor` or `homeassistant`, `.local`/`.lan`/`.internal` names and port 25. The proxy connects to the checked
  address itself, so DNS rebinding does not help a page. The add-on's own ports (8099, 8100) are unreachable.
- Limits: two renderer processes, a 384 MB script heap per renderer, three downloads at once, a session is ended after
  4 hours, and Chromium, Xvfb and any helper of the browser user are killed when the browser stops or the add-on
  shuts down.
- Chromium comes from Debian's own repository (the image is based on Debian trixie, `build.yaml`), where the Debian
  security team publishes Chromium updates. The version is **fixed when the image is built**, so it only becomes
  current again when you **rebuild or update the add-on**: do that regularly, and leave `browser_enabled` off if you do
  not use it. The add-on logs the Chromium version at every start and **refuses to start the browser** (with a
  prominent warning in the log) when the installed major version is below `MIN_CHROMIUM_MAJOR`
  (`app/car_media_hub/browser_proc.py`, currently 140; raised with add-on releases).
- Expect the browser option to stay **unavailable on Home Assistant OS**: the Chromium sandbox needs user namespaces,
  the sandbox probe usually fails there, and the browser then does not start (see `browser_allow_unsandboxed` above for
  the dangerous alternative).
- Downloaded archives are untrusted. `7z` and `bsdtar` never run as root: they run as the separate unprivileged user
  `extract` (uid 1011, no shell, no access to `/data` or the Supervisor token) with a clean environment, limits on
  memory, CPU time, file size, open files and processes, and write into a folder that user owns for the duration of the
  run. Entry names are validated first (no `..`, absolute or drive paths), links, devices and encrypted entries are
  refused, as are archives with more than 100,000 entries or more uncompressed bytes than the limit or the free disk
  space allows; the result is checked again afterwards (no links, no hard links, nothing outside the folder). zip and
  tar archives are read by Python's own libraries. The folders above the extraction folder must be enterable by others
  (the default).
- If the browser user's processes outlive "stop", the add-on kills them with `kill(-1, SIGKILL)` issued as that user
  (atomic for the whole uid), repeats the /proc scan as a backup, and caps the browser user's number of processes
  (`RLIMIT_NPROC`).
- The network service of Chromium runs as the browser user inside the add-on's network namespace; a bug there reaches
  the same network as `browser_allow_unsandboxed` would, even with the sandbox on. Prefer a separate add-on without the
  Home Assistant APIs for the browser if that worries you.
- `ws://` pages do not work through the filtering proxy (WebSocket upgrades are refused); `wss://` works.

A page can still abuse other public sites you are logged in to in this browser; use it for downloads only.

### Architectures

The add-on is built for `amd64` and `aarch64` only. `armv7` was dropped: Home Assistant deprecated its 32-bit base
images and Debian's Chromium on armhf is unverified. The Python dependencies (`aiohttp`, `mutagen`) come from Debian's
packages, so the build needs no compiler and no pip wheels.

### Archive extraction

`.rar` and `.7z` releases are unpacked by `bsdtar`/`7z` as the unprivileged user `extract` (uid 1011). After every run
(listing and extraction) every process of that user is killed, and once more when the add-on starts. Afterwards the
add-on takes the extracted folder back with a descriptor-based walk that never follows links: owner root, folders
0755, files 0644, ACLs and extended attributes removed, and everything that is not a regular file or folder (links,
FIFOs, sockets, devices) deleted. Extracted releases therefore reach the library with normal permissions, and
archives nested in subfolders of a `.rar`/`.7z` release are unpacked too. The `umask 077` applies only to the
extractor process, never to the add-on.

The browser is started from Debian's real binary `/usr/lib/chromium/chromium`, not the `/usr/bin/chromium` shell
wrapper (which sources files below `HOME`); if only the wrapper exists, `HOME` is `/nonexistent`.

### Chromium

Chromium (about 150-250 MB) is installed in the image from Debian's packages (`chromium`, `xvfb`, `fonts-freefont-ttf`,
`fonts-liberation`, `fonts-noto-color-emoji`, for `amd64` and `aarch64`), so the browser works out of the box; nothing is downloaded at run time. The first
build takes a few minutes and the image is larger. If the viewer says that Chromium is not installed, the image is an old or incomplete
build, or one made with another Dockerfile: update or rebuild the add-on and read the apt step of the build log. With `xvfb` (installed too) Chromium runs on a virtual screen as a normal, not
headless, browser; this passes the human checks of sites such as Cloudflare more often, but not always: they also
look at the graphics hardware, which a container does not have. If a check never passes, open the page with the
arrow next to its title in your own browser.

## Sync API

With `sync_enabled` on and a valid `sync_token`, the add-on serves `library_dir` on its own port
8100, separate from the web UI, for the **CarNavigationHelper** car app (and, optionally, **cyp**
directly).

- `GET /api/v1/files` returns a JSON list of `name` (path relative to `library_dir`, e.g.
  `Album/CD 1/01.mp3`), `size`, `mtime` (when the file arrived in the library) and `sha256`
  (always `null`), newest first.
- `GET /api/v1/files/<path>` returns the file (each path part URL-encoded). Files are sent with `sendfile` (no copy through
  Python) and carry `Accept-Ranges: bytes`, a **strong** `ETag` (`"<size hex>-<mtime_ns hex>"`, quoted) and `Last-Modified`. One byte range
  is supported (`bytes=a-b` or `a-`, answer `206`; behind the end `416`); with `If-Range` the range is honoured when it equals the current
  ETag, or the exact `Last-Modified` of a file that was last modified more than a second ago (RFC 9110: a date is only a strong validator
  then); anything else sends the whole file. The ETag is the safe choice. Parallel range requests of one file are fine.
- Streams: one client (by address) may run up to 8 file or probe streams at once, the add-on 16 in total; above that the answer is `503` with
  `Retry-After: 2` and the body `{"error":"busy"}` (not to be confused with the `503` of an unavailable library, which carries
  `Retry-After: 300`). The listing and every file response carry `X-Max-Streams: 8` (the per-client limit) so a client can size its worker pool.
  A stream that has accepted no data for 30 s (a car that fell asleep) is cancelled and its slot goes to the next request, at once; the same
  holds for a connection that is already closing. Progress is counted per 256 KiB, so a slow but moving connection (above about 8 KB/s) is
  never taken for stalled. When the add-on is at the total limit and one client holds at least two streams more than the asking one, that
  client's oldest stream is given up too (the app resumes it with a `Range` request), so two busy clients cannot lock out a third.
  The client is identified by its address on port 8100. Behind a reverse proxy, a VPN add-on or Docker's userland proxy all clients share one
  address and therefore one budget of 8 streams; `X-Forwarded-For` is deliberately not trusted (a client could fake it).
- `GET /api/probe?bytes=N` streams `N` bytes (default 8 MiB, at most 64 MiB; `mb=N` is a shorthand) of random data from memory (no disk) for
  measuring the network path: `Cache-Control: no-store`, exact `Content-Length`, `X-Max-Streams`, `X-Probe-Started`; it counts as a stream.
  `GET /api/probe/disk?bytes=N` reads up to `N` bytes (at most 64 MiB) of the largest library file and answers
  `{"bytes", "seconds", "cached"}` (the add-on's disk speed; `cached` is a guess). Only one disk probe runs at a time (another gets `503`
  busy), in a worker thread of its own so downloads and listings are not held up; `HEAD` answers the headers only (no read, no slot). The
  second run of a file is usually served from the page cache (`cached: true`).
- **Listing freshness.** A listing is reused for 30 s. After that the next request starts a rebuild in the background and is answered from the
  previous listing, but only while that listing is at most 120 s old; an older one is not served: the request waits for the rebuild (as
  before). So files added, renamed or deleted directly in the library folder (Samba, the NAS, the Home Assistant media browser) show up
  within 30 s plus the time of one rebuild, and never later than about 2 minutes. A cheap check (modification times of the library folder
  and its first-level folders, at most every 5 s) makes changes made directly in those folders visible within the 30 s as well, by
  rebuilding at once; changes deeper in the tree are picked up at the 30 s mark. New files stay hidden for 60 s after they appeared (the
  copy must finish). Adding or deleting through the add-on invalidates the listing at once, and a file that is asked for but not listed
  is looked for again (at most every 5 s).
- Every request needs `Authorization: Bearer <sync_token>`; without it the answer is 401.

Only audio files the clients can play (`.mp3 .flac .wav .ogg .m4a`) are listed. Names the clients
cannot store (characters such as `? : *`, names that differ only in case, very long names) are left
out, logged and shown in the status bar; releases imported by Car Media and Trips are already renamed so
this does not happen. When two **folders** differ only in case or Unicode form (`Pink Floyd/` and
`pink floyd/`), only one of them is served, always the same one (the one already published, also
after a restart, else the one that arrived first); every file of the other is left out as *folder
collides with ...*. Rename, merge or delete the folder reported as *folder collides with*, never the
served one: the car app holds the served spelling, and phone storage does not tell the two apart.
If the served folder of such a pair is deleted anyway, the other one is not listed either; the
status bar says *folder was published as X: rename it to X to list it*. A folder that is renamed only
in case or Unicode form (and keeps exactly the same files) is still listed under its old spelling, so
the phone neither deletes nor duplicates it. A deleted folder with no twin is forgotten: if you later
add a folder of the same name in another case, reuse the exact old spelling, or the phone may keep a
duplicate. Empty (0-byte) files and symbolic links
are also left out, without a message. A newly added release appears in the list after about 1-2
minutes.

**Missing library.** The add-on does not create `library_dir` when it starts. While the folder is
missing, is not a folder or cannot be read (for example network storage whose server is down: the
add-on still starts), the API answers `503` with `library_unavailable` (and the Log warns at start),
so the car app deletes nothing. Create the folder or fix the `library_dir` option, or bring the
storage back. A `staging_dir` or `inbox_dir` that lies inside a missing `library_dir` is not created
either (the Log names it), because that would create the library. While the sync API is enabled
and `staging_dir` lies inside the missing `library_dir`, nothing is downloaded or imported either (the
status bar and the *library unavailable* notification say why) until the folder exists or you press
**Confirm**. The default layout keeps staging outside the library
(`/media/.car_media_hub/staging`). While the sync API is enabled, adding does not create a missing `library_dir` either: the
release waits and a persistent notification says why, until you create the folder or press
**Confirm** in the status bar (then the next release added creates it). The status bar shows this
reason and the **Confirm** button even when the sync API is off or not listening. **Confirm**
is offered only where it can help (a missing, new or deliberately empty folder), not for a folder that
cannot be read: restore access to the storage instead, and everything resumes by itself.

**Empty-library guard.** If the library suddenly looks empty (for example a disk that is not
mounted) although it had files, the API answers 503 instead of an empty list, so the car app does
not delete its music. The guard is only lifted when deletions in the Library section left the
library with nothing to list, or when you press **Confirm**; after a partial deletion it stays armed.
The status bar shows *library unexpectedly empty* while it holds; press **Confirm** if the library
really is meant to be empty. Releases wait to be added while the library looks missing or unexpectedly empty (a
persistent notification *library unavailable* says so), because one release added to an empty
mount point would turn the 503 into a short list and the car app would delete everything else. This
also holds with the sync API turned off, once it has published something: the status bar then shows
the reason and **Confirm** on its own (*Adding to the library is on hold: ...*).

The traffic is plain HTTP, so the token is only protected on your home network. Use a reverse
proxy with HTTPS for access from outside.

### Trips and energy

The car app can upload finished trips (and, optionally, power/SoC samples) to the same port 8100 as the
library sync. It needs the same `sync_enabled` and `sync_token`, and the same header
`Authorization: Bearer <sync_token>`; without it every answer is 401. The full contract with examples is in
`docs/TRIPS_API.md` of the repository. In short:

- `POST /api/trips`: a JSON **list** of trips, at most 1000 items and 5 MB (413 beyond that). A trip is
  identified by its `id` (uuid), so sending it again replaces it. The answer is
  `{"inserted": n, "updated": n, "rejected": n, "errors": [{"index", "id", "reason"}]}`; valid items are
  stored even when others are rejected.
- `GET /api/trips?since=<iso>&before=<iso>&limit=<1..1000>&shape=0|1`: newest first (by `started_at`),
  `since` is exclusive; `next_before` in the answer pages to older trips.
- `GET /api/trips/{id}`, `DELETE /api/trips/{id}` (also removes its samples).
- `POST /api/trips/{id}/samples`: list of `{trip_id, t, soc, power_kw, speed_kmh, lat, lon}`;
  `GET /api/trips/{id}/samples` returns them.
- `GET /api/stats`: `total` and `last_30_days` with `trips`, `km`, `kwh` and `avg_kwh_per_100km`.

Trip fields: `id`, `started_at`, `ended_at` (ISO 8601 with zone, UTC), `start_lat`, `start_lon`, `end_lat`,
`end_lon`, `distance_m`, `duration_s`, and optional `energy_kwh`, `soc_start`, `soc_end` (percent),
`avg_consumption_kwh_per_100km`, `ext_temp_c`, `shape` (polyline, precision 6), `source` (default
`car-app`), `vehicle`.

**Home Assistant entities** (created by the add-on, updated after each accepted upload or deletion and at
start; Home Assistant forgets them when it restarts until the add-on publishes again, so restart the
add-on after a Home Assistant restart or send any upload):

| Entity | Meaning |
|---|---|
| `sensor.car_media_hub_last_trip_distance` | km of the trip that ended last |
| `sensor.car_media_hub_last_trip_consumption` | its kWh/100 km (reported value, else derived from kWh and km) |
| `sensor.car_media_hub_last_trip_end` | its end time (timestamp) |
| `sensor.car_media_hub_total_distance` | km of all trips |
| `sensor.car_media_hub_month_energy` | kWh of trips that started in the current calendar month (UTC) |
| `sensor.car_media_hub_average_consumption` | kWh/100 km over all trips that have a kWh value |

### Vehicle values

`POST /api/vehicle/samples` (same port and token) takes batches of sampled vehicle signals (at most 5000 rows and
5 MB per request, `413` beyond that; re-sending is safe). They appear as `sensor.car_media_hub_vehicle_soc`,
`..._hv_power`, `..._v12`, `..._speed`, `..._odometer` and so on (with `device_class`, `state_class` and unit, so
Home Assistant records long-term statistics), on the **Vehicle** page with one history chart per signal, and, with
`vehicle_statistics_import`, as statistics with their original time stamps. A ready-made dashboard is
`docs/lovelace-vehicle.yaml` (also copied to `/share/car_media_hub/lovelace-vehicle.yaml` at start). Contract,
examples and the details of publishing and retention: `docs/VEHICLE_API.md`.

The **Vehicle** page opens with the shortest range that has data and says when the last value came; signals without data
in the range take one line. Charge state and drive state are shown as text. The sensors of values that still matter when the
car is parked (SoC, range, odometer, energy, 12 V, temperatures) keep the last value, also from a late upload; the attribute
`last_sample` says how old it is. Momentary ones (speed, power, current, voltages, states) become `unavailable` after 15 minutes.

**What you have to do in the car app.** The add-on only receives; without these steps the page stays empty:

1. Install a current build of the car app (older ones have no vehicle export).
2. In its Home Assistant sync settings enter the address with port 8100 and the `sync_token`, then switch on
   **Send vehicle values to Home Assistant**.
3. Set up the vehicle adapter in the app.
4. Drive or charge with the **Vehicle** screen open in the app: the car is asked for values only while it is open (or during
   an EV trip).
5. Let the device join an unmetered network that reaches Home Assistant, for example the home Wi-Fi. The app uploads when it
   joins the Wi-Fi and otherwise every few hours.

All Home Assistant sensors of the add-on are published again every 10 minutes and when Home Assistant has started,
so a Home Assistant restart no longer needs an add-on restart.

### EV settings

`GET /api/settings/ev` and `PUT /api/settings/ev` (same token) store the car app's EV settings (operator
preferences, tariffs, owned cards, default tariff, battery and vehicle choice) as one JSON document with a
revision. The app uses them to keep its settings after a phone or box change. `PUT` sends
`{"base_revision", "settings"}` and gets `409` with the current document when the revision is stale;
bodies are limited to 1 MB. Contract: docs/TRIPS_API.md, section *EV settings*.

### Setting it up

1. In the **Configuration** tab turn on `sync_enabled` and enter a `sync_token`: at least 16
   characters, letters, digits and punctuation, no spaces. Keep it; the clients need the same value.
2. In the **Network** section of the same tab enter `8100` as the host port for `8100/tcp` (it is
   empty by default) and **Save**. Use another host port, for example 8101, if 8100 is taken.
3. Restart the add-on. The Log says `Sync API listening on port 8100`, or
   `Sync API not started: <reason>`; the status bar shows the same.
4. Find the address of your Home Assistant machine on your network (for example `192.168.1.10`,
   in **Settings -> System -> Network**) and test from a computer on the same network:

   ```
   curl -H "Authorization: Bearer YOUR-TOKEN" http://192.168.1.10:8100/api/v1/files
   ```

   A JSON list means it works; `401` means a wrong token; a timeout or "connection refused" means
   the port is not reachable (check steps 1-3); `503` with `library_unavailable` means `library_dir`
   is missing or cannot be read (check the option and the storage behind it).

**Car app (CarNavigationHelper):** in **Content sync** enter the server address
`http://192.168.1.10:8100` (your Home Assistant address and the host port) and the same sync token,
then tap **Sync now**. Choose your home Wi-Fi under **Wi-Fi network for automatic sync** to sync
automatically. The car app keeps the newest files (by arrival time) that fit its storage limit.

**cyp:** in the usual chain (Car Media and Trips -> car app -> phone -> cyp) cyp keeps pointing at the car
app: the phone's address and the car app's key in cyp's single **App sync** setting (called
*Second sync* in cyp's README). It needs no change; only the car app is pointed at Car Media and Trips.
cyp can also sync straight from Car Media and Trips (enter `http://192.168.1.10:8100` and the sync token
there, then **Save** and **Sync now**), but cyp has only one such source: this **replaces** the
phone, so away from your home network cyp cannot sync at all. Use it only for a cyp that stays on
your home network. cyp copies new files into the MPD music folder and never deletes files.

| What you see | What to do |
|---|---|
| Log or status says `Sync API not started` | Enable `sync_enabled`, check the token (16+ printable characters, no spaces), restart |
| The list answers `503` `library_unavailable` | `library_dir` is missing, not a folder or unreadable (a network share that is down, a permission or I/O error): fix the option or the mount |
| The add-on does not start after entering 8100 in the Network section | Another add-on still publishes host port 8100: stop it, or use another host port |
| "Cannot reach the server" in the car app | Check the address, the host port in the Network section, and that the phone is on the same Wi-Fi |
| "Wrong token" | Copy the token again: it must match exactly |
| A file is missing in the list | Check **Sync API** in the status bar for left-out names (empty files and symbolic links are not listed there); new releases need 1-2 minutes |

## Offline map regions

The add-on can host offline map regions (map, routing tiles and an address database) for the car app, which downloads them
from the add-on when it is reachable. The regions are folders in `region_storage_dir` (default
`/share/car_media_hub/regions`, the Samba share `share`), one folder per region, in the **unified region folder layout**: the same
folders are what the car app reads from a USB stick (see [Unified region folder](#unified-region-folder-compressed-only-storage)):

```
/share/car_media_hub/regions/<regionId>/
    manifest.json     id, name {de,en}, bounds [west,south,east,north], version, source, license, created, routingGroup
    files.json        portable description of the files (layout 1): plain size + SHA-256 and the stored objects with their parts
                      (written by the add-on, last and atomically; do not edit)
    map.pmtiles       PMTiles v3 map (planetiler, OpenMapTiles), stored as it is
    routing.tar.gz    Valhalla tile extract, gzip (or routing.tar.gz.001, .002 ... when it would pass 4 GiB - 1)
    places.sqlite.gz  address and place database, gzip
    want.json         written by the add-on (Maps and data page): wanted, wantedAt, wantedBy, removeRequested, removeAt (do not edit)
    .store-cache.json add-on private: hashes of plain files not stored yet, "verified" records (ignored when the folder is copied)
```

A plain `routing.tar`, `places.sqlite` or `map.pmtiles` that you upload, import, copy in by hand or that an older add-on left is
"pending plain": the add-on hashes it, stores it (gzip for routing and places) and writes its entry in `files.json`; the plain
routing/places file is deleted only after the stored copy was verified.

Reports of car apps are kept in `<region_storage_dir>/.devices/<deviceId>.json` (written by the add-on, see below).

**Backups and disk space.** `/share` and `/media` are part of Home Assistant full backups, so tens of GB of region packs enlarge every
full backup; to keep them out of backups use `region_storage_dir: /data/regions` (excluded from add-on backups via `backup_exclude`; the
files then live in the add-on's data partition and are not visible over Samba). Uploads and imports stop when less than
`min_free_space_gb` (default 50) would stay free: on a small host lower that option or put the packs on the share by hand.

`regionId` matches `[a-z0-9][a-z0-9_-]{1,40}`. Every file is optional, but a region is only listed in the catalogue when it
has a map: `map.pmtiles` for older car apps, or [Organic Maps files](#organic-maps-files) chosen for it. `manifest.json` example:

```json
{"id": "oberpfalz", "name": {"de": "Oberpfalz", "en": "Upper Palatinate"}, "bounds": [11.6, 48.8, 13.0, 50.0],
 "version": "2026-11", "source": "Geofabrik oberpfalz-latest.osm.pbf", "license": "Data (c) OpenStreetMap contributors, ODbL",
 "created": "2026-11-16T10:00:00Z"}
```

### API (port 8100, same token and base address as the rest of the sync API; needs `sync_enabled`)

- `GET /api/regions/catalogue` is JSON in the format of the car app's `regions.json` version 2. Each region has `id`, `name`
  (English, else German), `names` `{de, en}`, `bounds`, `version`, `updatedAt`, `source`, `license`, `routingGroup`,
  `state`, `install`, `remove`, `installRevision`, `removeRevision` and `files`; each file has `kind` (`map`, `routing`, `places`), `name` (the file name the app stores:
  `<id>.pmtiles`, `<id>-tiles.tar`, `<id>-places.sqlite`; the routing file of a routing group is `<routingGroup>-<sha8>-tiles.tar`, see below), `url` (relative to the add-on base address, for example
  `/api/regions/files/oberpfalz/map.pmtiles`), `bytes` (`sizeBytes` repeats it), `sha256`. Only regions with a map file or with Organic Maps files are listed; a car app without Organic Maps ignores a region that has no
  `map.pmtiles`.
  The SHA-256 of a plain file is computed once in a background thread (a stored file that was copied in is verified instead, see below); until then the region has
  `"state": "hashing"`, `"hashing": [{"kind": "map", "progress": 0.42}]` and an empty `files` list, so a client never offers a
  file whose hash is not known (a file whose modification time is younger than 30 seconds, or whose size changed between two scans, waits for the copy to finish first and is neither listed nor served). The answer
  is `503` while `region_storage_dir` cannot be read.
- **Install / remove requests (pull model).** The phone or car box cannot be reached from Home Assistant, so the owner's wish is
  published in the catalogue and the app acts on it when it checks in. Every catalogue region has two booleans:
  `"install": true` after **Install on car app** was pressed on the Maps and data page (only while the region is `ready`: a region
  that is still hashing is offered when its hashes are known) and `"remove": true` after **Remove from car app** (cleared when
  every known device reported the region `absent` or `removed` after the request (`absent` does not count while the catalogue offers no files for the region: the app cannot see it then), else after 30 days; choosing install again
  cancels it). Both are `false` otherwise; old clients ignore the fields. A client installs what has `install: true` and removes
  what has `remove: true`; it must not delete a region merely because `install` is `false`.
  `installRevision` and `removeRevision` (strings, additive) identify the request: `installRevision` is the `wantedAt` time of the
  current install request (`""` while none is active), `removeRevision` the time of the current remove request. Each click on
  **Install on car app** / **Remove from car app** produces a new value, so an app can tell a NEW request from an old flag and let
  a user's local delete or cancel win until the revision changes.
- **Install queue and cancel (additive fields).** The car app installs one region at a time. `installOrder` (integer) is the
  position of the region among the regions that are wanted, in the order of the install requests (1, 2, 3 ...; `0` = not wanted);
  take the region with the smallest `installOrder` first and queue the others behind it. A region that is asked for again keeps its
  place, a new request (also after a cancel) goes to the end, a cancelled one drops out and the others move up; the queue lives in
  `want.json` (`wantedSeq`) and survives an add-on restart. **Install all** (`POST /regions/api/install` with `{"all": true}` or
  `{"ids": [...]}` in the page API) accepts many requests at once. **Cancel install** is a state of its own: `"cancel": true` and
  `"cancelRevision"` (time of the cancel, `""` otherwise) with `install: false` and an empty `installRevision`. The app must stop
  installing that region (a running download is aborted, a queued one is dropped; completed files stay, nothing is deleted unless
  `remove` is true). It stays until a new install (`install: true` with a new `installRevision`) or removal request replaces it.
  An install request never expires because a device is silent (devices are only forgotten after 90 days; the request stays).
  A region that gets a new file kind by an upload or import right now has `"state": "updating"`, `"updating": [{"kind"}]`,
  `files: []` and `install: false` (like `hashing`); a file that is replaced stays listed and served until the atomic rename.
- `POST /api/regions/devices/report` (bearer token, `Content-Type: application/json`, body at most 64 KB (8 KB up to 0.0.16); answers `{"ok": true}`,
  `400` bad content, `413` too large, `415` wrong type, `429` more than 20 devices) lets an app say what it has. Body:

  ```json
  {"deviceId": "0f8c2a9e-5b1d-4c7e-9a31-2d6b7e4a1c55", "name": "Car box", "appVersion": "1.4.0",
   "regions": [{"id": "oberpfalz", "state": "downloading", "version": "2026-11", "progress": 43.5,
                "message": "", "bytesDone": 1800000000, "bytesTotal": 4200000000}]}
  ```

  `deviceId` matches `[A-Za-z0-9_-]{8,64}` (a UUID the app keeps), `name` at most 60 characters, `appVersion` at most 40, at
  most 100 regions per report. Per region `id` (valid region id), `state` (`installed`, `downloading`, `queued`, `failed`,
  `removed`, `absent`; `paused`/`interrupted` (stored as `paused`) and `cancelled` are accepted too), `version`, `progress`
  (0-100), `message` (at most 200 characters, truncated), `bytesDone`, `bytesTotal`
  (whole numbers); wrong types or an unknown `state` give `400`. Optional per region:
  `"files": {"map": "<16 hex>", "routing": "...", "places": "..."}`, the first 16 hex digits of the SHA-256 of each installed
  (plain) file. An installed region with a prefix that differs from the catalogue's `sha256` is `outdated` ("older file" on the
  page) and not `current`, even if the version is the same; without `files`, or while a hash is still being computed, only the
  version counts. The add-on keeps the largest byte count a device reported for a
  region, so a `queued` or network-`failed` report after a wake-up (which carries no byte counts) still shows how far it got. A report replaces the previous one of the device (with `"truncated": true` the regions it leaves out keep their earlier entry), so list every
  region of the catalogue the app knows (`absent` for those it does not have). Devices are stored one file each
  (atomic writes), at most 20, and dropped after 90 days without a report.
- `GET /api/regions/devices` (bearer token) returns `{"devices": [{"deviceId", "name", "appVersion", "lastSeen", "ageSeconds",
  "running", "queue": [{"id", "position"}], "regions": [{"id", "state", "phase", "version", "progress", "message", "bytesDone",
  "bytesTotal", "doneBytes", "totalBytes", "ageSeconds", "queuePosition", "cancelAcknowledged", "updatedAt", "current", "outdated"}]}]}` for tooling.
  `state` is what the app reported; `phase` is what to show: `paused` for a `downloading` report that is older than 3 minutes (the car
  is asleep) or a `failed` report with a connection-type message ("Connection lost", "HTTP 5xx", "Queued until Wi-Fi") from an app that
  made progress, and `cancelled` for a region whose install the owner cancelled (`cancelAcknowledged` once the device reported
  after it). `doneBytes`/`totalBytes` are the best known progress. `running` is the region being downloaded, `queue` the queued ones
  in install order.
  **Estimated sync time.** An app may add `bytesPerSecond` (number 0 to 1e9, optional, missing = unknown) to a region of its report;
  without it the add-on derives the rate from consecutive `downloading` reports of the same region (bytesDone delta over the report
  times, exponential average with a 60 s time constant; a restart from zero, a gap longer than 3 minutes, another state or version
  restart the measurement; the rate is stored with the device and forgotten after 10 minutes). Per region the devices JSON then has
  `bytesPerSecond`, `rateSource` (`app`, `derived` or `""`), `etaSeconds` / `etaMinutes` (only while the device is downloading and
  the rate is at least 50 KB/s; minutes are rounded to whole minutes under 2 h, else to 5 minutes) and, for queued regions,
  `startsInSeconds` (the bytes left of the running region and of the queued regions ahead of it, divided by the running region's rate).
  Per device `estimate` is `{state, count, bytesLeft, bytesPerSecond, etaSeconds, etaMinutes}` with `state` `eta`, `measuring` (rate
  unknown or too low, or a size is unknown: no number), `paused` (nothing is moving) or `idle`. The page shows
  "all N queued regions: about 3 h 20 min (X GB left at Y MB/s)". Regions of one `routingGroup` share one routing archive, which the app
  downloads once under the region that runs first: the add-on counts that file once per device (the region that moves carries it, the
  others only count their own part; an installed region of the group means the file is on the device), and a region that still has
  0 bytes while another region of the group downloads gets `waitingForShared: true` and `sharedRouting` `{group, bytes, doneBytes,
  carrier}` (the page says "waiting for the shared routing file (X of Y GB done)" instead of 0 %); `leftBytes` is the remaining
  size per region.
  **Done and pending on the page.** A wanted region that every known device reports `installed` (in the catalogue version, or with no
  version) shows "Installed on the car app (n of m devices)" without queue wording; the request stays in `want.json` (the app needs it).
  Regions that are not done are pending: `installOrder` on the page API and `queue` / `queuePosition` in `/api/regions/devices` count
  only them, dense, in request order (the catalogue's `installOrder` still counts all wanted regions, `requestOrder` on the page API
  repeats it). A wanted region installed in an older version than the catalogue is "update pending" (`updatePending`, with a queue
  position among the pending ones); `current` tells per device region whether the installed version is the catalogue's. A device with
  nothing pending says "no installs pending".
  **Which code runs.** The Maps and data page ends with a grey line `build <id> · started <time> · v<version>`, and `/regions/api/list` and
  `/api/regions/devices` carry the same as a top-level `build: {id, started, version}`; the add-on logs `car_media_hub build <id>` at
  start. `id` is the first 10 hex characters of the SHA-256 over every `*.py` file below `app/car_media_hub` (sorted by relative path;
  per file: the path, a zero byte, the bytes, a zero byte). `python tools/addon_build_id.py <path>/app/car_media_hub` prints the id of
  a folder (compare it with what the page shows). `version` is read from `config.yaml` (copied to `/app/config.yaml` by the Dockerfile).
  The page also shows the note that it is an estimate that depends on Wi-Fi and on
  the car being awake (English or German).
- `GET` and `HEAD /api/regions/files/<id>/<name>` serve `map.pmtiles`, `routing.tar` or `places.sqlite` and nothing else (only a file whose SHA-256 is known and whose size and modification time still match it; a file that is being written or has just been replaced answers `503` with `Retry-After`) (the
  id must match the pattern above; links, folders and any other name give `404`). One byte range is supported (`bytes=a-b`,
  `a-`, `-n`, answer `206`; a range behind the end gives `416`; several ranges or a malformed header are ignored and the whole
  file is sent), with `ETag` (the strong ETag is the file's SHA-256 in quotes, `"<64 hex>"`, the same value as the catalogue's `sha256`), `Last-Modified` and
  `If-Range` (a range request is only honoured when `If-Range` names the current ETag or date, else the whole file is sent). The hash comes from `files.json` (a stored file counts as verified while the size, modification time, inode and ctime of every part
  match the private cache), so a resumed request right after an add-on restart is served without reading the file again. Files are sent with `sendfile` (in 256 KiB steps); one client may run 8 downloads at once and the add-on 16 in total (more get
  `503` with `Retry-After: 2`; every file response says `X-Max-Streams: 8`; a download that has not accepted data for 30 s, for example of a car that fell asleep, gives up its slot to the next request). Like all of the sync API the requests need `Authorization: Bearer <sync_token>` and only
  `GET`/`HEAD` are accepted.
- `GET` and `HEAD /api/regions/files/<id>/routing.tar.gz` and `.../places.sqlite.gz` serve the stored gzip stream (all parts of a split
  file as ONE stream) exactly like the plain files (range, `If-Range`, strong `ETag` = the SHA-256 of the stored stream, `X-Max-Streams`,
  the same stream budget); this is the catalogue's `transfer.url`. `map.pmtiles` of a map that is split in parts is served as one plain
  file. Part names (`*.001`), `files.json` and every other name give `404`.
- **Older car apps** ask for the plain `routing.tar` / `places.sqlite` of a file that is stored as gzip: the add-on unpacks it once
  into the plain cache (outside the regions folder), checks the plain size and SHA-256 against `files.json` and serves it like a normal
  file. Until it is ready the answer is `503 {"error":"plain_preparing"}` with `Retry-After: 30`; with `region_plain_on_demand` off or
  no space it is `503 {"error":"plain_unavailable","detail":"update the app"}` without `Retry-After`. The app's own SHA-256 check means
  nothing wrong is ever installed.
- Neighbouring regions can share one routing archive (Valhalla routes cannot cross the border of separate archives): give the
  regions the same `routingGroup` in their manifests and put `routing.tar` into one of them (the first by id that has one;
  the files of the others are ignored). Every region of the group then lists the same routing file (`name`
  `<routingGroup>-<first 8 hex digits of its sha256>-tiles.tar`, same `url`, `bytes` and `sha256`), so the app downloads it once. The name
  depends on the content, so two different routing files never share a name (a region that has its own `routing.tar` and no group still
  uses `<id>-tiles.tar`, which can therefore never equal a group's name). The name is plain and ends with `-tiles.tar`; the app only needs
  it to be unique and to carry the extension of its kind.

### Unified region folder (compressed-only storage)

The folder of a region on the share is the same layout the car app reads from a USB stick: copy the contents of
`/share/car_media_hub/regions` to `<stick>/Android/data/<appId>/files/carnav-update/` (or back) with Explorer or `cp -r`, no tool
needed (the app ignores `want.json`, `.devices`, temp files and `.store-cache.json`; leave out `.sources` and `.import-queue.json`,
which hold import addresses and possibly tokens). `tools/make_usb_pack.py` of the project builds
the same folders on a PC. There is no `MANIFEST.json` any more.

**`files.json` (layout 1)** describes every file by its plain size and SHA-256 and by its stored form:

```json
{"layout": 1, "created": "2026-11-25T10:00:00Z", "writer": "car_media_hub 0.0.7",
 "files": {"routing.tar": {"kind": "routing", "bytes": 5654000000, "sha256": "<plain>",
   "storage": {"encoding": "gzip", "bytes": 5100000000, "sha256": "<stored stream>",
               "parts": [{"file": "routing.tar.gz.001", "bytes": 2147483648, "sha256": "..."}, {"file": "routing.tar.gz.002", "bytes": 2147483648, "sha256": "..."},
                         {"file": "routing.tar.gz.003", "bytes": 805032704, "sha256": "..."}]}},
  "map.pmtiles": {"kind": "map", "bytes": 65959026, "sha256": "<plain>",
   "storage": {"encoding": "identity", "bytes": 65959026, "sha256": "<same>", "parts": [{"file": "map.pmtiles", "bytes": 65959026, "sha256": "<same>"}]}}}}
```

- **Stored objects.** `encoding` is `gzip` (stored name `<plain name>.gz`: one gzip member, level 6, mtime 0) or `identity` (the plain name).
  The add-on stores routing and places as gzip when the result is at most 95 % of the plain size (and at least 1 MiB), everything
  else as it is (a map's tiles are compressed already).
- **FAT32.** A stored object of at most 4 GiB - 1 is ONE file. A bigger one is cut into parts of 2 GiB named `<stored name>.001`,
  `.002` ... (up to 999; a single file is never numbered), on the share as well as on a stick, so the same folder fits a FAT32 stick.
  Manual recovery: `cat routing.tar.gz.* | gunzip > routing.tar`.
- **Validation.** A bad entry makes that one file unusable and shows a problem text on the Maps and data page, never a crash; a layout other than
  1 ignores the folder's files with the text "update the add-on". Unknown keys are ignored.
- **Copy in.** A folder copied into the share is adopted: its files are listed only when every part exists with the recorded size
  (else the page says "incomplete (copy in progress?)"), and after 30 seconds without change the verify job checks, one file at a time:
  each part's size and SHA-256, the whole stored stream, and for gzip the unpacked size and SHA-256 (unpacking is capped at the recorded
  size). While that runs the catalogue says `state: "hashing"`. A file that fails is "damaged" (problem text), is not offered or served and
  nothing is deleted. The result is cached in `.store-cache.json`, keyed by size, mtime, inode and ctime of every part, so a copy of the
  cache never vouches for copied files.
- **Ingest.** Uploads and imports still write a plain temporary file and rename it to the plain name; then one background thread stores
  it: gzip streamed into temporary parts (`.store-<kind>-<hex>.NNN.part`), the result verified against the plain SHA-256, the parts renamed,
  `files.json` written, and only then the plain file deleted (a crash leaves the plain file, and it is deleted at the next scan when it
  equals a verified stored copy). It needs about 60 % of the plain size plus `min_free_space_gb` free. Replacing a file deletes the old
  stored parts after the new description is written; deleting a file on the Maps and data page removes its parts, entry and plain copy.
- **One-time conversion.** At the first start of this version the same worker converts the plain files that earlier versions left: the
  old hash cache `files.json` provides the hashes, an existing `routing.tar.gz` / `places.sqlite.gz` with its `transfer.json` is reused as
  the stored object after a check against the plain hash (nothing is compressed twice), `transfer.json` is deleted. Nothing has to be run
  by hand; `tools/region_layout.py convert` does the same offline for a copy of the share.
- **Catalogue.** `url`, `bytes` and `sha256` of a file are always the plain file (older apps download that); a gzip file adds the optional
  `transfer` object:

```json
{"kind": "routing", "name": "oberpfalz-tiles.tar", "url": "/api/regions/files/oberpfalz/routing.tar", "bytes": 107581440,
 "sizeBytes": 107581440, "sha256": "<sha of the plain .tar>",
 "transfer": {"encoding": "gzip", "url": "/api/regions/files/oberpfalz/routing.tar.gz", "bytes": 41234567, "sha256": "<sha of the stored stream>"}}
```

  `transfer.bytes` is the whole stored stream even when it is split on disk (the add-on serves the parts as one stream). For a routing
  group the `transfer` url points to the stored file of the providing region, like the plain url. A current app downloads the stream
  (resumable, parallel ranges), checks its size and SHA-256, unpacks it and checks the plain size and SHA-256 before it installs the file.
- **Routing groups in the folder.** The routing file of a group lives once, in the provider's folder (the first region by id whose manifest
  has the `routingGroup` and a `routing.tar` entry); the other members only carry the same `routingGroup`. A second folder of the group
  that also has a routing entry is ignored.
- **Disk.** Stored routing and places take about 30-50 % of their plain size (a places file measured 29 %: 50.5 MB -> 15.1 MB). The **Maps and data**
  page shows per file `stored gzip 15.1 MB (plain 50.5 MB)`, the number of parts, `storing 40%`, `checking 60%` and the plain copy state.
- **Plain copies for older apps** (`region_plain_on_demand`) are the only plain files; they live in `/share/car_media_hub/plain-cache/`, one at
  a time is unpacked, and they are deleted after `region_plain_ttl_min` minutes without a request, when the file changes, at the add-on
  start, and oldest first above `region_plain_cache_gb`. Restoring plain files in the regions folder is not offered.
- Note that `region_max_file_mb` (default 8192 MB) limits uploads and imports of a plain file: a routing file above 8 GB needs a higher value.
- Downgrading to an add-on version before 0.0.7 is not supported for converted folders (it would see regions without plain files).
- Chargers: `.resources/chargers/` gets a layout-1 `files.json` (identity entries, kind `chargers`) whenever the add-on builds the database
  or the manifest is read, so a copy of that folder on a stick can be verified. Chargers stay plain.

### The Maps and data page

The **Maps and data** button lists the regions in a table, one line per region: name (hover for both names and the
version), routing group, size, which of the three files are there (**M** map, **R** routing, **P** places; a missing one is
struck through), a short state (**✓** on the car, **queued**, a percentage, **failed**, **!** for a problem), and the quick
buttons **Install** / **Cancel**, **Remove** (from the car app) and **Update**. A click on a column head sorts by that column
and a second click turns the order (the page remembers it in the browser; at first the table is sorted by routing group,
then by name). A click on a row opens its files and, under them,
**Import from URL**, **Edit details** and **Delete region**. From 6 regions there are a filter
box (name, id or routing group) and the chips **All**, **On the car**, **In progress**, **Updates**, **Needs attention**
and **Not on the car**, each with its count. In a narrow window the group and then the file column are left out.
**Check for
updates** looks for newer imported map files and a newer charger register without downloading; **Download update**
downloads. The page lets you:

- **create** and **delete** a region and **edit** its name, bounds, version, source, license and routing group;
- **upload** a file (a streamed upload into a temporary file in the same folder, checked and renamed atomically; the header
  must be a complete 127 byte `PMTiles` version 3 header, an `SQLite format 3` header with a valid page size, or a tar whose first
  header has `ustar` and a correct checksum; limit: option `region_max_file_mb`; the free space reserve `min_free_space_gb` is kept
  also while streaming, and a failed upload leaves no part file);
- **import from URL** (https only, no address of a private, local or internal network, none of this add-on's ports, no
  credentials in the address; the size limit applies; an optional expected SHA-256; it runs in the background with a progress
  bar and a **Cancel** button; a cancelled or broken import resumes with the same address, but only when the first answer had a strong
  ETag or a `Last-Modified` and the server confirms it (`If-Range`), else it restarts at 0; an import stops after
  `region_import_max_hours`; after a full disk the partial file is deleted). Imports run one at a time in the order requested (the others show
  `queued (queue position n)` and can be cancelled); the queue is kept in `.import-queue.json` in the regions folder (it holds the
  addresses, so keep that folder private) and an add-on restart continues the running and the waiting imports by itself, a part that
  is cut off by a lost connection resumes after a pause (5 s up to 5 min) without a click, and a part is cut back to its last fsynced
  length before it resumes. A cancelled import does not come back. The SHA-256 computed while streaming is stored at once. Partial imports and unfinished uploads are listed under
  the region with a **Discard** button and are deleted automatically after 24 hours (at start and on every rescan);
- press **Install all** to request every region with a map at once (the car app installs one after the other, ordered by region id);
- press **Install on car app** (becomes **Cancel install**) per region: the car app installs it the next time it checks in, no
  clicking in the app is needed; **Remove from car app** (with a confirmation) makes the app delete it again (the files stay on
  the add-on). Under each region a line per known device shows `installed <version>`, `downloading 43 %`, `queued`,
  `failed: <message>`, `paused - last seen 12 min ago, 3.4 GB of 12.1 GB (continues when the car app runs again)`, `install cancelled` or `waiting for the app to check in (last seen 12 min ago)`, with the queue position of waiting regions (the page speaks German when the browser language is German); **Car app devices** lists name, last seen
  and app version, with a **Forget** button per device and **Forget all devices** (a device that reinstalled the app would otherwise
  keep a removal request pending; devices not seen for 90 days are dropped automatically; a forgotten device is listed again when it reports); The status refreshes every 5 s while a wanted region is not yet installed (otherwise every 30 s);
- **rescan** after you copied folders by hand (the add-on also rescans every 10 minutes, no restart is needed).

Like the other pages, it is reachable only through Home Assistant ingress, and every change needs the page's own request
header (CSRF protection). Uploads and imports never leave a half-written file under its real name.

### Organic Maps files

For a car app that draws its map with Organic Maps the add-on also serves `.mwm` files. This is additive: regions keep
their three files (a region is still listed only when it has a PMTiles map), and a car app that does not ask with `?om=` gets
the same catalogue as before. An older add-on ignores everything below.

```
<region_storage_dir>/.om/<version>/countries.json   file list of that data version (from the Organic Maps CDN; "v" = yymmdd)
<region_storage_dir>/.om/<version>/<Country>.mwm    shared by all regions, also World.mwm and WorldCoasts.mwm
<region_storage_dir>/.om/<version>/index.json       size, SHA-256 and modification time of the complete files
<region_storage_dir>/.om/requested.json, newest.json, queue.json
<region_storage_dir>/<regionId>/om.json             {"countries": ["Germany_Free State of Bavaria_Upper Palatinate"]}
```

**On the page.** Open a region, **Organic Maps files**: add a file by its name, or all files of a group (the
`affiliations` of `countries.json`, for example `Bayern`); World and WorldCoasts are always included. **Download** (in the
region) or **Download version** (block **Organic Maps files** at the bottom, every region) fetches them from
`https://cdn.organicmaps.app/maps/<version>/` through the same address checks as an import. The queue survives a restart, a
lost connection resumes. Nothing is downloaded without a click. The default version is the one car apps ask for, before that
261202. On a host without internet use **Upload file...**: first `countries.json` of the version, then the `.mwm` files; name,
version and size must match it (a file copied by hand into `.om/<version>/` is taken over by **Download**, which then only
hashes it).

**Verification.** The size must be the one of `countries.json`; the SHA-256 is computed from the received bytes and is what
the car app checks. The `h` hash of `countries.json` is not checked. The CDN keeps old versions only briefly: keep the
version your car app uses (it is not downloadable later). Downloads keep `min_free_space_gb` free; `region_max_file_mb`
does not apply (the size is fixed by `countries.json`).

**Versions.** `?om=<engine data version>` gets that version, else the newest older one the add-on has complete for the region
(and for World), never a newer one. Newer releases are only announced (latest GitHub release of Organic Maps, every
`charger_refresh_days` days or with **Check for updates**). After a device report, stored versions older than every version a
car is served or reports as installed are deleted; the newest stored one is always kept, and versions asked for or reported
within 90 days count.

**API** (same token as the rest of the sync API):

- `GET /api/regions/catalogue?om=261202` adds, when the files are complete:
  `"omWorld": {"version": 261202, "files": [{"id": "World", "url": "/api/regions/om/261202/World.mwm", "bytes": 1, "sha256": "..."},
  {"id": "WorldCoasts", ...}]}` at the top and, in each `ready` region with chosen files,
  `"om": {"version": 261202, "files": [{"id", "url", "bytes", "sha256"}]}`. `id` is the country id (file name without
  `.mwm`), `url` is percent-encoded (`%20` for spaces). Without both World files neither key is present. Save a file as
  `<version>/<id>.mwm`. `files[]` of a region never contains `.mwm`.
- `GET|HEAD /api/regions/om/<version>/<name>.mwm` serves one file like the other region files (one byte range, `If-Range`,
  strong `ETag` = SHA-256, `X-Max-Streams`, the shared stream budget); anything not in `countries.json` and complete is `404`.
- A device report may add per region `"om": {"version": 261202, "files": {"<id>": "<first 16 hex of the SHA-256>"}}` (what is
  installed; unusable values are ignored). `/api/regions/devices` returns it as `om` of the region.

**Licence.** Map data (c) OpenStreetMap and Organic Maps (`DATA_LICENSE.txt` of Organic Maps): the car app has to show this
attribution.

### Charger database

The EV trip planner of the car app needs a charger database. The add-on builds it on request. Every `charger_refresh_days` days (default 7; the first check about 2 minutes after
the start) it only looks whether there is a newer register, and says so in a notification and on the **Maps and data** page. When
you press **Download** / **Download update** it downloads the Bundesnetzagentur Ladesaeulenregister CSV (CC BY 4.0, about 55 MB, streamed to a temp file), converts it in a worker thread (only "In Betrieb" sites with a
position in Germany and a power value; the same converter and the same SQLite schema as `tools/build_charger_db.py` of the app repo),
checks the result (schema, integrity, at least 20000 sites, not below 60 % of the current file) and replaces
`<region_storage_dir>/.resources/chargers/chargers-de.sqlite` atomically. On any failure the old file stays and the Maps and data page shows the
reason. The sync API (`GET /api/resources/manifest`, `GET /api/resources/files/chargers/<name>`, same token) lists the file with its
SHA-256 (the file response carries it as strong `ETag`, supports one byte range and is sent with `sendfile`; the hash is cached by size, modification time, inode and ctime of the file,
never recomputed per request; a file replaced with the same size and a preserved modification time is still noticed); the car app checks it once a week, or at once with **Check now** on its Regions screen. It downloads only its first database by itself; a newer one is offered there and waits for the button. A register with the same date as the current database does
not replace it (the hash and the app's download stay the same).

On the **Maps and data** page the line **Charger database** shows the last successful update (time, number of charge points, date of the register),
the last check and the last error; **Download** / **Download update** starts a run at once (only one build runs at a time). Nothing is downloaded by itself. Map files that were
imported from an address are checked on the same schedule: a newer file shows **Update available** with **Download update**.
Uploaded or copied files have no address and cannot be checked; this includes everything imported with 0.0.16 or earlier,
because the address was not kept then (import such a file once more). The addresses are stored in the `.sources` folder of
the regions folder, which may hold tokens: keep it private. A failed check is tried again after 15 minutes, then every
6 hours. Messages you may see:
"no connection to the source (is the add-on online?) - ..." (see *Troubleshooting* below; a failed download is not repeated by itself), "the source changed its format ..."
or "no register CSV link found ..." (the Bundesnetzagentur changed the file or the page: set `charger_source_url` to the CSV address, or build
the file by hand with `tools/build_charger_db.py` and copy it to the folder above), "refused as probably broken" (the new file was much smaller
than the current one). Memory use is small (rows are inserted in batches; about 20 MB of disk for the result, 55 MB temporarily for the
download, in `.resources/tmp/`). A file you copy there by hand with another name is served as well; the app uses each charger id once.

**Troubleshooting the charger download.** Every error names the step that failed, the host, the seconds spent, the bytes received so far,
the attempt and the exception class, for example `no connection to the source (is the add-on online?) - landing page
(www.bundesnetzagentur.de) failed after 95.3 s, 0 bytes received (attempt 3 of 3): SocketTimeoutError: Timeout on reading data from socket`.
The steps are *landing page* (the Bundesnetzagentur page that links to the CSV), *CSV download*, *convert* and *validate*; the same text
is in the add-on log at WARNING level, and while a run is active the Charger database line shows the step, host, attempt and MB received.
A timeout while reading means the host connected but the other side sent nothing (a firewall, a proxy, a broken IPv6 route or the
Bundesnetzagentur site blocking the request); it is not a problem with the file. The add-on already uses IPv4 only and a browser-like
User-Agent, retries each HTTP step 3 times (pauses of 5 s and 20 s), does not repeat a failed download (press the button again; only the check for a newer register is retried),
and, when the landing page cannot be used, falls back to the address found in the last successful run and then to the dated file name
(`.../Ladesaeulenregister_BNetzA_<YYYY-MM-DD>.csv`, the last 60 days, newest first). If it still fails, open the CSV address in a browser
(copy the current link from the Bundesnetzagentur page "Ladesaeulenkarte") and enter it in the option `charger_source_url`: the add-on then
skips the landing page and downloads only that file (`data.bundesnetzagentur.de`). Remove the option later to follow new registers
automatically; a fixed address keeps delivering the same register until you change it.

### Preparing a region offline (recommended)

Building a map needs gigabytes of RAM and hours of CPU, so build the pack on a PC and copy it:

1. In the CarNavigationHelper project, run `tools/build_region_pack.py` (see `tools/README_REGION_PACKS.md`): it builds or
   collects `map` (planetiler), `routing` (Valhalla `tiles.tar`) and `places` (`tools/build_address_db.py`) for the region.
2. Copy the folder to the share as `/share/car_media_hub/regions/<id>/` (Samba `\\<ha>\share\car_media_hub\regions\<id>`). A folder written
   by `tools/make_usb_pack.py` or `tools/region_layout.py` (with `files.json`) is adopted and verified as it is; a folder of plain files
   from `build_region_pack.py` (the `*.gz` files of `--compress` are ignored) is stored by the add-on itself. The
   names `<id>.pmtiles`, `<id>-tiles.tar` and `<id>-places.sqlite` that the tool writes are renamed to `map.pmtiles`,
   `routing.tar` and `places.sqlite` by the add-on; add a `manifest.json` (or create the region on the page first and copy
   the files into its folder).
3. Press **Rescan** (or wait up to 10 minutes). The catalogue lists the region once its files are hashed and the car app downloads
   it the next time the add-on is reachable.

Each region in the catalogue should carry the attribution of its sources in `license`; OpenStreetMap data needs
"(c) OpenStreetMap contributors" (ODbL).

### Phase 2 (design only): building regions inside the add-on

An optional builder (Geofabrik PBF download, `osmium extract`, planetiler, Valhalla, address database) is only designed, not
implemented, and would not be enabled by default: a Raspberry-class Home Assistant host would need several GB of RAM and
tens of GB of disk for a region of Germany's size and hours of full CPU load, which can starve Home Assistant itself. See
[docs/REGION-BUILDER-DESIGN.md](docs/REGION-BUILDER-DESIGN.md).

## Trips page

The trips that the car app uploads can be browsed in the add-on's own web UI. Open it from the Home
Assistant sidebar: click **Car Media and Trips** (if the panel is not shown, go to
*Settings > Add-ons > Car Media and Trips* and switch on **Show in sidebar**), then choose
**Trips** in the navigation at the top of the page.

- **Totals** (one strip): number of trips, total km, total kWh, average kWh/100 km (energy over the km of the trips
  that have energy) and the last 30 days.
- **Overview map**: all trips of the selected month (or all trips) on one map, like the GPS logger.
  A trip with an uploaded track is drawn as a line, otherwise as a dashed straight line between start
  and end. Colour is the consumption from green (low) to red (high) with a legend; grey means unknown.
  Click or tap a line to see date, distance, duration, consumption and a **Details** link. Hovering a
  row of the list highlights the trip on the map, clicking a row zooms to it. To stay light, the newest
  200 trips keep their full track and older ones are thinned to about 40 points.
- **Consumption chart**: kWh/100 km of the last 20 trips (plain SVG), collapsed until you open it; the map can be collapsed too.
- **List**: newest first, 50 per page, month filter, SOC start to end, source (sources such as
  `e2e-test` or `mock` get a *test* badge). Times are shown in the browser's time zone.
- **Trip page**: all facts, a route map and a **Delete trip** button (asks for confirmation; the trip
  and its samples are removed and the Home Assistant sensors are updated). When no track was uploaded the page says so: enable
  *Include the driven route* in the car app (it then also sends the routes of up to 200 trips uploaded without one).
- **Estimated end values**: when the car sent no live data at the end of a trip, SOC, energy and consumption are marked *est.*
  (in the list too) and the trip page says how old the values are. The CSV has them as `end_estimated` and `end_age_s`.
- **CSV**: `CSV` downloads all trips, one row per trip, UTF-8 with BOM, separated by semicolons;
  `CSV (1,5)` uses a decimal comma for German Excel.

Map tiles come from OpenStreetMap (© OpenStreetMap contributors): the add-on fetches each tile once
and caches it in `/data/tile_cache`. Without internet access on the Home Assistant host the maps show
the routes on a plain background. Everything else works offline; there are no external scripts.

### Troubleshooting a bare 401

If a page of the add-on shows only `401` (or the page stays empty and a banner says *Session expired - reload this page*), the add-on
did not refuse you: it only ever answers `403` to requests that do not come from Home Assistant. The `401` comes from Home Assistant's
ingress layer, which checks a short-lived ingress session cookie before it forwards a request. The cookie expires after a while, for
example in a tab that was left idle, in the companion app after it was in the background, or when a page was opened from a bookmark
or browser history of `/api/hassio_ingress/<token>/` (such a link carries no fresh session). A long Browser viewer session on the
Media page can run into it as well.

The pages notice this themselves: a `401` on a request of the page (including the polling and the Browser viewer connection) shows the
banner with a **Reload** button and stops the page's requests. Press **Reload**; Home Assistant then issues a new session. Text typed
into a form stays on the page until you reload, so copy it first if you need it.

To avoid it: always open the add-on from the Home Assistant sidebar entry *Car Media and Trips* (or *Settings > Add-ons > Car Media and
Trips > Open Web UI*), not from a bookmark of the ingress address. Open the Media page once more after a long idle time. (This
description of Home Assistant's behaviour is taken from observed symptoms and not verified against its source; the add-on code itself
is checked: it has no `401` for ingress pages.)

## Writing a source plugin

Add a new website without touching the add-on: drop a Python file into the add-on's config
folder and describe the source in a JSON file. The add-on maps `addon_config` to `/config`
(on the host: `/addon_configs/<slug>/`, the folder whose name ends in `car_media_hub`, also
reachable with the File editor or Samba add-ons).

- `/config/plugins/*.py` - every file is imported at start-up; `@register_source("name")` classes
  become available as source types. A broken plugin is logged and skipped.
- `/config/sources.json` - list of sources to run in addition to the built-in options
  (`inbox_enabled`, `rss_*`). YAML (`sources.yaml`) is only read if PyYAML is installed,
  which the add-on image does not ship, so use JSON.

Subclass `RemoteSource` and implement two methods; polling, change detection, size limit,
downloading with checksum verification, retries and failure bookkeeping come for free:

```python
from car_media_hub.sources import RemoteFile, RemoteRelease, RemoteSource, register_source

@register_source("my_site")
class MySite(RemoteSource):
    default_api_base = "https://music.example.com"

    async def list_releases(self) -> list[RemoteRelease]:
        data = await self.http.get_json(f"{self.api_base}/api/albums", "albums")
        return [RemoteRelease(str(a["id"]), a["title"], {"url": a["page"]}) for a in data]

    async def list_files(self, release: RemoteRelease) -> list[RemoteFile]:
        data = await self.http.get_json(f"{self.api_base}/api/albums/{release.id}", "files")
        return [RemoteFile(f["path"], f["url"], f.get("bytes"), f.get("sha256"), "sha256")
                for f in data["files"]]
```

- `RemoteRelease(id, title, meta)`: `meta` is copied to the release report; `url`, `license` and
  `creator` are shown in the details of the release on the Media page. `list_files` may update `release.title`/`release.meta`.
- `RemoteFile(name, url, size, checksum, checksum_algo)`: `name` is a relative path (unsafe names
  are rejected); `size` and the checksum (`sha1`, `md5` or `sha256`) are optional but recommended.
- Override `select_file(f)` to change which files are downloaded (default: audio files and archives).
- Settings: every key of a spec except `type` is available as `self.settings`; the base class reads
  `name` (letters, digits, `_ . -`; needed when a type is used twice), `poll_minutes` (default 60),
  `check_time` (`HH:MM`, daily check instead of the interval), `run_on_start` (default true),
  `max_items_per_scan` (default 3). Validate your own settings in
  `__init__` and raise `ValueError` - the source is then skipped with an error in the log.
- Use `self.http.get_json(...)` for API calls (User-Agent, retries) and raise nothing special on
  failures; one failing release never stops the others. Free-space checks, the Stop button,
  download progress and the status bar entry also come from the base class. Finalising, state keys
  (`<name>:sig|fail|failsig|failat:<id>`, `<name>:lastpoll`) and download folders (`_downloads/<name>/<id>`) are handled by the base class.
- Need something different from "download files"? Subclass `Source` directly (`poll` and
  `finalize`) and register it the same way.

Example `/config/sources.json`:

```json
[
  {"type": "my_site", "poll_minutes": 120, "max_items_per_scan": 2},
  {"type": "rss", "name": "rss-extra", "feed_url": "https://example.org/feed.xml"},
  {"type": "inbox", "dir": "/share/more_music"}
]
```

Every source needs a unique name. A second `rss` source therefore needs its own `name` (the built-in one
is called `rss`); it keeps its own poll schedule, item state and download folder. An `inbox` entry takes an absolute `dir` and an optional `name` (default `inbox`
for `inbox_dir`, else `inbox-<folder name>`). Inbox folders must not overlap each other,
`staging_dir` or `library_dir`; an entry that does is skipped with an error in the Log.

**Security:** plugins are ordinary Python code that runs inside the add-on with its permissions
(Home Assistant API token, `/share`, `/media`, network). Only install plugins you have read and trust.

## Folders

The add-on maps `/share` and `/media` read-write. Keep `inbox_dir`, `staging_dir` and `library_dir`
under those paths, as three separate folders: the inbox deletes what it imports, so it must not be
`/share` or `/media` itself and must not contain or lie inside the library or staging folder; staging
must not be the library and may lie inside it only under a hidden (dot) folder. The add-on refuses to
start with such a layout and says why in the Log. A staging folder inside the library only works
while the library exists: with the sync API on, nothing is downloaded or imported while it is
missing (see *Missing library*), so prefer a sibling folder such as the default `/media/.car_media_hub/staging`.

`/share` and `/media` are separate mounts (of the same data disk), and a file cannot be renamed
from one to the other. The default `staging_dir`, `/media/.car_media_hub/staging`, is therefore on
the library's mount but outside `library_dir` (a dot folder: hidden in the media browser and never
served by the sync API), so adding a release is an instant rename that needs no extra space. With staging
in `/share` and the library in `/media`, every release added is **copied** and
briefly needs its size free a second time, until the staging copy is removed. The
default is an instant rename only while `library_dir` is on the local `/media` storage, as the
default `/media/music` is: a library under `/share` or on network storage mounted in `/media` is
another mount, so put `staging_dir` next to it on the same storage, or accept the copy. The inbox
can stay in `/share`.

With `delete_source` on, inbox releases need no net space for being added, because the inbox
original is removed once the release has passed the checks. Downloaded releases (RSS, plugins),
`delete_source` off, and a disk that fills up while a release waits need the extra room.
