"""0.0.9: a feed link that goes through trackers, ad redirectors and interstitials opens the real page.

The logic lives in ``link_resolver`` (plain HTTP, no Chromium) and is tested against a local server that plays many host
names at once (the fetcher is pointed at 127.0.0.1 with a resolver that stands in for the network guard's check).
"""
import asyncio
import base64
import json
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from car_media_hub import browser as br
from car_media_hub import link_resolver as lr
from car_media_hub.config import Config
from car_media_hub.netguard import BlockedURL, resolve_public

ARTICLE = "https://news.example.org/2026/story"


# ---------------------------------------------------------------- static recognition
@pytest.mark.parametrize("url,target", [
    ("https://www.google.com/url?q=https%3A%2F%2Fnews.example.org%2Fa&sa=U", "https://news.example.org/a"),
    ("https://adclick.g.doubleclick.net/pcs/click?xai=1&adurl=https://shop.example.com/x", "https://shop.example.com/x"),
    ("https://click.linksynergy.com/deeplink?id=1&murl=https%3A%2F%2Fshop.example.com%2F", "https://shop.example.com/"),
    ("https://tracker.example.net/click?u=https%3A%2F%2Fnews.example.org%2Fa", "https://news.example.org/a"),
    ("https://t.example.net/r?redirect=https%253A%252F%252Fnews.example.org%252Fa", "https://news.example.org/a"),
    ("https://consent.google.com/ml?continue=https://news.example.org/a&gl=DE", "https://news.example.org/a"),
    ("https://www.bing.com/ck/a?u=a1" + base64.urlsafe_b64encode(b"https://news.example.org/a").decode().rstrip("=") + "&ntb=1", None),
])
def test_unwrap_target(url, target):
    if target is None:  # bing is no known redirector here: only its path says so
        assert lr.unwrap_target(url) == "https://news.example.org/a"
    else:
        assert lr.unwrap_target(url) == target


def test_normal_pages_with_url_parameters_are_left_alone():
    assert lr.unwrap_target("https://news.example.org/article?u=https://other.example/") is None
    assert lr.unwrap_target("https://news.example.org/out?u=https://news.example.org/a") is None  # the same site
    assert lr.unwrap_target("https://news.example.org/story?id=3") is None


def test_unwrap_fully_peels_nested_trackers():
    inner = "https://news.example.org/a"
    middle = "https://tracker.example.net/click?u=" + quote(inner, safe="")
    outer = "https://adclick.g.doubleclick.net/pcs/click?adurl=" + quote(middle, safe="")
    assert lr.unwrap_fully(outer) == inner


def test_ad_and_consent_hosts():
    assert lr.is_ad_url("https://ad.doubleclick.net/ddm/clk/1") and lr.is_ad_url("https://x.taboola.com/a") and lr.is_ad_url("https://adf.ly/abc")
    assert lr.is_ad_url("https://ads.example.com/x")
    assert not lr.is_ad_url("https://news.example.org/ads-are-bad") and not lr.is_ad_url("https://example.com/")
    assert lr.is_consent_url("https://consent.yahoo.com/collectConsent") and not lr.is_consent_url(ARTICLE)
    assert lr.is_redirector_url("https://feedproxy.google.com/~r/x/1") and not lr.is_redirector_url(ARTICLE)


def test_meta_refresh_script_and_canonical_parsing():
    assert lr.meta_refresh_target('<meta http-equiv="refresh" content="0; url=/next?a=1&amp;b=2">', "https://a.example/x/") == "https://a.example/next?a=1&b=2"
    assert lr.meta_refresh_target("<meta http-equiv=refresh content='3;URL=https://b.example/z'>", "https://a.example/") == "https://b.example/z"
    assert lr.meta_refresh_target('<meta http-equiv="refresh" content="300; url=https://b.example/">', "https://a.example/") is None  # not a redirect
    assert lr.script_redirect_target('<script>window.location.replace("https:\\/\\/b.example\\/z")</script>', "https://a.example/") == "https://b.example/z"
    assert lr.script_redirect_target("<script>location.href='/page'</script>", "https://a.example/q") == "https://a.example/page"
    assert lr.script_redirect_target("<p>" + "text " * 400 + "</p><script>location.href='/page'</script>", "https://a.example/") is None
    page = '<link rel="canonical" href="/c"><meta property="og:url" content="https://a.example/og">'
    assert lr.page_addresses(page, "https://a.example/x?utm=1") == {"canonical": "https://a.example/c", "og": "https://a.example/og"}


