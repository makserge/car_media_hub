"""The second tab: opening, switching, closing, its request gate and downloads started in either tab."""
import asyncio
import time
from types import SimpleNamespace

from car_media_hub import browser as br
from car_media_hub.config import Config


def make(tmp_path):
    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "st", library_dir=tmp_path / "lib",
                 data_dir=tmp_path / "data", browser_enabled=True)
    browser = br.EmbeddedBrowser(SimpleNamespace(cfg=cfg, sources=[]))
    calls = []

    class Cdp:
        async def send(self, method, params=None, session=None, timeout=20.0):
            calls.append((method, params, session))
            if method == "Target.createTarget":
                return {"targetId": "T2"}
            if method == "Target.attachToTarget":
                return {"sessionId": "S-" + params["targetId"]}
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "F-" + session}}}
            return {}

    browser._cdp = Cdp()
    browser._target, browser._session, browser._main_frame = "T1", "S-T1", "F-S-T1"
    browser.url = "https://one.example.com/"
    return browser, calls


async def opened(tmp_path):
    browser, calls = make(tmp_path)
    await browser.open_in_second_tab("https://two.example.com/")
    return browser, calls


async def test_second_tab_is_gated_before_it_loads_and_the_first_one_stays(tmp_path):
    browser, calls = await opened(tmp_path)
    methods = [(m, s) for m, _, s in calls]
    assert methods.index(("Fetch.enable", "S-T2")) < methods.index(("Page.navigate", "S-T2"))
    assert browser._tab_index == 1 and browser._parked["url"] == "https://one.example.com/"
    assert [t["url"] for t in browser._status()["tabs"]][0] == "https://one.example.com/"


async def test_there_is_never_a_third_tab(tmp_path):
    browser, calls = await opened(tmp_path)
    for start in (1, 0):
        await browser.switch_tab(start)
        await browser.open_in_second_tab("https://three.example.com/")
        assert browser._tab_index == 1 and browser._parked["_target"] == "T1"
    assert sum(m == "Target.createTarget" for m, _, _ in calls) == 1


async def test_switching_and_closing(tmp_path):
    browser, calls = await opened(tmp_path)
    await browser.handle({"t": "tab", "i": 0})
    assert browser._session == "S-T1" and browser.url == "https://one.example.com/"
    await browser.handle({"t": "tab", "i": 1})
    await browser.handle({"t": "closetab"})
    assert browser._session == "S-T1" and browser._parked is None and browser._status()["tabs"] == []
    assert ("Target.closeTarget", {"targetId": "T2"}, None) in calls


async def test_the_hidden_tab_is_still_gated(tmp_path):
    browser, calls = await opened(tmp_path)
    for request, url in (("r1", "https://ok.example.com/x"), ("r2", "http://192.168.1.1/admin")):
        browser._on_event("Fetch.requestPaused", {"requestId": request, "request": {"url": url}}, "S-T1")
    await asyncio.sleep(0.05)
    assert ("Fetch.continueRequest", {"requestId": "r1"}, "S-T1") in calls
    assert ("Fetch.failRequest", {"requestId": "r2", "errorReason": "BlockedByClient"}, "S-T1") in calls


async def test_downloads_from_both_tabs_are_allowed_and_tagged(tmp_path):
    browser, _ = await opened(tmp_path)
    for guid, frame in (("g1", "F-S-T1"), ("g2", "F-S-T2")):
        browser._gesture_until = time.monotonic() + 3
        browser._on_event("Browser.downloadWillBegin", {"guid": guid, "suggestedFilename": guid + ".zip",
                                                        "url": "https://x.example.com/a.zip", "frameId": frame}, None)
    assert [(d["tab"], d["state"]) for d in browser.downloads.values()] == [(1, "running"), (2, "running")]


async def test_a_second_tab_that_closes_itself_returns_to_the_first(tmp_path):
    browser, _ = await opened(tmp_path)
    browser._on_event("Target.targetDestroyed", {"targetId": "T2"}, None)
    await asyncio.sleep(0.05)
    assert browser._parked is None and browser._tab_index == 0 and browser._session == "S-T1"
