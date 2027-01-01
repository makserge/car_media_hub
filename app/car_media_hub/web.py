"""Ingress web UI: status bar, recently added releases, library browser."""
from __future__ import annotations

import dataclasses
import html
import inspect
import json
import logging
import os
import re
import zlib
from datetime import datetime
from typing import Any, Awaitable, Callable

from aiohttp import web

from car_media_hub.browser import register_browser_pages
from car_media_hub.feed_web import register_feed_pages
from car_media_hub.diskspace import NoSpaceError
from car_media_hub.regions_web import register_region_pages
from car_media_hub.session_guard import SESSION_GUARD_TAG
from car_media_hub.trips_web import register_trip_pages
from car_media_hub.vehicle_web import register_vehicle_pages

log = logging.getLogger(__name__)

INGRESS_IP = "172.30.32.2"
STATUSES = ("processing", "pending", "approved", "declined", "empty", "failed")
DECIDED_STATUSES = ["approved", "declined", "empty", "failed"]
_CONTROLLER = web.AppKey("controller", object)

_REMOVAL_LABELS = (
    ("removed_cyrillic_name", "Cyrillic file names"),
    ("removed_cyrillic_tags", "Cyrillic tags"),
    ("removed_mp3_due_to_flac", "MP3 (FLAC present)"),
    ("removed_duplicate_tracks", "duplicate tracks"),
    ("tags_stripped", "tags stripped"),
    ("removed_hidden", "hidden entries"),
)


def human_size(num: float) -> str:
    """Format a byte count, e.g. ``1.5 MB``."""
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"  # pragma: no cover


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _release_dict(release: Any) -> dict[str, Any]:
    return dataclasses.asdict(release) if dataclasses.is_dataclass(release) else dict(vars(release))


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


@web.middleware
async def ip_middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    """Only the Supervisor ingress proxy may talk to us (unless disabled for dev/tests)."""
    if os.environ.get("CAR_MEDIA_HUB_ALLOW_ANY_IP") != "1" and request.remote != INGRESS_IP:
        log.warning("Rejected request from %s", request.remote)
        return web.json_response({"ok": False, "error": "Forbidden"}, status=403, headers={"Cache-Control": "no-store"})
    return await handler(request)


def _wants_json(request: web.Request) -> bool:
    path = request.path
    return "/api/" in path or path.endswith(".json") or path.endswith("/ping") or "application/json" in request.headers.get("Accept", "")


@web.middleware
async def json_errors_middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    """Errors of fetch endpoints are JSON ``{"ok": false, "error": ...}`` (the page script tells them from an HTML 401/403 page of
    Home Assistant); pages keep their plain text answers. Redirects and successes pass untouched."""
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        if exc.status < 400 or not _wants_json(request) or exc.content_type == "application/json":
            raise
        return web.json_response({"ok": False, "error": exc.reason or "error"}, status=exc.status, headers={"Cache-Control": "no-store"})
    except Exception:  # noqa: BLE001
        if not _wants_json(request):
            raise
        log.exception("unhandled error in %s", request.path)
        return web.json_response({"ok": False, "error": "internal error"}, status=500, headers={"Cache-Control": "no-store"})
    if response.status >= 400 and _wants_json(request) and not isinstance(response, web.FileResponse)             and getattr(response, "content_type", "") in ("text/plain", "text/html") and getattr(response, "body", None) is not None:
        text = response.text if hasattr(response, "text") else ""
        return web.json_response({"ok": False, "error": (text or response.reason or "error")[:200]}, status=response.status,
                                 headers={"Cache-Control": "no-store"})
    return response


async def ping(request: web.Request) -> web.Response:
    """Tiny liveness / session probe of the page script (GET and HEAD, same checks as every ingress route)."""
    return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- rendering


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _render_row(rel: Any) -> str:
    """One release as a list row: what was added, what was removed by the checks, why it waits or failed."""
    report = rel.report or {}
    e = html.escape
    kept = _as_list(report.get("kept_tracks"))
    waiting = rel.status == "pending"  # passed the checks, not yet in the library
    bits = [f"{len(kept)} tracks", e(human_size(report.get("total_bytes", 0)))]
    # a release that brought nothing new: say where its tracks are instead of "0 tracks, 0 B"
    already = ""
    folders = _as_list(report.get("already_in"))
    known = int(report.get("known_tracks") or 0)
    if rel.status == "empty" and known:
        where = (f'are in the library already: {e(", ".join(str(f) for f in folders))}' if folders
                 else "are known from an earlier import")
        already = f'<div class="sub">{known} tracks {where}</div>'
        bits = []
    if report.get("source"):
        bits.append("from " + e(str(report["source"])))
    removals = [f"{len(items)} {label}" for key, label in _REMOVAL_LABELS
                if (items := _as_list(report.get(key))) and not (already and key == "removed_duplicate_tracks")]
    if removals:
        bits.append("removed: " + e(", ".join(removals)))
    if report.get("creator"):
        bits.append("by " + e(str(report["creator"])))
    # what the review card showed before releases were added by themselves: where it came from and what is in it
    more = []
    url = str(report.get("url") or "")
    if url.startswith(("https://", "http://")):
        more.append(f'<div class="sub more"><a href="{e(url, quote=True)}" target="_blank" rel="noopener noreferrer nofollow">{e(url)}</a></div>')
    lic = str(report.get("license") or "")
    if lic.startswith(("https://", "http://")):
        more.append(f'<div class="sub more">License: <a href="{e(lic, quote=True)}" target="_blank" rel="noopener noreferrer nofollow">{e(lic)}</a></div>')
    elif lic:
        more.append(f'<div class="sub more">License: {e(lic)}</div>')
    unsyncable = _as_list(report.get("unsyncable"))
    if unsyncable:
        more.append(f'<div class="warn more">{len(unsyncable)} audio file(s) in a format the sync API does not serve</div>')
    files = [str(t[0]) if isinstance(t, (list, tuple)) and t else str(t) for t in kept]
    files += [str(o) for o in _as_list(report.get("other_files"))]
    renamed = [f"{old} \u2192 {new}" for old, new in
               (p for p in _as_list(report.get("renamed")) if isinstance(p, (list, tuple)) and len(p) == 2)]
    for title, names in (("Files", files), ("Renamed", renamed), ("Not syncable", [str(n) for n in unsyncable])):
        if names:
            items = "".join(f"<li>{e(n)}</li>" for n in names)
            more.append(f'<details class="sub more"><summary>{title} ({len(names)})</summary><ul>{items}</ul></details>')
    error = ""
    if rel.error:
        error = f'<div class="{"warn" if waiting else "error"}">{"" if waiting else "Error: "}{e(rel.error)}</div>'
    label = {"approved": "added", "pending": "waiting", "empty": "nothing new"}.get(rel.status, rel.status)
    discard = ""
    if waiting:  # on the line itself, so that a waiting release does not have to be open for it
        label_attr = e("Discard " + str(rel.name), quote=True)
        discard = (f'<button class="ghost small danger discard" title="Discard" aria-label="{label_attr}">'
                   '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>'
                   '</svg></button>')
    # one line (name, state, date; a problem right below it); the rest opens with a click
    return (
        f'<details class="rel" data-id="{e(rel.id, quote=True)}">'
        f'<summary><span class="name">{e(rel.name)}</span><span class="status {e(rel.status, quote=True)}">{e(label)}</span>'
        f'<span class="sub">{e(_fmt_time(rel.created_at)[5:])}</span>{already}{error}{discard}</summary>'
        f'<div class="sub more">{" · ".join([e(_fmt_time(rel.created_at)), *bits])}</div>{"".join(more)}</details>'
    )