# ---------------------------------------------------------------- a local server that plays many hosts
class Site:
    """Routes by the Host header (without the port): ``routes[(host, path)]`` is a handler or a (status, headers, body) tuple."""

    def __init__(self):
        self.routes = {}
        self.hits = []

    async def handle(self, request):
        host = request.host.split(":")[0]
        self.hits.append((host, request.path_qs))
        entry = self.routes.get((host, request.path))
        if entry is None:
            return web.Response(status=404, text="not found")
        status, headers, body = entry
        return web.Response(status=status, headers=headers, text=body, content_type="text/html")


@pytest.fixture
async def site():
    s = Site()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", s.handle)
    server = TestServer(app)
    await server.start_server()
    s.port = server.port

    def u(host, path="/"):
        return f"http://{host}:{server.port}{path}"

    async def pin(host, port):  # stands for resolve_public's answer: every name lives on the test server
        return "127.0.0.1"

    s.u = u
    s.fetch = lr.SafeFetcher(resolve=pin)
    yield s
    await server.close()


def redirect(to, status=302):
    return (status, {"Location": to}, "")


def page(body="", head=""):
    return (200, {}, f"<html><head>{head}</head><body>{body}</body></html>")


ALLOW = lambda url: url  # noqa: E731 - the test server is on a loopback address, which the real guard refuses


async def resolve(site, start, **kw):
    return await lr.resolve_link(start, site.fetch, allow=ALLOW, **kw)


async def test_tracker_then_interstitial_then_article(site):
    u = site.u
    site.routes[("ad.doubleclick.net", "/ddm/clk")] = redirect(u("go.example.net", "/wait"))
    site.routes[("go.example.net", "/wait")] = page("<p>Please wait 5 seconds</p>", '<meta http-equiv="refresh" content="3; url=' + u("news.example.org", "/story") + '">')
    site.routes[("news.example.org", "/story")] = page("<h1>Story</h1>" + "<p>text</p>" * 300)
    res = await resolve(site, u("ad.doubleclick.net", "/ddm/clk"))
    assert res.url == u("news.example.org", "/story") and not res.ad and res.changed
    assert len(res.chain) == 3


async def test_long_302_chain_of_ten_hops(site):
    u = site.u
    for i in range(10):
        site.routes[(f"h{i}.example.net", "/")] = redirect(u(f"h{i + 1}.example.net", "/"))
    site.routes[("h10.example.net", "/")] = page("<p>done</p>" * 200)
    res = await resolve(site, u("h0.example.net", "/"))
    assert res.url == u("h10.example.net", "/") and len(res.chain) == 11 and not res.reason


async def test_chain_beyond_the_cap_stops_with_the_reason(site):
    u = site.u
    for i in range(40):
        site.routes[(f"c{i}.example.net", "/")] = redirect(u(f"c{i + 1}.example.net", "/"))
    res = await resolve(site, u("c0.example.net", "/"), max_hops=6)
    assert "more than 6 redirects" in res.reason and len(site.hits) == 6
    assert res.url == u("c6.example.net", "/")  # where it got to: opened from there (the browser then says what it finds)


async def test_loop_is_detected_and_reported(site):
    u = site.u
    site.routes[("a.example.net", "/")] = redirect(u("b.example.net", "/"))
    site.routes[("b.example.net", "/")] = redirect(u("a.example.net", "/"))
    res = await resolve(site, u("a.example.net", "/"))
    assert res.reason.startswith("redirect loop") and len(site.hits) == 2


async def test_script_location_redirect_stub(site):
    u = site.u
    site.routes[("click.linksynergy.com", "/x")] = page("", "<script>window.location.href = '" + u("news.example.org", "/story") + "';</script>")
    site.routes[("news.example.org", "/story")] = page("<p>article</p>" * 300)
    res = await resolve(site, u("click.linksynergy.com", "/x"))
    assert res.url == u("news.example.org", "/story")


