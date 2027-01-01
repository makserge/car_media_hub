"""Embedded browser: a headless Chromium inside the add-on that the Media page shows as a live picture.

The browser is an opt-in option (``browser_enabled``, default off): nothing here starts unless it is on.
Chromium and Xvfb run as the unprivileged ``browser`` user with a clean environment (no Supervisor token),
all their traffic goes through a local filtering proxy that refuses private, local and Home Assistant
addresses, and the Chromium sandbox is required: without it the browser starts only with the explicit option
browser_allow_unsandboxed. Chromium is started on demand
and stopped after a while without a viewer. Downloads need a click or key press of the viewer, must be
archives, are saved into a private folder and handed to the "browser" inbox source only when complete
(unfinished ones: see :mod:`car_media_hub.browser_resume`). The page's picture arrives as JPEG frames
(DevTools ``Page.startScreencast``); mouse and keyboard events of the viewer are sent back with
``Input.dispatch*``. Everything goes through one DevTools connection to Chromium on 127.0.0.1.
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import json
import logging
import os
import platform
import re
import shutil
import signal
import stat
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .browser_proc import (
    MAX_LIFETIME_SECONDS, build_browser_env, chromium_args, chromium_version_problem, is_wrapper_script, read_chromium_version, detect_sandbox_support, harden_data_dir, kill_user_processes,
    popen_drop_kwargs, ensure_sticky_dir, foreign_profile_entry, prepare_incoming, prepare_profile, read_small_file, unprivileged_user,
)
from .browser_proxy import FilteringProxy
from .browser_resume import ResumeMixin
from .config import ARCHIVE_EXTS
from .session_guard import SESSION_GUARD_TAG
from .link_resolver import Resolution, SafeFetcher, is_ad_url, is_consent_url, resolve_link, unwrap_fully
from .netguard import BlockedURL, check_navigation_url, plain_url, safe_download_name

log = logging.getLogger(__name__)

BROWSER_KEY = web.AppKey("car_media_hub.browser", object)

WIDTH, HEIGHT = 1280, 800  # the first size of the page (the viewer then sends its own)
WINDOW = (2560, 1600)  # the Chromium window: its content area (window minus toolbar) must be larger than any page size, or screenshots are cut
MAX_PAGE = (2560, 1440)  # the largest page size the viewer may ask for (inside WINDOW, with room for the toolbar)
ALLOWED_REDIRECTS = 12  # redirects (HTTP, script or refresh) allowed after a click or an opened address; the next one is refused. 0 = none, -1 = no limit here
NAV_WINDOW = 10.0  # seconds after a click, key press or opened address in which ONE page load is expected
SAME_PAGE_LIMIT = 4  # one address may load this many times after a click (consent / cookie walls come back to it); more is a loop
MAX_REDIRECTS = 12  # redirects (HTTP or by script) after a click or an opened address; the next one is stopped
IDLE_SECONDS = 600  # stop Chromium this long after the last viewer left (and no download runs)
START_TIMEOUT = 25.0
DOWNLOAD_GESTURE_SECONDS = 5.0  # ONE download is allowed this long after a click or key press of the viewer (then the window is used up)
MAX_RUNNING_DOWNLOADS = 3
MAX_TABS = 3
MAX_DEVICE_PIXELS = 2560 * 1600  # a page is never rendered with more pixels than this (there is no GPU): the pixel ratio is lowered
JPEG_QUALITY = 80  # while the page moves; the still picture that follows is lossless
FRAMES_IN_FLIGHT = 3  # pictures on their way to one viewer; while so many are not confirmed, only the newest one is kept
ACK_TIMEOUT = 10.0  # a viewer that confirmed nothing for this long gets pictures again
SHARP_DELAY = 0.4
FRAME_GAP = 0.05  # seconds between two frames asked of Chromium (about 20 per second at most)
POPUP_GESTURE_SECONDS = 3.0  # a new tab / window opened this long after a click or key press of the viewer was asked for
# what belongs to one tab: swapped as a whole when another tab is shown (see EmbeddedBrowser._select)
TAB_FIELDS = ("_target", "_session", "_main_frame", "url", "title", "_intended", "_nav_until", "_commits", "_redirects",
              "_gate_redirects", "_seen_docs", "_ad_retries", "_refused", "_page")
NEW_TAB_URL = "about:blank#car-media-hub-tab"  # marks the tab the add-on creates itself
POPUP_GRACE_SECONDS = 4.0  # an asked-for window may take this long to learn its address (or to start a download) before it is closed
CAST_TRIES = 12  # Chromium refuses the screencast while a page is being committed ("Not attached to an active page"): asked again
CAST_RETRY_SECONDS = 0.25
PICTURE_WAIT = 6.0  # a viewer that got no picture this long after a page was committed gets a screenshot, or is told why not
REAL_CHROMIUM = "/usr/lib/chromium/chromium"  # Debian: the binary behind the /usr/bin/chromium wrapper script
BINARIES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")
# runs in every page and frame (a new tab or window is left to the add-on, see EmbeddedBrowser._popup)
PAGE_SCRIPT = r"""(function(){
try{if(!window.chrome)window.chrome={runtime:{}}}catch(e){}
try{var cs=new CSSStyleSheet();cs.replaceSync('::-webkit-scrollbar{width:11px!important;height:11px!important;background:transparent!important}::-webkit-scrollbar-thumb{background:rgba(110,110,110,.65)!important;border-radius:6px!important}::-webkit-scrollbar-button{display:none!important;width:0!important;height:0!important}::-webkit-scrollbar-corner{background:transparent!important}');document.adoptedStyleSheets=[].concat(Array.from(document.adoptedStyleSheets),[cs])}catch(e){}
})();"""
_BUTTONS = {0: "left", 1: "middle", 2: "right"}
# the cursor of the element under the mouse: a link has "pointer", text fields "text" ...
CURSOR_JS = """function(x,y){try{var e=document.elementFromPoint(x,y);if(!e)return'';var c=getComputedStyle(e).cursor;
if(c==='auto'){var n=e.tagName;if(n==='INPUT'||n==='TEXTAREA'||e.isContentEditable)c='text';
else if(e.closest&&e.closest('a[href]'))c='pointer'}return c}catch(err){return''}}"""
CURSORS = {"pointer", "text", "crosshair", "move", "grab", "grabbing", "not-allowed", "wait", "progress", "help", "cell", "copy",
           "alias", "context-menu", "no-drop", "zoom-in", "zoom-out", "vertical-text", "ew-resize", "ns-resize", "nesw-resize",
           "nwse-resize", "col-resize", "row-resize", "e-resize", "w-resize", "n-resize", "s-resize"}


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) of a JPEG, read from its header without decoding it."""
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        if marker == 0xFF:
            i += 1
        elif marker == 0x01 or 0xD0 <= marker <= 0xD9:
            i += 2
        else:
            i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def _png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) > 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return None


class BrowserError(Exception):
    pass


class BrowserUnavailable(BrowserError):
    """The browser cannot run in this image or container at all (no Chromium, no browser user, no sandbox, too old):
    asking again does not help, the add-on has to be rebuilt or an option changed."""


def _guard_request_url(url: str) -> None:
    """Raise BlockedURL for a page (or frame) address the browser must not load: only http(s) to public hosts;
    about:, blob: and data: documents cannot reach the network by themselves."""
    scheme = urlsplit(url).scheme.lower()
    if scheme in ("http", "https"):
        check_navigation_url(url)
    elif scheme not in ("about", "blob", "data"):
        raise BlockedURL("only http and https addresses can be opened")


def _web_page(url: str) -> str:
    """``url`` when it is a page of the web (not about:blank or an error page), else ""."""
    return url if url.lower().startswith(("http://", "https://")) else ""


class _Cdp:
    """A DevTools connection: commands with answers, and events passed to ``on_event``."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, on_event: Any) -> None:
        self._ws = ws
        self._next = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._on_event = on_event
        self.closed = asyncio.Event()
        self._reader = asyncio.ensure_future(self._read())

    async def send(self, method: str, params: dict[str, Any] | None = None, session: str | None = None,
                   timeout: float = 20.0) -> dict[str, Any]:
        self._next += 1
        ident = self._next
        message: dict[str, Any] = {"id": ident, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        future = asyncio.get_running_loop().create_future()
        self._pending[ident] = future
        try:
            await self._ws.send_str(json.dumps(message))
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(ident, None)

    async def fire(self, method: str, params: dict[str, Any], session: str | None = None) -> None:
        """Send a command without waiting for its answer (mouse and key events: they must not queue up)."""
        self._next += 1
        message: dict[str, Any] = {"id": self._next, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        await self._ws.send_str(json.dumps(message))

    async def _read(self) -> None:
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if "id" in data:
                    future = self._pending.get(data["id"])
                    if future and not future.done():
                        if "error" in data:
                            future.set_exception(BrowserError(data["error"].get("message", "DevTools error")))
                        else:
                            future.set_result(data.get("result", {}))
                elif "method" in data:
                    try:
                        self._on_event(data["method"], data.get("params", {}), data.get("sessionId"))
                    except Exception:  # noqa: BLE001 - one bad event must not stop the reader
                        log.exception("browser: handling %s failed", data.get("method"))
        except Exception:  # noqa: BLE001
            log.debug("browser: DevTools reader ended", exc_info=True)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(BrowserError("the browser connection closed"))
            self.closed.set()

    async def close(self) -> None:
        self._reader.cancel()
        try:
            await self._ws.close()
        except Exception:  # noqa: BLE001
            pass


class _Viewer:
    """One open viewer page: the newest frame and the pending texts, pumped to its WebSocket."""

    def __init__(self) -> None:
        self.frame: bytes | None = None
        self.texts: list[str] = []
        self.event = asyncio.Event()
        self.acking = False  # the page confirms pictures (an older, still open page does not and gets every one)
        self.inflight = 0

    def ack(self) -> None:
        self.acking = True
        self.inflight = max(0, self.inflight - 1)
        self.event.set()

    def held(self) -> bool:
        return self.acking and self.inflight >= FRAMES_IN_FLIGHT

    def push_frame(self, data: bytes) -> None:
        self.frame = data  # a slow viewer skips frames instead of queueing them
        self.event.set()

    def push_text(self, text: str) -> None:
        self.texts.append(text)
        self.event.set()


NO_CHROMIUM = ("Chromium is not installed in this add-on image (the shipped Dockerfile installs the Debian package "
               "'chromium'; a build without it, such as an offline test build, has no browser). Rebuild the add-on with the "
               "shipped Dockerfile, or switch browser_enabled off")


def unavailable_reason(cfg: Any) -> str:
    """Why the embedded browser cannot run in this image although ``browser_enabled`` is on, or "". Only what is
    known without starting a process (Chromium installed? the unprivileged user there?); the Media page then opens the
    feed items in the person's own browser and says why, instead of leading into a viewer that stays empty."""
    if not getattr(cfg, "browser_enabled", False):
        return ""
    if not find_binary():
        return NO_CHROMIUM
    try:
        unprivileged_user()
    except RuntimeError as exc:
        return str(exc)
    return ""


def find_binary() -> str | None:
    override = os.environ.get("CAR_MEDIA_HUB_CHROMIUM")
    if override and os.path.exists(override):
        return override
    # Debian's /usr/bin/chromium is a shell script that sources files (/etc/chromium.d, and per-user init files below
    # HOME, which is the browser user's own profile). The real binary reads none of them.
    if os.access(REAL_CHROMIUM, os.X_OK):
        return REAL_CHROMIUM
    for name in BINARIES:
        path = shutil.which(name)
        if path:
            return path
    return None


