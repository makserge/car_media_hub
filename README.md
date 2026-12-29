# Car Media and Trips

Home Assistant add-on that watches an inbox folder and RSS feeds for new music
releases, extracts and cleans them, and moves what passes the checks into your music library. The library can be
served to the CarNavigationHelper car app (and from it to cyp) over the local network.

- Safe extraction of zip, tar, rar (bsdtar) and 7z archives
- Removes tracks with Cyrillic names or tags, MP3s when FLAC is present, and tracks already in your library
- Makes file names safe for phones and FAT/exFAT cards; hidden files and `__MACOSX` are removed
- No manual review: every release is checked by the same rules and added; a notification says what was added
- Newer charger registers and imported map files are announced and downloaded only on request
- Optional (option `browser_enabled`, **off by default**): feed items open in a Chromium that runs inside the add-on, as an unprivileged user behind a filter for private networks and Home Assistant (Chromium is Debian's package, fixed at image build time (rebuild/update regularly), and the browser refuses to start when it is too old; a compromised browser is NOT contained by the filter: the browser does not start unless Chromium's sandbox works, or you set `browser_allow_unsandboxed`); downloads need your click. Read *Security of the browser* in the Documentation before enabling it
- When enabled, feed items open in a Chromium that runs inside the add-on (shown live on the Media page); its downloads go to the inbox and are picked up, cleaned and added
  - A click loads the page plus up to 3 redirects (`ALLOWED_REDIRECTS` in `browser.py`); the next redirect is refused before it loads and the viewer says so
  - The picture always matches the page, so the mouse cursor and clicks land on the link you see: moving frames that are shifted or of another size are replaced by screenshots, and a still picture of the wrong size is not shown (the log says when)
  - Every click opens the page of the item you clicked, and the viewer's "Media" link steps back in the history, so Home Assistant's Back button returns to the Home Assistant page before it
  - An item is marked **downloaded** when its download is complete (opening it only marks it as viewed)
- RSS/Atom source: downloads enclosures (for sites where the file is behind a page, use the add-on browser)
- Sync API on port 8100 for the car app, and cyp if you want (token protected)
- Free-space guard, Stop button and live status in the web UI, with four pages: **Media**, **Trips**, **Vehicle** and **Maps and data**
- The **Media** page is compact: one line per entry, details behind an expander, long lists with **Show more**, and filter boxes
  - At the very top, only when something waits: **Waiting to be added**, with the reason and **Discard**
  - Below it two columns (on a narrow screen they stack with the RSS feed first): on the left the status with one line per source,
    browser downloads, **Recently added** and the **Library** (click a folder to open it; the top level has **Delete**); on the right
    the **RSS feed**
  - The RSS feed shows opened items in violet and downloaded ones in green, the date of the last check, and can be filtered by
    title and by New / Viewed / Downloaded
- The inbox takes archives (`.zip .rar .7z .tar` ...) and folders; an entry is imported once it is unchanged for two scans in a row and for `settle_seconds` (so about 1-2 minutes after the file is complete). It logs what it finds and why it ignores a file
- Trip API on the same port: the car app uploads trips and energy consumption; Home Assistant shows them as `sensor.car_media_hub_*` entities (see docs/TRIPS_API.md)
- Offline map regions for the car app: the add-on hosts `map.pmtiles`, `routing.tar` and `places.sqlite` per region under `/share/car_media_hub/regions` (stored compressed, described by `files.json`; the same folders can be copied to a USB stick for the car app), lists them at `/api/regions/catalogue` (SHA-256 computed in the background) and serves them with resumable range requests; the **Maps and data** page creates, uploads, imports (https URL) and edits regions and has **Install on car app** / **Remove from car app** buttons (the app picks the wish up from the catalogue and reports its progress back). Each region is one summary row that opens to its controls. Prepare packs on a PC and copy them to the share (see *Offline map regions* in the Documentation)
- Source plugins for further websites

## Installation

In Home Assistant open the add-on store, menu (three dots) -> **Repositories**, add `https://github.com/makserge/car_media_hub`, then install
**Car Media and Trips**. New versions are then offered as updates. The image is built on your Home Assistant, which needs
internet access for it; the first build takes a while.

### Moving from a local add-on

A copy installed from the `addons` folder is a different add-on to Home Assistant, with data of its own. To move:

1. Update the local copy to 0.0.20 or newer and start it.
2. Install the add-on from GitHub, but **do not start it yet**. Copy the options: *Configuration* tab, menu (three dots) ->
   **Edit in YAML**. The folders must be the same in both; also copy the port under *Network*.
3. In the local copy open **Maps and data** -> *Move to another copy of this add-on* -> **Prepare the data**.
4. Stop the local copy and switch off its *Start on boot*. Never run both at the same time.
5. Start the copy from GitHub. The same place on its page says what was taken over.
6. Remove the local copy only when everything is there: that deletes its data.

Unfinished downloads need a new link when the site wants a login: the logins of the embedded browser are not copied.
Source plugins and `sources.json` in the add-on's configuration folder have to be copied by hand.

See the **Documentation** tab for options and automation examples.