async def test_target_inside_the_address_is_taken_without_asking_the_tracker(site):
    u = site.u
    target = u("news.example.org", "/story")
    site.routes[("news.example.org", "/story")] = page("<p>article</p>" * 300)
    res = await resolve(site, u("tracker.example.net", "/click?u=" + quote(target, safe="")))
    assert res.url == target and [h[0] for h in site.hits] == ["news.example.org"]  # the tracker was never called


async def test_canonical_beats_a_redirector_and_tracking_parameters(site):
    u = site.u
    real = u("news.example.org", "/story")
    site.routes[("feedproxy.google.com", "/r1")] = redirect(u("news.example.org", "/story?utm_source=feed&utm_medium=rss"))
    site.routes[("news.example.org", "/story")] = page("<p>article</p>" * 300, f'<link rel="canonical" href="{real}">')
    res = await resolve(site, u("feedproxy.google.com", "/r1"))
    assert res.url == real


async def test_chain_ending_on_an_ad_page_falls_back_to_the_item_link(site):
    u = site.u
    site.routes[("news.example.org", "/story")] = redirect(u("ad.doubleclick.net", "/x"))
    site.routes[("ad.doubleclick.net", "/x")] = page("<p>advertisement</p>")
    res = await resolve(site, u("news.example.org", "/story"))
    assert res.url == u("news.example.org", "/story") and not res.ad


async def test_only_an_ad_page_is_found(site):
    u = site.u
    site.routes[("adf.ly", "/abc")] = page("<p>Skip Ad</p>")
    res = await resolve(site, u("adf.ly", "/abc"))
    assert res.ad


async def test_unreachable_host_gives_the_link_back_with_a_reason(site):
    res = await resolve(site, site.u("missing.example.net", "/x"))
    assert res.url == site.u("missing.example.net", "/x") and "404" in res.reason


async def test_the_network_guard_applies_to_every_hop(site):
    guarded = lr.SafeFetcher()  # the real guard: loopback is refused
    with pytest.raises(OSError):
        await guarded(site.u("news.example.org", "/story"))
    res = await lr.resolve_link("http://127.0.0.1:1/x", guarded)  # the real `allow`
    assert "not allowed" in res.reason
    site.routes[("tracker.example.net", "/hop")] = redirect("http://192.168.1.1/admin")
    res = await resolve(site, site.u("tracker.example.net", "/hop"), )
    assert res.chain[-1] == "http://192.168.1.1/admin"  # (ALLOW in this test lets it be listed, the fetch below would not)
    with pytest.raises(BlockedURL):
        await resolve_public("192.168.1.1", 80)


# ---------------------------------------------------------------- the browser
def make_browser(tmp_path):
    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "st", library_dir=tmp_path / "lib",
                 data_dir=tmp_path / "data", browser_enabled=True)
    browser = br.EmbeddedBrowser(SimpleNamespace(cfg=cfg, sources=[]))
    calls = []

    async def cmd(method, params=None, page=True):
        calls.append((method, params))
        return {}

    browser._cmd = cmd
    browser._main_frame = "MAIN"
    return browser, calls


def paused(url, rid="1"):
    return {"requestId": rid, "frameId": "MAIN", "resourceType": "Document", "request": {"url": url}}


def test_limit_is_longer_than_three():
    assert br.ALLOWED_REDIRECTS >= 10 and br.MAX_REDIRECTS >= 10


async def test_open_item_resolves_the_redirector_first(tmp_path):
    browser, calls = make_browser(tmp_path)
    seen = []

    async def fetch(url):
        seen.append(url)
        if "tracker" in url:
            return lr.Fetched(302, "https://news.example.org/story")
        return lr.Fetched(200, "", "text/html", "<p>" + "article " * 400 + "</p>")

    browser._fetch = fetch
    await browser.open_item("rss", "i1", "https://tracker.example.net/c/9", "1")
    nav = [p["url"] for m, p in calls if m == "Page.navigate"]
    assert nav == ["https://news.example.org/story"] and browser._intended == "https://news.example.org/story"


async def test_open_item_with_only_an_ad_page_says_so(tmp_path):
    browser, calls = make_browser(tmp_path)

    async def fetch(url):
        return lr.Fetched(200, "", "text/html", "<p>Skip Ad</p>")

    browser._fetch = fetch
    with pytest.raises(br.BrowserError, match="advertising or tracking page .*adf.ly.*Open it in your own browser"):
        await browser.open_item("rss", "i2", "https://adf.ly/abc", "2")
    assert browser._intended == "" and not [1 for m, _ in calls if m == "Page.navigate"]


