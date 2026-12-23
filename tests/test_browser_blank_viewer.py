"""0.0.7: a click on a feed item must never end in an empty viewer.

The picture: Chromium refuses ``Page.startScreencast`` ("Not attached to an active page") while the page of the item
is being committed, which is exactly when the viewer of a clicked feed item asks for it; that refusal was final and
no picture ever came. What cannot be shown (no Chromium in the image, a refused address, no picture) is said in the
viewer in place of the picture, and the Media page does not lead into a browser that cannot run.
"""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import browser as br
from car_media_hub import browser_proxy as bpx
from car_media_hub import feed_web
from car_media_hub.config import Config

ROOT = Path(__file__).resolve().parents[1]
MAIN = "MAIN-FRAME"
SESSION = "SESSION-1"
NOT_ATTACHED = "Not attached to an active page"


def make(tmp_path, refuse=0, shots=None, **kw):
    """A browser whose DevTools commands are recorded; the first ``refuse`` screencast starts are refused the way
    Chromium does it during a page commit. ``shots``: the base64 data a screenshot returns."""
    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "st", library_dir=tmp_path / "lib",
                 data_dir=tmp_path / "data", browser_enabled=True, **kw)
    browser = br.EmbeddedBrowser(SimpleNamespace(cfg=cfg, sources=[]))
    calls = []
    state = {"refuse": refuse}

    async def cmd(method, params=None, page=True):
        calls.append((method, params))
        if method == "Page.startScreencast" and state["refuse"] > 0:
            state["refuse"] -= 1
            raise br.BrowserError(NOT_ATTACHED)
        if method == "Page.captureScreenshot":
            return {"data": shots or ""}
        return {}

    browser._cmd = cmd
    browser._cdp = FakeCdp()  # "connected": a refused command is asked again
    browser._alive = lambda: True
    browser._session = SESSION
    browser._main_frame = MAIN
    return browser, calls, state


class FakeCdp:
    """Stands for the DevTools connection: there, and closable when the browser is stopped."""

    async def close(self):
        pass


def count(calls, method):
    return sum(1 for m, _ in calls if m == method)