class EmbeddedBrowser(ResumeMixin):
    def __init__(self, controller: Any) -> None:
        self.controller = controller
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._xvfb: asyncio.subprocess.Process | None = None
        self._http: aiohttp.ClientSession | None = None
        self._cdp: _Cdp | None = None
        self._session: str | None = None
        self._target: str | None = None
        self._viewers: set[_Viewer] = set()
        self._proxy: FilteringProxy | None = None
        self._ids: tuple[int, int] | None = None  # (uid, gid) of the unprivileged browser user
        self._sandbox: bool | None = None  # does the Chromium sandbox work here? (detected at the first start)
        self._started_at = 0.0
        self._gesture_until = 0.0  # downloads are allowed until then (monotonic): set only by the viewer's own input
        self._tasks: set[asyncio.Task] = set()
        self._latest: bytes | None = None
        self._requested: tuple[str, str, str, str] | None = None
        self._nonce = 0  # the time of the newest click on a feed item (ms)
        self._redirects = 0  # redirects since the last click, key press or opened address
        self._gate_redirects = 0  # redirects let through since the last click, key press or opened address
        self._nav_until = 0.0  # a page load is expected until this time (monotonic); the first one uses it up
        self._last_meta: tuple | None = None
        self._frames_ok: bool | None = None  # do the moving frames show exactly the page area (same size, no offset)?
        self._shot_busy = False
        self._have_frame = False  # the picture shown now is a moving frame that matched the page
        self._still_ok: bool | None = None
        self._cursor_xy = (0.0, 0.0)  # the newest mouse position: the cursor is asked for it, also after the mouse stopped
        self._cursor_timer: asyncio.TimerHandle | None = None
        self._cursor_again = False
        self._commits = 0  # pages committed since then (the first one is the page asked for, the others are redirects)
        self._main_frame = ""
        self._popups: dict[str, str] = {}  # new tabs / windows that were asked for: target id -> the address it reported so far
        self._popup_closed: set[str] = set()  # ids of new tabs already closed or handled (a late event about them is ignored)
        self._open_until = 0.0  # a new tab / window is wanted until then (monotonic): set only by the viewer's own click or key press
        self._size = (WIDTH, HEIGHT, 1.0)  # the viewport (CSS pixels, device pixel ratio) follows the viewer's window
        self._frame_seq = 0
        self._casting = False  # the screencast (frames of the page) runs only while a viewer is open
        self._offset_warned = False
        self._cursor = "default"  # the mouse cursor the page asks for, shown over the picture
        self._cursor_busy = False
        self._cursor_t = 0.0
        self._loading = False  # a new page was asked for and has not been committed yet: no frames of the old one are shown
        self._loading_timer: asyncio.TimerHandle | None = None
        self._cast_lock = asyncio.Lock()
        # a screenshot puts the page size it found back when it is done, undoing a size set meanwhile: never both at once
        self._metrics_lock = asyncio.Lock()
        self._sharp_timer: asyncio.TimerHandle | None = None
        self._capturing = 0  # screenshots being taken: each makes Chromium send screencast frames of its own
        self._seen_frames: dict[tuple[int, int] | None, bytes] = {}  # the last moving frame of each size
        self._item: tuple[str, str] | None = None  # (rss source name, item id) the downloads belong to
        self._item_url = ""  # the feed's own link of that item: where its download was started from
        self._idle_since = time.time()
        self._resume_after_stop = False  # the session limit ended the browser, not the viewer: downloads go on by themselves
        self.url = ""
        self.title = ""
        # empty while there is one tab; else one entry per tab (TAB_FIELDS), None at the place of the shown one
        self._tabs: list[dict[str, Any] | None] = []
        self._tab_index = 0  # which tab is shown, from 0
        self._tab_lock = asyncio.Lock()
        self._making_tab = False
        self.downloads: dict[str, dict[str, Any]] = {}
        self._dl_names: dict[str, str] = {}  # guid -> safe file name of a download that was let through
        self._init_resume()
        self.unavailable = ""  # why the browser cannot run here at all (set by a start that found it out)
        self._picture_wait = False  # a check "did the viewers get a picture?" is waiting
        self._fetch = SafeFetcher()  # how the add-on looks into a feed link (replaced in tests)
        self._intended = ""  # the real page of the feed item being opened (the redirector, if any, resolved); "" = no guard
        self._seen_docs: dict[str, int] = {}  # page addresses loaded since the last click or address (a repeated one is a loop)
        self._ad_retries = 0  # times an advertising page was replaced by the intended address since the last click or address
        self._refused: tuple[str, str] | None = None  # (address, why) of the page the gate refused since the last click or address
        self._page = ""  # the last web page the tab really showed; a new tab starts with the page that opened it

    @property
    def cfg(self) -> Any:
        return self.controller.cfg

    # ---- helpers
    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda t: t.cancelled() or t.exception() and log.debug("browser: %s", t.exception()))

    def _alive(self) -> bool:
        return bool(self._cdp and not self._cdp.closed.is_set() and self._proc and self._proc.returncode is None)

    def _broadcast(self, message: dict[str, Any]) -> None:
        text = json.dumps(message)
        for viewer in self._viewers:
            viewer.push_text(text)

    def _status(self) -> dict[str, Any]:
        shown = {"url": self.url, "title": self.title}
        tabs = [shown if tab is None else {"url": tab["url"], "title": tab["title"]} for tab in self._tabs]
        return {"t": "state", "url": self.url, "title": self.title, "tabs": tabs, "tab": self._tab_index,
                "downloads": self.rows()}

    async def _cmd(self, method: str, params: dict[str, Any] | None = None, page: bool = True) -> dict[str, Any]:
        if not self._cdp:
            raise BrowserError("the browser is not running")
        return await self._cdp.send(method, params, self._session if page else None)

    def _user_action(self, gesture: bool = True) -> None:
        """A click, a key press or an address starts a new count: only what the site does by itself is a redirect.
        ``gesture`` opens the download window (one download); a reload or a feed item opened by the page is no gesture."""
        self._redirects = 0
        self._commits = 0
        if gesture:
            self._gesture_until = time.monotonic() + DOWNLOAD_GESTURE_SECONDS  # a person did something: one download may follow
        self._nav_until = time.monotonic() + NAV_WINDOW
        self._gate_redirects = 0
        self._refused = None
        self._seen_docs = {}
        self._ad_retries = 0
        if gesture:  # a person clicked: where the page leads is the person's business from here on
            self._intended = ""

    def _note_redirect(self, url: str) -> None:
        self._redirects += 1
        log.info("browser: redirect %d to %s", self._redirects, plain_url(url))
        if self._redirects > MAX_REDIRECTS:
            self._redirects = 0
            self._spawn(self._break_loop(url))

    async def _break_loop(self, url: str) -> None:
        log.warning("browser: more than %d redirects, stopped at %s", MAX_REDIRECTS, plain_url(url))
        await self._cmd("Page.stopLoading")
        await self._cmd("Page.navigate", {"url": "about:blank"})  # ends the scripts that keep redirecting
        await asyncio.sleep(1.0)
        self._broadcast({"t": "notice", "big": True, "open": self._intended,
                         "message": f"Stopped after more than {MAX_REDIRECTS} redirects (at {plain_url(url)}). The site keeps "
                                    "sending the browser on; it may need a cookie, a captcha or a step that this "
                                    "browser cannot do. Open it in your own browser (the arrow next to the title)."})

    async def _jump(self, url: str, why: str) -> None:
        """Go straight to ``url`` (the real page) instead of the tracking / advertising address the page was sent to."""
        log.info("browser: %s: going to %s", why, url)
        self._nav_until = time.monotonic() + NAV_WINDOW  # this load is asked for by the add-on: no redirect
        self._gate_redirects = 0
        self._redirects = 0
        self._commits = 0
        try:
            await self._cmd("Page.navigate", {"url": url})
        except (BrowserError, asyncio.TimeoutError) as exc:
            log.debug("browser: jump to %s failed: %s", url, exc)

    def _ad_guard(self, url: str) -> str:
        """What to do with a page address while a feed item is being opened: the address to go to instead ("" = let it
        through). A redirector that names its target is replaced by it; an advertising or consent page by the intended page."""
        if not self._intended or url == self._intended:
            return ""
        inner = unwrap_fully(url)
        if inner != url:
            try:
                _guard_request_url(inner)
                return inner
            except BlockedURL:
                pass
        if (is_ad_url(url) or is_consent_url(url)) and self._ad_retries < 2:
            return self._intended
        return ""

    def _after_commit(self, url: str) -> None:
        """An advertising page was committed although a feed item's page was asked for: go to the intended address again
        (twice at most), then say so."""
        if not self._intended or url == self._intended or not (is_ad_url(url) or is_consent_url(url)):
            return
        if self._ad_retries < 2:
            self._ad_retries += 1
            self._spawn(self._jump(self._intended, "advertising page " + url[:200]))
        else:
            self._ad_refused(url)

    def _ad_refused(self, url: str) -> None:
        log.warning("browser: ended on an advertising page %s instead of %s", url, self._intended)
        self._refused = (url, "it is an advertising or tracking page")
        self._broadcast({"t": "notice", "big": True, "open": self._intended,
                         "message": f"The link leads to an advertising page ({urlsplit(url).hostname or url}) and the real page "
                                    f"({self._intended}) could not be reached from here. It may need a cookie, a captcha or a step "
                                    "this browser cannot do. Open it in your own browser."})

    async def _gate(self, params: dict[str, Any]) -> None:
        """Fetch.requestPaused: let through the page that was asked for, refuse the ones the site sends the browser to."""
        request_id = params.get("requestId", "")
        main = not self._main_frame or params.get("frameId") == self._main_frame
        block = False
        why = ""
        try:
            _guard_request_url(params.get("request", {}).get("url", ""))
        except BlockedURL as exc:  # file:, ftp:, chrome: ... or a private / local / Home Assistant address
            block, why = True, str(exc)
        if not block and params.get("resourceType") == "Document" and main:
            url = params.get("request", {}).get("url", "")
            instead = self._ad_guard(url)
            if instead:  # a tracker / advertising address on the way to the item's page: go to the real address directly
                if instead == self._intended:
                    self._ad_retries += 1
                self._spawn(self._jump(instead, "advertising or tracking address " + url[:200]))
                try:
                    await self._cmd("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
                except (BrowserError, asyncio.TimeoutError) as exc:
                    log.debug("browser: gate %s failed: %s", request_id, exc)
                return
            self._seen_docs[url] = self._seen_docs.get(url, 0) + 1
            if self._seen_docs[url] > SAME_PAGE_LIMIT and not self._nav_until > time.monotonic():  # the same page asked for again and again
                block, why = True, "the site sends the browser round in a circle (redirect loop)"
        if not block and ALLOWED_REDIRECTS >= 0 and params.get("resourceType") == "Document" and main:
            counted = True
            if not params.get("redirectedRequestId") and time.monotonic() <= self._nav_until:
                self._nav_until = 0.0  # the page the click or the address asked for
                counted = False
            if counted:  # an HTTP redirect (301, 302, 307 ...), or a script or a refresh loading a page by itself
                self._gate_redirects += 1
                block = self._gate_redirects > ALLOWED_REDIRECTS
        try:
            if block:
                url = params.get("request", {}).get("url", "")
                log.info("browser: request blocked to %s (%s)", plain_url(url), why or "too many redirects")
                if main:
                    self._refused = (url, why or f"more than {ALLOWED_REDIRECTS} redirects after one click")
                await self._cmd("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
                if why:  # the page itself was refused: nothing is shown, so the reason takes its place; a frame is a small note
                    self._broadcast({"t": "notice", "message": f"Blocked (to {plain_url(url)}): {why}.", "big": bool(main), "open": self._intended if main else ""})
                else:
                    self._broadcast({"t": "notice", "big": bool(main), "open": self._intended if main else "",
                                     "message": f"Redirect blocked (to {plain_url(url)}): more than {ALLOWED_REDIRECTS} redirects after one click."})
            else:
                await self._cmd("Fetch.continueRequest", {"requestId": request_id})
        except (BrowserError, asyncio.TimeoutError) as exc:
            log.debug("browser: gate %s failed: %s", request_id, exc)

    async def _refresh_title(self, target: str) -> None:
        try:
            info = (await self._cdp.send("Target.getTargetInfo", {"targetId": target})).get("targetInfo", {})
        except (AttributeError, BrowserError, asyncio.TimeoutError) as exc:
            log.debug("browser: no title: %s", exc)
            return
        title = info.get("title", "")
        other = self._parked_by("_target", target)
        if target == self._target:
            self.title = title
        elif other is not None:
            self._tabs[other]["title"] = title
        else:
            return
        self._broadcast(self._status())

    async def _gate_parked(self, params: dict[str, Any], session: str) -> None:
        """The request gate of the tab that is not shown: the same address rules, no redirect bookkeeping."""
        request_id = params.get("requestId", "")
        url = params.get("request", {}).get("url", "")
        try:
            try:
                _guard_request_url(url)
            except BlockedURL as exc:
                log.info("browser: request blocked to %s (%s)", plain_url(url), exc)
                await self._cdp.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"}, session)
            else:
                await self._cdp.send("Fetch.continueRequest", {"requestId": request_id}, session)
        except (BrowserError, asyncio.TimeoutError) as exc:
            log.debug("browser: gate %s failed: %s", request_id, exc)

    def _begin_loading(self) -> None:
        self._loading = True
        self._latest = None  # the picture of the previous page must not be shown for the new one
        self._seen_frames.clear()
        self._have_frame = False
        self._broadcast({"t": "loading"})
        if self._loading_timer:
            self._loading_timer.cancel()
        self._loading_timer = asyncio.get_running_loop().call_later(15, self._end_loading)  # never stay loading for ever

    def _end_loading(self) -> None:
        if self._loading_timer:
            self._loading_timer.cancel()
            self._loading_timer = None
        if not self._loading:
            return
        self._loading = False
        self._broadcast({"t": "loaded"})
        if self._casting:
            self._frame_seq += 1
            self._spawn(self._sharp(self._frame_seq))
        elif self._viewers and self._alive():  # the screencast could not start while the page was being committed
            self._spawn(self._cast(True))
        self._expect_picture()

    def _expect_picture(self) -> None:
        """A viewer is there and a page is shown: a picture must arrive. Checked once after PICTURE_WAIT."""
        if self._picture_wait or not self._viewers:
            return
        self._picture_wait = True
        self._spawn(self._picture_check())

    async def _picture_check(self) -> None:
        """No picture reached the viewers (the screencast gave no frame and no still): take a screenshot; when even that
        gives nothing the viewers are told, so nobody looks at an empty area without a word."""
        try:
            await asyncio.sleep(PICTURE_WAIT)
        finally:
            self._picture_wait = False
        if not self._viewers or not self._alive() or self._latest is not None:
            return
        if self._loading:  # still waiting for the page: asked again when it is committed (or given up)
            return
        log.warning("browser: no picture of %s after %.0f s; taking a screenshot", plain_url(self.url) or "the page", PICTURE_WAIT)
        await self._cast(True)
        await self._shot()
        if self._latest is None and self._viewers:
            self._broadcast({"t": "notice", "big": True,
                             "message": "The browser is running but gives no picture of the page. Press Reload (the round "
                                        "arrow); if it stays empty, restart the add-on and look into its log (lines "
                                        "starting with 'browser:')."})

    async def _cursor_at(self, x: float, y: float) -> None:
        """Ask the page which cursor it shows at this point and pass it to the viewers."""
        if self._cursor_busy:
            self._cursor_again = True  # the mouse moved while the page was asked: ask again for the newest position
            return
        self._cursor_busy = True
        try:
            result = await self._cmd("Runtime.evaluate", {"expression": f"({CURSOR_JS})({x:.1f},{y:.1f})", "returnByValue": True})
            value = str(result.get("result", {}).get("value", "")).split(",")[-1].strip().lower()
            value = value if value in CURSORS else "default"
            if value != self._cursor:
                self._cursor = value
                self._broadcast({"t": "cursor", "c": value})
        except (BrowserError, asyncio.TimeoutError):
            pass
        finally:
            self._cursor_busy = False
            if self._cursor_again:
                self._cursor_again = False
                self._spawn(self._cursor_at(*self._cursor_xy))

    def _cursor_later(self, delay: float) -> None:
        """Ask for the cursor once more after the mouse stopped or the page scrolled under it."""
        if self._cursor_timer is None:
            self._cursor_timer = asyncio.get_running_loop().call_later(delay, self._cursor_trailing)

    def _cursor_trailing(self) -> None:
        self._cursor_timer = None
        self._cursor_t = time.monotonic()
        self._spawn(self._cursor_at(*self._cursor_xy))

    async def _fire(self, method: str, params: dict[str, Any]) -> None:
        if not self._cdp:
            raise BrowserError("the browser is not running")
        await self._cdp.fire(method, params, self._session)

    async def _sharp(self, seq: int) -> None:
        """The page stopped changing: replace the last (compressed) frame by one lossless picture (PNG)."""
        if seq != self._frame_seq or not self._viewers or not self._alive():
            return
        result = await self._capture({"format": "png", "optimizeForSpeed": True})
        if seq != self._frame_seq:
            return
        data = base64.b64decode(result.get("data", ""))
        if not data:
            return  # no picture is not a picture (the check in _picture_check then says so)
        size = _png_size(data)
        width, height, ratio = self._size
        ok = size is None or (abs(size[0] - width * ratio) <= 3 and abs(size[1] - height * ratio) <= 3)
        if ok != self._still_ok:
            self._still_ok = ok
            log.info("browser: still picture (PNG) %s (PNG %s, page %sx%s)", "matches the page" if ok else
                     "DOES NOT match the page: the last moving frame stays", size, int(width * ratio), int(height * ratio))
        if not ok and self._have_frame:
            return  # a cut or stretched still would put the links somewhere else than the mouse; the moving frame is exact
        self._latest = data
        for viewer in self._viewers:
            viewer.push_frame(data)

    async def _capture(self, params: dict[str, Any]) -> dict[str, Any]:
        async with self._metrics_lock:
            self._capturing += 1
            try:
                return await self._cmd("Page.captureScreenshot", params)
            finally:
                self._capturing -= 1

    async def _shot(self) -> None:
        """A moving frame that does not match the page area is replaced by a screenshot of the page itself."""
        if self._shot_busy or self._loading or not self._viewers or not self._alive():
            return
        self._shot_busy = True
        try:
            result = await self._capture({"format": "jpeg", "quality": JPEG_QUALITY})
            data = base64.b64decode(result.get("data", ""))
            if data and not self._loading:
                self._latest = data
                for viewer in self._viewers:
                    viewer.push_frame(data)
        except (BrowserError, asyncio.TimeoutError) as exc:
            log.debug("browser: screenshot failed: %s", exc)
        finally:
            self._shot_busy = False

    async def _ack(self, frame_session: int) -> None:
        await asyncio.sleep(FRAME_GAP)  # the pause is what limits the frame rate: Chromium sends the next frame after the ack
        await self._cmd("Page.screencastFrameAck", {"sessionId": frame_session})

    # ---- start / stop
    async def ensure_started(self) -> None:
        async with self._lock:
            if self._alive():
                return
            await self._stop_locked()
            try:
                try:
                    await self._start_locked()
                except BrowserError as exc:
                    if not (self._sandbox and str(exc).startswith("Chromium exited at start")
                            and getattr(self.cfg, "browser_allow_unsandboxed", False)):
                        raise  # without the explicit option the browser never runs unsandboxed
                    # the probe said yes but Chromium could not set its sandbox up: fall back (unprivileged user, clean env, proxy stay)
                    log.warning("browser: Chromium did not start with its sandbox (%s); retrying without it", exc)
                    self._sandbox = False
                    await self._stop_locked()
                    await self._start_locked()
            except BaseException as exc:
                if isinstance(exc, BrowserUnavailable):
                    self.unavailable = str(exc)  # the Media page says so and opens the feed items in the person's own browser
                await self._stop_locked()
                raise
            self.unavailable = ""

    @staticmethod
    def _prepare_folders(profile: Path, incoming_root: Path, ready: Path, ids: tuple[int, int] | None) -> Path:
        """Blocking. The profile belongs to the browser user and is prepared without following links it planted; the
        download folder lies outside it, below a root-owned parent; the folder of finished downloads belongs to root;
        the add-on's own files in /data are not readable by the browser user. Returns the download folder."""
        harden_data_dir(profile.parent)
        prepare_profile(profile, ids)
        incoming = prepare_incoming(incoming_root, ids)
        ready.mkdir(parents=True, exist_ok=True)
        os.chmod(ready, 0o700)
        return incoming

    def kill_now(self) -> None:
        """Synchronous last resort (shutdown, atexit): kill Chromium, Xvfb and every process of the browser user."""
        for process in (self._proc, self._xvfb):
            if process and process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        try:
            kill_user_processes(self._ids if self._ids is not None else None)
        except Exception:  # noqa: BLE001
            pass

    async def _start_locked(self) -> None:
        if not getattr(self.cfg, "browser_enabled", False):
            raise BrowserError("the embedded browser is switched off (option browser_enabled)")
        binary = find_binary()
        if not binary:
            raise BrowserUnavailable(NO_CHROMIUM)
        try:
            self._ids = unprivileged_user()
        except RuntimeError as exc:  # root and no 'browser' user: never run Chromium as root
            raise BrowserUnavailable(str(exc)) from None
        ids = self._ids
        problem = chromium_version_problem(await read_chromium_version(binary, ids))
        if problem:
            log.warning("browser: REFUSING TO START: %s", problem)
            raise BrowserUnavailable(problem)
        profile = Path(self.cfg.browser_profile_dir)
        ready = Path(self.cfg.browser_ready_dir)
        if self._sandbox is None:
            self._sandbox = await detect_sandbox_support(ids)
        if self._sandbox:
            log.info("browser: the Chromium sandbox is available and stays on")
        elif getattr(self.cfg, "browser_allow_unsandboxed", False):
            log.warning("browser: the Chromium sandbox does not work in this container and option browser_allow_unsandboxed is "
                        "ON: Chromium runs WITHOUT it. A compromised page then has the add-on's network access (Home "
                        "Assistant, other add-ons, your LAN); the filtering proxy does not contain it")
        else:
            raise BrowserUnavailable(
                "the Chromium sandbox cannot work in this container (no user namespaces), so the browser is not started. "
                "Only if you accept that a malicious page could then reach your network, set browser_allow_unsandboxed (see the Documentation)")
        await asyncio.to_thread(kill_user_processes, ids)  # leftovers of a run that was killed
        incoming = await asyncio.to_thread(self._prepare_folders, profile, Path(self.cfg.browser_incoming_root), ready, ids)
        for leftover in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
            try:
                (profile / leftover).unlink()
            except OSError:
                pass
        self._proxy = FilteringProxy()
        proxy_port = await self._proxy.start()
        headless = True
        display = None
        xvfb = shutil.which("Xvfb")
        if xvfb:  # a virtual screen: Chromium then runs as a normal (not headless) browser, which sites such as Cloudflare accept more often
            for leftover in ("/tmp/.X99-lock", "/tmp/.X11-unix/X99"):
                try:
                    os.unlink(leftover)
                except OSError:
                    pass
            try:
                ensure_sticky_dir("/tmp/.X11-unix")  # fd-based: never follows a link
            except OSError:
                pass
            self._xvfb = await asyncio.create_subprocess_exec(
                xvfb, ":99", "-screen", "0", "2560x1600x24", "-nolisten", "tcp", stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=build_browser_env(profile),
                cwd=str(profile), **popen_drop_kwargs(ids),
            )
            await asyncio.sleep(1.0)
            if self._xvfb.returncode is None:
                display = ":99"
                headless = False
            else:
                log.warning("browser: Xvfb exited (code %s); using headless Chromium", self._xvfb.returncode)
                self._xvfb = None
        env = build_browser_env(profile, display, wrapper=is_wrapper_script(binary))  # explicit minimal environment: no SUPERVISOR_TOKEN, no add-on secrets
        args = chromium_args(binary, profile, headless=headless, sandbox=bool(self._sandbox), proxy_port=proxy_port, window=WINDOW)
        log.info("browser: starting %s (%s, sandbox %s)", binary, "headless" if headless else "on a virtual screen",
                 "on" if self._sandbox else "OFF")
        self._started_at = time.monotonic()
        self._proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, env=env, cwd=str(profile), **popen_drop_kwargs(ids),
        )
        atexit.register(self.kill_now)
        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + START_TIMEOUT
        endpoint = ""
        while time.monotonic() < deadline:
            if self._proc.returncode is not None:
                problem = f"Chromium exited at start (code {self._proc.returncode})"
                foreign = await asyncio.to_thread(foreign_profile_entry, profile, ids)
                if foreign:  # Chromium cannot use a profile another user wrote into, and "Try again" never helps then
                    problem += (f": '{foreign[0]}' in its profile {profile} belongs to another user (uid {foreign[1]}), so "
                                "Chromium cannot use the profile. Stop the add-on, delete that folder (the logins saved in "
                                "the embedded browser are lost) and start it again")
                raise BrowserError(problem)
            text = await asyncio.to_thread(read_small_file, port_file)  # as root, from a browser-owned folder: no links
            lines = (text or "").split("\n")
            if len(lines) >= 2 and lines[0].strip().isdigit() and re.fullmatch(r"/devtools/browser/[0-9A-Za-z-]{8,64}", lines[1].strip()):
                endpoint = f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}"
                break
            await asyncio.sleep(0.2)
        if not endpoint:
            raise BrowserError("Chromium did not start in time")
        self._http = aiohttp.ClientSession()
        ws = await self._http.ws_connect(endpoint, max_msg_size=0, heartbeat=None)
        self._cdp = _Cdp(ws, self._on_event)
        cdp = self._cdp
        await cdp.send("Target.setDiscoverTargets", {"discover": True})
        targets = (await cdp.send("Target.getTargets")).get("targetInfos", [])
        page = next((t for t in targets if t.get("type") == "page"), None)
        if page is None:
            self._target = (await cdp.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
        else:
            self._target = page["targetId"]
        # allowAndName: the file is saved under its GUID in a private folder; the add-on names it and moves it (H1)
        await cdp.send("Browser.setDownloadBehavior", {"behavior": "allowAndName", "downloadPath": str(incoming), "eventsEnabled": True})
        await self._prepare_page()
        self._casting = False
        self._idle_since = time.time()
        self._blanked = False  # the session is over time and its pages were left, only a download keeps it
        self._spawn(self._watch())
        log.info("browser: ready, downloads are checked and handed to the 'browser' inbox %s", ready)

    async def _prepare_page(self) -> None:
        """Attach to the tab ``self._target`` and set it up: size, identity, page script and the request gate."""
        self._session = (await self._cdp.send("Target.attachToTarget", {"targetId": self._target, "flatten": True}))["sessionId"]
        await self._cmd("Page.enable")
        try:
            self._main_frame = (await self._cmd("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        except (BrowserError, KeyError):
            self._main_frame = ""
        await self._cmd("Emulation.setDeviceMetricsOverride", self._metrics())
        version = await self._cdp.send("Browser.getVersion")
        log.debug("browser: running %s", version.get("product", "an unknown Chromium"))
        agent = str(version.get("userAgent", "")).replace("HeadlessChrome", "Chrome")
        self._agent = agent
        if agent:
            override: dict[str, Any] = {"userAgent": agent, "acceptLanguage": "en-US,en"}
            full = str(version.get("product", "")).split("/")[-1]
            major = full.split(".")[0]
            if major.isdigit():  # the client hints (Sec-CH-UA) name "HeadlessChrome" too; say plain Chrome there as well
                machine = platform.machine().lower()
                override["userAgentMetadata"] = {
                    "brands": [{"brand": "Chromium", "version": major}, {"brand": "Google Chrome", "version": major},
                               {"brand": "Not-A.Brand", "version": "99"}],
                    "fullVersionList": [{"brand": "Chromium", "version": full}, {"brand": "Google Chrome", "version": full},
                                        {"brand": "Not-A.Brand", "version": "99.0.0.0"}],
                    "platform": "Linux", "platformVersion": "6.1.0", "architecture": "arm" if "arm" in machine or "aarch" in machine else "x86",
                    "model": "", "mobile": False, "bitness": "64", "wow64": False,
                }
            await self._cmd("Emulation.setUserAgentOverride", override)
        await self._cmd("Page.addScriptToEvaluateOnNewDocument", {"source": PAGE_SCRIPT})
        await self._cmd("Network.enable")
        # every page and frame request is checked (scheme, host) before it is sent; sub-resources go through the proxy
        await self._cmd("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})
        try:
            await self._cmd("Network.setBypassServiceWorker", {"bypass": True})
        except BrowserError:
            pass
        try:
            await self._cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})
        except BrowserError:
            pass  # an older Chromium; typing still works in most pages

    # ---- the tabs
    def _parked_by(self, key: str, value: Any) -> int | None:
        """The number (from 0) of the tab that is not shown and has this target or session."""
        if value is None:
            return None
        return next((i for i, tab in enumerate(self._tabs) if tab is not None and tab[key] == value), None)

    def _select(self, index: int) -> None:
        """Show tab ``index`` and park the shown one (state only; the picture is handled by the caller)."""
        if not self._tabs or index == self._tab_index:
            return
        self._tabs[self._tab_index] = {name: getattr(self, name) for name in TAB_FIELDS}
        for name, value in self._tabs[index].items():
            setattr(self, name, value)
        self._tabs[index] = None
        self._tab_index = index

    def _drop_tab(self, index: int) -> None:
        """Forget a tab that is not shown. The tabs after it move up, and so do the numbers in the download list."""
        self._tabs.pop(index)
        if index < self._tab_index:
            self._tab_index -= 1
        if len(self._tabs) < 2:
            self._tabs = []
        for row in self.downloads.values():
            if row["tab"] == index + 1:
                row["tab"] = 0
            elif row["tab"] > index + 1:
                row["tab"] -= 1

    async def _stop_cast_for_swap(self) -> None:
        self._end_loading()
        if self._casting:
            try:
                await self._cmd("Page.stopScreencast")
            except (BrowserError, asyncio.TimeoutError) as exc:
                log.debug("browser: screencast stop failed: %s", exc)
            self._casting = False
        self._latest = None
        self._have_frame = False

    async def _show_tab(self) -> None:
        """The picture of the tab that is shown now (the caller holds the cast lock)."""
        try:
            await self._cdp.send("Target.activateTarget", {"targetId": self._target})
            async with self._metrics_lock:
                await self._cmd("Emulation.setDeviceMetricsOverride", self._metrics())
        except (BrowserError, asyncio.TimeoutError) as exc:
            log.debug("browser: showing the tab failed: %s", exc)
        if self._viewers:
            await self._start_cast_locked()
        self._broadcast(self._status())

    async def switch_tab(self, index: int) -> None:
        async with self._tab_lock:
            if index not in range(len(self._tabs)) or index == self._tab_index:
                return
            async with self._cast_lock:
                await self._stop_cast_for_swap()
                self._select(index)
                await self._show_tab()

    async def close_tab(self) -> None:
        """Close the shown tab (never the first one); the one before it is shown. Downloads are not touched."""
        async with self._tab_lock:
            index = self._tab_index
            if not self._tabs or index == 0:
                return
            async with self._cast_lock:
                await self._stop_cast_for_swap()
                self._select(index - 1)
                target = self._tabs[index]["_target"]
                self._drop_tab(index)
                await self._show_tab()
            self._popup_closed.add(target)
            await self._close_target(target)

    async def open_in_new_tab(self, url: str) -> None:
        """Show ``url`` in another tab, which is created while there are fewer than MAX_TABS. With all of them open the
        third one is used again (the second one when the third is shown). The first tab is never replaced.
        A tab is made by the add-on (not the page), so every request of it passes the gate from the first one on."""
        async with self._tab_lock:
            async with self._cast_lock:
                opener = self._page
                await self._stop_cast_for_swap()
                if len(self._tabs) < MAX_TABS:
                    shown = {name: getattr(self, name) for name in TAB_FIELDS}
                    before, index = list(self._tabs), self._tab_index
                    try:
                        self._making_tab = True
                        target = (await self._cdp.send("Target.createTarget", {"url": NEW_TAB_URL}))["targetId"]
                        self._popup_closed.discard(target)
                        tabs = list(before) or [None]
                        tabs[index] = shown
                        self._tabs, self._tab_index = tabs + [None], len(tabs)
                        self._target, self._session, self._main_frame = target, None, ""
                        self.url, self.title, self._intended, self._refused, self._seen_docs = "", "", "", None, {}
                        await self._prepare_page()
                    except BaseException:
                        for name, value in shown.items():
                            setattr(self, name, value)
                        self._tabs, self._tab_index = before, index
                        await self._show_tab()
                        raise
                    finally:
                        self._making_tab = False
                else:
                    self._select(MAX_TABS - 1 if self._tab_index != MAX_TABS - 1 else 1)
                self._nav_until = time.monotonic() + NAV_WINDOW  # asked for by the click: not a redirect
                self._commits = self._redirects = self._gate_redirects = 0
                self._intended, self._refused, self._seen_docs = "", None, {}
                self._page = opener  # an address that is a file never becomes a page of its own
                await self._show_tab()
            await self._cmd("Page.navigate", {"url": url})

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        cdp, proc, http, xvfb, proxy = self._cdp, self._proc, self._http, self._xvfb, self._proxy
        self._cdp, self._proc, self._http, self._session, self._target, self._xvfb = None, None, None, None, None, None
        self._popups.clear()
        self._popup_closed.clear()
        self._tabs, self._tab_index, self._making_tab = [], 0, False
        self._open_until = 0.0
        self._proxy = None
        self._latest = None
        self._requested = None
        self._nonce = 0
        self._page = ""
        self._casting = False
        self._loading = False
        if self._loading_timer:
            self._loading_timer.cancel()
            self._loading_timer = None
        if cdp:
            await cdp.close()
        if http:
            await http.close()
        for process in (proc, xvfb):
            if process and process.returncode is None:
                log.info("browser: stopping")
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(process.pid, sig)
                    except (ProcessLookupError, PermissionError):
                        break
                    try:
                        await asyncio.wait_for(process.wait(), 3)
                        break
                    except asyncio.TimeoutError:
                        continue
        if proxy:
            await proxy.stop()
        # helpers that left their process group (or outlived Chromium) must not stay behind
        await asyncio.to_thread(kill_user_processes, self._ids)
        self._chromium_gone(self._resume_after_stop)
        self._resume_after_stop = False
        for viewer in self._viewers:
            viewer.push_text(json.dumps({"t": "closed"}))

    async def _watch(self) -> None:
        """Stop Chromium once nobody has looked at it for a while and no download runs."""
        while self._alive():
            await asyncio.sleep(30)
            self._check_stalls()
            if time.monotonic() - self._started_at > MAX_LIFETIME_SECONDS and not await self._outlive_for_download():
                log.info("browser: session limit reached, stopping (it starts again on the next use)")
                self._resume_after_stop = True
                await self.stop()
                return
            if self._viewers or any(d["state"] == "running" for d in self.downloads.values()):
                self._idle_since = time.time()
            elif time.time() - self._idle_since > IDLE_SECONDS:
                log.info("browser: idle, stopping")
                await self.stop()
                return
        if not self._alive():  # Chromium ended by itself
            self._chromium_gone()

    async def _outlive_for_download(self) -> bool:
        """The session is over time. A download of Chromium's own keeps it: stopping would cut it off, and a link that
        works once cannot be asked a second time. With no viewer the pages are left, so no web content goes on running."""
        if not any(d["state"] == "running" and guid not in self._jobs for guid, d in self.downloads.items()):
            return False
        if self._viewers:
            self._blanked = False
        elif not self._blanked:
            self._blanked = True
            self._requested = None  # the same viewer page coming back loads its item again
            log.info("browser: session limit reached; kept until the download ends, its pages are left")
            sessions = [self._session, *(tab["_session"] for tab in self._tabs if tab)]
            for session in filter(None, sessions):
                try:
                    await self._cdp.send("Page.navigate", {"url": "about:blank"}, session)
                except Exception as exc:  # noqa: BLE001 - a tab that is gone needs no leaving
                    log.info("browser: a page could not be left: %s", exc)
        return True

    # ---- DevTools events (called from the reader: only schedule work, never wait for an answer)
    def _on_event(self, method: str, params: dict[str, Any], session: str | None) -> None:
        other = self._parked_by("_session", session)
        parked = self._tabs[other] if other is not None else None
        if method == "Page.loadEventFired":  # Chromium does not always report a title that arrives after the address
            target = parked["_target"] if parked is not None else (
                self._target if session == self._session else None)
            if target:
                self._spawn(self._refresh_title(target))
            return
        if parked is not None:
            if method == "Fetch.requestPaused":  # must be answered, or the page in the other tab hangs
                self._spawn(self._gate_parked(params, session))
                return
            if method == "Page.frameNavigated" and not params.get("frame", {}).get("parentId"):
                parked["_main_frame"] = params["frame"].get("id", parked["_main_frame"])
                parked["_page"] = _web_page(params["frame"].get("url", "")) or parked["_page"]
                return
            if method == "Page.javascriptDialogOpening":
                self._spawn(self._cdp.send("Page.handleJavaScriptDialog", {"accept": True}, session))
                return
        if method == "Page.screencastFrame":
            if session != self._session:
                return
            self._spawn(self._ack(params.get("sessionId", 0)))
            offset = params.get("metadata", {}).get("offsetTop", 0)
            if offset and not self._offset_warned:
                self._offset_warned = True
                log.warning("browser: the picture is shifted down by %s px (a bar above the page?); clicks will miss", offset)
            meta = params.get("metadata", {})
            key = (meta.get("deviceWidth"), meta.get("deviceHeight"), meta.get("offsetTop"), meta.get("pageScaleFactor"))
            if key != self._last_meta:  # logged only when it changes: a jump of the picture shows up here
                self._last_meta = key
                log.info("browser: screencast frame device %sx%s, offsetTop %s, scale %s", *key)
            if self._loading:
                return
            frame = base64.b64decode(params.get("data", ""))
            width, height, ratio = self._size
            size = _jpeg_size(frame)
            # the picture must be exactly the page area: a frame with an offset (a bar above the page) or another size would
            # be drawn shifted or stretched, so links would not be where the mouse is (hand over the wrong link, wrong click)
            # Chromium may send the frames of a HiDPI page in CSS pixels: the same area, drawn larger by the viewer
            css = size is not None and abs(size[0] - width) <= 3 and abs(size[1] - height) <= 3
            ok = abs(offset or 0) < 1 and (size is None or css or (abs(size[0] - width * ratio) <= 3 and abs(size[1] - height * ratio) <= 3))
            if self._capturing and ratio > 1 and size is not None and not css:
                return  # made by the screenshot itself
            # A screenshot makes Chromium send the unchanged page again: passing that on would replace the sharp still and
            # ask for the next one, for ever
            if self._seen_frames.get(size) == frame:
                return
            self._seen_frames[size] = frame
            if ok != self._frames_ok:
                self._frames_ok = ok
                log.info("browser: moving frames %s (frame %s, page %sx%s, offsetTop %s)", "match the page" if ok else
                         "DO NOT match the page: screenshots are shown while the page moves", size, int(width * ratio), int(height * ratio), offset)
            if ok:
                self._have_frame = True
                self._latest = frame
                for viewer in self._viewers:
                    viewer.push_frame(frame)
            else:
                self._spawn(self._shot())
            self._frame_seq += 1
            if self._sharp_timer:
                self._sharp_timer.cancel()
            seq = self._frame_seq
            self._sharp_timer = asyncio.get_running_loop().call_later(SHARP_DELAY, lambda: self._spawn(self._sharp(seq)))
        elif method == "Page.frameNavigated":
            frame = params.get("frame", {})
            if session == self._session and not frame.get("parentId"):
                log.info("browser: page loaded %s", plain_url(frame.get("url", "")))
                self._page = _web_page(frame.get("url", "")) or self._page
                self._main_frame = frame.get("id", self._main_frame)
                self._commits += 1
                if self._commits > 1:  # a page that was not asked for: sent on by a script or a refresh
                    self._note_redirect(frame.get("url", ""))
                self._after_commit(frame.get("url", ""))
                self._end_loading()  # the new page is committed
        elif method == "Page.navigatedWithinDocument":  # a page that changes its address by script
            if session == self._session and params.get("frameId") == self._main_frame:
                self._page = _web_page(params.get("url", "")) or self._page
        elif method == "Fetch.requestPaused":
            if session == self._session:
                self._spawn(self._gate(params))
        elif method == "Network.requestWillBeSent":
            if params.get("type") == "Document" and session == self._session and params.get("redirectResponse") \
                    and (not self._main_frame or params.get("frameId") == self._main_frame):
                self._note_redirect(params.get("request", {}).get("url", ""))  # an HTTP redirect (301, 302, 307 ...)
            if params.get("type") == "Document" and session == self._session and log.isEnabledFor(logging.DEBUG):
                headers = {k.lower(): v for k, v in params.get("request", {}).get("headers", {}).items()}
                keep = ("user-agent", "accept-language", "accept", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "sec-fetch-site", "sec-fetch-mode", "upgrade-insecure-requests")
                log.debug("browser: request %s headers %s", params["request"].get("url", ""), {k: headers[k] for k in keep if k in headers})
        elif method == "Target.targetInfoChanged":
            info = params.get("targetInfo", {})
            if info.get("targetId") == self._target:
                self.url, self.title = info.get("url", ""), info.get("title", "")
                self._broadcast(self._status())
            elif parked is not None and info.get("targetId") == parked["_target"]:
                parked["url"], parked["title"] = info.get("url", ""), info.get("title", "")
                self._broadcast(self._status())
            else:
                self._popup(info)
        elif method == "Target.targetCreated":
            self._popup(params.get("targetInfo", {}))
        elif method == "Page.javascriptDialogOpening":
            self._spawn(self._cmd("Page.handleJavaScriptDialog", {"accept": True}))
        elif method == "Browser.downloadWillBegin":
            self._download_begins(params)
        elif method == "Browser.downloadProgress":
            item = self.downloads.get(params.get("guid", ""))
            if item is None or item["state"] not in ("running", "blocked"):
                return
            guid = item["id"]
            item["received"], item["total"] = int(params.get("receivedBytes", 0)), max(0, int(params.get("totalBytes", 0)))
            if params.get("state") != "canceled":
                self._moved(guid, item["received"], item["total"])
            now = time.time()
            if now - item["t"] >= 1.0:  # smoothed speed in bytes per second, for the estimated time left
                instant = max(0.0, (item["received"] - item["r"]) / (now - item["t"]))
                item["speed"] = instant if not item["speed"] else 0.7 * item["speed"] + 0.3 * instant
                item["t"], item["r"] = now, item["received"]
            state = params.get("state", "inProgress")
            limit = int(self.cfg.max_release_size_mb) * 1024 * 1024
            if state == "completed" and item["state"] == "running":
                item["state"] = "moving"
                self._spawn(self._finish_download(guid))
            elif state == "canceled":
                if item["state"] == "running":
                    self._chromium_ended(guid)
                else:
                    item["ended"] = time.time()
            elif item["state"] == "running" and (item["received"] > limit or item["total"] > limit):
                item["note"] = f"larger than max_release_size_mb ({self.cfg.max_release_size_mb} MB)"
                if guid in self._live:
                    self._live[guid]["mode"] = "drop"
                self._spawn(self._cancel_quietly(guid))
            self._broadcast(self._status())
        elif method in ("Target.targetDestroyed", "Target.detachedFromTarget"):
            self._popups.pop(str(params.get("targetId", "")), None)
            gone_target, gone_session = params.get("targetId"), params.get("sessionId")
            gone = self._parked_by("_target", gone_target or None)
            if gone is None:
                gone = self._parked_by("_session", gone_session or None)
            if gone is not None:
                if gone == 0:
                    log.warning("browser: the first tab was closed")
                self._drop_tab(gone)
                self._broadcast(self._status())
            elif (gone_target and gone_target == self._target) or (gone_session and gone_session == self._session):
                if self._tabs and self._tab_index:  # another tab closed itself
                    self._spawn(self.close_tab())
                else:
                    log.warning("browser: the page was closed")

    def _popup(self, info: dict[str, Any]) -> None:
        """A new tab or window (target=_blank, window.open, an ad). One that the viewer just asked for by a click or key
        press is shown in another tab (its address, once it is known; the page's own window is closed and the add-on
        opens the address itself). Everything else is closed at once. Only the first event of a target decides; later
        ones just report its address."""
        target = str(info.get("targetId") or "")
        if info.get("type") != "page" or not target or target == self._target or self._target is None:
            return
        if target in self._popup_closed:
            return
        if self._making_tab and str(info.get("url", "")) == NEW_TAB_URL:  # the add-on's own second tab
            return
        if target in self._popups:  # an address change of a window that was asked for
            self._popups[target] = str(info.get("url", ""))
            return
        opener = str(info.get("openerId") or "")
        wanted = time.monotonic() <= self._open_until and (not opener or opener == self._target)
        if not wanted:
            log.info("browser: a new tab (%s) that nobody asked for was closed", plain_url(str(info.get("url", "")))[:120])
            self._close_popup(target)
            return
        self._open_until = 0.0  # one new tab per click: a second window of the same click is an advertisement
        self._popups[target] = str(info.get("url", ""))
        self._spawn(self._take_popup(target))

    def _close_popup(self, target: str) -> None:
        self._popup_closed.add(target)
        self._popups.pop(target, None)
        if len(self._popup_closed) > 200:  # the set of old ids must not grow for ever
            self._popup_closed = set(list(self._popup_closed)[-100:])
        if self._cdp:
            self._spawn(self._close_target(target))

    async def _close_target(self, target: str) -> None:
        cdp = self._cdp
        if cdp is None:
            return
        try:
            await cdp.send("Target.closeTarget", {"targetId": target})
        except Exception:  # noqa: BLE001  (the tab is gone already, or the connection is)
            pass

    async def _take_popup(self, target: str) -> None:
        """Wait for the address of a new tab that the viewer asked for, close that window, open it in another tab."""
        deadline = time.monotonic() + POPUP_GRACE_SECONDS
        url = ""
        while time.monotonic() < deadline and target in self._popups:
            candidate = self._popups.get(target, "")
            if candidate and not candidate.startswith("about:blank"):
                url = candidate
                break
            await asyncio.sleep(0.1)
        if url:
            self._close_popup(target)
            try:
                check_navigation_url(url)
            except BlockedURL:
                log.info("browser: a new tab asked for by the viewer pointed at a refused address, closed")
                return
            if is_ad_url(url):
                log.info("browser: a new tab with an advertising address was closed: %s", url[:200])
                return
            log.info("browser: opening in another tab: %s", plain_url(url)[:200])
            try:
                await self.open_in_new_tab(url)
            except (BrowserError, KeyError, asyncio.TimeoutError) as exc:
                log.warning("browser: could not open another tab: %s", exc)
                self._broadcast({"t": "notice", "message": "The new tab could not be opened."})
            return
        if target in self._popups:  # no address: perhaps a download in that tab; let it begin, then close
            await asyncio.sleep(max(0.0, deadline - time.monotonic()))
        if target not in self._popup_closed:
            self._close_popup(target)

    def _download_begins(self, params: dict[str, Any]) -> None:
        """A download starts. It continues only when the viewer's user did something a moment ago (click, key press,
        opened address), it is an archive and not too many run: a page cannot push a file in by itself (H1)."""
        guid = str(params.get("guid", ""))
        suggested = str(params.get("suggestedFilename") or "download")
        name = safe_download_name(suggested, ARCHIVE_EXTS)
        running = sum(1 for d in self.downloads.values() if d["state"] == "running")
        reason = ""
        frame = str(params.get("frameId") or "")
        others = {t["_main_frame"]: i for i, t in enumerate(self._tabs) if t is not None and t["_main_frame"]}
        tab = 1 + others.get(frame, self._tab_index)
        link = urlsplit(plain_url(str(params.get("url", "")))).hostname or "an unknown address"  # only the host: the path may hold a token too
        if time.monotonic() > self._gesture_until:
            reason = "blocked: it started without a click or key press in this browser"
        elif frame and self._main_frame and frame != self._main_frame and frame not in others and frame not in self._popups:  # (an older Chromium sends no frameId: the click alone counts)
            reason = "blocked: it was started by an embedded frame, not by the page itself"
        elif name is None:
            reason = "not an archive: only zip, rar, 7z and tar files are taken"
        elif running >= MAX_RUNNING_DOWNLOADS:
            reason = "too many downloads at once"
        self.downloads[guid] = {
            "id": guid, "name": name or suggested[:80], "state": "blocked" if reason else "running", "received": 0, "total": 0,
            "speed": 0.0, "t": time.time(), "r": 0, "note": reason, "tab": tab,
        }
        if reason:
            self.downloads[guid]["ended"] = time.time()
            log.warning("browser: download %s refused (%s) from %s", suggested[:80], reason, link)
            self._spawn(self._cancel_quietly(guid))
        else:
            self._gesture_until = 0.0  # one download per click: the next one needs the next click
            self._dl_names[guid] = name or ""
            self._track(guid, name or "", str(params.get("url", "")), self._tabs[others[frame]]["_page"] if frame in others else self._page)
            log.info("browser: download %s started (from %s)", name, link)
        self._prune_rows()
        self._broadcast(self._status())

    async def _cancel_quietly(self, guid: str) -> None:
        try:
            await self._cmd("Browser.cancelDownload", {"guid": guid}, page=False)
        except (BrowserError, asyncio.TimeoutError) as exc:
            log.debug("browser: cancelling %s failed: %s", guid, exc)

    def _hand_over(self, guid: str, name: str, source: Path | None = None) -> Path:
        """Blocking: copy the finished file from the browser user's private folder into the "browser" inbox as a root-owned
        file (opened without following links: the browser user owns the source folder and could swap the file for a link),
        under a temporary name, then rename it. The source is deleted."""
        if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", guid) or not name:
            raise ValueError("bad download id")
        source = source or Path(self.cfg.browser_incoming_dir) / guid
        ready = Path(self.cfg.browser_ready_dir)
        limit = int(self.cfg.max_release_size_mb) * 1024 * 1024
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("the downloaded file is not a regular file")
            if info.st_nlink != 1:
                raise ValueError("the downloaded file has several hard links")
            if self._ids is not None and info.st_uid != self._ids[0]:
                raise ValueError("the downloaded file does not belong to the browser user")
            if info.st_size > limit:
                raise ValueError(f"larger than max_release_size_mb ({self.cfg.max_release_size_mb} MB)")
            ready.mkdir(parents=True, exist_ok=True)
            ext = next((x for x in sorted(ARCHIVE_EXTS, key=len, reverse=True) if name.lower().endswith(x)), "")
            stem = name[: len(name) - len(ext)]
            temp = ready / f".{guid}.part"  # a dot name is ignored by the inbox until the rename
            temp.unlink(missing_ok=True)  # left by a restart during the copy
            out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(out, "wb") as dst, os.fdopen(fd, "rb", closefd=False) as src:
                    copied = 0
                    while chunk := src.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > limit:
                            raise ValueError("the downloaded file grew beyond max_release_size_mb")
                        dst.write(chunk)
                final, n = ready / name, 1
                while True:  # os.link fails when the name is taken: never overwrites the file of a download that ended at the same time
                    try:
                        os.link(temp, final)
                        break
                    except FileExistsError:
                        n += 1
                        final = ready / f"{stem} ({n}){ext}"
                os.unlink(temp)
            except BaseException:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
                raise
        finally:
            os.close(fd)
        try:
            os.unlink(source)
        except OSError:
            pass
        return final

    async def _finish_download(self, guid: str) -> None:
        piece = self._pieces.get(guid)  # read before it is released
        of_item = tuple(piece["item"]) if piece and piece.get("item") else None
        item = self.downloads.get(guid)
        name = self._dl_names.pop(guid, "")
        if item is None:
            return
        await self._release(guid)
        try:
            dest = await asyncio.to_thread(self._hand_over, guid, name)
        except (OSError, ValueError) as exc:
            item["state"], item["note"] = "failed", str(exc) or type(exc).__name__
            log.warning("browser: download %s could not be handed over: %s", name, exc)
        else:
            item["state"], item["note"] = "done", ""
            log.info("browser: download %s finished (%d bytes), in %s, to be checked and added to the library", name, item["received"], dest.parent)
            if of_item:
                self._item_done(of_item)  # the item it was started for, not what is open now
        item["ended"] = time.time()
        self._broadcast(self._status())

    def _item_done(self, item: tuple[str, str] | None = None) -> None:
        """A file of the feed item (default: the opened one) arrived: the item is done."""
        item = item or self._item
        if not item:
            return
        name, item_id = item
        source = next((s for s in self.controller.sources if getattr(s, "name", "") == name and hasattr(s, "mark_handled")), None)
        if source:
            source.mark_handled(item_id)

    # ---- actions of the viewer
    def _metrics(self) -> dict[str, Any]:
        width, height, ratio = self._size
        return {"width": width, "height": height, "deviceScaleFactor": ratio, "mobile": False}

    def _screencast(self) -> dict[str, Any]:
        width, height, ratio = self._size
        return {"format": "jpeg", "quality": JPEG_QUALITY, "maxWidth": int(width * ratio), "maxHeight": int(height * ratio), "everyNthFrame": 1}

    async def resize(self, width: int, height: int, ratio: float = 1.0) -> None:
        """Make the page as large as the viewer's window, at the viewer's pixel density (nothing is cut off or scaled)."""
        width, height = max(320, min(MAX_PAGE[0], width)), max(240, min(MAX_PAGE[1], height))
        size = (width, height, max(1.0, min(2.0, ratio, (MAX_DEVICE_PIXELS / (width * height)) ** 0.5)))
        if size == self._size:
            return
        self._size = size
        self._seen_frames.clear()
        async with self._cast_lock:
            was_casting = self._casting
            if was_casting:
                self._casting = False  # stopped now; a failure below must not leave "casting" set without a screencast
                try:
                    await self._cmd("Page.stopScreencast")
                except (BrowserError, asyncio.TimeoutError) as exc:
                    log.debug("browser: screencast stop failed: %s", exc)
            async with self._metrics_lock:
                await self._page_cmd_retrying("Emulation.setDeviceMetricsOverride", self._metrics())
            if was_casting or self._viewers:
                await self._start_cast_locked()

    async def _page_cmd_retrying(self, method: str, params: dict[str, Any]) -> bool:
        """A page command that Chromium refuses for a moment while a page is being committed (a click on a feed item
        opens the viewer and loads the item's page at the same time): asked again a few times. Returns whether it worked."""
        problem: Exception | None = None
        for attempt in range(CAST_TRIES):
            if attempt:
                await asyncio.sleep(CAST_RETRY_SECONDS)
            try:
                await self._cmd(method, params)
                return True
            except asyncio.TimeoutError:
                # no answer at all is not the short refusal of a page being committed: asking a browser that hangs
                # again and again would hold the viewer (and the screencast lock) for minutes
                log.warning("browser: %s got no answer in time", method)
                return False
            except BrowserError as exc:
                if not self._cdp:  # the browser is gone: there is nobody to ask again
                    return False
                problem = exc
                log.debug("browser: %s refused (%s), try %d of %d", method, exc, attempt + 1, CAST_TRIES)
        log.warning("browser: %s failed %d times: %s", method, CAST_TRIES, problem or "no answer")
        return False

    async def _start_cast_locked(self) -> None:
        """Start the screencast (the caller holds the lock). Without it no picture ever reaches the viewer, so a refusal
        is never final: it is asked again here, and once more when the page is committed (see _end_loading)."""
        if self._casting:
            return
        self._seen_frames.clear()  # a new screencast (also of another tab): its first frame is always shown
        if await self._page_cmd_retrying("Page.startScreencast", self._screencast()):
            self._casting = True
            self._frame_seq += 1
            self._spawn(self._sharp(self._frame_seq))  # a page that does not change would show nothing otherwise

    async def _cast(self, on: bool) -> None:
        """Frames are rendered and encoded only while somebody looks: a hidden page leaves the CPU to the downloads."""
        async with self._cast_lock:
            if not self._alive() or on == self._casting:
                return
            if on:
                await self._start_cast_locked()
                return
            try:
                await self._cmd("Page.stopScreencast")
            except (BrowserError, asyncio.TimeoutError) as exc:
                log.debug("browser: screencast stop failed: %s", exc)
            self._casting = False
            if self._sharp_timer:
                self._sharp_timer.cancel()

    async def navigate(self, url: str, gesture: bool = True) -> None:
        url = url.strip()
        if "://" not in url:
            url = "https://" + url
        try:
            check_navigation_url(url)  # http(s) only, no private / local / internal host
        except BlockedURL as exc:
            raise BrowserError(f"{plain_url(url)[:300]} is not opened: {exc}") from None
        log.info("browser: opening %s", plain_url(url))
        self._user_action(gesture)
        try:
            await self._cmd("Page.stopLoading")  # whatever the previous page was still loading must not win
            await self._cmd("Network.clearBrowserCache")
        except (BrowserError, asyncio.TimeoutError):
            pass
        try:
            result = await self._cmd("Page.navigate", {"url": url})
        except asyncio.TimeoutError:
            raise BrowserError(f"{plain_url(url)} did not answer in time") from None
        error = str(result.get("errorText") or "")
        if error:
            raise BrowserError(f"could not open {plain_url(url)}: {self._explain(url, error)}")

    def _explain(self, url: str, error: str) -> str:
        """Chromium's error text for a page that was not loaded, with the reason when the add-on itself refused it."""
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        blocked = self._proxy.blocked_hosts.get(host) if self._proxy and host else None
        if blocked:
            return f"blocked by the add-on's network filter ({blocked})"
        if error == "net::ERR_BLOCKED_BY_CLIENT" and self._refused:
            return f"blocked (to {plain_url(self._refused[0])}): {self._refused[1]}"
        if error == "net::ERR_ABORTED":
            return "it is not a page (a file download, or the load was stopped); files are only taken after a click inside this browser"
        return error

    async def resolve_item_url(self, url: str) -> str:
        """The real page of a feed link: a tracker / advertising redirector is followed by the add-on itself (a safe fetch,
        no Chromium) and replaced by the page it leads to. The result is remembered as the intended page: when the browser
        still ends on an advertising page it is sent there again. A link that cannot be resolved is opened as it is."""
        try:
            check_navigation_url(url if "://" in url else "https://" + url)
        except BlockedURL:
            self._intended = ""
            return url  # navigate() says why it is not opened
        try:
            res: Resolution = await resolve_link(url if "://" in url else "https://" + url, self._fetch)
        except Exception as exc:  # noqa: BLE001 - the link itself is the fallback
            log.warning("browser: could not look into %s: %s", url, exc)
            self._intended = unwrap_fully(url)
            return self._intended
        if res.changed:
            log.info("browser: feed link %s leads to %s (%d step(s))%s", url, res.url, len(res.chain), f"; {res.reason}" if res.reason else "")
        elif res.reason:
            log.info("browser: feed link %s: %s", url, res.reason)
        if res.ad:  # nothing but advertising / tracking / consent pages could be found: say so instead of opening one
            self._intended = ""
            raise BrowserError(f"The link leads to an advertising or tracking page ({urlsplit(res.url).hostname or res.url}) and the "
                               f"real page could not be found{': ' + res.reason if res.reason else ''}. Open it in your own browser.")
        self._intended = res.url
        return res.url

    async def open_item(self, source: str, item_id: str, url: str, nonce: str = "", again: str = "") -> bool:
        """The viewer page was opened for a feed item; go to its page. Only a reconnect of the same viewer page (same
        ``nonce``, made at the click) keeps the page as it is, so a new click always shows the item's own page.
        ``again``: the id of a kept download whose page is opened instead. Returns whether a new page is being loaded."""
        wanted = (source, item_id, url or again, nonce)
        if self._requested == wanted:
            return False
        if nonce.isdigit() and self._nonce and int(nonce) < self._nonce:
            log.info("browser: ignored a request that is older than the last click (%s)", url)
            return False  # an old viewer page reconnecting after a newer item was opened
        page = self._again(again) if again else ""
        if nonce.isdigit():
            self._nonce = int(nonce)
        self._requested = wanted
        if page:
            url = page
        else:
            self._item = (source, item_id) if source and item_id else None
            self._item_url = url if self._item else ""
        if not url:
            return False
        await self.switch_tab(0)  # a feed item opens in the first tab
        self._begin_loading()
        try:
            # the feed's link is followed like the first time; a page a download was on is opened as it is
            target = page if page and page != self._item_url else await self.resolve_item_url(url)
            await self.navigate(target, gesture=False)  # the page of a feed item is not a click on a download
        except BaseException:
            self._intended = ""
            self._end_loading()
            self._requested = None  # nothing was opened: the same viewer page coming back (reload, Back) asks and is told again
            raise
        return True

    async def handle(self, message: dict[str, Any]) -> None:
        kind = message.get("t")
        if (kind == "mouse" and message.get("k") == "down") or (kind == "key" and message.get("k") == "down"):
            self._user_action()
            self._open_until = time.monotonic() + POPUP_GESTURE_SECONDS
        elif kind == "reload":
            self._user_action(gesture=False)
        if kind == "tab":
            await self.switch_tab(int(message.get("i", 0)))
        elif kind == "closetab":
            await self.close_tab()
        elif kind == "cancel":
            await self.cancel_download(str(message.get("id", "")))
        elif kind == "resume":
            self.resume_download(str(message.get("id", "")))
        elif kind == "unpack":
            self.unpack_download(str(message.get("id", "")))
        elif kind == "again":
            page = self._again(str(message.get("id", "")))
            await self.navigate(await self.resolve_item_url(page) if page == self._item_url else page, gesture=False)
        elif kind == "delete":
            await self.delete_download(str(message.get("id", "")))
        elif kind == "mouse":
            action = {"move": "mouseMoved", "down": "mousePressed", "up": "mouseReleased"}.get(message.get("k"))
            if not action:
                return
            if action == "mouseMoved":
                self._cursor_xy = (float(message.get("x", 0)), float(message.get("y", 0)))
                now = time.monotonic()
                if now - self._cursor_t > 0.08:
                    self._cursor_t = now
                    self._spawn(self._cursor_at(*self._cursor_xy))
                else:
                    self._cursor_later(0.1)  # the last move of a series would otherwise never be asked about
            held = int(message.get("m", 0))
            if action == "mouseMoved":  # moving with a button held is a drag (scrollbar, text selection)
                button = "left" if held & 1 else "right" if held & 2 else "middle" if held & 4 else "none"
            else:
                button = _BUTTONS.get(int(message.get("b", 0)), "left")
            await self._fire("Input.dispatchMouseEvent", {
                "type": action, "x": float(message.get("x", 0)), "y": float(message.get("y", 0)), "button": button,
                "buttons": int(message.get("m", 0)), "clickCount": int(message.get("c", 1)) if action != "mouseMoved" else 0,
                "modifiers": int(message.get("mod", 0)),
            })
        elif kind == "wheel":
            self._cursor_xy = (float(message.get("x", 0)), float(message.get("y", 0)))
            self._cursor_later(0.2)  # what is under the mouse changes when the page scrolls
            await self._fire("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": float(message.get("x", 0)), "y": float(message.get("y", 0)),
                "deltaX": float(message.get("dx", 0)), "deltaY": float(message.get("dy", 0)),
            })
        elif kind == "key":
            params: dict[str, Any] = {
                "modifiers": int(message.get("mod", 0)), "key": str(message.get("key", "")), "code": str(message.get("code", "")),
                "windowsVirtualKeyCode": int(message.get("vk", 0)), "nativeVirtualKeyCode": int(message.get("vk", 0)),
            }
            if message.get("k") == "up":
                params["type"] = "keyUp"
            else:
                text = str(message.get("text", ""))
                params["type"] = "keyDown" if text else "rawKeyDown"
                if text:
                    params["text"] = params["unmodifiedText"] = text
                if message.get("cmd") == "selectAll":
                    params["commands"] = ["selectAll"]
            await self._fire("Input.dispatchKeyEvent", params)
        elif kind == "text":
            await self._fire("Input.insertText", {"text": str(message.get("text", ""))[:20000]})
        elif kind == "resize":
            await self.resize(int(message.get("w", WIDTH)), int(message.get("h", HEIGHT)), float(message.get("dpr", 1)))
        elif kind == "nav":
            self._item, self._item_url = None, ""  # downloads of a typed address are not the feed item's
            await self.navigate(str(message.get("url", "")))
        elif kind in ("back", "forward"):  # the history of the embedded browser; the host's Back button never touches it
            history = await self._cmd("Page.getNavigationHistory")
            index = int(history.get("currentIndex", 0)) + (-1 if kind == "back" else 1)
            entries = history.get("entries", [])
            if 0 <= index < len(entries):
                await self._cmd("Page.navigateToHistoryEntry", {"entryId": entries[index]["id"]})
        elif kind == "stop":
            await self._cmd("Page.stopLoading")
            self._end_loading()
        elif kind == "reload":
            await self._cmd("Page.reload")

    def recent_downloads(self) -> list[dict[str, Any]]:
        """Running and kept downloads and those that ended in the last ten minutes (for the Media page)."""
        now = time.time()
        rows = []
        for d in self.rows():
            if "ended" in d and now - d["ended"] >= 600:
                continue
            row = dict(d)
            if d["state"] == "running":
                live = self._live.get(d["id"])
                row["stalled"] = now - (live["moved"] if live else d["t"]) > 15
                if d["speed"] > 0 and d["total"] > d["received"] and not row["stalled"]:
                    row["eta"] = int((d["total"] - d["received"]) / d["speed"])
            rows.append(row)
        return rows

    # ---- the viewer WebSocket
    async def serve(self, request: web.Request) -> web.StreamResponse:
        # no permessage-deflate: the pictures are compressed already, deflating them only costs time
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1_000_000, compress=False)
        await ws.prepare(request)
        viewer = _Viewer()
        try:
            await self.ensure_started()
        except Exception as exc:  # noqa: BLE001 - whatever stops the start is shown in the viewer, never an empty page
            if isinstance(exc, (BrowserError, OSError, asyncio.TimeoutError, aiohttp.ClientError)):
                log.warning("browser: %s", exc)
            else:
                log.exception("browser: could not start")
            try:
                await ws.send_str(json.dumps({"t": "error", "message": str(exc) or type(exc).__name__,
                                              "permanent": isinstance(exc, BrowserUnavailable)}))
                await ws.close()
            except (ConnectionError, RuntimeError):
                pass  # the viewer left while the browser was starting
            return ws
        self._viewers.add(viewer)
        self._idle_since = time.time()
        viewer.push_text(json.dumps(self._status()))
        # the pump runs from here on: what is said below (the state, a refused item, "no picture") reaches the viewer
        # at once, also while Chromium is slow to answer the page load or the start of the screencast
        pump = asyncio.ensure_future(_pump(ws, viewer))
        try:
            q = request.query
            try:
                await self.open_item(q.get("src", ""), q.get("item", ""), q.get("url", ""), q.get("n", ""), q.get("again", ""))
            except (BrowserError, asyncio.TimeoutError) as exc:  # the item's page was refused or did not load: say so in its place
                log.warning("browser: %s", exc)
                viewer.push_text(json.dumps({"t": "notice", "big": True, "message": str(exc) or "the browser did not answer in time"}))
            if self._loading:
                viewer.push_text(json.dumps({"t": "loading"}))
            else:
                viewer.push_text(json.dumps({"t": "loaded"}))
                if self._latest:
                    viewer.push_frame(self._latest)
            self._expect_picture()
            await self._cast(True)
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    message = json.loads(msg.data)
                    if message.get("t") == "ack":
                        viewer.ack()
                        continue
                    await self.handle(message)
                except (BrowserError, ValueError, TypeError, asyncio.TimeoutError) as exc:
                    viewer.push_text(json.dumps({"t": "notice", "message": str(exc) or "the browser did not answer in time"}))
        finally:
            pump.cancel()
            self._viewers.discard(viewer)
            self._idle_since = time.time()
            if not self._viewers:
                self._spawn(self._cast(False))
        return ws