async def test_gate_sends_an_ad_redirect_straight_to_the_target(tmp_path):
    browser, calls = make_browser(tmp_path)
    browser._intended = ARTICLE
    ad = "https://adclick.g.doubleclick.net/pcs/click?adurl=" + quote("https://news.example.org/other", safe="")
    await browser._gate(paused(ad))
    await asyncio.sleep(0)
    assert ("Fetch.failRequest", {"requestId": "1", "errorReason": "BlockedByClient"}) in calls
    assert ("Page.navigate", {"url": "https://news.example.org/other"}) in calls
    await browser._gate(paused("https://ad.doubleclick.net/x", "2"))  # no target inside: the intended page
    await asyncio.sleep(0)
    assert ("Page.navigate", {"url": ARTICLE}) in calls


async def test_ad_page_after_navigation_renavigates_then_shows_the_panel(tmp_path):
    browser, calls = make_browser(tmp_path)
    browser._intended = ARTICLE
    ad = "https://popads.net/landing"
    browser._after_commit(ad)
    browser._after_commit(ad)
    await asyncio.sleep(0)
    assert [p["url"] for m, p in calls if m == "Page.navigate"] == [ARTICLE, ARTICLE]
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    browser._after_commit(ad)  # third time: no more tries
    notice = json.loads(viewer.texts[-1])
    assert notice["big"] and notice["open"] == ARTICLE and "popads.net" in notice["message"]
    assert browser._refused and "advertising" in browser._refused[1]


async def test_a_click_by_the_person_ends_the_guard(tmp_path):
    browser, calls = make_browser(tmp_path)
    browser._intended = ARTICLE
    browser._user_action()  # a click / key press / typed address
    assert browser._intended == ""
    await browser._gate(paused("https://ad.doubleclick.net/x"))
    assert ("Fetch.continueRequest", {"requestId": "1"}) in calls  # the person chose to go there


async def test_gate_allows_a_long_chain_and_stops_a_loop(tmp_path):
    browser, calls = make_browser(tmp_path)
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    browser._user_action()
    browser._nav_until = 0.0
    for i in range(10):  # ten hops: no longer refused
        await browser._gate({**paused(f"https://h{i}.example.net/", str(i)), "redirectedRequestId": "x"})
    assert not [1 for m, _ in calls if m == "Fetch.failRequest"]
    for i in range(5):  # the same address again and again
        await browser._gate({**paused("https://h1.example.net/", f"l{i}"), "redirectedRequestId": "x"})
    fails = [p for m, p in calls if m == "Fetch.failRequest"]
    assert fails and "circle" in browser._refused[1]
    assert json.loads(viewer.texts[-1])["big"]


async def test_cap_blocks_with_real_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "ALLOWED_REDIRECTS", 4)
    browser, calls = make_browser(tmp_path)
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    browser._intended = ARTICLE
    browser._nav_until = 0.0
    for i in range(6):
        await browser._gate({**paused(f"https://r{i}.example.net/", str(i)), "redirectedRequestId": "x"})
    assert len([1 for m, _ in calls if m == "Fetch.failRequest"]) == 2
    last = json.loads(viewer.texts[-1])
    assert last["big"] and last["open"] == ARTICLE and "more than 4 redirects" in last["message"]


def test_decode_body_survives_missing_or_unknown_charset():
    assert lr._decode_body("zażółć".encode("utf-8"), None) == "zażółć"
    assert lr._decode_body("zażółć".encode("utf-8"), "bogus-xx") == "zażółć"
    assert lr._decode_body("caf\xe9".encode("latin-1"), "iso-8859-1") == "caf\xe9"


async def test_fetch_page_without_charset_header():
    async def handler(request):  # Content-Type without a charset: aiohttp's own guessing would raise RuntimeError
        return web.Response(body=b"<html>hi</html>", headers={"Content-Type": "text/html"})

    app = web.Application()
    app.router.add_get("/p", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        async def pin(host, port):
            return "127.0.0.1"

        got = await lr.SafeFetcher(resolve=pin)(f"http://example.com:{server.port}/p")
        assert "hi" in got.body
    finally:
        await server.close()