def texts(viewer):
    return [json.loads(t) for t in viewer.texts]


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(br, "CAST_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(br, "PICTURE_WAIT", 0.05)


# ---------------------------------------------------------------- the screencast is not given up
async def test_screencast_refused_during_a_page_commit_is_asked_again(tmp_path):
    browser, calls, _ = make(tmp_path, refuse=3)
    browser._viewers.add(br._Viewer())
    await browser._cast(True)
    assert browser._casting is True
    assert count(calls, "Page.startScreencast") == 4  # three refusals, then it runs


async def test_screencast_starts_when_the_page_is_committed(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(br, "CAST_TRIES", 2)
    browser, calls, state = make(tmp_path, refuse=2)
    browser._viewers.add(br._Viewer())
    browser._begin_loading()
    with caplog.at_level("WARNING"):
        await browser._cast(True)
    assert browser._casting is False and "Page.startScreencast failed 2 times" in caplog.text  # no longer silent
    browser._on_event("Page.frameNavigated", {"frame": {"id": MAIN, "url": "https://example.com/item"}}, SESSION)
    await asyncio.sleep(0.05)
    assert browser._casting is True and browser._loading is False
    assert count(calls, "Page.startScreencast") == 3


async def test_a_gone_browser_is_not_asked_again(tmp_path):
    browser, calls, _ = make(tmp_path, refuse=99)
    browser._cdp = None
    browser._viewers.add(br._Viewer())
    assert await browser._page_cmd_retrying("Page.startScreencast", {}) is False
    assert count(calls, "Page.startScreencast") == 1


async def test_resize_during_a_page_commit_does_not_lose_the_screencast(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "CAST_TRIES", 2)
    browser, calls, state = make(tmp_path)
    browser._viewers.add(br._Viewer())
    await browser._cast(True)
    assert browser._casting is True
    state["refuse"] = 2  # the viewer's first "resize" arrives while the item's page is being committed
    await browser.resize(1000, 700, 1.0)
    assert browser._casting is False  # the flag says the truth: the screencast was stopped and could not start again
    assert ("Emulation.setDeviceMetricsOverride", {"width": 1000, "height": 700, "deviceScaleFactor": 1.0, "mobile": False}) in calls
    await browser._cast(True)  # (the page commit does this, see the test above)
    assert browser._casting is True
    assert [p for m, p in calls if m == "Page.startScreencast"][-1]["maxWidth"] == 1000  # at the new size


async def test_resize_keeps_the_order_stop_metrics_start(tmp_path):
    browser, calls, _ = make(tmp_path)
    browser._viewers.add(br._Viewer())
    await browser._cast(True)
    calls.clear()
    await browser.resize(900, 600, 2.0)
    assert [m for m, _ in calls if m != "Page.captureScreenshot"] == ["Page.stopScreencast", "Emulation.setDeviceMetricsOverride", "Page.startScreencast"]
    assert browser._casting is True


# ---------------------------------------------------------------- no picture is never silent
async def test_no_picture_is_replaced_by_a_screenshot(tmp_path):
    import base64

    browser, calls, _ = make(tmp_path, shots=base64.b64encode(b"\xff\xd8jpeg-bytes").decode())
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    browser._casting = True  # running, but Chromium sends no frame
    browser._expect_picture()
    await asyncio.sleep(0.2)
    assert viewer.frame == b"\xff\xd8jpeg-bytes" and browser._latest == b"\xff\xd8jpeg-bytes"
    assert not [m for m in texts(viewer) if m["t"] == "notice"]


async def test_no_picture_at_all_is_said_in_the_viewer(tmp_path, caplog):
    browser, calls, _ = make(tmp_path, shots="")
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    browser._casting = True
    with caplog.at_level("WARNING"):
        browser._expect_picture()
        browser._expect_picture()  # one check at a time
        await asyncio.sleep(0.2)
    notices = [m for m in texts(viewer) if m["t"] == "notice"]
    assert len(notices) == 1 and notices[0]["big"] is True and "gives no picture" in notices[0]["message"]
    assert "no picture of" in caplog.text


async def test_a_picture_that_arrived_needs_no_check(tmp_path):
    browser, calls, _ = make(tmp_path)
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    browser._latest = b"frame"
    browser._expect_picture()
    await asyncio.sleep(0.15)
    assert count(calls, "Page.captureScreenshot") == 0 and not viewer.texts


# ---------------------------------------------------------------- why a page was not opened
async def test_refused_address_names_the_address(tmp_path):
    browser, calls, _ = make(tmp_path)
    with pytest.raises(br.BrowserError, match=r"http://192\.168\.8\.233:8123/ is not opened: addresses of private"):
        await browser.navigate("http://192.168.8.233:8123/")
    assert count(calls, "Page.navigate") == 0


async def test_navigation_error_says_what_the_add_on_refused(tmp_path):
    browser, calls, _ = make(tmp_path)

    async def cmd(method, params=None, page=True):
        return {"errorText": errors.pop(0)} if method == "Page.navigate" else {}

    browser._cmd = cmd
    browser._proxy = SimpleNamespace(blocked_hosts={"rebind.example.com": "rebind.example.com points to a private, local or internal address"})
    errors = ["net::ERR_TUNNEL_CONNECTION_FAILED", "net::ERR_ABORTED", "net::ERR_NAME_NOT_RESOLVED", "net::ERR_BLOCKED_BY_CLIENT"]
    with pytest.raises(br.BrowserError, match="blocked by the add-on's network filter .*points to a private"):
        await browser.navigate("https://rebind.example.com/a")
    with pytest.raises(br.BrowserError, match="it is not a page"):
        await browser.navigate("https://files.example.com/album.zip")
    with pytest.raises(br.BrowserError, match="net::ERR_NAME_NOT_RESOLVED"):  # Chromium's own words when the add-on has none
        await browser.navigate("https://nowhere.example.com/")
    browser._user_action = lambda gesture=True: None  # (keeps what the gate noted for this test)
    browser._refused = ("https://example.com/next", "only 3 redirect(s) per click are allowed in this browser")
    with pytest.raises(br.BrowserError, match=r"blocked \(to https://example.com/next\): only 3 redirect"):
        await browser.navigate("https://example.com/start")


async def test_slow_page_is_named_instead_of_TimeoutError(tmp_path):
    browser, calls, _ = make(tmp_path)

    async def cmd(method, params=None, page=True):
        if method == "Page.navigate":
            raise asyncio.TimeoutError
        return {}

    browser._cmd = cmd
    with pytest.raises(br.BrowserError, match="https://slow.example.com/ did not answer in time"):
        await browser.navigate("https://slow.example.com/")


async def test_gate_tells_big_when_the_page_itself_is_refused(tmp_path):
    browser, calls, _ = make(tmp_path)
    viewer = br._Viewer()
    browser._viewers.add(viewer)
    paused = {"requestId": "1", "frameId": MAIN, "resourceType": "Document", "request": {"url": "http://172.30.32.2/"}}
    await browser._gate(paused)
    await browser._gate({**paused, "requestId": "2", "frameId": "AD-FRAME"})
    notices = [m for m in texts(viewer) if m["t"] == "notice"]
    assert [n["big"] for n in notices] == [True, False]  # the page: in place of the picture; a frame: a small note
    assert browser._refused == ("http://172.30.32.2/", "addresses of private, local and internal networks are blocked")
    assert count(calls, "Fetch.failRequest") == 2 and count(calls, "Fetch.continueRequest") == 0
    browser._user_action()
    assert browser._refused is None


async def test_proxy_remembers_why_a_host_was_refused():
    async def resolver(host, port):
        return {"rebind.example.com": ["192.168.1.20"]}[host]

    proxy = bpx.FilteringProxy(resolver)
    port = await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT rebind.example.com:443 HTTP/1.1\r\n\r\n")
        await writer.drain()
        assert (await asyncio.wait_for(reader.read(4096), 5)).startswith(b"HTTP/1.1 403")
        writer.close()
        assert "private, local or internal" in proxy.blocked_hosts["rebind.example.com"]
        for i in range(250):  # the notes do not grow for ever
            proxy._note_blocked(f"h{i}.example.com", "x")
        assert len(proxy.blocked_hosts) <= 200
    finally:
        await proxy.stop()


# ---------------------------------------------------------------- the viewer WebSocket (aiohttp test client)
class Feed:
    name = type_name = "rss"

    async def feed_items(self):
        return [{"id": "1", "title": "Album", "link": "https://example.com/album", "handled": False}]


async def client_for(tmp_path, **kw):
    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "st", library_dir=tmp_path / "lib",
                 data_dir=tmp_path / "data", browser_enabled=True, **kw)
    ctl = SimpleNamespace(cfg=cfg, sources=[Feed()])
    app = web.Application()
    feed_web.register_feed_pages(app, ctl)
    browser = br.register_browser_pages(app, ctl)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, browser


async def read_texts(ws, until, limit=20):
    """The JSON messages of the viewer socket up to (and with) the first one of type ``until`` (or the close)."""
    out = []
    for _ in range(limit):
        msg = await asyncio.wait_for(ws.receive(), 5)
        if msg.type != web.WSMsgType.TEXT:
            break
        out.append(json.loads(msg.data))
        if out[-1]["t"] == until:
            break
    return out


async def test_image_without_chromium_says_so_in_the_viewer_and_on_the_media_page(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(br, "find_binary", lambda: None)  # the offline test build: no Chromium, no Xvfb, no browser user
    with caplog.at_level("WARNING"):
        client, browser = await client_for(tmp_path)
    try:
        assert "browser_enabled is on, but the browser cannot run" in caplog.text  # at the start, not only after a click
        feed = await (await client.get("/api/feed")).json()
        assert feed["browser"] is False and "Chromium is not installed" in feed["browser_problem"]
        assert feed["sources"][0]["items"][0]["link"] == "https://example.com/album"  # still there: opened in the own browser
        page = await client.get("/viewer?src=rss&item=1&url=https%3A%2F%2Fexample.com%2Falbum&n=1")
        assert page.status == 200 and 'id="fail"' in await page.text()
        ws = await client.ws_connect("/viewer/ws?src=rss&item=1&url=https%3A%2F%2Fexample.com%2Falbum&n=1")
        messages = await read_texts(ws, "error")
        assert messages == [{"t": "error", "message": br.NO_CHROMIUM, "permanent": True}]
        assert (await asyncio.wait_for(ws.receive(), 5)).type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED, web.WSMsgType.CLOSING)
        assert browser.unavailable == br.NO_CHROMIUM and browser._proc is None and browser._proxy is None
    finally:
        await client.close()


async def test_missing_sandbox_found_at_the_start_reaches_the_media_page(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "find_binary", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(br, "unprivileged_user", lambda: None)

    async def version(binary, ids, timeout=15.0):
        return "Chromium 150.0.1.2 built on Debian"

    async def no_sandbox(ids, timeout=10.0):
        return False

    monkeypatch.setattr(br, "read_chromium_version", version)
    monkeypatch.setattr(br, "detect_sandbox_support", no_sandbox)
    client, browser = await client_for(tmp_path)
    try:
        feed = await (await client.get("/api/feed")).json()
        assert feed["browser"] is True and feed["browser_problem"] == ""  # nothing is known before the first start
        ws = await client.ws_connect("/viewer/ws?url=https%3A%2F%2Fexample.com%2Falbum")
        messages = await read_texts(ws, "error")
        assert messages[-1]["permanent"] is True and "sandbox cannot work in this container" in messages[-1]["message"]
        feed = await (await client.get("/api/feed")).json()
        assert feed["browser"] is False and "browser_allow_unsandboxed" in feed["browser_problem"]
    finally:
        await client.close()


async def test_unexpected_start_failure_is_shown_not_swallowed(tmp_path, monkeypatch, caplog):
    client, browser = await client_for(tmp_path)

    async def boom():
        raise KeyError("targetId")

    browser.ensure_started = boom
    try:
        ws = await client.ws_connect("/viewer/ws?url=https%3A%2F%2Fexample.com%2Falbum")
        with caplog.at_level("ERROR"):
            messages = await read_texts(ws, "error")
        assert messages[-1]["t"] == "error" and messages[-1]["permanent"] is False and "targetId" in messages[-1]["message"]
        assert browser.unavailable == ""  # may pass: the Media page keeps the embedded browser
    finally:
        await client.close()


async def started_client(tmp_path):
    """The viewer socket in front of a "running" browser (commands recorded, nothing started)."""
    client, browser = await client_for(tmp_path)
    calls = []

    async def cmd(method, params=None, page=True):
        calls.append((method, params))
        return {}

    async def started():
        return None

    browser.ensure_started = started
    browser._cmd = cmd
    browser._cdp = FakeCdp()
    browser._alive = lambda: True
    browser._session, browser._main_frame = SESSION, MAIN
    return client, browser, calls


async def test_feed_item_with_a_refused_address_is_explained_in_place_of_the_picture(tmp_path):
    client, browser, calls = await started_client(tmp_path)
    try:
        ws = await client.ws_connect("/viewer/ws?src=rss&item=7&url=http%3A%2F%2F192.168.8.233%3A8123%2F&n=5")
        messages = await read_texts(ws, "notice")
        assert [m["t"] for m in messages] == ["state", "loading", "loaded", "notice"]
        assert messages[-1]["big"] is True and "http://192.168.8.233:8123/ is not opened" in messages[-1]["message"]
        assert count(calls, "Page.navigate") == 0
        await ws.close()
    finally:
        await client.close()


async def test_feed_item_click_loads_the_page_and_casts_although_the_first_start_is_refused(tmp_path):
    client, browser, calls = await started_client(tmp_path)
    refused = {"n": 2}
    plain = browser._cmd

    async def cmd(method, params=None, page=True):
        if method == "Page.startScreencast" and refused["n"] > 0:
            refused["n"] -= 1
            calls.append((method, params))
            raise br.BrowserError(NOT_ATTACHED)
        return await plain(method, params, page)

    browser._cmd = cmd
    try:
        ws = await client.ws_connect("/viewer/ws?src=rss&item=1&url=https%3A%2F%2Fexample.com%2Falbum&n=9")
        messages = await read_texts(ws, "loading")
        assert messages[-1] == {"t": "loading"}
        for _ in range(100):
            if browser._casting:
                break
            await asyncio.sleep(0.01)
        assert browser._casting is True and count(calls, "Page.startScreencast") == 3
        assert ("Page.navigate", {"url": "https://example.com/album"}) in calls
        browser._on_event("Page.frameNavigated", {"frame": {"id": MAIN, "url": "https://example.com/album"}}, SESSION)
        browser._on_event("Page.screencastFrame", {"data": "QUJD", "sessionId": 1, "metadata": {"offsetTop": 0}}, SESSION)
        frame = None
        for _ in range(20):
            msg = await asyncio.wait_for(ws.receive(), 5)
            if msg.type == web.WSMsgType.BINARY:
                frame = msg.data
                break
        assert frame == b"ABC"  # the picture reaches the viewer
        await ws.close()
    finally:
        await client.close()


async def test_a_refused_feed_item_is_explained_again_when_the_viewer_page_is_reloaded(tmp_path):
    client, browser, calls = await started_client(tmp_path)
    try:
        for _ in range(2):  # the click, then F5 (or Back / Forward to the same viewer address): the same n
            ws = await client.ws_connect("/viewer/ws?src=rss&item=7&url=http%3A%2F%2F192.168.8.233%3A8123%2F&n=5")
            messages = await read_texts(ws, "notice")
            assert messages[-1]["t"] == "notice" and messages[-1]["big"] is True
            assert "http://192.168.8.233:8123/ is not opened" in messages[-1]["message"]
            await ws.close()
        assert browser._requested is None
    finally:
        await client.close()


async def test_a_feed_item_that_did_not_load_is_tried_again_on_reload(tmp_path):
    client, browser, calls = await started_client(tmp_path)
    plain = browser._cmd

    async def cmd(method, params=None, page=True):
        if method == "Page.navigate":
            calls.append((method, params))
            return {"errorText": "net::ERR_NAME_NOT_RESOLVED"}
        return await plain(method, params, page)

    browser._cmd = cmd
    try:
        for _ in range(2):
            ws = await client.ws_connect("/viewer/ws?src=rss&item=1&url=https%3A%2F%2Fexample.com%2Falbum&n=9")
            messages = await read_texts(ws, "notice")
            assert messages[-1]["big"] is True and "net::ERR_NAME_NOT_RESOLVED" in messages[-1]["message"]
            await ws.close()
        assert count(calls, "Page.navigate") == 2
    finally:
        await client.close()


async def test_a_page_that_opened_is_kept_when_the_same_viewer_page_reconnects(tmp_path):
    client, browser, calls = await started_client(tmp_path)
    try:
        for _ in range(2):
            ws = await client.ws_connect("/viewer/ws?src=rss&item=1&url=https%3A%2F%2Fexample.com%2Falbum&n=9")
            await read_texts(ws, "loading")
            await ws.close()
        assert count(calls, "Page.navigate") == 1
    finally:
        await client.close()


async def test_the_viewer_is_told_at_once_while_the_screencast_start_hangs(tmp_path):
    client, browser, calls = await started_client(tmp_path)
    plain = browser._cmd
    hang = asyncio.Event()

    async def cmd(method, params=None, page=True):
        if method == "Page.startScreencast":
            calls.append((method, params))
            await hang.wait()  # Chromium does not answer
            raise asyncio.TimeoutError
        return await plain(method, params, page)

    browser._cmd = cmd
    try:
        ws = await client.ws_connect("/viewer/ws?src=rss&item=7&url=http%3A%2F%2F192.168.8.233%3A8123%2F&n=5")
        messages = await read_texts(ws, "notice")  # arrives although the screencast start has not come back
        assert messages[0]["t"] == "state" and messages[-1]["big"] is True
        assert count(calls, "Page.startScreencast") <= 1 and browser._casting is False
        hang.set()
        await ws.close()
    finally:
        hang.set()
        await client.close()


async def test_no_answer_is_not_asked_again_and_again(tmp_path, caplog):
    browser, calls, _ = make(tmp_path)

    async def cmd(method, params=None, page=True):
        calls.append((method, params))
        raise asyncio.TimeoutError

    browser._cmd = cmd
    with caplog.at_level("WARNING"):
        assert await browser._page_cmd_retrying("Page.startScreencast", {}) is False
    assert count(calls, "Page.startScreencast") == 1  # one wait of the command's own timeout, not twelve
    assert "got no answer in time" in caplog.text


# ---------------------------------------------------------------- a profile Chromium cannot use
def test_foreign_profile_entry_names_what_another_user_owns(tmp_path, monkeypatch):
    from car_media_hub import browser_proc as bp

    profile = tmp_path / "browser-profile"
    (profile / "Default").mkdir(parents=True)
    (profile / "Default" / "Cookies").write_text("x")
    (profile / "Local State").write_text("x")
    mine = os.lstat(profile).st_uid
    assert bp.foreign_profile_entry(profile, (mine, mine)) is None
    assert bp.foreign_profile_entry(profile, None) is None  # no user switch (development machine): nothing to compare
    assert bp.foreign_profile_entry(tmp_path / "missing", (mine, mine)) is None
    real = os.lstat

    def lstat(path, *a, **k):
        st = real(path, *a, **k)
        if str(path).replace(os.sep, "/").endswith("Default/Cookies"):
            return SimpleNamespace(st_uid=mine + 7)
        return st

    monkeypatch.setattr(bp.os, "lstat", lstat)
    assert bp.foreign_profile_entry(profile, (mine, mine)) == ("Default/Cookies", mine + 7)


def test_start_failure_names_a_profile_of_another_user():
    source = (ROOT / "app" / "car_media_hub" / "browser.py").read_text(encoding="utf-8")
    start = source.index('problem = f"Chromium exited at start (code {self._proc.returncode})"')
    block = source[start:start + 700]
    # the text still begins with "Chromium exited at start": the fallback to a start without the sandbox looks for it
    assert "foreign_profile_entry, profile, ids" in block and "belongs to another user" in block
    assert "delete that folder" in block and "raise BrowserError(problem)" in block


# ---------------------------------------------------------------- the pages
def test_media_page_asks_again_when_it_is_shown_from_the_back_cache():
    from car_media_hub.web import _PAGE

    assert "window.addEventListener('pageshow', function(ev){ if (ev.persisted) loadFeed(); });" in _PAGE


def test_viewer_page_shows_failures_in_place_of_the_picture():
    page = br._PAGE
    assert 'id="fail" hidden' in page and 'id="failopen"' in page and 'id="failretry"' in page and 'id="failback"' in page
    assert "fail('The embedded browser could not start'" in page and "m.permanent" in page
    assert "if (m.big) fail('The browser could not show this page'" in page
    assert "fail('The browser was closed'" in page and "fail('No connection to the add-on'" in page
    # a state message (title, address, download progress: they come all the time) no longer wipes a note
    assert "renderDownloads(m.downloads || []); show('')" not in page
    # the way out is only ever an http(s) address
    assert "p.protocol === 'http:' || p.protocol === 'https:'" in page and "noopener noreferrer nofollow" in page
    # a browser without createImageBitmap (or one that refuses a picture) still draws, and says when it cannot
    assert "function paintImage" in page and "if (!window.createImageBitmap) return paintImage(blob)" in page
    assert "fail('The picture cannot be shown'" in page


def test_media_page_names_a_browser_that_cannot_run():
    from car_media_hub.web import _PAGE

    assert 'id="feed-note" hidden' in _PAGE and "d.browser_problem" in _PAGE
    assert "browserOn = !!d.browser;" in _PAGE  # false while the browser cannot run: the items open in the own browser


def test_unavailable_reason(tmp_path, monkeypatch):
    off = SimpleNamespace(browser_enabled=False)
    on = SimpleNamespace(browser_enabled=True)
    monkeypatch.setattr(br, "find_binary", lambda: None)
    assert br.unavailable_reason(off) == "" and br.unavailable_reason(on) == br.NO_CHROMIUM
    monkeypatch.setattr(br, "find_binary", lambda: "/usr/bin/chromium")

    def no_user():
        raise RuntimeError("the user 'browser' does not exist in this image: the browser is not started as root")

    monkeypatch.setattr(br, "unprivileged_user", no_user)
    assert "does not exist in this image" in br.unavailable_reason(on)
    monkeypatch.setattr(br, "unprivileged_user", lambda: (1010, 1010))
    assert br.unavailable_reason(on) == ""


def test_docs_say_what_the_viewer_shows_when_it_cannot():
    docs = (ROOT / "DOCS.md").read_text(encoding="utf-8")
    assert "When the browser cannot show a page" in docs and "offline" in docs