async def _pump(ws: web.WebSocketResponse, viewer: _Viewer) -> None:
    try:
        while True:
            try:
                await asyncio.wait_for(viewer.event.wait(), ACK_TIMEOUT if viewer.held() else None)
            except asyncio.TimeoutError:
                viewer.inflight = 0
            viewer.event.clear()
            texts, viewer.texts = viewer.texts, []
            for text in texts:
                await ws.send_str(text)
            if viewer.frame is not None and not viewer.held():
                frame, viewer.frame = viewer.frame, None
                viewer.inflight += 1
                await ws.send_bytes(frame)
    except (ConnectionError, RuntimeError, asyncio.CancelledError):
        return


_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Browser</title>
<style>
:root{color-scheme:light dark}
html,body{height:100%;overscroll-behavior:none} /* a swipe inside the page must not be taken as the browser's Back */
body{position:fixed;inset:0;margin:0;font:14px system-ui,sans-serif;background:#1b1b1b;color:#eee;overflow:hidden}
#bar{position:absolute;left:0;right:0;top:0;height:42px;box-sizing:border-box;display:flex;flex-wrap:nowrap;gap:6px;align-items:center;padding:0 8px;background:#202124;border-bottom:2px solid #2980b9;overflow:hidden;white-space:nowrap}
#bar a,#bar button{color:#8cf;background:none;border:1px solid #3a3a3a;border-radius:4px;padding:4px 9px;font:inherit;cursor:pointer;text-decoration:none}
#bar button:disabled{opacity:.4}
#tabs{display:flex;gap:2px;flex:0 1 auto;min-width:0}#tabs[hidden]{display:none}
#bar #tab0,#bar #tab1,#bar #tab2{max-width:10vw;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#bar #tabs button.on{background:#2980b9;color:#fff;border-color:#2980b9}
#dl button{margin-left:8px;color:#8cf;background:none;border:1px solid #555;border-radius:4px;cursor:pointer}
#url{flex:1 1 auto;min-width:60px;background:#111;color:#eee;border:1px solid #3a3a3a;border-radius:4px;padding:5px 8px;font:inherit}
#stage{position:absolute;left:0;right:0;top:42px;bottom:0;overflow:hidden;background:#fff;overscroll-behavior:none}
#screen{position:absolute;left:0;top:0;display:block;background:#fff;outline:none;cursor:default;touch-action:none;overscroll-behavior:none}
#kbd{position:fixed;left:-1000px;top:0;width:10px;height:10px;opacity:0}
#loading{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;background:#fff;color:#222;z-index:3}
#loading[hidden]{display:none}
/* what cannot be shown is said in the middle of the page, in place of the picture: never an empty area */
#fail{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:16px;box-sizing:border-box;overflow:auto;background:#fff;color:#222;z-index:5}
#fail[hidden]{display:none}
#failbox{max-width:680px;border:1px solid #c0392b;border-left-width:6px;border-radius:6px;padding:16px 20px;background:#fff8f6}
#failbox h2{margin:0 0 8px;font-size:18px;color:#a52a1a}
#failtext{margin:0 0 14px;line-height:1.45;white-space:pre-wrap;overflow-wrap:anywhere}
#failbox a,#failbox button{display:inline-block;margin:0 10px 6px 0;color:#0b57d0;background:#fff;border:1px solid #9ab;border-radius:4px;padding:6px 12px;font:inherit;cursor:pointer;text-decoration:none}
#failbox [hidden]{display:none}
.spin{width:38px;height:38px;border:4px solid #ddd;border-top-color:#111;border-radius:50%;animation:spin 0.9s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
#over{position:absolute;left:0;right:0;bottom:0;z-index:4}
#msg{padding:8px 12px;background:rgba(32,33,36,.94);color:#ffb4a8;cursor:pointer}
#msg[hidden],#dl:empty{display:none}
#dl{max-height:20vh;overflow:auto;padding:4px 10px;font-size:13px;background:rgba(32,33,36,.92)}
#dl::-webkit-scrollbar{width:8px}#dl::-webkit-scrollbar-button{display:none}#dl::-webkit-scrollbar-thumb{background:#666;border-radius:4px}
#dl div{display:flex;flex-wrap:wrap;align-items:center;padding:2px 0;overflow-wrap:anywhere}#dl button.stop{margin-left:auto}.warn{color:#ffcc80}.ok{color:#a5d6a7}
</style>@@GUARD@@</head><body>
<div id="bar">
<a href="./" id="back">&#9664; Media</a>
<button id="reload" title="Reload">&#8635;</button><button id="stop" title="Stop loading">&#10005;</button>
<span id="tabs" hidden><button id="tab0"></button><button id="tab1"></button><button id="tab2"></button><button id="tabx" title="Close this tab">&#215;</button></span>
<input id="url" placeholder="https://" autocomplete="off" spellcheck="false">
<button id="go">Go</button>
</div>
<div id="stage"><canvas id="screen" width="1280" height="800" tabindex="0"></canvas><div id="loading"><div class="spin"></div><div>Loading&hellip;</div></div>
<div id="fail" hidden><div id="failbox" role="alert"><h2 id="failtitle"></h2><p id="failtext"></p>
<a id="failopen" target="_blank" rel="noopener noreferrer nofollow" hidden>Open the page in your own browser</a><button id="failretry" hidden>Try again</button><a id="failback" href="./">Back to Media</a><button id="failclose" hidden>Close this message</button></div></div></div>
<textarea id="kbd" autocomplete="off" autocapitalize="off"></textarea>
<div id="over"><div id="msg" hidden></div><div id="dl"></div></div>
<script>
(function(){
var W = 1280, H = 800, DPR = 1;
var stage = document.getElementById('stage');
var q = new URLSearchParams(location.search);
var canvas = document.getElementById('screen'), ctx = canvas.getContext('2d');
var kbd = document.getElementById('kbd'), url = document.getElementById('url');
var loadingBox = document.getElementById('loading'), waitFrame = false;
function hideLoading(){ loadingBox.hidden = true; waitFrame = false; }
var msg = document.getElementById('msg'), dl = document.getElementById('dl');
var ws = null, closed = false, retryMs = 2000;
var msgTimer = null;
/* a small note below the picture; it stays until it is clicked, a new page is asked for, or (unless keep) 20 s passed */
function show(text, keep){
  clearTimeout(msgTimer); msg.textContent = text; msg.hidden = !text;
  if (text && !keep) msgTimer = setTimeout(function(){ show(''); }, 20000);
}
msg.addEventListener('click', function(){ show(''); });
/* the address the viewer was opened for (a feed item), only http(s): offered as a way out when the browser cannot show it */
var ownUrl = (function(){
  try { var p = new URL(q.get('url') || ''); return (p.protocol === 'http:' || p.protocol === 'https:') ? p.href : ''; } catch (e) { return ''; }
})();
var failBox = document.getElementById('fail'), failOpen = document.getElementById('failopen');
var failRetry = document.getElementById('failretry'), failClose = document.getElementById('failclose');
/* the message in place of the picture. retry: a button that loads the viewer again; canClose: the picture behind may be looked at */
function fail(title, text, retry, canClose){
  hideLoading();
  document.getElementById('failtitle').textContent = title;
  document.getElementById('failtext').textContent = text;
  failOpen.hidden = !ownUrl; if (ownUrl) failOpen.href = ownUrl;
  failRetry.hidden = !retry; failClose.hidden = !canClose;
  failBox.hidden = false;
}
function unfail(){ failBox.hidden = true; }
failRetry.addEventListener('click', function(){ location.reload(); });
failClose.addEventListener('click', unfail);
function send(o){ if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }
function measure(){ /* the page fills the free area of the window at the screen's pixel density: sharp, nothing cut off */
  var sw = Math.max(320, Math.floor(stage.clientWidth)), sh = Math.max(240, Math.floor(stage.clientHeight));
  var d = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
  if (Math.abs(sw - W) < 2 && Math.abs(sh - H) < 2 && d === DPR && canvas.width === Math.floor(W * d)) return false;
  W = sw; H = sh; DPR = d; canvas.width = Math.floor(sw * d); canvas.height = Math.floor(sh * d);
  /* one canvas pixel on one screen pixel, also at 125 % or 150 % */
  canvas.style.width = canvas.width / d + 'px'; canvas.style.height = canvas.height / d + 'px';
  return true;
}
/* "Media" steps back in the history when the Media page is where we came from: a plain link would add one more entry
   (Media, Viewer, Media) and Home Assistant's Back button would then return to this viewer instead of the HA page before */
function goBack(e){
  var cameFromReview = false;
  try { cameFromReview = history.length > 1 && !!document.referrer && new URL(document.referrer).origin === location.origin; } catch (err) {}
  if (cameFromReview){ e.preventDefault(); history.back(); }
  else { e.preventDefault(); location.replace('./'); }
}
document.getElementById('back').addEventListener('click', goBack);
document.getElementById('failback').addEventListener('click', goBack);
function announce(){ send({t: 'resize', w: W, h: H, dpr: DPR}); }
var resizeTimer = null;
function onResize(){ if (measure()){ if (lastBlob) draw(lastBlob); /* a new size empties the canvas */ clearTimeout(resizeTimer); resizeTimer = setTimeout(announce, 150); } }
if (window.ResizeObserver) new ResizeObserver(onResize).observe(stage); else window.addEventListener('resize', onResize);
var silentCloses = 0; /* connections in a row that closed without a single message of the add-on */
function connect(){
  var u = new URL('viewer/ws' + location.search, location.href);
  u.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  var heard = false;
  ws = new WebSocket(u.href);
  ws.binaryType = 'blob';
  ws.onopen = function(){ retryMs = 2000; measure(); announce(); };
  ws.onmessage = function(e){
    if (!heard){ heard = true; if (silentCloses >= 3) unfail(); silentCloses = 0; }
    if (typeof e.data !== 'string'){
      send({t: 'ack'}); /* the add-on holds pictures back while this link cannot keep up */
      lastBlob = e.data;
      draw(e.data);
      return;
    }
    var m = JSON.parse(e.data);
    if (m.t === 'cursor'){ canvas.style.cursor = m.c; }
    else if (m.t === 'loading'){ loadingBox.hidden = false; waitFrame = false; unfail(); show(''); }
    else if (m.t === 'loaded'){ waitFrame = true; setTimeout(hideLoading, 2500); }
    else if (m.t === 'state'){
      if (document.activeElement !== url) url.value = m.url || '';
      document.title = m.title || 'Browser';
      renderTabs(m.tabs || [], m.tab || 0);
      renderDownloads(m.downloads || []); /* a note that is shown stays: the state changes all the time */
    } else if (m.t === 'error'){
      closed = true;
      fail('The embedded browser could not start', m.message + (m.permanent ? '' : '\n\nThis may pass: try again in a moment.'), !m.permanent, false);
    } else if (m.t === 'notice'){
      if (m.open){ try { var o = new URL(m.open); if (o.protocol === 'http:' || o.protocol === 'https:') ownUrl = o.href; } catch (e) {} }
      if (m.big) fail('The browser could not show this page', m.message, false, true); else show(m.message);
    } else if (m.t === 'closed'){
      closed = true;
      fail('The browser was closed', 'It stops after a while without a viewer, at its session limit and with the add-on. "Try again" starts it and opens the page again.', true, false);
    }
  };
  /* a close can follow a 401 of Home Assistant's ingress layer (the handshake is refused, the page only sees code 1006):
     ask once with a plain request; after a 401 the banner is shown and no new connection is tried */
  ws.onclose = function(){
    if (closed || window.cmhSession.dead) return;
    if (!heard && ++silentCloses === 3){
      fail('No connection to the add-on', 'This page loaded, but its live connection (a WebSocket) to the add-on closes before anything arrives, so there is no picture. The add-on may be restarting; a proxy in front of Home Assistant must pass WebSockets. The connection is tried again by itself.', true, false);
    }
    window.cmhSession.probe('api/browser/downloads').then(function(ok){
      if (!ok || closed) return;
      setTimeout(connect, retryMs); retryMs = Math.min(15000, retryMs * 2);
    });
  };
}
var decoding = false, queued = null, badFrames = 0, lastBlob = null;
function blit(im){ /* a picture of the canvas's size is copied pixel for pixel; only another size is scaled */
  if (Math.abs(im.width - canvas.width) <= 3 && Math.abs(im.height - canvas.height) <= 3) ctx.drawImage(im, 0, 0);
  else { ctx.imageSmoothingQuality = 'high'; ctx.drawImage(im, 0, 0, canvas.width, canvas.height); }
}
function paintImage(blob){ /* the way for browsers without createImageBitmap (or when it refuses the picture) */
  return new Promise(function(resolve, reject){
    var im = new Image(), src = URL.createObjectURL(blob);
    im.onload = function(){ blit(im); URL.revokeObjectURL(src); resolve(); };
    im.onerror = function(){ URL.revokeObjectURL(src); reject(new Error('the picture could not be decoded')); };
    im.src = src;
  });
}
function paint(blob){
  if (!window.createImageBitmap) return paintImage(blob);
  return createImageBitmap(blob).then(function(b){ blit(b); if (b.close) b.close(); }, function(){ return paintImage(blob); });
}
function draw(blob){ /* one frame at a time: a frame that arrives while one is decoded replaces the one waiting */
  if (decoding){ queued = blob; return; }
  decoding = true;
  paint(blob).then(function(){ badFrames = 0; if (waitFrame) hideLoading(); }, function(){
    if (++badFrames === 5) fail('The picture cannot be shown', 'The browser of the add-on is running and sends pictures, but this browser could not decode any of them.', true, false);
  }).then(function(){
    decoding = false;
    if (queued){ var next = queued; queued = null; draw(next); }
  });
}
function renderTabs(list, shown){
  document.getElementById('tabs').hidden = list.length < 2;
  if (list.length < 2) return;
  document.getElementById('tabx').hidden = shown === 0;
  [0, 1, 2].forEach(function(i){
    var b = document.getElementById('tab' + i);
    b.hidden = i >= list.length;
    if (b.hidden) return;
    b.textContent = (i + 1) + ': ' + (list[i].title || list[i].url || 'New tab');
    b.title = list[i].url || '';
    b.className = i === shown ? 'on' : '';
  });
}
[0, 1, 2].forEach(function(i){ document.getElementById('tab' + i).onclick = function(){ send({t: 'tab', i: i}); }; });
document.getElementById('tabx').onclick = function(){ send({t: 'closetab'}); };
function renderDownloads(list){
  dl.textContent = '';
  list.forEach(function(d){
    var row = document.createElement('div');
    var pct = d.total ? ' ' + Math.round(100 * d.received / d.total) + '%' : '';
    row.textContent = (d.tab ? 'Tab ' + d.tab + ': ' : '') + d.name + ' - ' + (d.state === 'running' ? 'downloading' + pct : d.state === 'done' ? 'saved' : d.state + (d.state === 'paused' ? pct : '')) + (d.note ? ' (' + d.note + ')' : '');
    row.className = d.note || d.state === 'blocked' ? 'warn' : (d.state === 'done' ? 'ok' : '');
    function act(label, kind, ask){
      var b = document.createElement('button');
      b.textContent = label;
      if (kind === 'cancel') b.className = 'stop';
      b.onclick = function(){ if (!ask || confirm(ask)) send({t: kind, id: d.id}); };
      row.appendChild(b);
    }
    if (d.state === 'running') act('Stop', 'cancel');
    if (d.state === 'paused'){
      if (d.again) act('Open the ' + d.again, 'again'); act('Unpack what is there', 'unpack');
      act('Delete', 'delete', 'Delete the saved part of ' + d.name + '?');
    }
    dl.appendChild(row);
  });
}
function pos(e){
  var r = canvas.getBoundingClientRect();
  return {x: Math.max(0, Math.min(W - 1, (e.clientX - r.left) * W / r.width)), y: Math.max(0, Math.min(H - 1, (e.clientY - r.top) * H / r.height))};
}
function mods(e){ return (e.altKey ? 1 : 0) | (e.ctrlKey ? 2 : 0) | (e.metaKey ? 4 : 0) | (e.shiftKey ? 8 : 0); }
var last = 0, pendingMove = null, moveTimer = null;
var dragging = false;
canvas.addEventListener('mouseup', function(e){
  if (e.button === 3 || e.button === 4){ e.preventDefault(); send({t: e.button === 3 ? 'back' : 'forward'}); }
});
canvas.addEventListener('auxclick', function(e){ e.preventDefault(); });
function dropMove(){ clearTimeout(moveTimer); moveTimer = null; pendingMove = null; }
function flushMove(){ var m = pendingMove; dropMove(); if (m){ last = Date.now(); send(m); } }
/* at most one move per gap, and always the last one: the pointer must end where the mouse stopped */
function moveMsg(e, gap){
  var p = pos(e); pendingMove = {t: 'mouse', k: 'move', x: p.x, y: p.y, m: e.buttons, mod: mods(e)};
  var wait = gap - (Date.now() - last);
  if (wait <= 0) flushMove(); else if (!moveTimer) moveTimer = setTimeout(flushMove, wait);
}
canvas.addEventListener('mousemove', function(e){ if (!dragging) moveMsg(e, 50); });
canvas.addEventListener('mousedown', function(e){
  e.preventDefault();
  if (e.button > 2) return; /* the side buttons act on mouse up */
  kbd.focus(); dragging = true; dropMove(); var p = pos(e);
  send({t: 'mouse', k: 'down', x: p.x, y: p.y, b: e.button, m: e.buttons, c: e.detail || 1, mod: mods(e)});
});
/* while a button is held the whole window follows the mouse, so a scrollbar or a selection can be dragged past the edge */
window.addEventListener('mousemove', function(e){
  if (dragging) moveMsg(e, 16);
});
window.addEventListener('mouseup', function(e){
  if (!dragging) return; dragging = false; dropMove(); var p = pos(e);
  send({t: 'mouse', k: 'up', x: p.x, y: p.y, b: e.button, m: e.buttons, c: e.detail || 1, mod: mods(e)});
});
canvas.addEventListener('contextmenu', function(e){ e.preventDefault(); });
/* scrolling: the first step goes at once, what follows within 30 ms is summed and sent as one */
var scrollSum = null, scrollTimer = null;
function flushScroll(){
  scrollTimer = null;
  if (scrollSum){ send(scrollSum); scrollSum = null; scrollTimer = setTimeout(flushScroll, 30); }
}
function scrollPage(p, dx, dy){
  if (!scrollSum) scrollSum = {t: 'wheel', x: p.x, y: p.y, dx: 0, dy: 0};
  scrollSum.x = p.x; scrollSum.y = p.y; scrollSum.dx += dx; scrollSum.dy += dy;
  if (!scrollTimer) flushScroll();
}
var tx = 0, ty = 0;
canvas.addEventListener('touchstart', function(e){ var t = e.touches[0]; tx = t.clientX; ty = t.clientY; }, {passive: true});
canvas.addEventListener('touchmove', function(e){ /* a finger drag scrolls the page */
  e.preventDefault(); var t = e.touches[0], p = pos(t);
  scrollPage(p, tx - t.clientX, ty - t.clientY); tx = t.clientX; ty = t.clientY;
}, {passive: false});
var reverse = /Mac/.test(navigator.platform); /* macOS scrolls the other way here */
canvas.addEventListener('wheel', function(e){
  e.preventDefault(); scrollPage(pos(e), reverse ? -e.deltaX : e.deltaX, reverse ? -e.deltaY : e.deltaY);
}, {passive: false});
function keyMsg(e, k){
  var text = '';
  if (k === 'down'){
    if (e.key === 'Enter') text = '\r';
    else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) text = e.key;
  }
  var m = {t: 'key', k: k, key: e.key, code: e.code, vk: e.keyCode, text: text, mod: mods(e)};
  if (k === 'down' && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') m.cmd = 'selectAll';
  return m;
}
kbd.addEventListener('keydown', function(e){
  /* Alt+Left / Alt+Right (Cmd+[ / Cmd+] on a Mac) move in the history of the embedded browser, not of Home Assistant */
  if ((e.altKey && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) || (e.metaKey && (e.key === '[' || e.key === ']'))){
    e.preventDefault(); send({t: (e.key === 'ArrowLeft' || e.key === '[') ? 'back' : 'forward'}); return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'v') return; /* the paste event carries the text */
  e.preventDefault(); send(keyMsg(e, 'down'));
});
kbd.addEventListener('keyup', function(e){
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'v') return;
  e.preventDefault(); send(keyMsg(e, 'up'));
});
kbd.addEventListener('paste', function(e){
  e.preventDefault(); var t = (e.clipboardData || window.clipboardData).getData('text'); if (t) send({t: 'text', text: t});
});
canvas.addEventListener('focus', function(){ kbd.focus(); });
document.getElementById('reload').onclick = function(){ send({t: 'reload'}); };
document.getElementById('stop').onclick = function(){ send({t: 'stop'}); hideLoading(); };
document.getElementById('go').onclick = function(){ if (url.value.trim()) send({t: 'nav', url: url.value}); };
url.addEventListener('keydown', function(e){ if (e.key === 'Enter') document.getElementById('go').click(); });
connect();
})();
</script></body></html>
"""


_PAGE = _PAGE.replace("@@GUARD@@", SESSION_GUARD_TAG)


def register_browser_pages(app: web.Application, controller: Any) -> EmbeddedBrowser | None:
    """Register the viewer routes. With ``browser_enabled`` off (the default) only an empty downloads list is
    served, the viewer, its WebSocket and everything that could start Chromium do not exist."""

    async def no_downloads(request: web.Request) -> web.Response:
        return web.json_response({"running": False, "downloads": []})

    if not getattr(controller.cfg, "browser_enabled", False):
        app.router.add_get("/api/browser/downloads", no_downloads)
        return None
    browser = EmbeddedBrowser(controller)
    app[BROWSER_KEY] = browser
    problem = unavailable_reason(controller.cfg)
    if problem:
        log.warning("browser: browser_enabled is on, but the browser cannot run: %s. The feed items open in your own "
                    "browser until then", problem)

    async def page(request: web.Request) -> web.Response:
        return web.Response(text=_PAGE, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def socket(request: web.Request) -> web.StreamResponse:
        return await browser.serve(request)

    async def downloads(request: web.Request) -> web.Response:
        return web.json_response({"running": browser._alive(), "downloads": browser.recent_downloads()})

    def action(run: Any) -> Any:
        async def handler(request: web.Request) -> web.Response:
            try:
                guid = str((await request.json())["id"])
            except (ValueError, KeyError, TypeError):
                return web.json_response({"error": "id is required"}, status=400)
            try:
                done = run(guid)
                if asyncio.iscoroutine(done):
                    done = await done
            except (BrowserError, asyncio.TimeoutError) as exc:
                return web.json_response({"error": str(exc) or type(exc).__name__}, status=502)
            return web.json_response({"ok": done})
        return handler

    async def lifetime(_: web.Application) -> Any:
        await browser.load_pieces()
        keeper = asyncio.ensure_future(browser.run_housekeeping())
        yield
        keeper.cancel()
        await browser.close()

    app.router.add_get("/viewer", page)
    app.router.add_get("/viewer/ws", socket)
    app.router.add_get("/api/browser/downloads", downloads)
    app.router.add_post("/api/browser/downloads/cancel", action(browser.cancel_download))
    app.router.add_post("/api/browser/downloads/resume", action(browser.resume_download))
    app.router.add_post("/api/browser/downloads/unpack", action(browser.unpack_download))
    app.router.add_post("/api/browser/downloads/delete", action(browser.delete_download))
    app.cleanup_ctx.append(lifetime)
    return browser