# The page is one self-contained document. Dynamic data reaches the DOM only through
# textContent (client side) or html.escape (server side); markers are filled in a single pass.
_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Car Media and Trips</title>
<style>
:root{--bg:#f4f4f6;--fg:#1c1c1e;--card:#fff;--line:rgba(128,128,128,.3);--ok:#1e8449;--bad:#c0392b;--info:#1f6fa8;--warn:#8a5a08;--warnbg:#fdf2d9;--seen:#8e44ad;--mute:#5d5d66;--btn:#1f6fa8;--okbg:#1e8449;--badbg:#c0392b;--warnbd:#8a5a08}
@media(prefers-color-scheme:dark){:root{--bg:#1c1c1e;--fg:#eee;--card:#2c2c2e;--ok:#4cc27e;--bad:#ff8a7a;--info:#6cb8f0;--warn:#f0b34a;--warnbg:#4a3a14;--seen:#c79bea;--mute:#b4b4bc;--btn:#2a78b8}}
*{box-sizing:border-box}
body{font:15px/1.35 system-ui,sans-serif;margin:0;padding:10px 12px;background:var(--bg);color:var(--fg)}
h1{font-size:1.15rem;margin:0 0 8px}h2{font-size:.95rem;margin:0;display:inline}
.nav{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 8px}
.nav a{padding:7px 14px;border-radius:16px;text-decoration:none;color:var(--fg);background:var(--card);box-shadow:0 1px 2px rgba(0,0,0,.15);font-size:.9rem}
.nav a.on{background:var(--btn);color:#fff}
.panel{background:var(--card);border-radius:10px;padding:8px 12px;margin:8px 0;box-shadow:0 1px 2px rgba(0,0,0,.15)}
details.panel>summary{cursor:pointer;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 8px;list-style:none;min-height:28px}
details.panel>summary::-webkit-details-marker,.rel>summary::-webkit-details-marker{display:none}
details.panel>summary::before{content:'▸';color:var(--mute)}
details.panel[open]>summary::before{content:'▾'}
details.panel[open]>summary{margin-bottom:4px}
.sub{font-size:.8rem;color:var(--mute)}
.sub,.error,.warn,.banner{overflow-wrap:anywhere} /* a file name without spaces must not make the page wider than the screen */
.error{color:var(--bad);font-size:.85rem}
.warn{color:var(--warn);font-size:.85rem}
.status{font-size:.7rem;padding:1px 7px;border-radius:8px;background:#6b6b73;color:#fff;white-space:nowrap}
.status.approved{background:var(--okbg)}.status.declined,.status.failed{background:var(--badbg)}.status.pending{background:var(--warnbd)}
button{font:inherit;font-size:.85rem;border:0;border-radius:6px;padding:7px 14px;cursor:pointer;color:#fff;background:var(--btn);min-height:34px}
button.small{padding:4px 10px;min-height:30px;font-size:.8rem}
button.ghost{background:none;color:var(--info);border:1px solid var(--line)}
/* the foot of a long list: how many rows show, and small buttons for more, all or fewer */
.pager{display:flex;flex-wrap:wrap;align-items:center;justify-content:flex-end;gap:4px 6px;border-top:1px solid var(--line);padding:5px 0 2px}
.pager .sub{margin-right:auto}
/* a list that was opened further: its foot stays at the lower edge of the window, so 'Show fewer' is never a long way down */
.pager.open{position:sticky;bottom:0;background:var(--card)}
button.danger{background:var(--badbg)}button:disabled{opacity:.5;cursor:default}
button.ghost.danger{background:none;color:var(--bad)}
[hidden]{display:none!important}
.row{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px}
.grow{flex:1 1 120px;min-width:0;word-break:break-word}
progress{width:100%;height:10px;margin:4px 0;display:block}
.banner{background:var(--warnbg);color:var(--warn);border-radius:8px;padding:6px 10px;margin:6px 0;font-size:.85rem}
.banner .sub{color:inherit}.banner button{margin-top:4px}
input[type=search],select{font:inherit;font-size:.85rem;padding:5px 8px;min-height:32px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg);min-width:0}
input[type=search]{flex:1 1 110px}
.tools{margin:0 0 4px}
.src{display:flex;flex-wrap:wrap;align-items:center;gap:2px 8px;padding:3px 0;border-top:1px solid var(--line);margin-top:3px}
.src .error{flex-basis:100%}
.entry{display:flex;flex-wrap:wrap;align-items:center;gap:2px 8px;padding:4px 0;border-top:1px solid var(--line);min-height:34px}
.entry .name{flex:1 1 0;min-width:45%;word-break:break-word}
/* the library: the name on the left (a long one wraps there), size, files and date in columns on the right */
.lib .name{display:flex;flex-wrap:wrap;align-items:baseline;gap:0 10px}
.lib .toggle,.lib .title{flex:1 1 15em;min-width:0;word-break:break-word}
.lib .meta{flex:0 0 auto;font-variant-numeric:tabular-nums}
.lib .meta span{display:inline-block;min-width:4.8em;text-align:right}.lib .meta span:last-child{min-width:6em}
.lib button.icon{min-width:30px;height:30px}
.children .lib .name{margin-right:38px} /* no button in an opened folder: its columns stay under those above */
#library{container-type:inline-size}
@container (max-width:480px){ /* a phone, or a narrow column: the figures are one line of text below the name */
.lib .meta{flex-basis:100%}.lib .toggle+.meta{padding-left:11px}
.lib .meta span,.lib .meta span:last-child{min-width:0}.lib .meta span:empty{display:none}
.lib .meta span+span::before{content:'·';margin:0 .4em}
.children .lib .name{margin-right:0}
}
.entry .sub{white-space:nowrap}
.entry .msg{flex-basis:100%;white-space:normal}
.entry button.toggle{background:none;color:var(--info);padding:4px 0;text-align:left;font-size:.95rem;font-weight:600;min-height:0;word-break:break-word}
.entry progress{flex:1 1 100%;margin:0}
#stop-btn{margin-left:auto} /* at the right edge: the text before it changes its length all the time */
.dltable{width:100%;border-collapse:collapse;font-size:.85rem}
.dltable th{text-align:left;font-weight:600;font-size:.75rem;color:var(--mute);padding:2px 10px 4px 0}
.dltable td{border-top:1px solid var(--line);padding:5px 10px 5px 0;vertical-align:middle}
.dltable .num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;width:1%}
.dltable .state{white-space:nowrap;width:1%}
.dltable .file{word-break:break-word;min-width:180px}.dltable .file .sub{display:block}
.dltable progress{display:inline-block;width:70px;height:6px;margin:0 8px 0 0;vertical-align:middle}
.dltable .st-done{color:var(--ok)}.dltable .st-blocked,.dltable .st-failed{color:var(--bad)}.dltable .st-stalled{color:var(--warn)}
.dltable .actions{width:1%;white-space:nowrap;text-align:right;padding-right:0}
button.icon{display:inline-flex;align-items:center;justify-content:center;min-width:34px;height:34px;min-height:0;padding:0;vertical-align:middle}
button.icon .label{display:none}
button.icon svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.dltable .actions button{margin-left:4px}
@media(max-width:900px){ /* a phone or a narrow window: each download is a block, the figures are named, the buttons stay on the right */
.dltable,.dltable tbody{display:block}.dltable thead{display:none}
.dltable tr{display:flex;flex-wrap:wrap;align-items:center;gap:2px 12px;border-top:1px solid var(--line);padding:5px 0}
.dltable td,.dltable td.num,.dltable td.state{display:block;border:0;padding:0;width:auto;min-width:0}
.dltable .file{flex:1 1 100%}.dltable td:empty{display:none}
.dltable td[data-label]::before{content:attr(data-label) ' ';color:var(--mute);font-size:.75rem}
.dltable td.bar{flex:1 1 100%;display:flex;align-items:center;gap:8px}.dltable progress{order:1;flex:1 1 auto;width:auto;margin:0}
.dltable .actions{width:auto;margin-left:auto}
/* a touch screen shows no tooltips: the buttons are named */
.dltable .actions button{gap:5px;padding:0 10px}.dltable .actions .label{display:inline}
}
.children{margin:0 0 4px 6px;padding-left:8px;border-left:2px solid var(--line)}
.feedlink,.feedlink:visited{color:var(--info);word-break:break-word;text-decoration:none}.feedlink:hover{text-decoration:underline}
.feedlink.name{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;padding:3px 0}
.feed-visited .feedlink,.c-seen{color:var(--seen)}.feed-done .feedlink,.c-done{color:var(--ok)}
.tag-done{color:var(--ok);font-weight:600}
.rel{border-top:1px solid var(--line)}
.rel>summary{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 8px;cursor:pointer;list-style:none;padding:5px 0;min-height:32px}
.rel .name{flex:1 1 0;min-width:45%;word-break:break-word}
.rel .name::before{content:'▸ ';color:var(--mute)}.rel[open] .name::before{content:'▾ '}
.rel>summary .error,.rel>summary .warn{flex-basis:100%}
.rel .more{padding:0 0 6px 14px;white-space:normal;word-break:break-word}.rel .more ul{margin:2px 0;padding-left:18px}.rel .more summary{cursor:pointer}
/* waiting releases: one line each - name, why it waits, date, discard (the panel says "waiting" already) */
#waiting .rel>summary{flex-wrap:nowrap;align-items:center}#waiting .status{display:none}
#waiting .name{flex:0 1 auto;min-width:0}#waiting .rel>summary .warn{flex:1 1 0;min-width:0;order:1}
#waiting .rel>summary .sub{order:2;margin-left:auto;white-space:nowrap}
.rel .discard{order:3;display:inline-flex;align-items:center;justify-content:center;width:34px;height:30px;padding:0;flex:none}
.rel .discard svg{width:17px;height:17px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
@media(max-width:700px){#waiting .rel>summary{flex-wrap:wrap}#waiting .name{flex:1 1 0}
#waiting .rel>summary .sub{order:1}#waiting .rel .discard{order:2}#waiting .rel>summary .warn{order:3;flex-basis:100%}}
.cols{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:0 12px;align-items:start}
@media(max-width:900px){.cols{grid-template-columns:minmax(0,1fr)}.col-feed{order:-1}}
details ul{max-height:200px;overflow:auto;font-size:.8rem;padding-left:20px;margin:4px 0;word-break:break-word}
</style>@@GUARD@@</head><body>
<h1>Car Media and Trips</h1>
<nav class="nav"><a class="on" href="./">Media</a><a href="trips">Trips</a><a href="vehicle">Vehicle</a><a href="regions">Maps and data</a></nav>

<details class="panel" id="waiting-box" open@@WAITINGHIDDEN@@>
<summary><h2>Waiting to be added</h2><span class="sub">(<span id="nwaiting">@@NWAITING@@</span>)</span></summary>
<div id="waiting">
@@WAITING@@
</div>
</details>

<details class="panel" id="dl-box" open hidden>
<summary><h2>Browser downloads</h2><span class="sub" id="dl-count"></span></summary>
<table class="dltable">
<thead><tr><th>File</th><th>Status</th><th class="num">Downloaded</th><th class="num">Size</th><th class="num">Progress</th><th class="num">Speed</th><th class="num">Time left</th><th class="actions">Actions</th></tr></thead>
<tbody id="dl-list"></tbody>
</table>
</details>

<div class="cols">
<div class="col-main">
<div class="panel" id="statusbar">
<div class="row"><h2>Status</h2><span class="grow" id="activity-line">Loading status&hellip;</span><button class="danger small" id="stop-btn" hidden>Stop</button></div>
<progress id="activity-progress" hidden></progress>
<div class="sub" id="activity-detail"></div>
<div class="banner" id="space-warning" hidden></div>
<div class="sub" id="disk-line"></div>
<div id="sync"></div>
<div id="sources"></div>
<div class="error" id="status-error" hidden></div>
</div>

<details class="panel" id="decided-box" open@@DECIDEDHIDDEN@@>
<summary><h2>Recently added</h2><span class="sub" id="decided-count"></span></summary>
<div id="decided">
@@DECIDED@@
</div>
<div class="pager" id="decided-more" hidden></div>
</details>

<details class="panel" id="library-box" open>
<summary><h2>Library</h2><span class="sub" id="library-count"></span></summary>
<div class="row tools"><input type="search" id="library-filter" placeholder="Filter by name" aria-label="Filter the library" hidden><span class="grow"></span><button class="small ghost" id="library-refresh">Refresh</button></div>
<div id="library"><p class="sub">Loading&hellip;</p></div>
<p class="sub" id="library-none" hidden>Nothing matches the filter.</p>
<div class="pager" id="library-more" hidden></div>
<div class="error" id="library-error" hidden></div>
</details>
</div>

<div class="col-feed">
<details class="panel" id="feed-box" open>
<summary><h2>RSS feed</h2><span class="sub grow" id="feed-line">Loading feed&hellip;</span></summary>
<p class="error" id="feed-note" hidden></p>
<div class="row tools" id="feed-tools" hidden><input type="search" id="feed-filter" placeholder="Filter titles" aria-label="Filter the feed items"><select id="feed-state" aria-label="Which items"><option value="">All</option><option value="new">New</option><option value="seen">Viewed</option><option value="done">Downloaded</option></select><button class="small ghost" id="feed-refresh">Refresh</button></div>
<div id="feed"></div>
<p class="sub" id="feed-none" hidden>No item matches the filter.</p>
<div class="pager" id="feed-more" hidden></div>
</details>
</div>
</div>

<script>
(function(){
'use strict';
var FAST = 1500, SLOW = 8000;
/* rows a long list shows at first: [a phone or a narrow window, two columns]. The feed stands beside three blocks
   there, so it starts longer; the same number is one step of 'Show more' */
var LIMITS = {decided: [5, 8], library: [10, 12], feed: [10, 25]};
var NO_FILTER = {library: 7, feed: 6};  /* a list up to this long gets no filter */
var lastKeys = {}, lastState = null, lastPending = null, lastPolls = null, lastRelRev = null, timer = null, refreshing = false;
var lastLibRev = null, curLibRev = null, lastLibProblem = null, libProblem = null, libLoaded = false, libLoading = false;

function $(id){ return document.getElementById(id); }
function el(tag, cls, text){
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}
function clear(n){ while (n.firstChild) n.removeChild(n.firstChild); }
function fmtBytes(n){
  if (n === null || n === undefined || isNaN(n)) return '?';
  var units = ['B','KB','MB','GB','TB'], v = Number(n), i = 0;
  while (v >= 1024 && i < units.length - 1){ v /= 1024; i++; }
  return (i === 0 ? String(Math.round(v)) : v.toFixed(1)) + ' ' + units[i];
}
function fmtTime(ts){ return ts ? new Date(ts * 1000).toLocaleString() : '-'; }
/* short form for one-line rows: the time today, else day and time */
function fmtShort(ts){
  if (!ts) return '-';
  var d = new Date(ts * 1000), hm = d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
  if (d.toDateString() === new Date().toDateString()) return hm;
  return d.toLocaleDateString([], {day: 'numeric', month: 'short'}) + ' ' + hm;
}
function fmtDate(ts){ return ts ? new Date(ts * 1000).toLocaleDateString() : '-'; }
function changed(key, data){
  var s = JSON.stringify(data);
  if (lastKeys[key] === s) return false;
  lastKeys[key] = s;
  return true;
}
function api(url, opts){
  return fetch(url, opts).then(function(r){
    return r.json().catch(function(){ return {}; }).then(function(j){
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      return j;
    });
  });
}
function post(url, body){
  var opts = {method: 'POST'};
  if (body !== undefined){
    opts.headers = {'Content-Type': 'application/json'};
    opts.body = JSON.stringify(body);
  }
  return api(url, opts);
}
function showError(id, err){
  var n = $(id);
  if (!err){ n.hidden = true; n.textContent = ''; return; }
  n.textContent = String(err.message || err);
  n.hidden = false;
}

/* ------------------------------------------------------- long lists: limit and filter */

var narrow = window.matchMedia ? window.matchMedia('(max-width:900px)') : {matches: false};  /* the width where the two columns become one */
function firstRows(id){ return LIMITS[id][narrow.matches ? 0 : 1]; }
/* list -> the number of rows it was opened to. Kept for this tab only: the way back from the viewer finds the list
   as it was left, a new visit starts short */
var opened = {}, pagers = {};
try { opened = JSON.parse(sessionStorage.getItem('cmh-rows') || '{}') || {}; } catch (e) { opened = {}; }
function rowLimit(id){ var n = Number(opened[id]), first = firstRows(id); return n > first ? n : first; }

/* shows the first rows of a list (rows filtered out do not count) and says so in its foot; returns how many rows match */
function applyLimit(id){
  var box = $(id), bar = $(id + '-more'), p = pagers[id], first = firstRows(id), max = rowLimit(id), count = 0;
  Array.prototype.forEach.call(box.children, function(n){
    if (n.getAttribute('data-off') === '1'){ n.hidden = true; return; }
    count++;
    n.hidden = count > max;
  });
  var showing = Math.min(count, max), rest = count - showing, step = Math.min(first, rest);
  bar.hidden = count <= first;
  bar.classList.toggle('open', showing > first);
  p.count.textContent = showing + ' of ' + count;
  p.fewer.hidden = showing <= first;
  p.more.hidden = !rest;
  p.more.textContent = 'Show ' + step + ' more';
  p.all.hidden = rest <= step;  /* the step already shows the rest */
  return count;
}
function applyFilter(id, test){
  Array.prototype.forEach.call($(id).children, function(n){ n.setAttribute('data-off', test(n) ? '0' : '1'); });
  return applyLimit(id);
}
function showRows(id, how){
  var first = firstRows(id), p = pagers[id];
  if (how === 'fewer') delete opened[id];
  else opened[id] = how === 'all' ? 1e9 : rowLimit(id) + first;
  try { sessionStorage.setItem('cmh-rows', JSON.stringify(opened)); } catch (e) {}
  applyLimit(id);
  if (p[how].hidden) (how === 'fewer' ? p.more : p.fewer).focus();  /* the button that was pressed is gone: the focus stays in the foot */
  /* the list is short again: the window must not be left below its block */
  if (how === 'fewer' && $(id + '-box').getBoundingClientRect().top < 0) $(id + '-box').scrollIntoView();
}
['decided', 'library', 'feed'].forEach(function(id){
  var bar = $(id + '-more'), p = pagers[id] = {count: el('span', 'sub')};
  bar.setAttribute('role', 'group');
  bar.setAttribute('aria-label', $(id + '-box').querySelector('h2').textContent + ': rows shown');
  bar.appendChild(p.count);
  [['fewer', 'Show fewer'], ['more', ''], ['all', 'Show all']].forEach(function(b){
    p[b[0]] = el('button', 'small ghost', b[1]);
    p[b[0]].addEventListener('click', function(){ showRows(id, b[0]); });
    bar.appendChild(p[b[0]]);
  });
});
(function(){  /* the window became narrow or wide (a phone was turned): the first page has another length */
  var again = function(){ ['decided', 'library', 'feed'].forEach(applyLimit); };
  if (narrow.addEventListener) narrow.addEventListener('change', again); else if (narrow.addListener) narrow.addListener(again);
})();

/* blocks that were closed stay closed on the next visit */
var closedBoxes = {};
try { closedBoxes = JSON.parse(localStorage.getItem('cmh-closed') || '{}') || {}; } catch (e) { closedBoxes = {}; }
Array.prototype.forEach.call(document.querySelectorAll('details.panel'), function(d){
  if (closedBoxes[d.id]) d.open = false;
  d.addEventListener('toggle', function(){
    if (d.open) delete closedBoxes[d.id]; else closedBoxes[d.id] = 1;
    try { localStorage.setItem('cmh-closed', JSON.stringify(closedBoxes)); } catch (e) {}
  });
});

/* ---------------------------------------------------------------- status */

function renderActivity(a){
  var line = 'Idle', detail = [], prog = $('activity-progress'), stop = $('stop-btn');
  var total = a.total, got = a.received;
  switch (a.state){
    case 'polling': line = 'Checking ' + (a.source || 'sources') + '...'; break;
    case 'downloading':
      line = 'Downloading' + (a.file ? ' ' + a.file : '') + (a.source ? ' from ' + a.source : '');
      break;
    case 'processing': line = 'Processing' + (a.release ? ' ' + a.release : '') + '...'; break;
    case 'indexing': line = 'Indexing the library (first start only)...'; break;
  }
  if (a.state === 'downloading' && a.release) detail.push(a.release);
  if (a.state === 'downloading' && got !== null && got !== undefined){
    var txt = fmtBytes(got);
    if (total){ txt += ' of ' + fmtBytes(total) + ' (' + Math.min(100, Math.round(got * 100 / total)) + '%)'; }
    detail.push(txt);
  }
  $('activity-line').textContent = line;
  $('activity-detail').textContent = detail.join(' - ');
  if (a.state === 'downloading' && total){
    prog.max = total; prog.value = Math.min(got || 0, total); prog.hidden = false;
  } else if (a.state === 'downloading' || a.state === 'indexing' || a.state === 'processing'){
    prog.removeAttribute('value'); prog.removeAttribute('max'); prog.hidden = false;
  } else {
    prog.hidden = true;
  }
  stop.hidden = a.state !== 'downloading';
}

function renderDisk(d){
  var line = 'Free space: ' + fmtBytes(d.free_bytes) + ' (minimum ' + fmtBytes(d.min_free_bytes) + ')';
  $('disk-line').textContent = line;
  var w = $('space-warning');
  if (d.waiting_for_space){
    var low = d.free_bytes === null || d.free_bytes === undefined || d.free_bytes < d.min_free_bytes;
    if (low){
      w.textContent = 'Waiting for free space: downloads are paused until at least ' +
        fmtBytes(d.min_free_bytes) + ' stay free.';
    } else {
      // enough is free for ordinary downloads: one big release waits for more, the others go on
      w.textContent = 'Waiting for free space: ' + (d.waiting_release ? d.waiting_release : 'a release') +
        ' needs ' + (d.needed_bytes ? 'at least ' + fmtBytes(d.needed_bytes) + ' free' : 'more free space') +
        ' before it is fetched; other releases continue.';
    }
    w.hidden = false;
  } else { w.hidden = true; }
}

/* one line per source: name, when it was checked, the result, 'Check now'; an error gets its own line */
function renderSources(list){
  var box = $('sources');
  clear(box);
  if (!list.length){ box.appendChild(el('div', 'sub', 'No source is enabled.')); return; }
  list.forEach(function(s){
    var row = el('div', 'src'), bits = [];
    row.appendChild(el('b', null, s.name));
    if (s.type && s.type !== s.name) bits.push(s.type);  /* the type only when it says more than the name */
    bits.push(s.last_poll_at ? 'checked ' + fmtShort(s.last_poll_at) : 'not checked yet');
    if (s.next_poll_at) bits.push('next ' + fmtShort(s.next_poll_at));
    if (s.waiting_for_space) bits.push('waiting for space');
    if (!s.error && s.last_result) bits.push(s.last_result);
    var info = el('span', 'sub grow', bits.join(' \u00b7 '));
    info.title = 'Last check: ' + fmtTime(s.last_poll_at) + ', next check: ' + fmtTime(s.next_poll_at);
    row.appendChild(info);
    var btn = el('button', 'small', 'Check now');
    btn.addEventListener('click', function(){
      btn.disabled = true;
      post('api/sources/' + encodeURIComponent(s.name) + '/poll')
        .then(function(){ showError('status-error', null); schedule(200); })
        .catch(function(err){ showError('status-error', err); btn.disabled = false; });
    });
    row.appendChild(btn);
    if (s.error) row.appendChild(el('div', 'error', s.error));
    box.appendChild(row);
  });
}

function renderSync(s, problem){
  var box = $('sync');
  clear(box);
  var line;
  if (!s.enabled) line = 'Sync API: disabled';
  else if (s.listening) line = 'Sync API: listening on port ' + s.port + ', ' + (s.files || 0) + ' files';
  else line = 'Sync API: not listening' + (s.reason ? ' (' + s.reason + ')' : '');
  box.appendChild(el('div', 'sub', line));
  function confirmButton(question){
    var b = el('button', 'small', 'Confirm');
    b.addEventListener('click', function(){
      if (!confirm(question)) return;
      b.disabled = true;
      post('api/sync/confirm-empty')
        .then(function(){ showError('status-error', null); schedule(200); })
        .catch(function(err){ showError('status-error', err); b.disabled = false; });
    });
    return b;
  }
  var syncBanner = false;
  if (s.paused_empty){
    syncBanner = true;
    var w = el('div', 'banner');
    w.appendChild(el('div', null, 'The library is unexpectedly empty. The sync API is paused so clients do not ' +
      'delete their copies. If you emptied it on purpose, confirm.'));
    w.appendChild(confirmButton('Confirm that the library is empty on purpose? The sync API will resume and clients will remove their copies.'));
    box.appendChild(w);
  } else if (s.listening && s.error){
    syncBanner = true;
    var e = el('div', 'banner');
    e.appendChild(el('div', null, 'The sync API answers 503 (clients keep their copies): ' + s.error +
      '. Check library_dir and the storage behind it.'));
    // Confirm only helps when the folder is missing (new, or moved on purpose): it lifts the guard, so a
    // folder that cannot be read (share down, permission or I/O error) must be fixed, not confirmed.
    if (/No such file or directory|Not a directory|is not a folder/i.test(s.error)){
      e.appendChild(el('div', 'sub', 'If library_dir is right and the folder is new or meant to be empty, confirm: ' +
        'releases are then added there, and clients remove copies of files that are not in it.'));
      e.appendChild(confirmButton('Is this library new or meant to be empty (' + s.error + ')? Releases will then be ' +
        'added there, and the car app removes every synced file that is not in it. Do not confirm while ' +
        'a network share is only unmounted.'));
    } else {
      e.appendChild(el('div', 'sub', 'This is not fixed by confirming: restore access to the folder (the share, ' +
        'its credentials or permissions); the sync API recovers by itself.'));
    }
    box.appendChild(e);
  }
  if (problem && !syncBanner){
    // approvals are refused although the sync API shows nothing (disabled, not listening, or its listing
    // is not rebuilt yet): the user still needs to see why, and to be able to confirm
    var p = el('div', 'banner');
    p.appendChild(el('div', null, 'Adding to the library is on hold: ' + problem + '.'));
    if (!/cannot be read/i.test(problem)){
      p.appendChild(el('div', 'sub', 'If the library is new, moved or meant to be empty, confirm: releases are then ' +
        'added there, and sync clients remove copies of files that are not in it.'));
      p.appendChild(confirmButton('Is this library new, moved or meant to be empty (' + problem + ')? Releases ' +
        'will then be added there, and sync clients remove every synced file that is not in it. Do not confirm while ' +
        'a network share is only unmounted.'));
    } else {
      p.appendChild(el('div', 'sub', 'Restore access to the folder; adding continues by itself.'));
    }
    box.appendChild(p);
  }
  var rej = s.rejected || [];
  if (rej.length){
    var det = el('details'), total = s.rejected_total || rej.length;
    det.appendChild(el('summary', 'sub', 'Names the sync API does not serve (' + total + ')'));
    var ul = el('ul');
    rej.forEach(function(r){ ul.appendChild(el('li', null, r.name + ' - ' + r.reason)); });
    if (total > rej.length) ul.appendChild(el('li', 'sub', '... and ' + (total - rej.length) + ' more'));
    det.appendChild(ul);
    box.appendChild(det);
  }
}

function renderStatus(s){
  var a = s.activity || {};
  renderActivity(a);
  if (changed('disk', s.disk || {})) renderDisk(s.disk || {});
  if (changed('sources', s.sources || [])) renderSources(s.sources || []);
  if (changed('sync', [s.sync || {}, s.library_problem || null])) renderSync(s.sync || {}, s.library_problem || null);
  showError('status-error', null);
  var pend = s.pending_count, rel = s.releases_rev;
  if (rel !== undefined && rel !== null){
    /* every change of a release (added, failed, empty, discarded) shows at once, also one that came and went between two polls */
    if (lastRelRev === null) lastRelRev = rel;
    else if (rel !== lastRelRev) refreshReviews(rel);  /* the revision is kept only once the list was replaced */
    if (lastStatusRev !== null && s.status_rev !== lastStatusRev) feedSoon();
    lastStatusRev = s.status_rev;
  } else if ((lastPending !== null && pend !== lastPending) || (lastState && lastState !== 'idle' && a.state === 'idle')){
    refreshReviews();
  }
  lastPending = pend;
  /* approval, deletion, a library that came back: list again; a listing that failed is tried again with the next status */
  curLibRev = s.library_rev === undefined ? null : s.library_rev;
  libProblem = s.library_problem || null;
  if (!libLoaded || curLibRev !== lastLibRev || libProblem !== lastLibProblem) loadLibrary();
  /* only the feeds: the inbox is scanned every minute, and reading the feed asks its server */
  var polls = (s.sources || []).filter(function(x){ return !feedNames || feedNames[x.name]; }).map(function(x){ return x.last_poll_at || 0; }).join(',');
  if (lastPolls !== null && polls !== lastPolls) feedSoon();  /* a new check: its date and the new items */
  lastPolls = polls;
  lastState = a.state;
  return a.state !== 'idle';
}

function schedule(ms){
  if (timer) clearTimeout(timer);
  timer = setTimeout(tick, ms);
}
function tick(){
  api('api/status').then(function(s){
    schedule(renderStatus(s) ? FAST : SLOW);
  }).catch(function(err){
    if (lastState === null) $('activity-line').textContent = 'The status is not available.';
    showError('status-error', err);
    if (!libLoaded) loadLibrary();
    schedule(SLOW);
  });
}

/* --------------------------------------------------------------- releases */

function openIds(box){
  var ids = {};
  Array.prototype.forEach.call(box.querySelectorAll('details[data-id]'), function(d){
    var id = d.getAttribute('data-id');
    ids[id] = d.open;
    Array.prototype.forEach.call(d.querySelectorAll('details'), function(sub, i){ ids[id + '#' + i] = sub.open; });
  });
  return ids;
}
function decidedCount(){
  var n = $('decided').children.length;
  $('decided-count').textContent = n ? '(' + n + ')' : '';
  applyLimit('decided');
}
function refreshReviews(rev){
  if (refreshing) return;
  refreshing = true;
  fetch('./').then(function(r){ if (!r.ok) throw new Error('HTTP ' + r.status); return r.text(); }).then(function(text){
    var doc = new DOMParser().parseFromString(text, 'text/html');
    ['waiting', 'decided'].forEach(function(id){
      var src = doc.getElementById(id), dst = $(id);
      if (!src || !dst) return;
      var was = openIds(dst);
      clear(dst);
      Array.prototype.slice.call(src.children).forEach(function(node){
        var copy = document.importNode(node, true), key = copy.getAttribute('data-id');
        if (key !== null && was[key] !== undefined) copy.open = was[key];  /* a row the person opened stays open */
        if (key !== null) Array.prototype.forEach.call(copy.querySelectorAll('details'), function(sub, i){ if (was[key + '#' + i]) sub.open = true; });
        dst.appendChild(copy);
      });
      $(id + '-box').hidden = doc.getElementById(id + '-box').hidden;
    });
    var n = doc.getElementById('nwaiting');
    if (n) $('nwaiting').textContent = n.textContent;
    decidedCount();
    if (rev !== undefined) lastRelRev = rev;
  }).catch(function(){}).then(function(){ refreshing = false; });
}

document.addEventListener('click', function(ev){
  var btn = ev.target.closest ? ev.target.closest('button.discard') : null;
  if (!btn) return;
  ev.preventDefault();  /* the button is on the line that opens the release */
  var row = btn.closest('[data-id]');
  if (!confirm('Discard this release? Its files are deleted and it is not imported again.')) return;
  btn.disabled = true;
  fetch('api/releases/' + encodeURIComponent(row.getAttribute('data-id')) + '/decline', {method: 'POST'}).then(function(r){
    if (r.ok) return null;
    return r.json().catch(function(){ return {}; }).then(function(j){ alert(j.error || ('HTTP ' + r.status)); });
  }).catch(function(err){ alert(err); }).then(function(){
    refreshing = false;
    refreshReviews();
    schedule(200);
  });
});

$('stop-btn').addEventListener('click', function(){
  var b = $('stop-btn');
  b.disabled = true;
  post('api/stop').catch(function(err){ showError('status-error', err); }).then(function(){
    b.disabled = false;
    schedule(300);
  });
});

/* --------------------------------------------------------------- library */

var openLib = {}; /* folders that are open (path -> true): they stay open when the library is listed again */

function renderEntries(box, entries, depth){
  entries.forEach(function(e){
    var item = el('div', 'lib-item');
    var row = el('div', 'entry lib');
    var name = el('div', 'name');
    var kids = null, toggle = null, loaded = false;
    item._key = String(e.name || '').toLowerCase();
    if (e.is_dir){
      toggle = el('button', 'toggle');
      name.appendChild(toggle);
    } else {
      name.appendChild(el('span', 'title', e.name));
    }
    row.appendChild(name);
    /* size, files and date as columns at the right edge: the eye runs down one of them */
    var info = el('span', 'sub meta');
    [fmtBytes(e.size), e.is_dir ? (e.files === 1 ? '1 file' : (e.files || 0) + ' files') : '', fmtDate(e.mtime)].forEach(function(t){
      info.appendChild(el('span', null, t));
    });
    info.title = (e.is_dir ? (e.files || 0) + ' audio files, ' : '') + 'changed ' + fmtTime(e.mtime);
    name.appendChild(info);
    if (depth === 0){
      iconButton(row, 'trash', 'Delete', e.is_dir ? 'Delete the folder and everything in it' : 'Delete the file', e.name, 'ghost danger', function(del){
        var msg = 'Delete "' + e.name + '"' + (e.is_dir ? ' and everything in it' : '') + '? This cannot be undone.';
        if (!confirm(msg)) return;
        del.disabled = true;
        post('api/library/delete', {path: e.path})
          .then(function(){ delete openLib[e.path]; loadLibrary(); schedule(300); })
          .catch(function(err){ showError('library-error', err); del.disabled = false; });
      });
    }
    item.appendChild(row);
    if (e.is_dir){
      kids = el('div', 'children');
      item.appendChild(kids);
      var label = function(){ toggle.textContent = (openLib[e.path] ? '\u25BE ' : '\u25B8 ') + e.name; kids.hidden = !openLib[e.path]; };
      var load = function(){
        loaded = true;
        clear(kids);
        kids.appendChild(el('p', 'sub', 'Loading...'));
        api('api/library?path=' + encodeURIComponent(e.path)).then(function(d){
          clear(kids);
          var list = d.entries || [];
          if (!list.length) kids.appendChild(el('p', 'sub', 'Empty.'));
          renderEntries(kids, list, depth + 1);
        }).catch(function(err){
          loaded = false;
          clear(kids);
          kids.appendChild(el('div', 'error', 'Could not list the folder: ' + (err && err.message ? err.message : err)));
        });
      };
      toggle.addEventListener('click', function(){
        openLib[e.path] = !openLib[e.path];
        label();
        if (openLib[e.path] && !loaded) load();
      });
      label();
      if (openLib[e.path]) load();
    }
    box.appendChild(item);
  });
}

function filterLibrary(){
  var q = $('library-filter').value.trim().toLowerCase();
  var n = applyFilter('library', function(item){ return item._key === undefined || !q || item._key.indexOf(q) >= 0; });
  $('library-none').hidden = n > 0;
}

function renderLibrary(data){
  var box = $('library');
  clear(box);
  showError('library-error', null);
  var entries = data.entries || [];
  if (!entries.length){
    box.appendChild(el('p', 'sub', libProblem ? 'The library folder is not available: ' + libProblem + '.' : 'The library is empty.'));
  }
  $('library-count').textContent = entries.length ? '(' + entries.length + ')' : '';
  $('library-filter').hidden = entries.length <= NO_FILTER.library;
  if ($('library-filter').hidden) $('library-filter').value = '';
  renderEntries(box, entries, 0);
  filterLibrary();
}

function loadLibrary(){
  if (libLoading) return;
  libLoading = true;
  var rev = curLibRev, problem = libProblem;
  api('api/library?path=').then(function(d){
    renderLibrary(d);
    libLoaded = true; lastLibRev = rev; lastLibProblem = problem;  /* only a listing that worked counts: a failed one is asked again */
  }).catch(function(err){
    if (!libLoaded) clear($('library'));
    showError('library-error', 'Could not list the library: ' + (err && err.message ? err.message : err) + ' (trying again)');
  }).then(function(){ libLoading = false; });
}
$('library-filter').addEventListener('input', filterLibrary);
$('library-refresh').addEventListener('click', loadLibrary);
/* files copied into the library from outside (a network share) show when the page is looked at again */
document.addEventListener('visibilitychange', function(){ if (!document.hidden && libLoaded) loadLibrary(); });

/* --------------------------------------------------------------- rss feed */

var browserOn = false; /* the embedded browser is an option (browser_enabled): off = items open in your own browser */
var lastStatusRev = null, feedNames = null;  /* names of the RSS sources */
var feedState = {}, feedRows = {};  /* item -> what its row says, kept across a redraw of the list */
var resolved = {};     /* item -> the real page the add-on found: the next click opens it at once */
var feedTotal = 0, feedTimer = null;
/* only http(s) links (absolute, or relative to this page) are ever put into an href */
function safeHref(u){
  if (typeof u !== 'string' || !u) return '';
  try { var p = new URL(u, location.href); return (p.protocol === 'http:' || p.protocol === 'https:') ? p.href : ''; } catch (e) { return ''; }
}
/* a visible link on the row: it works with a fresh click when the browser did not let the page open the window */
function showGo(row, url, label){
  var go = row._go;
  if (!go){
    go = el('a', 'feedlink sub');
    go.target = '_blank'; go.rel = 'noopener noreferrer nofollow';
    row._go = go;
    row.appendChild(go);
  }
  go.href = url;
  go.textContent = label;
}
function feedMsg(row, text, isError){
  var n = row._note;
  if (!n){ n = el('span'); row._note = n; row.appendChild(n); }
  n.className = (isError ? 'error' : 'sub') + ' msg';
  n.textContent = text;
  n.hidden = !text;
}
function openFeedItem(base, source, id, row){
  var key = JSON.stringify([source, id]);
  if (resolved[key]){ window.open(resolved[key], '_blank', 'noopener,noreferrer'); return; }  /* known: opened within the click */
  var state = feedState[key] || (feedState[key] = {});
  if (state.busy) return;
  state.busy = true;
  /* the list may be drawn again while the add-on looks: write to the row that shows now */
  function say(text, isError){ state.msg = text; state.bad = isError; feedMsg(feedRows[key] || row, text, isError); }
  function link(url, label){ state.url = url; state.label = label; showGo(feedRows[key] || row, url, label); }
  say('Opening\u2026 the add-on looks for the real page.', false);
  fetch(base + '&json=1', {cache: 'no-store'}).then(function(r){
    return r.json().catch(function(){ return {}; }).then(function(j){
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      return j;
    });
  }).then(function(j){
    var url = (typeof j.url === 'string' && /^https?:/i.test(j.url)) ? safeHref(j.url) : '';
    if (!url) throw new Error('no usable address');
    if (j.ad){
      /* nothing is opened by itself: the original link is an explicit choice */
      say('The link of this item leads to an advertising or tracking page' + (j.reason ? ' (' + j.reason + ')' : '') + '.', true);
      link(url, 'Open the original link anyway \u2197');
      return;
    }
    resolved[key] = url;
    say('', false);
    link(url, 'Open page \u2197');
    /* after a slow answer the browser may refuse this window (the click is too long ago): the link above still works */
    window.open(url, '_blank', 'noopener,noreferrer');
  }).catch(function(e){
    say('Could not open the item: ' + (e && e.message || e), true);
  }).then(function(){ state.busy = false; });
}
function loadFeed(){
  api('api/feed').then(function(d){
    browserOn = !!d.browser;
    /* switched on but it cannot run in this image (no Chromium, no browser user, no sandbox): said here, and the items
       open in your own browser instead of in a viewer that could show nothing */
    var note = $('feed-note');
    note.textContent = d.browser_problem ? 'The embedded browser is switched on (browser_enabled) but cannot run here: ' + d.browser_problem + '. Until then the items open in your own browser.' : '';
    note.hidden = !d.browser_problem;
    feedNames = {};
    (d.sources || []).forEach(function(x){ feedNames[x.source] = true; });
    renderFeed(d.sources || []);
  }).catch(function(err){
    $('feed-line').textContent = 'Could not read the feed: ' + err.message;
    $('feed-tools').hidden = false;
  });
}
/* several reasons to read the feed again within a few seconds make one request */
function feedSoon(){
  if (feedTimer) clearTimeout(feedTimer);
  feedTimer = setTimeout(function(){ feedTimer = null; loadFeed(); }, 2500);
}
function markVisited(row, source, id){
  if (!row.classList.contains('feed-done')){ row.classList.add('feed-visited'); row._state = 'seen'; }
  fetch('api/feed/visited', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({source: source, id: id})}).catch(function(){});
}
function filterFeed(){
  var q = $('feed-filter').value.trim().toLowerCase(), st = $('feed-state').value;
  var n = applyFilter('feed', function(row){
    if (row._key === undefined) return true;  /* the error line of a source */
    return (!q || row._key.indexOf(q) >= 0) && (!st || row._state === st);
  });
  $('feed-none').hidden = n > 0 || !feedTotal;
}
function feedLine(parts){
  var n = $('feed-line');
  clear(n);
  parts.forEach(function(p, i){
    if (i) n.appendChild(document.createTextNode(' \u00b7 '));
    n.appendChild(typeof p === 'string' ? document.createTextNode(p) : p);
  });
}
function renderFeed(sources){
  var box = $('feed'), total = 0, done = 0, seen = 0, checked = 0;
  clear(box);
  feedTotal = 0;
  feedRows = {};
  $('feed-none').hidden = true;
  if (!sources.length){
    $('feed-line').textContent = 'No RSS feed is configured (rss_feed_url).';
    $('feed-tools').hidden = true;
    $('feed-more').hidden = true;
    return;
  }
  sources.forEach(function(src){
    checked = Math.max(checked, src.checked_at || 0);
    if (src.error){
      box.appendChild(el('div', 'error', src.source + ': ' + src.error));
      return;
    }
    src.items.forEach(function(it){
      total++;
      if (it.handled) done++;
      if (it.visited && !it.handled) seen++;
      var row = el('div', 'entry' + (it.handled ? ' feed-done' : it.visited ? ' feed-visited' : ''));
      row._key = String(it.title || it.id).toLowerCase();
      row._state = it.handled ? 'done' : it.visited ? 'seen' : 'new';
      var rowKey = JSON.stringify([src.source, it.id]), kept = feedState[rowKey];
      feedRows[rowKey] = row;
      var a = el('a', 'feedlink', it.title || it.id);
      a.className = 'feedlink name';
      a.title = it.title || it.id;
      var link = safeHref(it.link);
      if (link && !browserOn){
        /* the add-on follows the tracker / advertising chain itself and redirects to the real page */
        a.href = 'api/feed/go?src=' + encodeURIComponent(src.source) + '&item=' + encodeURIComponent(it.id);
        a.rel = 'noopener noreferrer nofollow';
        /* the request must carry the ingress session: a new window (Companion app: the external browser) has no cookie and gets 401,
           so the add-on is asked from this page and only the final external address is opened */
        a.addEventListener('click', function(ev){
          ev.preventDefault();
          openFeedItem(a.href, src.source, it.id, row);
        });
      } else if (link){
        var viewerHref = 'viewer?src=' + encodeURIComponent(src.source) + '&item=' + encodeURIComponent(it.id) + '&url=' + encodeURIComponent(link) + '&n=';
        a.href = viewerHref + Date.now();
        /* the number is the time of the click, not of the list: a list kept by the Back button must not look older than the item opened before */
        a.addEventListener('click', function(){ a.href = viewerHref + Date.now(); });
      }
      /* the item counts as viewed at the click, before any answer of the add-on */
      var mark = function(ev){ if (ev.type === 'click' || ev.button === 1) markVisited(row, src.source, it.id); };
      a.addEventListener('click', mark);
      a.addEventListener('auxclick', mark);
      row.appendChild(a);
      if (link && browserOn){
        var ext = el('a', 'feedlink sub', '\u2197'); /* the same page in your own browser */
        ext.href = link; ext.target = '_blank'; ext.rel = 'noopener noreferrer nofollow'; ext.title = 'Open in your own browser';
        ext.addEventListener('click', mark);
        ext.addEventListener('auxclick', mark);
        row.appendChild(ext);
      }
      if (it.handled) row.appendChild(el('span', 'sub tag-done', '\u2713 downloaded'));  /* set when the download of the item is complete */
      if (kept && kept.msg) feedMsg(row, kept.msg, kept.bad);
      if (kept && kept.url) showGo(row, kept.url, kept.label);
      box.appendChild(row);
    });
  });
  feedTotal = total;
  var parts = [total + (total === 1 ? ' item' : ' items')];
  if (done) parts.push(el('span', 'c-done', done + ' downloaded'));
  if (seen) parts.push(el('span', 'c-seen', seen + ' viewed'));
  parts.push('last check: ' + (checked ? fmtShort(checked) : 'not yet'));
  feedLine(parts);
  $('feed-line').title = checked ? 'Last check: ' + fmtTime(checked) : '';
  if (!total && !box.firstChild) box.appendChild(el('p', 'sub', 'The feed has no items.'));
  $('feed-tools').hidden = false;
  $('feed-filter').hidden = $('feed-state').hidden = total <= NO_FILTER.feed;
  if ($('feed-filter').hidden) $('feed-filter').value = $('feed-state').value = '';  /* no filter without its controls */
  filterFeed();
}
$('feed-filter').addEventListener('input', filterFeed);
$('feed-state').addEventListener('change', filterFeed);
/* downloads of the add-on browser, so their progress is visible without its window */
function fmtEta(sec){
  if (sec < 60) return sec + ' s';
  if (sec < 3600) return Math.round(sec / 60) + ' min';
  return Math.floor(sec / 3600) + ' h ' + Math.round((sec % 3600) / 60) + ' min';
}
var ICONS = {  /* 24x24 line drawings */
  stop: 'M7 7h10v10H7z',
  open: 'M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5',
  unpack: 'M4 8h16v11a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1zM3 4h18v4H3zM12 11v6M9 14l3 3 3-3',
  trash: 'M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3'
};
function iconButton(cell, icon, label, title, name, cls, click){
  var ns = 'http://www.w3.org/2000/svg', svg = document.createElementNS(ns, 'svg'), path = document.createElementNS(ns, 'path');
  svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('aria-hidden', 'true');
  path.setAttribute('d', ICONS[icon]);
  svg.appendChild(path);
  var b = el('button', 'icon' + (cls ? ' ' + cls : ''));
  b.title = title;
  b.setAttribute('aria-label', label + ' ' + name + '. ' + title);
  b.appendChild(svg);
  b.appendChild(el('span', 'label', label));
  b.addEventListener('click', function(){ click(b); });
  cell.appendChild(b);
}
function dlButton(cell, it, icon, label, action, title, cls, ask){
  iconButton(cell, icon, label, title, it.name, cls, function(b){
    if (ask && !confirm(ask)) return;
    b.disabled = true;
    post('api/browser/downloads/' + action, {id: it.id})
      .then(function(){ if (dlRows[it.id]) dlRows[it.id].sig = dlRows[it.id].acts = ''; loadDownloads(); })
      .catch(function(){ b.disabled = false; });
  });
}
function dlCell(tr, cls, label, text){
  var td = el('td', cls, text);
  if (label && text) td.setAttribute('data-label', label);
  tr.appendChild(td);
  return td;
}
var lastDoneIds = null, dlRows = {};
function loadDownloads(){
  api('api/browser/downloads').then(function(d){
    var list = d.downloads || [], box = $('dl-list');
    var doneIds = list.filter(function(x){ return x.state === 'done'; }).map(function(x){ return x.id; }).join(',');
    if (lastDoneIds !== null && doneIds !== lastDoneIds) loadFeed();  /* a finished download marks its feed item as done */
    lastDoneIds = doneIds;
    $('dl-box').hidden = !list.length;
    var active = list.filter(function(x){ return x.state === 'running'; }).length;  /* readable while the block is closed */
    $('dl-count').textContent = '(' + list.length + ')' + (active ? ' \u00b7 ' + active + ' downloading' : '');
    /* An unchanged row is not touched, and the buttons of a row stay while it offers the same actions:
       focus and tooltips survive the polls. */
    var kept = {};
    Object.keys(dlRows).forEach(function(id){  /* gone rows first: a row that only moves up would lose the focus */
      if (!list.some(function(x){ return x.id === id; }) && dlRows[id].tr.parentNode === box) box.removeChild(dlRows[id].tr);
    });
    list.forEach(function(it, i){
      var sig = JSON.stringify(it), acts = [it.state, it.again, it.site, it.name].join('|'), old = dlRows[it.id];
      if (old && old.sig === sig){
        kept[it.id] = old;
        if (box.children[i] !== old.tr) box.insertBefore(old.tr, box.children[i] || null);
        return;
      }
      var tr = el('tr'), running = it.state === 'running';
      var file = dlCell(tr, 'file', '', it.name);
      file.title = it.name;
      if (it.state === 'done') file.appendChild(el('span', 'sub', 'It will be checked in a few minutes, see Recently added for the result'));
      if (it.note) file.appendChild(el('span', 'sub', it.note));
      dlCell(tr, 'state st-' + (running && it.stalled ? 'stalled' : it.state), '',
             running ? (it.stalled ? 'no progress' : 'downloading') : it.state === 'done' ? 'saved' : it.state);
      var has = running || it.state === 'paused' || it.state === 'done' || it.received > 0;
      dlCell(tr, 'num', 'Downloaded', has ? fmtBytes(it.received) : '');
      var total = it.total || (it.state === 'done' ? it.received : 0);
      dlCell(tr, 'num', 'Size', total ? fmtBytes(total) : has ? 'unknown' : '');
      var percent = total ? Math.min(100, Math.round(100 * it.received / total)) : null;
      var done = dlCell(tr, running ? 'num bar' : 'num', 'Progress', percent === null ? '' : percent + '%');
      if (running){
        var bar = el('progress'); bar.max = 100;
        if (percent !== null) bar.value = percent;
        bar.setAttribute('aria-label', 'Progress of ' + it.name);
        done.insertBefore(bar, done.firstChild);
        if (percent === null) done.setAttribute('data-label', 'Progress');
      }
      dlCell(tr, 'num', 'Speed', running && it.speed ? fmtBytes(it.speed) + '/s' : '');
      dlCell(tr, 'num', 'Time left', running && it.eta !== undefined ? fmtEta(it.eta) : '');
      var actions = dlCell(tr, 'actions', '');
      if (running) dlButton(actions, it, 'stop', 'Stop', 'cancel', 'Stop the download; what is there is kept', 'stop');
      if (it.state === 'paused'){
        if (it.again) iconButton(actions, 'open', 'Open ' + it.again, 'Open the ' + it.again + ': start the download on ' + it.site + ' again, the saved part is then used', it.name, '', function(){
          location.href = 'viewer?again=' + encodeURIComponent(it.id) + '&n=' + Date.now();
        });
        dlButton(actions, it, 'unpack', 'Unpack', 'unpack', 'Unpack what is there: adds the complete files as an incomplete release', 'ghost');
        dlButton(actions, it, 'trash', 'Delete', 'delete', 'Delete the saved part', 'danger', 'Delete the saved part of ' + it.name + '?');
      }
      if (old && old.acts === acts){  /* the figures are new, the buttons stay */
        while (old.tr.children.length > 1) old.tr.removeChild(old.tr.firstChild);
        while (tr.children.length > 1) old.tr.insertBefore(tr.firstChild, old.tr.lastChild);
        tr = old.tr;
      } else if (old && old.tr.parentNode === box) box.removeChild(old.tr);
      if (box.children[i] !== tr) box.insertBefore(tr, box.children[i] || null);
      kept[it.id] = {sig: sig, acts: acts, tr: tr};
    });
    while (box.children.length > list.length) box.removeChild(box.lastChild);
    dlRows = kept;
  }).catch(function(){});
}
setInterval(loadDownloads, 3000);
loadDownloads();
$('feed-refresh').addEventListener('click', loadFeed);
/* coming back from the viewer (the Back button may show this page as it was kept): what the browser found out at its
   start (no sandbox, too old) must be on the list now, not after Refresh */
window.addEventListener('pageshow', function(ev){ if (ev.persisted) loadFeed(); });

decidedCount();
tick();
loadFeed();
})();
</script>
</body></html>
"""

_PAGE = _PAGE.replace("@@GUARD@@", SESSION_GUARD_TAG)  # first script of the page: wraps fetch before any other code runs
_MARKER = re.compile(r"@@([A-Z]+)@@")


def render_index(waiting: list[Any], decided: list[Any]) -> str:
    """Render the Media page. All release-derived text is HTML-escaped; blocks with nothing to show are hidden."""
    values = {
        "NWAITING": str(len(waiting)),
        "WAITING": "\n".join(_render_row(r) for r in waiting),
        "WAITINGHIDDEN": "" if waiting else " hidden",
        "DECIDED": "\n".join(_render_row(r) for r in decided),
        "DECIDEDHIDDEN": "" if decided else " hidden",
    }
    return _MARKER.sub(lambda m: values.get(m.group(1), m.group(0)), _PAGE)


# ------------------------------------------------------------------ routes


def _dumps(data: Any) -> str:
    return json.dumps(data, default=str)


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=_dumps)


def _error(message: str, status: int) -> web.Response:
    return _json({"ok": False, "error": message}, status)


async def _guarded(what: str, call: Callable[[], Awaitable[Any]]) -> web.Response:
    """Run ``call`` and map exceptions to HTTP errors (ValueError 400, KeyError/FileNotFoundError 404)."""
    try:
        return _json(await call())
    except ValueError as exc:
        return _error(str(exc) or "invalid request", 400)
    except KeyError as exc:
        return _error(f"not found: {exc.args[0] if exc.args else ''}", 404)
    except FileNotFoundError:
        return _error("not found", 404)
    except Exception as exc:  # noqa: BLE001
        log.exception("%s failed", what)
        return _error(str(exc) or type(exc).__name__, 500)


async def index(request: web.Request) -> web.Response:
    db = request.app[_CONTROLLER].db
    pending = db.list(["pending"], limit=100)
    decided = db.list(DECIDED_STATUSES, limit=20)
    # Names may contain lone surrogates (undecodable file-name bytes, older rows): never 500.
    body = render_index(pending, decided).encode("utf-8", "replace")
    return web.Response(body=body, content_type="text/html", charset="utf-8")


async def api_list(request: web.Request) -> web.Response:
    raw = request.query.get("status")
    statuses = None
    if raw:
        statuses = [s.strip() for s in raw.split(",") if s.strip()]
        bad = [s for s in statuses if s not in STATUSES]
        if bad:
            return web.json_response({"ok": False, "error": f"unknown status: {', '.join(bad)}"}, status=400)
    releases = request.app[_CONTROLLER].db.list(statuses, limit=100)
    return web.json_response([_release_dict(r) for r in releases])


def _decision(action: str):
    async def handler(request: web.Request) -> web.Response:
        controller = request.app[_CONTROLLER]
        release_id = request.match_info["id"]
        try:
            release = await _maybe_await(getattr(controller, action)(release_id))
        except KeyError:
            return web.json_response({"ok": False, "error": f"unknown release {release_id}"}, status=404)
        except ValueError as exc:  # pipeline.InvalidState
            return web.json_response({"ok": False, "error": str(exc)}, status=409)
        except NoSpaceError as exc:  # the copy into the library would not fit; nothing was changed
            return web.json_response(
                {"ok": False, "error": f"not enough free space to move the release into the library: {exc}"},
                status=507,
            )
        except Exception as exc:
            log.exception("%s failed for %s", action, release_id)
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
        return web.json_response({"ok": True, "status": release.status})

    return handler


async def api_status(request: web.Request) -> web.Response:
    controller = request.app[_CONTROLLER]
    # status_async probes the free space off the event loop (bounded); older controllers lack it
    status = getattr(controller, "status_async", None) or controller.status

    async def call() -> Any:
        data = await _maybe_await(status())
        if isinstance(data, dict) and "releases_rev" not in data:
            data["releases_rev"] = _releases_rev(controller)
            data["status_rev"] = _releases_rev(controller, errors=False)
        return data

    return await _guarded("status", call)


def _releases_rev(controller: Any, errors: bool = True) -> int | None:
    """A number that changes with every change of the newest releases (a new one, another state). The page lists
    'Waiting' and 'Recently added' again when it changes, so a release that was handled between two polls shows too."""
    try:
        rows = controller.db.list(None, limit=30)
        rows += controller.db.list(statuses=["pending"], limit=1000)
        return zlib.crc32("|".join(f"{r.id}:{r.status}:{r.error or '' if errors else ''}" for r in rows).encode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - the page then falls back to the waiting count
        return None


async def api_stop(request: web.Request) -> web.Response:
    controller = request.app[_CONTROLLER]

    async def call() -> dict[str, Any]:
        return {"ok": True, "stopped": bool(await _maybe_await(controller.stop_current()))}

    return await _guarded("stop", call)


async def api_poll(request: web.Request) -> web.Response:
    controller = request.app[_CONTROLLER]
    name = request.match_info["name"]

    async def call() -> dict[str, Any]:
        polled = await _maybe_await(controller.request_poll(name))
        return {"ok": True, "sources": list(polled)}

    return await _guarded("poll request", call)


async def api_library(request: web.Request) -> web.Response:
    controller = request.app[_CONTROLLER]
    rel = request.query.get("path", "")
    return await _guarded("library listing", lambda: _maybe_await(controller.library_listing(rel)))


async def api_library_delete(request: web.Request) -> web.Response:
    controller = request.app[_CONTROLLER]
    # JSON only: a cross-site form post cannot send this content type without a preflight.
    if request.content_type != "application/json":
        return _error("expected a JSON body", 400)
    try:
        body = await request.json()
    except ValueError:
        return _error("invalid JSON body", 400)
    rel = body.get("path") if isinstance(body, dict) else None
    if not isinstance(rel, str):
        return _error("'path' must be a string", 400)
    return await _guarded("library delete", lambda: _maybe_await(controller.delete_library_path(rel)))


async def api_confirm_empty(request: web.Request) -> web.Response:
    controller = request.app[_CONTROLLER]
    return await _guarded("confirm empty library", lambda: _maybe_await(controller.confirm_empty_library()))


def _publish_trips(controller: Any) -> None:
    """Publish the trip sensors again after a trip was deleted on the Trips page (as DELETE on the sync API does).
    The publisher belongs to the sync server; the controller knows that server through its ``sync_status``."""
    server = getattr(getattr(controller, "sync_status", None), "__self__", None)
    publisher = getattr(controller, "trip_publisher", None) or getattr(server, "publisher", None)
    if publisher is not None:
        publisher.publish_soon()


def create_app(controller: Any, regions: Any = None, chargers: Any = None, map_updates: Any = None,
               handover: Any = None) -> web.Application:
    """Build the aiohttp application serving the ingress UI (``regions``: the RegionManager of the Maps and data page)."""
    app = web.Application(middlewares=[ip_middleware, json_errors_middleware])
    app[_CONTROLLER] = controller
    app.router.add_get("/", index)
    app.router.add_get("/ping", ping)
    app.router.add_get("/api/releases", api_list)
    app.router.add_post("/api/releases/{id}/approve", _decision("approve"))
    app.router.add_post("/api/releases/{id}/decline", _decision("decline"))
    app.router.add_get("/api/status", api_status)
    app.router.add_post("/api/stop", api_stop)
    app.router.add_post("/api/sources/{name}/poll", api_poll)
    app.router.add_get("/api/library", api_library)
    app.router.add_post("/api/library/delete", api_library_delete)
    app.router.add_post("/api/sync/confirm-empty", api_confirm_empty)
    register_trip_pages(app, lambda: controller.db, on_change=lambda: _publish_trips(controller))
    register_vehicle_pages(app, lambda: controller.db)
    register_feed_pages(app, controller)
    register_region_pages(app, regions, chargers, map_updates, handover)
    register_browser_pages(app, controller)
    return app
