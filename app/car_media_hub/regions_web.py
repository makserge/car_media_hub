"""The **Maps and data** page of the ingress UI and its admin API.

Everything lives below ``/regions`` (the page) and ``/regions/api/...``. Like the other admin POSTs, the API is only
reachable through ingress (``ip_middleware``) and needs the header ``X-Requested-With: car-media-hub`` (a cross-site
form cannot send it without a preflight), a JSON body where there is one, and no cross-site ``Sec-Fetch-Site`` / foreign
``Origin``. All URLs in the page are relative (it lives under the ingress path). Text from manifests is only put into
the page with ``textContent`` and never into markup.
"""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from aiohttp import web

from .build_info import build_info, footer_text
from .handover import HandoverError
from .om_maps import parse_version
from .regions import FILE_NAMES, RegionError, RegionManager
from .trips_web import _page

log = logging.getLogger(__name__)

_MANAGER = web.AppKey("regions_web_manager", object)
_CHARGERS = web.AppKey("regions_web_chargers", object)
_UPDATES = web.AppKey("regions_web_map_updates", object)
_HANDOVER = web.AppKey("regions_web_handover", object)
HEADER = "car-media-hub"
UPLOAD_CHUNK = 1 << 20


def _json(payload: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


def _fail(message: str, status: int) -> web.Response:
    return _json({"ok": False, "error": message}, status)


def _hostname(netloc: str) -> str:
    try:
        return (urlsplit("//" + netloc).hostname or "").lower()
    except ValueError:
        return ""


def check_admin_request(request: web.Request, *, json_body: bool = True) -> web.Response | None:
    """None when the request may change something, else the refusing response."""
    if request.headers.get("X-Requested-With") != HEADER:
        return _fail("expected a request from the page", 400)
    if json_body and request.content_type != "application/json":
        return _fail("expected a JSON body", 400)
    site = request.headers.get("Sec-Fetch-Site")
    if site == "cross-site":
        return _fail("cross-site requests are refused", 403)
    origin = request.headers.get("Origin")
    if origin and site not in ("same-origin", "same-site"):  # an old browser: compare the host names
        wanted = _hostname(urlsplit(origin).netloc)
        known = {_hostname(request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()), _hostname(request.host or "")}
        if wanted and wanted not in known:
            return _fail("the Origin of the request does not match", 403)
    return None


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError:
        raise RegionError("invalid JSON body") from None
    if not isinstance(data, dict):
        raise RegionError("the body must be a JSON object")
    return data


def _manager(request: web.Request) -> RegionManager:
    manager = request.app.get(_MANAGER)
    if manager is None:
        raise RegionError("regions are not available", 503)
    return manager


Handler = Callable[[web.Request, RegionManager], Awaitable[dict[str, Any]]]


def _admin(handler: Handler, *, json_body: bool = True) -> Callable[[web.Request], Awaitable[web.Response]]:
    async def wrapped(request: web.Request) -> web.Response:
        refused = check_admin_request(request, json_body=json_body)
        if refused is not None:
            return refused
        try:
            return _json({"ok": True, **await handler(request, _manager(request))})
        except RegionError as exc:
            return _fail(str(exc), exc.status)
        except Exception:  # noqa: BLE001
            log.exception("Regions page: %s failed", request.path)
            return _fail("internal error (see the add-on log)", 500)

    return wrapped


def _fields(data: dict[str, Any]) -> dict[str, Any]:
    name = data.get("name")
    if name is None:
        name = {"de": data.get("name_de"), "en": data.get("name_en")}
    bounds = data.get("bounds")
    if isinstance(bounds, str):  # "west,south,east,north" typed into a form field
        try:
            bounds = [float(p) for p in bounds.replace(";", ",").split(",") if p.strip()]
        except ValueError:
            raise RegionError("bounds must be four numbers: west, south, east, north") from None
    return {
        "name": name, "bounds": bounds, "version": data.get("version"), "source": data.get("source"),
        "license": data.get("license"), "routingGroup": data.get("routingGroup"),
    }


async def _list(request: web.Request) -> web.Response:
    try:
        chargers, checker = request.app.get(_CHARGERS), request.app.get(_UPDATES)
        overview = await _manager(request).overview()
        if checker is not None:
            known = await checker.state()
            for region in overview["regions"]:
                for f in region["files"]:
                    f["source"] = known.get(region["id"], {}).get(f["kind"])  # None: not imported from an address
        overview["om"] = await _manager(request).om.overview()
        handover = request.app.get(_HANDOVER)
        overview["handover"] = await asyncio.to_thread(handover.status) if handover is not None else None
        return _json({"ok": True, **overview, "build": build_info(),
                      "chargers": chargers.status() if chargers is not None else None})
    except RegionError as exc:
        return _fail(str(exc), exc.status)


async def _rescan(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    await manager.rescan()
    return {}


async def _chargers_refresh(request: web.Request) -> web.Response:
    refused = check_admin_request(request, json_body=False)
    if refused is not None:
        return refused
    chargers = request.app.get(_CHARGERS)
    if chargers is None:
        return _fail("the charger refresh is not available", 503)
    started = chargers.trigger()
    return _json({"ok": True, "started": started, "chargers": chargers.status()})


async def _create(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    data = await _body(request)
    manifest = await manager.create_region(str(data.get("id", "")), _fields(data))
    return {"manifest": manifest}


async def _edit(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    manifest = await manager.update_manifest(request.match_info["id"], _fields(await _body(request)))
    return {"manifest": manifest}


async def _delete(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    await manager.delete_region(request.match_info["id"])
    return {}


async def _delete_file(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    await manager.delete_file(request.match_info["id"], request.match_info["kind"])
    return {}


async def _upload(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    size = await manager.save_upload(
        request.match_info["id"], request.match_info["kind"], request.content.iter_chunked(UPLOAD_CHUNK), request.content_length)
    return {"size": size}


async def _import(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    data = await _body(request)
    task = manager.start_import(
        request.match_info["id"], str(data.get("kind", "")), data.get("url"), str(data.get("sha256") or ""))
    return {"task": task.public()}


async def _check_updates(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    """Look now for newer map files and a newer charger register; nothing is downloaded."""
    checker, chargers = request.app.get(_UPDATES), request.app.get(_CHARGERS)
    maps = await checker.check() if checker is not None else 0
    charger_error = None
    if chargers is not None:
        busy = chargers.status().get("running")  # then nothing is looked at: an old error is not a new one
        state = await chargers.check()
        if not busy:
            charger_error = state.get("checkError")
    if manager is not None and await asyncio.to_thread(manager.om.used):
        await manager.om.check_newest()
    return {"maps": maps, "failed": checker.failed if checker is not None else 0, "chargerError": charger_error}


async def _update_file(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    """Download the newer version of an imported file (the address is the add-on's record, not the request's)."""
    checker = request.app.get(_UPDATES)
    if checker is None:
        raise RegionError("update checks are not available", 404)
    region_id, kind = request.match_info["id"], request.match_info["kind"]
    address = await asyncio.to_thread(checker.address, region_id, kind)
    return {"task": manager.start_import(region_id, kind, address).public()}


async def _discard_part(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    await manager.discard_part(request.match_info["id"], request.match_info["kind"])
    return {}


async def _forget(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    await manager.forget_device(request.match_info["did"])
    return {}


async def _forget_all(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    return {"forgotten": await manager.forget_all_devices()}


async def _cancel(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    return {"cancelled": manager.cancel_task(request.match_info["tid"])}


async def _wanted(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    data = await _body(request)
    want = await manager.set_wanted(request.match_info["id"], data.get("wanted"), data.get("by"))
    return {"wanted": want["wanted"], "wantedAt": want["wantedAt"]}


async def _install_many(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    """``{"ids": [...]}`` (in this order) or ``{"all": true}``: several install requests accepted at once."""
    data = await _body(request)
    if data.get("all") is True:
        return {"requested": await manager.install_all(data.get("by"))}
    return {"requested": await manager.set_wanted_many(data.get("ids"), data.get("by"))}


async def _remove(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    data = await _body(request)
    want = await manager.request_remove(request.match_info["id"], data.get("by"))
    return {"removeRequested": want["removeRequested"], "removeAt": want["removeAt"]}


def _om_version(value: Any) -> int:
    version = parse_version(value)
    if version is None:
        raise RegionError("the version must be six digits (yymmdd), for example 261202")
    return version


async def _om_countries(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    known = await manager.om.ensure_countries(_om_version(request.match_info["version"]))
    return {"countries": [{"id": c, **v} for c, v in sorted(known.items())]}


async def _om_assign(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    data = await _body(request)
    version = _om_version(data["version"]) if data.get("version") else None
    return {"countries": await manager.om.assign(request.match_info["id"], data.get("countries"), version)}


async def _om_download(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    data = await _body(request)
    region = str(data["region"]) if data.get("region") else None
    return {"queued": await manager.om.download(_om_version(request.match_info["version"]), region)}


async def _om_cancel(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    return {"cancelled": await manager.om.cancel()}


async def _om_delete(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    await manager.om.delete_version(_om_version(request.match_info["version"]))
    return {}


async def _om_upload(request: web.Request, manager: RegionManager) -> dict[str, Any]:
    size = await manager.om.save_upload(
        _om_version(request.match_info["version"]), request.match_info["name"],
        request.content.iter_chunked(UPLOAD_CHUNK), request.content_length)
    return {"size": size}


def _handover(action: str) -> Callable[[web.Request], Awaitable[web.Response]]:
    """``prepare``, ``discard`` or ``accept`` of :class:`car_media_hub.handover.Handover`."""
    async def handler(request: web.Request, manager: RegionManager) -> dict[str, Any]:
        handover = request.app.get(_HANDOVER)
        if handover is None:
            raise RegionError("not available", 503)
        try:
            return {"handover": await asyncio.to_thread(getattr(handover, action))}
        except HandoverError as exc:
            raise RegionError(str(exc), 409) from exc
    return _admin(handler)


async def _page_handler(request: web.Request) -> web.Response:
    footer = f'<p class="sub" id="build" style="color:gray;font-size:.75rem">{html.escape(footer_text(build_info()))}</p>'
    body = _page("Maps and data", "./", "regions", _BODY + footer, head=f"<style>{_REGION_CSS}</style>", scripts=f"<script>{_JS}</script>")
    return web.Response(body=body.encode("utf-8"), content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "no-store"})


def register_region_pages(app: web.Application, manager: RegionManager | None, chargers: Any = None,
                          map_updates: Any = None, handover: Any = None) -> None:
    if handover is not None:
        app[_HANDOVER] = handover
    if manager is not None:
        app[_MANAGER] = manager
    if chargers is not None:
        app[_CHARGERS] = chargers
    if map_updates is not None:
        app[_UPDATES] = map_updates
    r = app.router
    r.add_get("/regions", _page_handler)
    r.add_get("/regions/api/list", _list)
    r.add_post("/regions/api/rescan", _admin(_rescan))
    r.add_post("/regions/api/chargers/refresh", _chargers_refresh)
    r.add_post("/regions/api/updates/check", _admin(_check_updates))
    r.add_post("/regions/api/{id}/files/{kind}/update", _admin(_update_file))
    r.add_post("/regions/api/devices/forget-all", _admin(_forget_all))
    r.add_post("/regions/api/devices/{did}/forget", _admin(_forget))
    r.add_post("/regions/api/create", _admin(_create))
    r.add_post("/regions/api/{id}/manifest", _admin(_edit))
    r.add_post("/regions/api/{id}/delete", _admin(_delete))
    r.add_post("/regions/api/install", _admin(_install_many))
    r.add_post("/regions/api/{id}/wanted", _admin(_wanted))
    r.add_post("/regions/api/{id}/remove", _admin(_remove))
    r.add_post("/regions/api/{id}/files/{kind}/delete", _admin(_delete_file))
    r.add_put("/regions/api/{id}/upload/{kind}", _admin(_upload, json_body=False))
    r.add_post("/regions/api/{id}/parts/{kind}/discard", _admin(_discard_part))
    r.add_post("/regions/api/{id}/import", _admin(_import))
    r.add_post("/regions/api/tasks/{tid}/cancel", _admin(_cancel))
    r.add_post("/regions/api/{id}/om", _admin(_om_assign))
    for action in ("prepare", "discard", "accept"):
        r.add_post(f"/regions/api/handover/{action}", _handover(action))
    r.add_post("/regions/api/om/cancel", _admin(_om_cancel))
    r.add_post("/regions/api/om/{version}/countries", _admin(_om_countries))
    r.add_post("/regions/api/om/{version}/download", _admin(_om_download))
    r.add_post("/regions/api/om/{version}/delete", _admin(_om_delete))
    r.add_put("/regions/api/om/{version}/upload/{name}", _admin(_om_upload, json_body=False))


_REGION_CSS = """
.rlist{background:var(--card);border-radius:10px;padding:2px 12px;margin:8px 0;box-shadow:0 1px 2px rgba(0,0,0,.15)}
.rlist .empty{padding:8px 0;margin:0}
.rg{border-top:1px solid var(--line)}.rg:first-child{border-top:0}
.rg>summary{display:flex;flex-wrap:wrap;align-items:center;gap:3px 8px;padding:5px 0;cursor:pointer;list-style:none;min-height:38px}
.rg>summary::-webkit-details-marker{display:none}
.rg>summary::before{content:'▸';color:var(--mute)}.rg[open]>summary::before{content:'▾'}
.rg .nm{font-weight:600;flex:1 1 0;min-width:40%;word-break:break-word}
.pill{font-size:.72rem;padding:2px 8px;border-radius:9px;white-space:nowrap;border:1px solid var(--line);color:var(--mute)}
.pill.ok{background:var(--okbg);color:#fff;border-color:transparent}.pill.info{background:var(--btn);color:#fff;border-color:transparent}
.pill.warn{background:var(--warnbd);color:#fff;border-color:transparent}.pill.bad{background:var(--badbg);color:#fff;border-color:transparent}
.pill.upd{border-color:var(--ok);color:var(--ok);font-weight:600}
.rg .body{padding:0 0 4px 14px}.rg .body:last-child{padding-bottom:10px}
.meta{font-size:.8rem;color:var(--mute);word-break:break-word;margin:2px 0}
.frow{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;padding:5px 0;border-top:1px dashed var(--line);font-size:.85rem}
.rlist>.frow:first-child{border-top:0}
.frow .st{flex:1 1 160px;min-width:0;word-break:break-word}
.frow .url{flex:1 1 100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.car{margin:6px 0;padding:2px 8px;border-left:3px solid var(--line);font-size:.85rem}
.car .ln{margin:2px 0;word-break:break-word}
.btns{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.form{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:6px 12px;margin:6px 0}
.form label{display:flex;flex-direction:column;font-size:.75rem;gap:2px;color:var(--mute)}
input:not([type]),input[type=url],input[type=search]{font:inherit;font-size:.9rem;padding:6px 8px;min-height:34px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg);max-width:100%;min-width:0}
#rfilter{flex:1 1 140px}
body{max-width:940px}
#regions{padding:0;overflow-x:auto}
#rempty{padding:8px 12px}
.rt th{font-size:.78rem;color:var(--mute);padding:2px 8px}
button.sort{border:0;background:none;padding:4px 0;min-height:28px;font-size:inherit;font-weight:600;color:inherit}
.rr{cursor:pointer}.rr td{padding:2px 8px;vertical-align:middle}
.rr:hover td,.rr.open td{background:rgba(128,128,128,.08)}.rr.open td{border-bottom-color:transparent}
/* one line per region: the name takes what the other columns leave and is cut with an ellipsis */
td.nmc{width:100%;max-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.nmc .nm{font-weight:600}
button.x.tw{padding:0 6px 0 0;min-width:18px;min-height:24px;color:var(--mute)}
.rr .pill{margin-right:4px}
.fk{font-size:.72rem;font-weight:600;margin-right:5px;color:var(--mute);opacity:.5;text-decoration:line-through}
.fk.on{opacity:1;text-decoration:none;color:var(--fg)}.fk.busy{opacity:1;text-decoration:none;font-style:italic}
td.act{text-align:right}td.act button{margin-left:4px}
button.sm{min-height:24px;padding:1px 8px;font-size:.8rem}
.rd>td{white-space:normal;padding:4px 12px 10px 32px;background:rgba(128,128,128,.05)}
.rd .body{padding:0 0 4px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
button.chip{font-size:.8rem;padding:3px 10px;min-height:30px;border-radius:15px;white-space:nowrap}
button.chip[aria-pressed=true]{background:var(--btn);color:#fff;border-color:transparent}
/* a narrower window (the Home Assistant sidebar takes its share): the columns the open row repeats go first */
@media(max-width:900px){.rt th:nth-child(2),.rr>td:nth-child(2){display:none}}
@media(max-width:600px){.rt th:nth-child(4),.rr>td:nth-child(4){display:none}td.nmc{min-width:110px}}
@media(max-width:640px){.chips{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none}}
.acts{display:flex;flex-wrap:wrap;gap:4px 20px;align-items:center}.acts>.sec[open]{flex-basis:100%}.acts>.btns{margin-left:auto}
.frow .fn{min-width:56px}.frow .fz{min-width:70px}
.rd .frow{padding:2px 0}.rd .frow button{min-height:24px;padding:1px 8px;font-size:.8rem}
.sec{margin:4px 0}.sec>summary{cursor:pointer;font-size:.9rem;padding:6px 0}
.dev{font-size:.8rem}.dev td,.dev th{padding:3px 8px}
.scroll{overflow-x:auto}
.prog{width:120px;height:8px;vertical-align:middle}
.err{color:var(--bad);font-size:.85rem;word-break:break-word}.okmsg{color:var(--ok);font-size:.85rem;word-break:break-word}
button.x{border:0;background:none;color:inherit;padding:0 8px;min-height:28px;font-size:1rem;line-height:1}
#build{margin:8px 0 0}
"""

_BODY = """
<div class="tools"><button id="rescan" title="Look for region folders that were copied by hand">Rescan</button><button id="checkupd" title="Look for newer map files and a newer charger register; nothing is downloaded">Check for updates</button><button id="installall" title="Request the install of every region that has a map; the car app installs one region at a time, ordered by region id">Install all</button><input type="search" id="rfilter" placeholder="Filter regions" aria-label="Filter the regions" hidden></div>
<div class="sub" id="status"></div>
<div id="problem" class="err"></div><div id="topmsg"></div>
<div class="chips" id="chips" hidden></div>
<div class="rlist" id="tasks" hidden></div>
<div class="rlist" id="regions"><p class="empty" id="rempty">Loading...</p><table class="rt" id="rtable" hidden><thead><tr id="rhead"></tr></thead><tbody id="rbody"></tbody></table></div>
<div class="rlist" id="chargers"><details class="rg"><summary><span class="nm">Charger database</span><span id="ch-sum" class="sub"></span><span id="ch-new" class="pill"></span><span id="ch-bad" class="pill bad" hidden>problem</span><button id="ch-refresh" title="Download the Bundesnetzagentur register now and rebuild the charger database for the car app">Download</button></summary>
<div class="body"><div id="ch-line" class="meta"></div><div id="ch-err" class="err"></div></div></details></div>
<div class="rlist"><details class="rg" id="ombox"><summary><span class="nm">Organic Maps files</span><span id="om-sum" class="sub"></span></summary>
<div class="body"><p class="sub">Map files (.mwm) for the car app, shared by all regions. Choose the files of a region in its row, then download them here. Map data &copy; <a href="https://www.openstreetmap.org/copyright" rel="noreferrer" target="_blank">OpenStreetMap</a> and <a href="https://organicmaps.app" rel="noreferrer" target="_blank">Organic Maps</a>.</p>
<div id="om-info" class="meta"></div>
<div class="frow"><label>Version <input id="om-version" size="8" inputmode="numeric"></label><button id="om-download" title="World, WorldCoasts and the files chosen for the regions">Download version</button><button id="om-upload" title="For a host without internet: countries.json of the version first, then the .mwm files">Upload file...</button><button id="om-cancel" hidden>Cancel downloads</button></div>
<div id="om-msg"></div><div id="om-jobs"></div><div id="om-versions"></div></div></details></div>
<input type="file" id="om-file" accept=".mwm,.json" hidden>
<datalist id="om-list"></datalist>
<div class="rlist"><details class="rg" id="devbox"><summary><span class="nm">Car app devices</span><span id="devcount" class="sub"></span></summary>
<div class="body" id="devices"></div></details>
<details class="rg" id="newbox"><summary><span class="nm">New region</span></summary>
<div class="body"><div class="form">
<label>Id (a-z, 0-9, _ -)<input id="n-id"></label>
<label>Name (English)<input id="n-en"></label>
<label>Name (German)<input id="n-de"></label>
<label>Bounds west,south,east,north<input id="n-bounds" placeholder="11.6,48.8,13.0,50.0"></label>
<label>Version<input id="n-version" placeholder="2026-11"></label>
<label>Routing group (optional)<input id="n-group"></label>
<label>Source<input id="n-source" placeholder="Geofabrik oberpfalz-latest.osm.pbf"></label>
<label>License / attribution<input id="n-license" placeholder="Data (c) OpenStreetMap contributors, ODbL"></label>
</div><button id="create">Create region</button> <div id="create-msg"></div></div></details>
<details class="rg" id="hobox" hidden><summary><span class="nm">Move to another copy of this add-on</span><span id="ho-new" class="pill warn" hidden>data waiting</span></summary>
<div class="body"><p class="sub">For a change from the local add-on to the one installed from GitHub: Home Assistant keeps their data apart.
Trips, the list of music already added and unfinished downloads are copied; the options and the logins of the browser are not. This copy keeps everything.</p>
<div id="ho-line" class="meta"></div><div class="btns"><button id="ho-prepare">Prepare the data</button><button id="ho-accept" hidden>Replace the data of this copy</button><button id="ho-discard" hidden>Delete the prepared data</button></div>
<div id="ho-msg"></div></div></details>
<details class="rg"><summary><span class="nm">How it works</span></summary>
<div class="body"><p class="sub">Offline map regions for the car app. Files are served on the sync API (port 8100, same token) at
<code>/api/regions/catalogue</code>; the app downloads what you enable there. Prepare a pack on a PC
(<code>tools/build_region_pack.py</code>) and copy the folder to <code id="root">the regions folder</code>, or upload and import here.
Folders copied by hand appear after <b>Rescan</b> (automatic every 10 minutes); a file is offered once it has not changed for 30 seconds.
Unfinished uploads and imports older than 24 hours are deleted automatically.</p></div></details></div>
<input type="file" id="upfile" hidden>
"""

_JS = r"""
(function(){
var HDR={'X-Requested-With':'car-media-hub'},timer=null,openForms={},cards=Object.create(null),msgs={},msgEls={},uploads={},upEls={},hiddenTasks={},upTarget=null,loaded=false;
/* The list: a table, one row per region, sorted by a click on a column head; the chips and the search box filter it,
   and a click on a row opens the controls of the region in a row below it. */
var om=null,omList=null,omListVersion=null;
var chipEls={},headEls={},counts=null,flt='all',reveal=null,order=[],sortKey='group',sortDir=1;
var COLS=[['name','Region',''],['group','Group','wide'],['size','Size','n'],['files','Files','wide'],['car','Car',''],['','','']];
try{var saved=JSON.parse(localStorage.getItem('cmh-map-sort')||'null');
if(saved&&COLS.some(function(c){return c[0]&&c[0]===saved.k;})){sortKey=saved.k;sortDir=saved.d===-1?-1:1;}}catch(e){}
function $(id){return document.getElementById(id);}
function el(tag,attrs,text){var e=document.createElement(tag);if(attrs)for(var k in attrs)e.setAttribute(k,attrs[k]);if(text!=null)e.textContent=text;return e;}
function size(n){if(n==null)return'';var u=['B','KB','MB','GB'],i=0;while(n>=1024&&i<3){n/=1024;i++;}return(i?n.toFixed(1):n)+' '+u[i];}
function post(url,body){var h=Object.assign({'Content-Type':'application/json'},HDR);
return fetch(url,{method:'POST',headers:h,body:JSON.stringify(body||{})}).then(function(r){return r.json().catch(function(){return{ok:false,error:'HTTP '+r.status};});},
function(){return{ok:false,error:'no connection to the add-on'};});}
/* Messages live in the page state, not in the cards: the list is drawn again with every poll, and an error must stay
   until it is dismissed or the next action in the same place succeeds. */
function fillMsg(n,key){var m=msgs[key];n.textContent='';n.className=m?(m.ok?'okmsg':'err'):'';if(!m)return;n.appendChild(document.createTextNode(m.text));
if(!m.ok){var x=el('button',{'class':'x',title:'Dismiss','aria-label':'Dismiss'},'\u00d7');x.onclick=function(){setMsg(key,null);};n.appendChild(x);}}
function msgBox(key){var n=el('div');msgEls[key]=n;fillMsg(n,key);return n;}
function setMsg(key,text,ok){if(text)msgs[key]={text:text,ok:!!ok};else delete msgs[key];var n=msgEls[key];if(n)fillMsg(n,key);
if(text&&ok)setTimeout(function(){if(msgs[key]&&msgs[key].ok&&msgs[key].text===text)setMsg(key,null);},6000);}
function done(j,key,okText,after){key=key||'top';if(!j||!j.ok)setMsg(key,(j&&j.error)||'failed');else{setMsg(key,okText||null,true);if(after)after(j);}load();}
function stateText(f){if(!f.present)return'-';if(f.state==='ready')return'ready, sha256 '+f.sha256.slice(0,12)+'...';
if(f.state==='settling')return'waiting for the copy to finish';return(f.transfer&&f.transfer.encoding?'checking ':'hashing ')+Math.round((f.progress||0)*100)+'%';}
function gzText(f){var g=f.transfer;if(!g)return'';var t='';if(g.state==='building')return', storing '+Math.round((g.progress||0)*100)+'%';
t=', stored '+(g.encoding==='gzip'?'gzip ':'as is ')+size(g.size)+(f.size&&g.encoding==='gzip'?' (plain '+size(f.size)+')':'')+(g.parts>1?', '+g.parts+' parts':'');
var p=f.plainCopy;if(p)t+=p.state==='ready'?', plain copy for older apps ready':', preparing a plain copy for an older app '+Math.round((p.progress||0)*100)+'%';return t;}
var DE=/^de/i.test(navigator.language||'');
var T=DE?{moment:'gerade eben',min:function(n){return'vor '+n+' Min.';},h:function(n){return'vor '+n+' Std.';},days:function(n){return'vor '+n+' Tagen';},
paused:function(a,x){return'pausiert – zuletzt gesehen '+a+(x?', '+x:'')+' (läuft weiter, sobald die Auto-App wieder läuft)';},
cancelled:'Installation abgebrochen',cancelWait:function(a){return'Installation abgebrochen (die App hat sich noch nicht gemeldet, zuletzt gesehen '+a+')';},
of:function(a,b){return size(a)+' von '+size(b);},seen:'zuletzt gesehen ',
cancelNote:'Installation abgebrochen: die Auto-App beendet sie beim nächsten Melden; fertige Dateien bleiben.',
count:function(n,m){return n+' von '+m+' Geräten installiert';},
pos:function(n){return'Platz '+n+' in der Warteschlange';},
doneLine:function(n,m){return'Auf der Auto-App installiert ('+n+' von '+m+' Geräten)';},
updLine:function(n){return'Update ausstehend ('+T.pos(n)+')';},cancelReq:'Anfrage zurücknehmen',
updDev:function(n){return'Update ausstehend'+(n?' ('+T.pos(n)+')':'');},older:'ältere Datei',
waitShared:function(a,b){return'wartet auf die gemeinsame Routing-Datei ('+a+' von '+b+' geladen)';},mn:'Min.',hr:'Std.',
left:function(m){return'noch ca. '+m;},starts:function(m,p){return'wartet'+(p?' (Platz '+p+')':'')+', startet in ca. '+m+' (nach den vorherigen)';},
sum:function(n,m,g,r){return'alle '+n+' Regionen in der Warteschlange: etwa '+m+' ('+g+' übrig bei '+r+')';},
measuring:'misst die Geschwindigkeit …',idleSum:'nichts zu installieren',pausedSum:'pausiert',
note:'Schätzung, hängt vom WLAN ab und davon, dass das Auto wach ist.',run:'läuft: ',queue:'wartet: ',nothing:'keine Installationen offen',installAll:'Alle Regionen mit Karte zur Installation anfordern?'}:
{moment:'a moment ago',min:function(n){return n+' min ago';},h:function(n){return n+' h ago';},days:function(n){return n+' days ago';},
paused:function(a,x){return'paused — last seen '+a+(x?', '+x:'')+' (continues when the car app runs again)';},
cancelled:'install cancelled',cancelWait:function(a){return'install cancelled (the app has not checked in yet, last seen '+a+')';},
of:function(a,b){return size(a)+' of '+size(b);},seen:'last seen ',
cancelNote:'Install cancelled: the car app stops it the next time it checks in; completed files stay.',
count:function(n,m){return n+' of '+m+' devices installed';},
pos:function(n){return'queue position '+n;},
doneLine:function(n,m){return'Installed on the car app ('+n+' of '+m+' devices)';},
updLine:function(n){return'Update pending ('+T.pos(n)+')';},cancelReq:'Cancel request',
updDev:function(n){return'update pending'+(n?' ('+T.pos(n)+')':'');},older:'older file',
waitShared:function(a,b){return'waiting for the shared routing file ('+a+' of '+b+' done)';},mn:'min',hr:'h',
left:function(m){return'about '+m+' left';},starts:function(m,p){return'queued'+(p?' ('+T.pos(p)+')':'')+', ~'+m+' after the ones before';},
sum:function(n,m,g,r){return'all '+n+' queued regions: about '+m+' ('+g+' left at '+r+')';},
measuring:'measuring…',idleSum:'nothing to install',pausedSum:'paused',
note:'Estimate, depends on Wi-Fi and the car being awake.',run:'running: ',queue:'queued: ',nothing:'no installs pending',installAll:'Request the install of every region that has a map?'};
function dur(m){if(m<120)return m+' '+T.mn;var h=Math.floor(m/60),r=m%60;return h+' '+T.hr+(r?' '+r+' '+T.mn:'');}
function ago(s){if(s<90)return T.moment;if(s<5400)return T.min(Math.round(s/60));if(s<172800)return T.h(Math.round(s/3600));return T.days(Math.round(s/86400));}
function devName(d){return d.name||d.deviceId.slice(0,8);}
function devLine(r,d){var e=null;d.regions.forEach(function(x){if(x.id===r.id)e=x;});var who=devName(d)+': ';
var wait='waiting for the app to check in (last seen '+ago(d.ageSeconds)+')';
if(!e)return r.wanted||r.removeRequested?who+wait:null;
var ph=e.phase||e.state,part=e.totalBytes?T.of(e.doneBytes||0,e.totalBytes):'';
if(ph==='cancelled')return who+(e.cancelAcknowledged?T.cancelled:T.cancelWait(ago(e.ageSeconds)));
if(ph==='paused')return who+T.paused(ago(e.ageSeconds),part);
if(e.state==='installed')return who+'installed'+(e.version?' '+e.version:'')+(e.outdated?', '+T.older:'')+(e.om?', Organic Maps '+e.om.version:'')+(e.updatePending?', '+T.updDev(e.queuePosition):'');
if(e.state==='downloading'&&e.waitingForShared&&e.sharedRouting)return who+T.waitShared(size(e.sharedRouting.doneBytes),size(e.sharedRouting.bytes));
if(e.state==='downloading'){var x=[];if(e.totalBytes)x.push(T.of(e.doneBytes||0,e.totalBytes));
if(e.bytesPerSecond)x.push(size(e.bytesPerSecond)+'/s');if(e.etaMinutes)x.push(T.left(dur(e.etaMinutes)));
return who+'downloading '+Math.round(e.progress)+' %'+(x.length?' ('+x.join(', ')+')':'');}
if(e.state==='queued')return who+(e.startsInSeconds!=null&&e.queuePosition?T.starts(dur(Math.max(1,Math.round(e.startsInSeconds/60))),e.queuePosition):'queued'+(e.queuePosition?' ('+T.pos(e.queuePosition)+')':''));
if(e.state==='failed')return who+'failed'+(e.message?': '+e.message:'');
if(r.wanted)return who+wait;
if(r.removeRequested)return who+(e.state==='removed'?'removed':'not installed')+' (last seen '+ago(d.ageSeconds)+')';
return null;}
function busyFile(f){return f.busy||f.state==='hashing'||f.state==='settling'||(f.transfer&&f.transfer.state==='building')||(f.plainCopy&&f.plainCopy.state==='preparing');}
function busyRegion(r){return r.files.some(function(f){return busyFile(f)||uploads[r.id+'/'+f.kind];})||(r.parts||[]).some(function(p){return p.running;});}
function hasUpdate(r){return r.files.some(function(f){return f.source&&f.source.update&&!f.busy;});}
/* the state on the car in two or three words, for the closed row */
function carState(r,devs){if(r.removeRequested)return['removal requested','warn'];
var dl=null,inst=0,old=false,failed=false;devs.forEach(function(d){d.regions.forEach(function(x){if(x.id!==r.id)return;if(x.state==='installed')inst++;if(x.outdated)old=true;
if(x.state==='downloading')dl=x;if(x.state==='failed')failed=true;});});
if(dl&&r.wanted)return['installing '+Math.round(dl.progress||0)+' %','info'];
if(r.done)return['on the car','ok'];
if(r.wanted)return[failed?'install failed':r.updatePending?'update pending':'install requested'+(r.installOrder?' (#'+r.installOrder+')':''),failed?'bad':'info'];
if(r.cancelled)return['install cancelled',''];
if(old)return[T.older,'warn'];
if(inst)return['on the car','ok'];
return[r.hasMap?'not on the car':'no map file',''];}
/* what the chips, the group heads and the closed row need to know about a region */
function info(r,devs){var cs=carState(r,devs),work=busyRegion(r),bad=!!(r.manifestProblem||r.problems.length||r.files.some(function(f){return f.source&&f.source.error;}));
['car','file','imp','ed','del'].forEach(function(k){var x=msgs[r.id+':'+k];if(x&&!x.ok)bad=true;});
var inst=devs.some(function(d){return d.regions.some(function(x){return x.id===r.id&&x.state==='installed';});});
return{cs:cs,work:work,bad:bad,inst:inst,upd:hasUpdate(r),car:cs[1]==='ok',off:cs[1]==='',run:work||cs[1]==='info'||!!r.removeRequested,
att:bad||cs[1]==='bad'||(cs[1]==='warn'&&!r.removeRequested)};}
/* the state in the closed row: a word or less; "not on the car" says nothing, the Install button does */
function shortState(r,cs){if(r.removeRequested)return'removing';if(cs[1]==='ok')return'\u2713';if(cs[1]==='info')return/\d+ %/.test(cs[0])?cs[0].match(/\d+ %/)[0]:r.updatePending?'pending':'queued'+(r.installOrder?' #'+r.installOrder:'');
if(cs[1]==='bad')return'failed';if(cs[1]==='warn')return'old';if(r.cancelled)return'cancelled';return r.hasMap?'':'no map';}
function cell(tr,cls){var td=el('td',cls?{'class':cls}:null);tr.appendChild(td);return td;}
/* an action of a closed row: a refusal opens the row, where the message is */
function rowDone(c,j,key,okText){if(!j||!j.ok)toggle(c,true);done(j,key,okText);}
function updateAll(c){var r=c._r,id=encodeURIComponent(r.id),list=r.files.filter(function(f){return f.source&&f.source.update&&!f.busy;});
(function next(j){if((j&&!j.ok)||!list.length){rowDone(c,j,r.id+':file','Download of the update started');return;}
post('regions/api/'+id+'/files/'+list.shift().kind+'/update').then(next);})(null);}
function fillRow(c){var r=c._r,m=r.manifest,i=c._i,tr=c.tr,id=encodeURIComponent(r.id),key=r.id+':car',td,b;tr.textContent='';
td=cell(tr,'nmc');b=el('button',{'class':'x tw',type:'button','aria-expanded':c.open?'true':'false','aria-label':'Details of '+r.id},c.open?'\u25be':'\u25b8');
b.onclick=function(){toggle(c);};td.appendChild(b);td.appendChild(el('span',{'class':'nm'},m.name.en));
td.title=m.name.en+(m.name.de&&m.name.de!==m.name.en?' / '+m.name.de:'')+(m.version?' \u00b7 version '+m.version:'');
cell(tr,'wide').textContent=m.routingGroup||'';cell(tr,'n').textContent=size(r.totalBytes);
td=cell(tr,'wide');r.files.forEach(function(f){var up=uploads[r.id+'/'+f.kind],busy=up||busyFile(f);
td.appendChild(el('span',{'class':'fk'+(busy?' busy':f.present?' on':''),title:f.kind+': '+(up?'uploading':f.present?stateText(f)+' \u00b7 '+size(f.size):'no file')},f.kind.charAt(0).toUpperCase()+(busy?'\u2026':'')));});
td=cell(tr);var s=shortState(r,i.cs);if(s)td.appendChild(el('span',{'class':'pill '+i.cs[1],title:i.cs[0]},s));
if(i.work)td.appendChild(el('span',{'class':'pill',title:'working\u2026'},'\u2026'));
if(i.bad)td.appendChild(el('span',{'class':'pill bad',title:'problem: open the row'},'!'));
td=cell(tr,'act');
if(i.upd){b=el('button',{'class':'sm',type:'button',title:'Download the newer file found at the address it was imported from'},'Update');
b.onclick=function(){this.disabled=true;updateAll(c);};td.appendChild(b);}
/* a region that is on the car only offers Remove here; "cancel request" stays in the open row */
if(!r.done&&(r.wanted||r.hasMap)){b=el('button',{'class':'sm',type:'button',title:r.wanted?'Cancel install':'Install on car app'},r.wanted?'Cancel':'Install');
b.onclick=function(){this.disabled=true;post('regions/api/'+id+'/wanted',{wanted:!r.wanted}).then(function(j){rowDone(c,j,key);});};td.appendChild(b);}
if(i.inst&&!r.removeRequested){b=el('button',{'class':'sm',type:'button',title:'Remove from car app'},'Remove');
b.onclick=function(){if(confirm('Ask the car app to remove the region '+r.id+'? The files stay on the add-on.'))post('regions/api/'+id+'/remove').then(function(j){rowDone(c,j,key,'Removal requested');});};td.appendChild(b);}}
/* What is going on between this region and the car; null when there is nothing to say (the row has the buttons). */
function carBox(r,devs){if(r.done&&!r.removeRequested)return null;
var lines=[];devs.forEach(function(d){var t=devLine(r,d);if(t)lines.push(t);});
if(r.removeRequested)lines.unshift('Removal from the car app requested; the app removes it the next time it checks in.');
else if(r.wanted&&r.updatePending)lines.unshift(T.updLine(r.installOrder));
else if(r.wanted&&!r.ready)lines.unshift('Still hashing: offered to the app when ready.');
else if(r.wanted&&!devs.length)lines.unshift('No car app has checked in yet.');
else if(r.cancelled)lines.unshift(T.cancelNote);
if(!lines.length)return null;var box=el('div',{'class':'car'});lines.forEach(function(t){box.appendChild(el('div',{'class':'ln'},t));});return box;}
function queueText(d){var t=[];if(d.running)t.push(T.run+d.running);
if(d.queue&&d.queue.length)t.push(T.queue+d.queue.map(function(q){return q.position+'. '+q.id;}).join(', '));return t.length?t.join('; '):T.nothing;}
function deviceTable(devs){var box=$('devices');box.textContent='';$('devcount').textContent=devs.length?'('+devs.length+')':'none yet';
if(!devs.length){box.appendChild(el('p',{'class':'sub'},'No car app has reported yet.'));return;}
var wrap=el('div',{'class':'scroll'}),t=el('table',{'class':'dev'}),hd=el('tr');['Name','Last seen','App version','Device id','Install',''].forEach(function(h){hd.appendChild(el('th',null,h));});t.appendChild(hd);
devs.forEach(function(d){var tr=el('tr');[devName(d),ago(d.ageSeconds)+' ('+d.lastSeen.slice(0,16).replace('T',' ')+' UTC)',d.appVersion||'-',d.deviceId.slice(0,8)+'...',queueText(d)].forEach(function(x){tr.appendChild(el('td',null,x));});
var td=el('td'),fb=el('button',null,'Forget');fb.title='Remove this device from the list (it appears again when the app reports)';
fb.onclick=function(){if(confirm('Forget the device '+devName(d)+'? It is listed again the next time the app reports.'))post('regions/api/devices/'+encodeURIComponent(d.deviceId)+'/forget').then(function(j){done(j);});};
td.appendChild(fb);tr.appendChild(td);t.appendChild(tr);});
wrap.appendChild(t);box.appendChild(wrap);devs.forEach(function(d){var s=d.estimate;if(!s||s.state==='idle')return;
var txt=devName(d)+': '+(s.state==='eta'?T.sum(s.count,dur(s.etaMinutes),size(s.bytesLeft),size(s.bytesPerSecond)+'/s'):s.state==='measuring'?T.measuring:T.pausedSum)+(s.state==='eta'||s.state==='measuring'?' — '+T.note:'');
box.appendChild(el('div',{'class':'ln sub'},txt));});
var bt=el('div',{'class':'btns'}),all=el('button',null,'Forget all devices');
all.onclick=function(){if(confirm('Forget all '+devs.length+' devices? Pending removals of regions then wait for a new report.'))post('regions/api/devices/forget-all').then(function(j){done(j);});};
bt.appendChild(all);box.appendChild(bt);}
/* An upload belongs to the page, not to a card: its progress and its result survive the redrawing of the list. */
function upShow(key){var u=uploads[key],e=upEls[key];if(!u||!e)return;e[0].value=u.frac;e[1].textContent=Math.round(u.frac*100)+' %';}
function upload(id,kind,file){var key=id+'/'+kind,mk=id+':file',x=new XMLHttpRequest();
if(uploads[key])return;uploads[key]={frac:0,name:file.name};setMsg(mk,null);
x.open('PUT','regions/api/'+encodeURIComponent(id)+'/upload/'+kind);x.setRequestHeader('X-Requested-With','car-media-hub');
x.upload.onprogress=function(e){if(e.lengthComputable){uploads[key].frac=e.loaded/e.total;upShow(key);}};
x.onload=function(){delete uploads[key];var j={};try{j=JSON.parse(x.responseText);}catch(e){j={ok:false,error:'HTTP '+x.status};}
if(j.ok)setMsg(mk,'Uploaded '+file.name+'.',true);else setMsg(mk,'Upload of '+file.name+' failed: '+(j.error||'HTTP '+x.status));load();};
x.onerror=x.onabort=function(){delete uploads[key];setMsg(mk,'Upload of '+file.name+' failed: the connection was lost. The unfinished part is listed below; upload the file again.');load();};
x.send(file);load();}
$('upfile').onchange=function(){var f=this.files[0];if(f&&upTarget)upload(upTarget[0],upTarget[1],f);this.value='';};
/* Organic Maps: the version the page works with, its file list (for the chooser) and the block at the bottom */
function omVersion(){return $('om-version').value.trim()||String(om&&om.defaultVersion||'');}
function omLoadList(key){var v=omVersion();if(omList&&omListVersion===v)return Promise.resolve(true);
return post('regions/api/om/'+encodeURIComponent(v)+'/countries').then(function(j){if(!j.ok){done(j,key);return false;}
omList=j.countries;omListVersion=v;var dl=$('om-list');dl.textContent='';omList.forEach(function(c){if(c.id==='World'||c.id==='WorldCoasts')return;
dl.appendChild(el('option',{value:c.id},size(c.size)+(c.affiliations.length?' \u00b7 '+c.affiliations.join(', '):'')));});return true;});}
function omState(rid){var ids=om&&om.assignments[rid];if(!ids)return'';var v=Number(omVersion()),have={};
om.versions.forEach(function(x){if(x.version===v)x.files.forEach(function(f){have[f.id]=1;});});
var missing=ids.filter(function(c){return!have[c];}).length;
return'Organic Maps '+v+': '+ids.length+(ids.length===1?' file':' files')+', '+(missing?missing+' not downloaded':'ready');}
function omForm(r){var box=el('details',{'class':'sec'}),key='om-'+r.id,mk=r.id+':om',rid=encodeURIComponent(r.id);
var ids=(om&&om.assignments[r.id])||[];box.open=!!openForms[key];box.ontoggle=function(){openForms[key]=box.open;};
box.appendChild(el('summary',null,'Organic Maps files'+(ids.length?' ('+ids.length+')':'')));
function save(list){post('regions/api/'+rid+'/om',{countries:list,version:omVersion()}).then(function(j){done(j,mk,'Saved',function(){var c=cards[r.id];if(c)c._redo=true;});});}
ids.forEach(function(c){var ln=el('div',{'class':'frow'});ln.appendChild(el('span',{'class':'st'},c));var b=el('button',{type:'button'},'Remove');
b.onclick=function(){save(ids.filter(function(x){return x!==c;}));};ln.appendChild(b);box.appendChild(ln);});
var inp=el('input',{type:'search',list:'om-list',placeholder:'file name, or a group such as Bayern',size:'40','data-def':''});inp.onfocus=function(){omLoadList(mk);};
var add=el('button',{type:'button',title:'Adds the file, or every file of the group'},'Add');
add.onclick=function(){var q=inp.value.trim();if(!q)return;omLoadList(mk).then(function(ok){if(!ok)return;
var found=omList.filter(function(c){return c.id===q;});if(!found.length)found=omList.filter(function(c){return c.affiliations.indexOf(q)>=0;});
if(!found.length){setMsg(mk,'No map file or group named '+q);return;}
inp.value='';save(ids.concat(found.map(function(c){return c.id;}).filter(function(c){return ids.indexOf(c)<0;})));});};
var row=el('div',{'class':'frow'});row.appendChild(inp);row.appendChild(add);
if(ids.length){var dl=el('button',{type:'button'},'Download');dl.onclick=function(){post('regions/api/om/'+encodeURIComponent(omVersion())+'/download',{region:r.id}).then(function(j){done(j,mk,'Download started');});};row.appendChild(dl);}
box.appendChild(row);box.appendChild(msgBox(mk));return box;}
function omBlock(){if(!om)return;var vi=$('om-version');if(!vi.value&&document.activeElement!==vi)vi.value=om.defaultVersion;
var info=[];info.push(om.requested.length?'car apps ask for version '+om.requested.join(', '):'no car app has asked for Organic Maps files yet');
if(om.newest)info.push('newest release: '+om.newest);if(om.newestError)info.push('version check failed: '+om.newestError);
$('om-info').textContent=info.join('; ');var jobs=$('om-jobs');jobs.textContent='';var active=0;
om.jobs.forEach(function(x){if(x.state!=='failed')active++;jobs.appendChild(el('div',{'class':x.state==='failed'?'err':'sub'},x.version+' '+x.id+': '+x.state+(x.state==='running'&&x.total?' '+Math.round(100*x.downloaded/x.total)+'%':'')+(x.error?' ('+x.error+')':'')));});
$('om-cancel').hidden=!active;var box=$('om-versions');box.textContent='';var total=0;
om.versions.forEach(function(v){total+=v.bytes;var ln=el('div',{'class':'frow'}),names=v.files.map(function(f){return f.id;});
ln.title=names.join(', ');ln.appendChild(el('b',{'class':'fn'},String(v.version)));ln.appendChild(el('span',{'class':'st sub'},v.files.length+' files, '+size(v.bytes)+(names.indexOf('World')<0||names.indexOf('WorldCoasts')<0?', World files missing':'')));
var b=el('button',{type:'button'},'Delete');b.onclick=function(){if(confirm('Delete the Organic Maps files of version '+v.version+'?'))post('regions/api/om/'+v.version+'/delete').then(function(j){done(j,'om','Deleted '+v.version);});};
ln.appendChild(b);box.appendChild(ln);});
$('om-sum').textContent=om.versions.length?om.versions.map(function(v){return v.version;}).join(', ')+' \u00b7 '+size(total):'none';}
$('om-download').onclick=function(){post('regions/api/om/'+encodeURIComponent(omVersion())+'/download').then(function(j){done(j,'om','Download started');});};
$('om-cancel').onclick=function(){post('regions/api/om/cancel').then(function(j){done(j,'om');});};
$('om-upload').onclick=function(){$('om-file').click();};
$('om-file').onchange=function(){var f=this.files[0],v=omVersion();this.value='';if(!f)return;setMsg('om','Uploading '+f.name+'...',true);
fetch('regions/api/om/'+encodeURIComponent(v)+'/upload/'+encodeURIComponent(f.name),{method:'PUT',headers:HDR,body:f})
.then(function(r){return r.json();}).catch(function(){return{ok:false,error:'no connection to the add-on'};}).then(function(j){done(j,'om','Uploaded '+f.name);});};
function fileRow(r,f){var key=r.id+'/'+f.kind,mk=r.id+':file',up=uploads[key],row=el('div',{'class':'frow'});
row.title=f.file+(f.present?': '+stateText(f)+gzText(f):': no file');
row.appendChild(el('b',{'class':'fn'},f.kind));row.appendChild(el('span',{'class':'sub fz'},f.present?size(f.size):'-'));
/* a ready file says nothing; hashing, a transfer and errors do */
var src=f.source,st=el('span',{'class':'st'},(f.present&&f.state!=='ready'?stateText(f):'')+(f.busy&&!up?' transfer running':''));
if(src&&src.error)st.appendChild(el('div',{'class':'err'},'update check: '+src.error));
row.appendChild(st);
if(up){var bar=el('progress',{'class':'prog',max:'1'}),pt=el('span',{'class':'sub'});row.appendChild(el('span',{'class':'st sub',title:up.name},'uploading '+up.name));
row.appendChild(bar);row.appendChild(pt);upEls[key]=[bar,pt];upShow(key);return row;}
if(src&&src.update&&!f.busy){var ub=el('button',null,'Download update');ub.onclick=function(){ub.disabled=true;post('regions/api/'+encodeURIComponent(r.id)+'/files/'+f.kind+'/update').then(function(j){done(j,mk,'Download of the update started');});};row.appendChild(ub);}
var b=el('button',null,f.present?'Replace...':'Upload...');b.onclick=function(){upTarget=[r.id,f.kind];$('upfile').click();};row.appendChild(b);
if(f.present){var d=el('button',null,'Remove');d.onclick=function(){if(confirm('Remove '+f.file+' of '+r.id+'?'))post('regions/api/'+encodeURIComponent(r.id)+'/files/'+f.kind+'/delete').then(function(j){done(j,mk,'Removed '+f.file);});};row.appendChild(d);}
return row;}
/* the part of an open card that follows the state of the add-on: drawn again with every poll */
function fillLive(live,r,devs){var mk=r.id+':file';live.textContent='';
if(r.manifestProblem)live.appendChild(el('div',{'class':'err'},'manifest: '+r.manifestProblem+' (edit and save it below)'));
r.problems.forEach(function(p){live.appendChild(el('div',{'class':'err'},p));});
var box=carBox(r,devs);if(box)live.appendChild(box);live.appendChild(msgBox(r.id+':car'));
r.files.forEach(function(f){live.appendChild(fileRow(r,f));});
var ot=omState(r.id);if(ot)live.appendChild(el('div',{'class':'meta'},ot));
(r.parts||[]).forEach(function(p){var ln=el('div',{'class':'frow'});ln.appendChild(el('span',{'class':'st sub'},(p.origin==='import'?'Partial import of ':'Unfinished upload of ')+p.kind+': '+size(p.size)+', '+ago(p.ageSeconds)+(p.running?' - transfer running':(p.origin==='import'?' - resumes with the same address, deleted after 24 h':' - deleted after 24 h'))));
if(!p.running){var pb=el('button',null,'Discard');pb.onclick=function(){post('regions/api/'+encodeURIComponent(r.id)+'/parts/'+p.kind+'/discard').then(function(j){done(j,mk);});};ln.appendChild(pb);}
live.appendChild(ln);});
live.appendChild(msgBox(mk));}
function field(value,attrs){var i=el('input',attrs);i.value=value||'';i.setAttribute('data-def',i.value);return i;}
/* the forms of an open card: left alone while something is typed into them */
function fillForms(box,r,card){var m=r.manifest,id=encodeURIComponent(r.id);box.textContent='';var acts=el('div',{'class':'acts'});box.appendChild(acts);
var imp=el('details',{'class':'sec'}),key='imp-'+r.id;imp.open=!!openForms[key];imp.ontoggle=function(){openForms[key]=imp.open;};
imp.appendChild(el('summary',null,'Import from URL (https)'));var fm=el('div',{'class':'form'});
var sel=el('select',{'data-def':'map'});['map','routing','places'].forEach(function(k){sel.appendChild(el('option',{value:k},k));});
var url=field('',{type:'url',placeholder:'https://example.org/oberpfalz.pmtiles'});
[['Kind',sel],['Address',url]].forEach(function(p){var l=el('label',null,p[0]);l.appendChild(p[1]);fm.appendChild(l);});
imp.appendChild(fm);var ib=el('button',null,'Start import');
ib.onclick=function(){ib.disabled=true;post('regions/api/'+id+'/import',{kind:sel.value,url:url.value}).then(function(j){ib.disabled=false;done(j,r.id+':imp','Import started',function(){card._redo=true;});});};
imp.appendChild(ib);imp.appendChild(msgBox(r.id+':imp'));acts.appendChild(imp);acts.appendChild(omForm(r));
var ed=el('details',{'class':'sec'}),ek='ed-'+r.id;ed.open=!!openForms[ek];ed.ontoggle=function(){openForms[ek]=ed.open;};ed.appendChild(el('summary',null,'Edit details'));
var ef=el('div',{'class':'form'}),vals={};
[['en','Name (English)',m.name.en],['de','Name (German)',m.name.de],['bounds','Bounds west,south,east,north',m.bounds?m.bounds.join(','):''],
['version','Version',m.version],['routingGroup','Routing group',m.routingGroup||''],['source','Source',m.source],['license','License / attribution',m.license]].forEach(function(p){
var i=field(p[2]);vals[p[0]]=i;var l=el('label',null,p[1]);l.appendChild(i);ef.appendChild(l);});
ed.appendChild(ef);var sb=el('button',null,'Save');
sb.onclick=function(){sb.disabled=true;post('regions/api/'+id+'/manifest',{name_en:vals.en.value,name_de:vals.de.value,bounds:vals.bounds.value,
version:vals.version.value,routingGroup:vals.routingGroup.value,source:vals.source.value,license:vals.license.value}).then(function(j){sb.disabled=false;done(j,r.id+':ed','Saved',function(){card._redo=true;});});};
ed.appendChild(sb);ed.appendChild(msgBox(r.id+':ed'));acts.appendChild(ed);
var bt=el('div',{'class':'btns'}),del=el('button',{'class':'danger'},'Delete region');
del.onclick=function(){if(confirm('Delete region '+r.id+' with all its files? This cannot be undone.'))post('regions/api/'+id+'/delete').then(function(j){done(j,r.id+':del');});};
bt.appendChild(del);acts.appendChild(bt);box.appendChild(msgBox(r.id+':del'));}
/* true while the person is in a form of the card: a field has the focus, or a value differs from what was drawn */
function pinned(card){var a=document.activeElement,box=card._forms;
if(a&&box.contains(a)&&/^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName))return true;
var f=box.querySelectorAll('[data-def]');for(var i=0;i<f.length;i++)if(f[i].value!==f[i].getAttribute('data-def'))return true;return false;}
function fillBody(card){var r=card._r;fillLive(card._live,r,card._devs);
if(!card._drawn||card._redo||!pinned(card)){fillForms(card._forms,r,card);card._drawn=true;card._redo=false;}}
function makeCard(){var c={open:false,_ok:false,tr:el('tr',{'class':'rr'}),dt:el('tr',{'class':'rd'}),_live:el('div',{'class':'body'}),_forms:el('div',{'class':'body'})};
var td=el('td',{colspan:String(COLS.length)});td.appendChild(c._live);td.appendChild(c._forms);c.dt.appendChild(td);c.dt.hidden=true;
c.tr.onclick=function(e){if(e.target.closest&&e.target.closest('button'))return;toggle(c);};return c;}
function toggle(c,open){c.open=open==null?!c.open:!!open;c.dt.hidden=!c.open||!c._ok;c.tr.className='rr'+(c.open?' open':'');
var b=c.tr.querySelector('button.tw');if(b){b.setAttribute('aria-expanded',c.open?'true':'false');b.textContent=c.open?'\u25be':'\u25b8';}
if(c.open&&c._r)fillBody(c);}
function updateCard(c,r,devs){var m=r.manifest;c._r=r;c._devs=devs;c._name=(m.name.en||'').toLowerCase();
c._key=(m.name.en+' '+(m.name.de||'')+' '+r.id+' '+(m.routingGroup||'')).toLowerCase();
c._i=info(r,devs);fillRow(c);if(c.open)fillBody(c);}
function sortVal(c,k){var r=c._r,m=r.manifest,i=c._i;
if(k==='group')return m.routingGroup||'\uffff';  // regions without a group: after the groups
if(k==='size')return r.totalBytes||0;
if(k==='files')return r.files.filter(function(f){return f.present;}).length;
// first click: what needs a look comes first
if(k==='car')return(7-((i.bad?4:0)+(i.upd?2:0)+(i.work?1:0)))+''+{bad:0,warn:1,info:2,ok:3,'':4}[i.cs[1]]+i.cs[0];
return c._name;}
function cmp(a,b){var x=sortVal(a,sortKey),y=sortVal(b,sortKey);if(x<y)return-sortDir;if(x>y)return sortDir;
return a._name<b._name?-1:a._name>b._name?1:a._r.id<b._r.id?-1:1;}
function drawHead(){var tr=$('rhead');COLS.forEach(function(col,n){var k=col[0],th=headEls[n];
if(!th){th=headEls[n]=el('th',col[2]?{'class':col[2]}:null);tr.appendChild(th);if(!k)return;
var b=el('button',{'class':'sort',type:'button',title:'Sort by this column'});th.appendChild(b);
b.onclick=function(){if(sortKey===k)sortDir=-sortDir;else{sortKey=k;sortDir=1;}
try{localStorage.setItem('cmh-map-sort',JSON.stringify({k:sortKey,d:sortDir}));}catch(e){}drawHead();place(true);};}
if(!k)return;var on=sortKey===k;th.firstChild.textContent=col[1]+(on?(sortDir>0?' \u25b4':' \u25be'):'');
th.setAttribute('aria-sort',on?(sortDir>0?'ascending':'descending'):'none');});}
/* Puts the rows in the sorted order. A row is only moved when it is not at its place, and a poll sorts nothing while
   somebody types in a form of an open row (a move takes the focus away). */
function place(force){var body=$('rbody'),all=Object.keys(cards).map(function(id){return cards[id];}),k=0;
if(force||!all.some(function(c){return c.open&&c._drawn&&pinned(c);}))order=all.sort(cmp);
else{order=order.filter(function(c){return cards[c._r.id]===c;});all.forEach(function(c){if(order.indexOf(c)<0)order.push(c);});}
order.forEach(function(c){[c.tr,c.dt].forEach(function(n){if(body.children[k]!==n)body.insertBefore(n,body.children[k]||null);k++;});});}
var CHIPS=[['all','All'],['car','On the car'],['run','In progress'],['upd','Updates'],['att','Needs attention'],['off','Not on the car']];
function drawChips(){var box=$('chips'),cnt=counts;if(!cnt)return;box.hidden=cnt.all<6;if(box.hidden)flt='all';
CHIPS.forEach(function(c){var k=c[0],b=chipEls[k];
if(!b){b=chipEls[k]=el('button',{'class':'chip',type:'button'});b.onclick=function(){flt=flt===k?'all':k;drawChips();apply(true);};box.appendChild(b);}
b.textContent=c[1]+' '+cnt[k];b.setAttribute('aria-pressed',flt===k?'true':'false');b.hidden=!cnt[k]&&flt!==k&&k!=='all';});}
/* Shows what the search box and the chosen chip let through. strict: the person changed the filter; otherwise (a poll)
   an open row that was shown stays, although its state no longer matches, so that nothing vanishes under the hands. */
function apply(strict){var q=$('rfilter').value.trim().toLowerCase(),n=0,all=0,e=$('rempty');
for(var id in cards){var c=cards[id],ok=(!q||c._key.indexOf(q)>=0)&&(flt==='all'||!!c._i[flt]);
if(!ok&&!strict&&c.open&&c._ok)ok=true;c._ok=ok;c.tr.hidden=!ok;c.dt.hidden=!ok||!c.open;all++;if(ok)n++;}
$('rtable').hidden=!n;e.hidden=n>0;
if(!n)e.textContent=all?'No region matches the filter.':'No regions yet. Create one under New region, or copy a prepared folder and press Rescan.';}
$('rfilter').oninput=function(){apply(true);};
function taskLine(t){var d=el('div',{'class':'frow'}),act=t.state==='running'||t.state==='queued';var pct=t.total?Math.round(100*t.downloaded/t.total)+'%':size(t.downloaded);
d.appendChild(el('b',null,'Import '+t.region+'/'+t.kind));
d.appendChild(el('span',{'class':'st'},t.state+(t.state==='queued'&&t.queuePosition?' ('+T.pos(t.queuePosition)+')':'')+(t.state==='running'?' '+pct+' ('+size(t.downloaded)+(t.total?' of '+size(t.total):'')+')':'')+(t.resumedFrom?' (resumed at '+size(t.resumedFrom)+')':'')));
if(act){var c=el('button',null,'Cancel');c.onclick=function(){c.disabled=true;post('regions/api/tasks/'+t.id+'/cancel').then(function(j){done(j);});};d.appendChild(c);}
else{var x=el('button',{'class':'x',title:'Hide this line','aria-label':'Hide this line'},'\u00d7');x.onclick=function(){hiddenTasks[t.id]=1;load();};d.appendChild(x);}
d.appendChild(el('span',{'class':'sub url',title:t.url},'from '+t.url));
if(t.error)d.appendChild(el('div',{'class':'err'},t.error));
return d;}
function render(j){var devs=j.devices||[],seen=Object.create(null),total=0,cnt={all:j.regions.length,car:0,run:0,upd:0,att:0,off:0};
loaded=true;om=j.om||null;omBlock();$('root').textContent=j.root;chargerLine(j.chargers);handoverLine(j.handover);$('problem').textContent=j.problem||'';
j.regions.forEach(function(r){var c=cards[r.id];seen[r.id]=1;if(!c)c=cards[r.id]=makeCard();updateCard(c,r,devs);total+=r.totalBytes||0;
['car','run','upd','att','off'].forEach(function(k){if(c._i[k])cnt[k]++;});});
Object.keys(cards).forEach(function(id){if(seen[id])return;var c=cards[id];[c.tr,c.dt].forEach(function(n){if(n.parentNode)n.parentNode.removeChild(n);});delete cards[id];
['car','file','imp','ed','del','om'].forEach(function(k){delete msgs[id+':'+k];});});
$('rfilter').hidden=j.regions.length<6;if($('rfilter').hidden)$('rfilter').value='';
var nc=reveal&&cards[reveal];reveal=null;if(nc){flt='all';$('rfilter').value='';}  // the region just created: in sight, with its controls
counts=cnt;drawChips();drawHead();place(false);apply(!!nc);if(nc){toggle(nc,true);if(nc.tr.scrollIntoView)nc.tr.scrollIntoView({block:'nearest'});}
deviceTable(devs);
var tb=$('tasks'),n=0;tb.textContent='';j.tasks.forEach(function(t){if(hiddenTasks[t.id])return;tb.appendChild(taskLine(t));n++;});tb.hidden=!n;
$('status').textContent=(j.regions.length?j.regions.length+(j.regions.length===1?' region':' regions')+' \u00b7 '+size(total)+' \u00b7 '+cnt.car+' on the car'+(cnt.upd?' \u00b7 '+cnt.upd+(cnt.upd===1?' update':' updates')+' available':'')+' \u00b7 ':'')+'limit per file '+size(j.maxFileBytes);}
function fail(text){if(text)$('problem').textContent=text;
if(!loaded){var e=$('rempty');$('rtable').hidden=true;e.hidden=false;e.textContent=(text?'The list is not available ('+text+')':'No connection to the add-on')+'; trying again.';}
schedule(null);}
function load(){fetch('regions/api/list',{headers:HDR}).then(function(r){return r.json();}).then(function(j){
if(!j.ok){fail(j.error||'error');return;}  // a failed answer must not end the polling
render(j);schedule(j);}).catch(function(){fail(null);});}
function schedule(j){clearTimeout(timer);var busy=j&&((j.chargers&&j.chargers.running)||j.tasks.some(function(t){return t.state==='running'||t.state==='queued';})||(j.om&&j.om.jobs.some(function(x){return x.state!=='failed';}))||j.regions.some(busyRegion));
var devs=(j&&j.devices)||[];
var pending=j&&j.regions.some(function(r){if(r.removeRequested)return true;if(!r.wanted)return false;
return!devs.some(function(d){return d.regions.some(function(x){return x.id===r.id&&x.state==='installed';});});});
timer=setTimeout(load,busy?2000:(pending?5000:30000));}
$('installall').onclick=function(){if(confirm(T.installAll))post('regions/api/install',{all:true}).then(function(j){done(j,'top','Install requested');});};
function chargerLine(c){$('chargers').hidden=!c;if(!c)return;
var t=function(s){return s?s.replace('T',' ').replace('Z',' UTC'):'never';};
var s=c.running?'working ('+(c.phase||'starting')+')...':(c.lastError&&c.lastStage?'failed at: '+c.lastStage+'; ':'')+'last success: '+t(c.lastSuccess)+(c.rows?', '+c.rows+' charge points':'')+(c.sourceUpdated?' (register dated '+c.sourceUpdated+')':'')+'; last check: '+t(c.lastCheck)+(c.enabled?'':' (automatic check is off: charger_refresh_days = 0)')+(c.checkError?'; check failed: '+c.checkError:'');
var nw=$('ch-new');nw.textContent=c.running?'working\u2026':(c.updateAvailable?(c.hasDatabase?'Update available':'Not downloaded yet'):c.checkError?'Check failed':c.lastCheck?'Up to date':'Not checked yet');
nw.className='pill'+(c.running?'':c.updateAvailable?(c.hasDatabase?' upd':' warn'):c.checkError?' warn':c.lastCheck?' ok':'');
$('ch-sum').textContent=c.rows?c.rows+' charge points':'';$('ch-bad').hidden=!(c.lastError||c.checkError);
$('ch-refresh').textContent=c.hasDatabase?(c.updateAvailable?'Download update':'Download again'):'Download';
$('ch-line').textContent=s;$('ch-err').textContent=c.lastError?'Last attempt failed ('+t(c.lastAttempt)+(c.lastStage?', stage: '+c.lastStage:'')+'): '+c.lastError+' The previous database is kept.':'';
$('ch-refresh').disabled=!!c.running;}
$('ch-refresh').onclick=function(e){e.preventDefault();post('regions/api/chargers/refresh').then(function(j){if(j&&j.chargers)chargerLine(j.chargers);if(j&&!j.ok)setMsg('top',j.error||'failed');setTimeout(load,1500);});};
$('checkupd').onclick=function(){var b=this;b.disabled=true;$('status').textContent='Checking for updates...';post('regions/api/updates/check').then(function(j){b.disabled=false;var bad=[];if(j&&j.failed)bad.push(j.failed+' map address'+(j.failed===1?'':'es')+' could not be checked');if(j&&j.chargerError)bad.push('charger register: '+j.chargerError);
var found=j&&j.maps?': '+j.maps+' newer map file'+(j.maps===1?'':'s'):'';
if(j&&j.ok&&bad.length){setMsg('top','Check failed: '+bad.join('; ')+found);load();}else done(j,'top','Checked for updates'+found);});};
function handoverLine(h){$('hobox').hidden=!h;if(!h)return;var w=h.state==='waiting',p=h.state==='prepared';
var what=w||p?h.trips+' trips, '+h.releases+' releases, '+h.downloads+' unfinished downloads ('+size(h.bytes)+')':'';
$('ho-line').textContent=p?'Prepared: '+what+'. Now stop this add-on, switch off its start on boot, and start the other one. What happens here from now on is not copied.':
w?'Waiting from another copy: '+what+'. '+(h.accepted?'It replaces the data of this copy at the next start: restart the add-on. '+h.message:h.message):h.message;
$('ho-new').hidden=!w;$('ho-prepare').hidden=w;$('ho-prepare').textContent=p?'Prepare again':'Prepare the data';$('ho-discard').hidden=!(w||p);$('ho-accept').hidden=!w||h.accepted;}
function hoButton(id,action,ask,text){$(id).onclick=function(){if(!confirm(ask))return;var b=this;b.disabled=true;post('regions/api/handover/'+action).then(function(j){b.disabled=false;if(j&&j.ok)handoverLine(j.handover);done(j,'ho',text);});};}
hoButton('ho-prepare','prepare','Copy the data of this add-on to the share folder? It holds the positions of your trips; the other copy deletes it after taking it.','Prepared');
hoButton('ho-accept','accept','Replace the trips and the music list of this copy by the waiting data at the next start?','Restart the add-on now');
hoButton('ho-discard','discard','Delete the prepared data from the share folder?','Deleted');
$('rescan').onclick=function(){var b=this;b.disabled=true;post('regions/api/rescan').then(function(j){b.disabled=false;done(j,'top','Rescan done');});};
$('create').onclick=function(){post('regions/api/create',{id:$('n-id').value,name_en:$('n-en').value,name_de:$('n-de').value,bounds:$('n-bounds').value,
version:$('n-version').value,routingGroup:$('n-group').value,source:$('n-source').value,license:$('n-license').value}).then(function(j){
done(j,'create','Region created',function(){reveal=j.manifest&&j.manifest.id||null;['id','en','de','bounds','version','group','source','license'].forEach(function(k){$('n-'+k).value='';});});});};
msgEls.top=$('topmsg');msgEls.create=$('create-msg');msgEls.om=$('om-msg');msgEls.ho=$('ho-msg');
load();
})();
"""
