"""0.0.10: cookies kept across the hops of one resolution, cookie-aware loop detection, browser-like headers, and the
add-on's own redirect for feed items opened in the person's own browser (browser_enabled off)."""
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import feed_web
from car_media_hub import link_resolver as lr

ALLOW = lambda url: url  # noqa: E731 - the test server is on loopback


class Wall:
    """Plays many hosts. news.example.org/story sends everybody without the cookie ok=1 through a consent wall that sets it
    and sends the browser back to the SAME address (what real consent / cookie walls do); with the cookie it shows the article."""

    def __init__(self):
        self.hits = []
        self.seen_headers = []

    async def handle(self, request):
        host, path = request.host.split(":")[0], request.path
        self.hits.append((host, path))
        self.seen_headers.append((host, path, dict(request.headers)))
        base = f"http://news.example.org:{self.port}"
        if host == "news.example.org" and path == "/story":
            if request.cookies.get("ok") != "1":
                raise web.HTTPFound(f"http://wall.example.net:{self.port}/accept")
            return web.Response(text="<html><body><h1>Story</h1>" + "<p>text</p>" * 300 + "</body></html>", content_type="text/html")
        if host == "wall.example.net" and path == "/accept":
            raise web.HTTPFound(f"{base}/set")
        if host == "news.example.org" and path == "/set":
            resp = web.HTTPFound(f"{base}/story")
            resp.set_cookie("ok", "1")
            raise resp
        if host == "news.example.org" and path == "/plain-loop":
            raise web.HTTPFound(f"{base}/plain-loop")
        if host == "news.example.org" and path == "/hop":
            raise web.HTTPFound(f"{base}/hop2")
        if host == "news.example.org" and path == "/hop2":
            return web.Response(text=f'<meta http-equiv="refresh" content="0; url={base}/final">', content_type="text/html")
        if host == "news.example.org" and path == "/final":
            return web.Response(text="<html><body>" + "<p>article</p>" * 300 + "</body></html>", content_type="text/html")
        return web.Response(status=404, text="x")


@pytest.fixture
async def wall():
    w = Wall()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", w.handle)
    server = TestServer(app)
    await server.start_server()
    w.port = server.port

    async def pin(host, port):
        return "127.0.0.1"

    w.fetch = lr.SafeFetcher(resolve=pin)
    w.u = lambda host, path="/": f"http://{host}:{server.port}{path}"
    yield w
    await server.close()


async def test_consent_wall_that_returns_to_the_same_address_is_passed_with_a_cookie_jar(wall):
    res = await lr.resolve_link(wall.u("news.example.org", "/story"), wall.fetch, allow=ALLOW)
    assert res.url == wall.u("news.example.org", "/story")
    assert "loop" not in res.reason and not res.ad
    assert wall.hits.count(("news.example.org", "/story")) == 2  # first without, then with the cookie


async def test_a_real_loop_without_any_cookie_change_is_still_reported(wall):
    res = await lr.resolve_link(wall.u("news.example.org", "/plain-loop"), wall.fetch, allow=ALLOW)
    assert "loop" in res.reason


async def test_cookies_do_not_leak_from_one_resolution_to_the_next(wall):
    await lr.resolve_link(wall.u("news.example.org", "/story"), wall.fetch, allow=ALLOW)
    wall.hits.clear()
    await lr.resolve_link(wall.u("news.example.org", "/story"), wall.fetch, allow=ALLOW)
    assert wall.hits[0] == ("news.example.org", "/story") and wall.hits[1][0] == "wall.example.net"


async def test_browser_like_headers_and_referer_for_a_refresh_hop(wall):
    await lr.resolve_link(wall.u("news.example.org", "/hop"), wall.fetch, allow=ALLOW)
    first = next(h for host, p, h in wall.seen_headers if p == "/hop")
    last = next(h for host, p, h in wall.seen_headers if p == "/final")
    assert "Chrome" in first["User-Agent"] and first["Sec-Fetch-Mode"] == "navigate" and "Referer" not in first
    assert "text/html" in first["Accept"] and "en" in first["Accept-Language"]
    assert last["Referer"] == wall.u("news.example.org", "/hop2")  # the page that made the refresh


async def test_cookie_state_differs_after_a_cookie_is_set(wall):
    wall.fetch.reset()
    before = wall.fetch.cookie_state()
    await wall.fetch(wall.u("news.example.org", "/set"))
    assert wall.fetch.cookie_state() != before


# ---------------------------------------------------------------- feed item opened in the person's own browser
class Feed:
    type_name = "rss"
    name = "psy"

    def __init__(self, link):
        self.link = link

    async def feed_items(self):
        return [{"id": "1", "title": "Album", "link": self.link, "handled": False}]


async def go_client(link, fetch):
    ctl = SimpleNamespace(sources=[Feed(link)])
    app = web.Application()

    async def go(request):
        return await feed_web._feed_go(ctl, request, fetch)

    app.router.add_get("/api/feed/go", go)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def test_go_redirects_to_the_real_page_not_the_advertising_chain(monkeypatch):
    real = "https://news.example.org/story"
    ad = "https://adclick.g.doubleclick.net/pcs/click?adurl=https%3A%2F%2Fnews.example.org%2Fstory"
    called = []

    async def fake(url):
        called.append(url)
        return lr.Fetched(200, "", "text/html", "<html>" + "<p>x</p>" * 400 + "</html>")

    monkeypatch.setattr(feed_web, "resolve_link", lambda link, fetch=None, **kw: lr.resolve_link(link, fake, allow=ALLOW))
    client = await go_client(ad, fake)
    try:
        resp = await client.get("/api/feed/go?src=psy&item=1", allow_redirects=False)
        assert resp.status == 302 and resp.headers["Location"] == real
        assert called == [real]  # the tracker itself was never asked
        assert (await client.get("/api/feed/go?src=psy&item=nope", allow_redirects=False)).status == 404
        assert (await client.get("/api/feed/go?src=other&item=1", allow_redirects=False)).status == 404
    finally:
        await client.close()


async def test_go_with_only_an_ad_page_explains_instead_of_opening_it(monkeypatch):
    ad = "https://ad.doubleclick.net/ddm/clk/1"

    async def fake(url):
        return lr.Fetched(200, "", "text/html", "<p>Skip ad</p>")

    monkeypatch.setattr(feed_web, "resolve_link", lambda link, fetch=None, **kw: lr.resolve_link(link, fake, allow=ALLOW))
    client = await go_client(ad, fake)
    try:
        resp = await client.get("/api/feed/go?src=psy&item=1", allow_redirects=False)
        assert resp.status == 200 and "advertising" in await resp.text()
    finally:
        await client.close()
