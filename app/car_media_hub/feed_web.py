"""The RSS feed block of the Media page: lists the feed items; the titles open the item pages in the
browser itself (a new tab), so the files are downloaded by that browser into the watched folder."""
from __future__ import annotations

import logging
from html import escape
from typing import Any

from aiohttp import web

from .browser import BROWSER_KEY, unavailable_reason
from .link_resolver import SafeFetcher, resolve_link, unwrap_fully
from .netguard import safe_http_url

log = logging.getLogger(__name__)


def _rss_sources(controller: Any) -> list[Any]:
    return [s for s in controller.sources if getattr(s, "type_name", "") == "rss" and hasattr(s, "feed_items")]


def _browser_state(controller: Any, browser: Any = None) -> tuple[bool, str]:
    """(open the items in the embedded browser?, why not although it is switched on). The reason is what the image
    lacks (no Chromium, no browser user) or what a start found out (no sandbox, Chromium too old): the items then open
    in the person's own browser and the page says why, instead of leading into a viewer that cannot show anything."""
    if not getattr(controller.cfg, "browser_enabled", False):
        return False, ""
    problem = str(getattr(browser, "unavailable", "") or "") or unavailable_reason(controller.cfg)
    return not problem, problem


def _checked_at(source: Any) -> float | None:
    """When the source last looked for new items (None: not yet)."""
    try:
        return source.status().get("last_poll_at")
    except Exception:  # noqa: BLE001 - only the date is missing then
        return None


async def _feed_api(controller: Any, browser: Any = None) -> web.Response:
    """The feed items of every RSS source: id, title, link and whether the item is marked as done."""
    sources = []
    for source in _rss_sources(controller):
        try:
            items = await source.feed_items()
        except Exception as exc:  # noqa: BLE001 - show the problem instead of an empty list
            log.warning("could not read the feed of %s: %s", source.name, exc)
            sources.append({"source": source.name, "error": str(exc) or type(exc).__name__,
                            "checked_at": _checked_at(source), "items": []})
            continue
        # defence in depth: the source already filters, but a plugin source may not
        items = [{**item, "link": safe_http_url(item.get("link"))} for item in items]
        sources.append({"source": source.name, "error": "", "checked_at": _checked_at(source), "items": items})
    usable, problem = _browser_state(controller, browser)
    return web.json_response({"sources": sources, "browser": usable, "browser_problem": problem})


async def _feed_done(controller: Any, request: web.Request) -> web.Response:
    """Mark one feed item as done (it is then hidden from the list of new items)."""
    try:
        body = await request.json()
        name, item_id = str(body["source"]), str(body["id"])
    except (ValueError, KeyError, TypeError):
        return web.json_response({"error": "source and id are required"}, status=400)
    source = next((s for s in _rss_sources(controller) if s.name == name), None)
    if source is None:
        return web.json_response({"error": "unknown source"}, status=404)
    source.mark_handled(item_id)
    return web.json_response({"ok": True})


async def _feed_visited(controller: Any, request: web.Request) -> web.Response:
    """Remember that an item was opened. JSON only, so a cross-site form cannot post it."""
    if request.content_type != "application/json":
        return web.json_response({"error": "expected a JSON body"}, status=400)
    try:
        body = await request.json()
        name, item_id = str(body["source"]), str(body["id"])
    except (ValueError, KeyError, TypeError):
        return web.json_response({"error": "source and id are required"}, status=400)
    source = next((s for s in _rss_sources(controller) if s.name == name), None)
    if source is None or not hasattr(source, "mark_visited") or len(item_id) > 4096:
        return web.json_response({"error": "unknown source or item"}, status=404)
    source.mark_visited(item_id)
    return web.json_response({"ok": True})


async def _feed_go(controller: Any, request: web.Request, fetch: Any = None) -> web.Response:
    """Open a feed item in the person's OWN browser (browser_enabled off, or no Chromium in the image): the add-on follows the
    item's link itself (trackers, advertising redirectors, consent walls, refresh / script hops, with one cookie jar) and sends
    the browser straight to the real page, so the person's browser never walks the advertising chain. Only a link of a current
    feed item is resolved (this is no general fetch service)."""
    name, item_id = request.query.get("src", ""), request.query.get("item", "")
    source = next((s for s in _rss_sources(controller) if s.name == name), None)
    if source is None:
        return web.json_response({"error": "unknown source"}, status=404)
    try:
        items = await source.feed_items()
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"error": str(exc) or type(exc).__name__}, status=502)
    link = next((safe_http_url(i.get("link")) for i in items if str(i.get("id")) == item_id), "")
    if not link:
        return web.json_response({"error": "unknown item or no usable link"}, status=404)
    as_json = request.query.get("json") == "1"  # the page asks with its ingress session and opens the answer itself
    try:
        res = await resolve_link(link, fetch or SafeFetcher())
    except Exception as exc:  # noqa: BLE001 - the item's own link is the fallback
        log.warning("feed link %s could not be resolved: %s", link, exc)
        if as_json:
            return web.json_response({"ok": True, "url": unwrap_fully(link), "ad": False, "reason": ""})
        raise web.HTTPFound(unwrap_fully(link))
    if res.reason:
        log.info("feed link %s -> %s (%s)", link, res.url, res.reason)
    if as_json:
        return web.json_response({"ok": True, "url": link if res.ad else res.url, "ad": bool(res.ad), "reason": res.reason or ""},
                                 headers={"Cache-Control": "no-store"})
    if res.ad:  # only advertising / tracking pages found: say so, and offer the original address as an explicit choice
        text = (f"<!doctype html><meta charset=utf-8><title>Advertising page</title><p>The link of this item leads to an advertising or "
                f"tracking page and the real page could not be found{(': ' + escape(res.reason)) if res.reason else ''}.</p>"
                f"<p><a rel='noopener noreferrer nofollow' href=\"{escape(link, quote=True)}\">Open the original link anyway</a></p>")
        return web.Response(text=text, content_type="text/html")
    raise web.HTTPFound(res.url)


def register_feed_pages(app: web.Application, controller: Any) -> None:
    async def feed(request: web.Request) -> web.Response:
        return await _feed_api(controller, request.app.get(BROWSER_KEY))

    async def done(request: web.Request) -> web.Response:
        return await _feed_done(controller, request)

    async def go(request: web.Request) -> web.Response:
        return await _feed_go(controller, request)

    async def visited(request: web.Request) -> web.Response:
        return await _feed_visited(controller, request)

    app.router.add_post("/api/feed/visited", visited)
    app.router.add_get("/api/feed", feed)
    app.router.add_get("/api/feed/go", go)
    app.router.add_post("/api/feed/done", done)
