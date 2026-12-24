"""More than one tab: opening, switching, closing, the request gate of hidden tabs and downloads from each."""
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
                self.made = getattr(self, "made", 1) + 1
                return {"targetId": f"T{self.made}"}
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
    await browser.open_in_new_tab("https://two.example.com/")
    return browser, calls


async def test_new_tab_is_gated_before_it_loads_and_the_first_one_stays(tmp_path):
    browser, calls = await opened(tmp_path)
    methods = [(m, s) for m, _, s in calls]
    assert methods.index(("Fetch.enable", "S-T2")) < methods.index(("Page.navigate", "S-T2"))
    assert browser._tab_index == 1 and browser._tabs[0]["url"] == "https://one.example.com/"
    assert [t["url"] for t in browser._status()["tabs"]][0] == "https://one.example.com/"


async def three(tmp_path):
    browser, calls = await opened(tmp_path)
    await browser.open_in_new_tab("https://three.example.com/")
    return browser, calls


def shown_targets(browser):
    return [browser._target if tab is None else tab["_target"] for tab in browser._tabs]


async def test_there_is_never_a_fourth_tab(tmp_path):
    browser, calls = await three(tmp_path)
    assert shown_targets(browser) == ["T1", "T2", "T3"] and browser._tab_index == 2
    for start, used in ((0, 2), (1, 2), (2, 1)):
        await browser.switch_tab(start)
        await browser.open_in_new_tab("https://four.example.com/")
        assert browser._tab_index == used and shown_targets(browser) == ["T1", "T2", "T3"]
    assert sum(m == "Target.createTarget" for m, _, _ in calls) == 2
    assert not [s for m, p, s in calls if m == "Page.navigate" and s == "S-T1"]


async def test_closing_the_middle_tab_renumbers_the_later_one_and_its_downloads(tmp_path):
    browser, calls = await three(tmp_path)
    browser.downloads = {"a": {"tab": 2, "state": "running"}, "b": {"tab": 3, "state": "running"}}
    await browser.switch_tab(1)
    await browser.handle({"t": "closetab"})
    assert shown_targets(browser) == ["T1", "T3"] and browser._tab_index == 0 and browser._session == "S-T1"
    assert [d["tab"] for d in browser.downloads.values()] == [0, 2]
    await browser.switch_tab(1)
    assert browser._session == "S-T3" and browser.url == ""


async def test_the_first_tab_cannot_be_closed(tmp_path):
    browser, calls = await three(tmp_path)
    await browser.switch_tab(0)
    await browser.handle({"t": "closetab"})
    assert len(browser._tabs) == 3 and not [m for m, _, _ in calls if m == "Target.closeTarget"]


async def test_switching_and_closing(tmp_path):
    browser, calls = await opened(tmp_path)
    await browser.handle({"t": "tab", "i": 0})
    assert browser._session == "S-T1" and browser.url == "https://one.example.com/"
    await browser.handle({"t": "tab", "i": 1})
    await browser.handle({"t": "closetab"})
    assert browser._session == "S-T1" and browser._tabs == [] and browser._status()["tabs"] == []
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


async def test_a_new_tab_that_closes_itself_returns_to_the_first(tmp_path):
    browser, _ = await opened(tmp_path)
    browser._on_event("Target.targetDestroyed", {"targetId": "T2"}, None)
    await asyncio.sleep(0.05)
    assert browser._tabs == [] and browser._tab_index == 0 and browser._session == "S-T1"
