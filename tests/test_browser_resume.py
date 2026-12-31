"""Unfinished browser downloads: kept, continued by the add-on, unpacked as far as they go, deleted after 30 days."""
import asyncio
import io
import json
import os
import random
import shutil
import tarfile
import time
import zipfile
from types import SimpleNamespace

import pytest
from aiohttp import web

from car_media_hub import archive as ar
from car_media_hub import browser as br
from car_media_hub import browser_partial as bp
from car_media_hub import browser_resume as rs
from car_media_hub.config import Config

GUID = "11111111-2222-3333-4444-555555555555"
NEW = "aaaaaaaa-2222-3333-4444-555555555555"
DATA = random.Random(1).randbytes(900_000)
needs_bsdtar = pytest.mark.skipif(shutil.which("bsdtar") is None, reason="needs bsdtar")


class Server:
    """Serves DATA; what it does wrong is set by the test."""

    def __init__(self):
        self.data, self.ranges, self.status, self.html, self.cut, self.requests = DATA, True, 0, False, [], []

    async def file(self, request):
        self.requests.append((request.path, dict(request.headers)))
        if self.status:
            return web.Response(status=self.status)
        if self.html:
            return web.Response(text="<html>log in</html>", content_type="text/html")
        start = int(request.headers.get("Range", "bytes=0-")[6:-1]) if self.ranges else 0
        body, headers = self.data[start:], {"Content-Type": "application/zip"}
        if self.ranges:
            headers["Content-Range"] = f"bytes {start}-{len(self.data) - 1}/{len(self.data)}"
        response = web.StreamResponse(status=206 if self.ranges else 200, headers=headers)
        response.content_length = len(body)
        await response.prepare(request)
        stop = self.cut.pop(0) if self.cut else None
        await response.write(body[:stop])
        if stop is not None:
            await asyncio.sleep(0.1)  # the client has read it
            request.transport.close()
        return response

    async def moved(self, request):
        self.requests.append((request.path, dict(request.headers)))
        raise web.HTTPFound("/file")


@pytest.fixture
async def server():
    srv = Server()
    app = web.Application()
    app.router.add_get("/file", srv.file)
    app.router.add_get("/moved", srv.moved)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    srv.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    yield srv
    await runner.cleanup()


def make(tmp_path, **kw):
    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "st", library_dir=tmp_path / "lib",
                 data_dir=tmp_path / "data", browser_enabled=True, **kw)
    cfg.browser_incoming_dir.mkdir(parents=True, exist_ok=True)
    cfg.browser_ready_dir.mkdir(parents=True, exist_ok=True)
    browser = br.EmbeddedBrowser(SimpleNamespace(cfg=cfg, sources=[]))
    browser.calls = []

    async def cmd(method, params=None, page=True):
        browser.calls.append(method)
        if method == "Network.getCookies":
            return {"cookies": [{"name": "sid", "value": "42"}]}
        if method == "Browser.cancelDownload":  # as Chromium does it: the file goes, then the event comes
            (cfg.browser_incoming_dir / (params["guid"] + ".crdownload")).unlink(missing_ok=True)
            progress(browser, 0, "canceled", params["guid"])
        return {}

    async def started():
        return None

    async def resolve(host, port):
        return host

    browser._cmd, browser.ensure_started, browser._alive = cmd, started, lambda: True
    browser._agent = "TestAgent"
    browser._policy = bp.Policy(check=lambda url: url, resolve=resolve, read_timeout=2)
    return browser, cfg


def progress(browser, received, state="inProgress", guid=GUID, total=len(DATA)):
    browser._on_event("Browser.downloadProgress", {"guid": guid, "state": state, "receivedBytes": received, "totalBytes": total}, None)


async def until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


async def begin(browser, cfg, url, have=300_000, guid=GUID, name="Album.zip", data=DATA):
    """Chromium downloads ``have`` bytes."""
    browser._user_action()
    browser._on_event("Browser.downloadWillBegin", {"guid": guid, "suggestedFilename": name, "url": url}, None)
    (cfg.browser_incoming_dir / f"{guid}.crdownload").write_bytes(data[:have])
    progress(browser, have, guid=guid, total=len(data))
    await until(lambda: guid not in browser._live or browser._live[guid].get("kept"))


def stuck(browser, guid=GUID):
    browser._live[guid]["moved"] -= rs.STALL_SECONDS + 1
    browser._live[guid].pop("next", None)
    browser._check_stalls()


def state(browser, guid=GUID):
    return browser.downloads[guid]["state"]


async def test_a_stuck_download_is_continued_with_the_browser_cookies(tmp_path, server):
    browser, cfg = make(tmp_path)
    browser.url = "https://site.example.com/album?x=1"
    await begin(browser, cfg, server.url + "/moved")
    browser._check_stalls()
    assert not browser._live[GUID].get("probing")  # data came a moment ago
    stuck(browser)
    await until(lambda: state(browser) == "done")
    assert (cfg.browser_ready_dir / "Album.zip").read_bytes() == DATA
    path, headers = server.requests[-1]
    assert path == "/file" and headers["Range"] == f"bytes={300_000 - bp.OVERLAP}-"
    assert headers["Cookie"] == "sid=42" and headers["User-Agent"] == "TestAgent"
    assert headers["Referer"] == "https://site.example.com/"  # only the site, not the page, to another host
    assert not list(cfg.browser_partial_dir.iterdir())


@pytest.mark.parametrize("wrong, says", [
    ({"ranges": False}, "does not support"), ({"status": 403}, "no longer valid"), ({"html": True}, "web page"),
    ({"data": DATA + b"x"}, "another size"), ({"data": b"x" * len(DATA)}, "changed")])
async def test_when_it_cannot_be_continued_chromium_keeps_its_connection(tmp_path, server, wrong, says):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    vars(server).update(wrong)
    stuck(browser)
    await until(lambda: browser.downloads[GUID]["note"])
    assert says in browser.downloads[GUID]["note"]
    assert state(browser) == "running" and "Browser.cancelDownload" not in browser.calls
    count = len(server.requests)
    stuck(browser)
    await asyncio.sleep(0.05)
    assert len(server.requests) == count  # not asked again and again
    progress(browser, 400_000)  # it moves again: the note goes
    assert browser.downloads[GUID]["note"] == ""


async def test_a_busy_server_costs_chromium_its_connection_only_after_some_tries(tmp_path, server, monkeypatch):
    monkeypatch.setattr(rs, "BACKOFF", (0.01, 0.01))
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    server.status = 503
    for i in range(1, rs.BUSY_TRIES):
        stuck(browser)
        await until(lambda: not browser._live[GUID]["probing"])
        assert "Browser.cancelDownload" not in browser.calls
    stuck(browser)
    await until(lambda: state(browser) == "paused")
    assert "503" in browser.downloads[GUID]["note"]
    assert browser.downloads[GUID]["received"] == 300_000


async def test_stop_keeps_the_piece_and_resume_goes_on_through_lost_connections(tmp_path, server, monkeypatch):
    monkeypatch.setattr(rs, "BACKOFF", (0.01, 0.01))
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    assert await browser.cancel_download(GUID)
    assert state(browser) == "paused" and browser._store.size(GUID) == 300_000
    assert not list(cfg.browser_incoming_dir.iterdir())
    server.cut = [100_000, 200_000, 150_000]
    assert browser.resume_download(GUID) and not browser.resume_download(GUID)
    await until(lambda: state(browser) == "done")
    assert (cfg.browser_ready_dir / "Album.zip").read_bytes() == DATA
    assert len(server.requests) == 4


async def test_a_download_chromium_gives_up_is_continued(tmp_path, server):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    progress(browser, 0, "canceled")
    await until(lambda: state(browser) == "done")
    assert (cfg.browser_ready_dir / "Album.zip").read_bytes() == DATA


async def test_stopping_the_continued_transfer(tmp_path, server, monkeypatch):
    monkeypatch.setattr(rs, "BACKOFF", (60,) * 6)
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    await browser.cancel_download(GUID)
    server.cut = [100_000]
    browser.resume_download(GUID)
    await until(lambda: "next try" in browser.downloads[GUID]["note"])
    assert await browser.cancel_download(GUID)
    await asyncio.sleep(0.02)
    assert state(browser) == "paused" and not browser._jobs
    assert browser._store.size(GUID) > 300_000


async def test_an_ordinary_download_leaves_nothing_behind(tmp_path, server):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file", have=len(DATA))
    os.rename(cfg.browser_incoming_dir / f"{GUID}.crdownload", cfg.browser_incoming_dir / GUID)
    progress(browser, len(DATA), "completed")
    await until(lambda: state(browser) == "done")
    assert (cfg.browser_ready_dir / "Album.zip").read_bytes() == DATA
    assert not list(cfg.browser_partial_dir.iterdir()) and not browser._pieces and not browser._live


async def test_a_fresh_link_of_the_same_file_continues_the_paused_piece(tmp_path, server):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, "http://127.0.0.1:1/expired")
    await browser.cancel_download(GUID)
    await begin(browser, cfg, server.url + "/file", have=1000, guid=NEW)
    await until(lambda: state(browser) == "done")
    assert NEW not in browser.downloads
    assert (cfg.browser_ready_dir / "Album.zip").read_bytes() == DATA


def shows(browser, url):
    browser._on_event("Page.frameNavigated", {"frame": {"id": "", "url": url}}, None)


async def test_the_page_is_kept_and_opened_again_and_its_new_link_continues_the_piece(tmp_path, server, caplog):
    caplog.set_level("INFO")
    browser, cfg = make(tmp_path)
    browser._item = ("rss", "7")
    page = "https://music.example.com/album?sid=SECRET1"
    shows(browser, page)
    shows(browser, "about:blank")  # not a page of the web
    server.status = 403
    await begin(browser, cfg, server.url + "/file?token=SECRET2")
    await browser.cancel_download(GUID)
    browser.resume_download(GUID)
    await until(lambda: "no longer valid" in browser.downloads[GUID]["note"])
    await asyncio.sleep(0.05)

    again, _ = make(tmp_path)  # the add-on was restarted
    await again.load_pieces()
    row = again.downloads[GUID]
    assert (row["again"], row["site"]) == ("page", "music.example.com")
    assert "SECRET" not in json.dumps([again.recent_downloads(), again._status()])
    opened = []
    plain = again._cmd

    async def cmd(method, params=None, page=True):
        if method == "Page.navigate":
            opened.append(params["url"])
        return await plain(method, params, page)

    again._cmd = cmd
    assert await again.open_item("", "", "", "5", GUID) and opened == [page] and again._item == ("rss", "7")
    assert not await again.open_item("", "", "", "5", GUID) and len(opened) == 1  # the same viewer reconnects
    await again.handle({"t": "again", "id": GUID})
    assert opened == [page, page]
    with pytest.raises(br.BrowserError):
        await again.handle({"t": "again", "id": NEW})
    server.status = 0
    await begin(again, cfg, server.url + "/file?token=SECRET3", have=1000, guid=NEW)
    await until(lambda: state(again) == "done")
    assert server.requests[-1][1]["Range"].startswith("bytes=2") and NEW not in again.downloads
    assert (cfg.browser_ready_dir / "Album.zip").read_bytes() == DATA
    assert "SECRET" not in "".join(r.getMessage() for r in caplog.records if r.name.startswith("car_media_hub"))


@pytest.mark.parametrize("record, expected", [
    ({"page": "https://a.example/x?s=1", "referer": "https://a.example/"}, ("https://a.example/x?s=1", "page")),
    ({"referer": "https://a.example/x?s=1"}, ("https://a.example/x?s=1", "page")),
    ({"referer": "https://a.example/"}, ("https://a.example/", "site")),
    ({"referer": "https://dl.example:8443/f?token=1"}, ("https://dl.example:8443/", "site")),  # the file itself, no page
    ({"page": "javascript:alert(1)"}, ("https://dl.example:8443/", "site")),
    ({"url": "blob:https://a.example/1"}, ("", "")),
    ({"url": "https://[bad/"}, ("", "")),
])
def test_which_page_is_opened_again(record, expected):
    assert rs.page_again({"page": "", "referer": "", "url": "https://dl.example:8443/f?token=1", **record}) == expected


async def test_a_download_of_a_new_tab_belongs_to_the_page_that_opened_it(tmp_path, server):
    browser, cfg = make(tmp_path)
    browser._tabs, browser._tab_index = [{**{n: getattr(browser, n) for n in br.TAB_FIELDS}, "_main_frame": "one"}, None], 1
    browser._tabs[0]["_page"] = "https://one.example/"
    browser._page, browser._main_frame, browser.url = "https://two.example/", "two", server.url + "/file"
    for guid, frame in ((GUID, "one"), (NEW, "two")):
        browser._user_action()
        browser._on_event("Browser.downloadWillBegin", {"guid": guid, "frameId": frame, "suggestedFilename": "A.zip",
                                                       "url": server.url + "/file"}, None)
    assert [browser._pieces[g]["page"] for g in (GUID, NEW)] == ["https://one.example/", "https://two.example/"]


async def test_of_two_pieces_of_one_size_the_one_with_the_same_name_goes_on(tmp_path, server):
    browser, cfg = make(tmp_path)
    for guid, name in (("33333333-1", "Other.zip"), (GUID, "Album.zip")):
        await begin(browser, cfg, "http://127.0.0.1:1/expired", guid=guid, name=name)
        browser._live[guid]["matched"] = True
        await browser.cancel_download(guid)
    await begin(browser, cfg, server.url + "/file?t=2", have=1000, guid=NEW)
    await until(lambda: state(browser) == "done")
    assert state(browser, "33333333-1") == "paused"


async def test_another_file_of_the_same_size_is_left_alone(tmp_path, server):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, "http://127.0.0.1:1/expired")
    await browser.cancel_download(GUID)
    server.data = b"y" * len(DATA)
    await begin(browser, cfg, server.url + "/file", have=1000, guid=NEW, data=server.data)
    await until(lambda: server.requests and state(browser) == "paused")
    assert state(browser, NEW) == "running"
    assert browser._pieces[GUID]["url"].endswith("/expired")


async def test_pieces_survive_a_restart_of_the_add_on(tmp_path, server):
    browser, cfg = make(tmp_path)
    browser._item = ("rss", "7")
    await begin(browser, cfg, server.url + "/file")
    # a crash: nothing was cancelled, the process is just gone
    (cfg.browser_partial_dir / "22222222-orphan.part").write_bytes(b"x")
    again, _ = make(tmp_path)
    await again.load_pieces()
    row = again.downloads[GUID]
    assert row["state"] == "paused" and row["received"] == 300_000 and list(again.downloads) == [GUID]
    assert "url" not in json.dumps(again.recent_downloads())  # the address may hold a token
    assert not (cfg.browser_partial_dir / "22222222-orphan.part").exists()
    done = []
    again.controller.sources = [SimpleNamespace(name="rss", mark_handled=done.append)]
    shutil.rmtree(cfg.browser_incoming_dir)  # the start of the browser empties it
    again.resume_download(GUID)
    await until(lambda: state(again) == "done")
    assert done == ["7"]
    assert (cfg.browser_ready_dir / "Album.zip").read_bytes() == DATA


async def test_the_session_limit_continues_and_an_ordinary_stop_pauses(tmp_path, server):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    browser._chromium_gone()
    assert state(browser) == "paused"
    browser.downloads[GUID]["state"] = "running"
    browser._live[GUID] = {"kept": True, "ended": asyncio.Event()}
    browser._chromium_gone(resume=True)
    await until(lambda: state(browser) == "done")


async def test_session_cookies_outlive_the_browser_but_are_not_written_to_disk(tmp_path, server):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    await until(lambda: browser._session_cookies.get(server.url + "/file"))
    await browser.cancel_download(GUID)
    await asyncio.sleep(0.05)
    assert "sid" not in (cfg.browser_partial_dir / f"{GUID}.json").read_text()

    async def forgot(method, params=None, page=True):
        return {}

    browser._cmd = forgot  # a new Chromium: the session cookies are gone
    browser.resume_download(GUID)
    await until(lambda: state(browser) == "done")
    assert server.requests[-1][1]["Cookie"] == "sid=42" and not browser._session_cookies


async def test_delete_and_the_30_day_limit(tmp_path, server):
    browser, cfg = make(tmp_path)
    for guid, age in ((GUID, 31), (NEW, 29)):
        await begin(browser, cfg, server.url + "/file", guid=guid, data=DATA[:-age])  # (another size: another file)
        await browser.cancel_download(guid)
        os.utime(browser._store.part(guid), (time.time() - age * 86400,) * 2)
    await browser.housekeep()
    assert list(browser.downloads) == [NEW]
    assert sorted(p.name for p in cfg.browser_partial_dir.iterdir()) == [f"{NEW}.json", f"{NEW}.part"]
    assert await browser.delete_download(NEW)
    assert not list(cfg.browser_partial_dir.iterdir()) and not browser.downloads


def test_an_almost_full_disk_takes_the_oldest_pieces_first(tmp_path):
    store = bp.PartialStore(tmp_path)
    now = time.time()
    for i, age in enumerate((3, 9, 1)):
        path = store.part(f"0000000{i}")
        path.write_bytes(b"x" * 100)
        os.utime(path, (now - age * 86400,) * 2)
    ids = ["00000000", "00000001", "00000002"]
    assert store.outdated(ids, bp.LOW_SPACE_BYTES, now) == []
    assert [g for g, _ in store.outdated(ids, bp.LOW_SPACE_BYTES - 150, now)] == ["00000001", "00000000"]


async def test_too_little_space_pauses(tmp_path, server, monkeypatch):
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file")
    await browser.cancel_download(GUID)
    monkeypatch.setattr(rs, "RESERVE_BYTES", 1 << 60)
    browser.resume_download(GUID)
    await until(lambda: state(browser) == "paused")
    assert "free space" in browser.downloads[GUID]["note"]


async def test_the_size_limit_leaves_no_piece(tmp_path, server):
    browser, cfg = make(tmp_path, max_release_size_mb=1)
    await begin(browser, cfg, server.url + "/file")
    progress(browser, 2 * 1024 * 1024, total=0)
    await until(lambda: state(browser) == "canceled" and not list(cfg.browser_partial_dir.iterdir()))


async def test_a_planted_link_is_not_kept(tmp_path):
    browser, cfg = make(tmp_path)
    secret = tmp_path / "options.json"
    secret.write_text("{secret}")
    store = browser._store
    os.symlink(secret, cfg.browser_incoming_dir / f"{GUID}.crdownload")
    with pytest.raises((ValueError, OSError)):
        store.keep({"id": GUID}, cfg.browser_incoming_dir, os.getuid())
    os.unlink(cfg.browser_incoming_dir / f"{GUID}.crdownload")
    os.link(secret, cfg.browser_incoming_dir / f"{GUID}.crdownload")
    with pytest.raises(ValueError):
        store.keep({"id": GUID}, cfg.browser_incoming_dir, os.getuid())
    assert not store.part(GUID).exists()


async def test_addresses_of_the_local_network_are_refused_by_default():
    async def cookies(url):
        return ""
    for url in ("http://127.0.0.1:8099/x", "http://192.168.1.1/x", "file:///etc/passwd"):
        with pytest.raises(bp.ResumeRefused):
            await bp.open_rest(url, 0, b"", 0, {}, cookies, bp.Policy())


# ---- unpacking
def reachable(tmp_path):
    """As root the extractor runs as its own user, which must get through pytest's private folders."""
    if os.geteuid() == 0:
        for folder in (tmp_path, *tmp_path.parents):
            os.chmod(folder, os.stat(folder).st_mode | 0o001)


def album(kind):
    """An archive of six incompressible 100 kB tracks."""
    tracks = {f"Album/{i:02d}.mp3": random.Random(i).randbytes(100_000) for i in range(6)}
    out = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in tracks.items():
                z.writestr(name, data)
    else:
        with tarfile.open(fileobj=out, mode="w:gz" if kind == "tar.gz" else "w") as t:
            for name, data in tracks.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
    return tracks, out.getvalue()


@needs_bsdtar
@pytest.mark.parametrize("kind", ["zip", "tar", "tar.gz"])
async def test_the_complete_files_of_a_piece_are_unpacked(tmp_path, server, kind):
    reachable(tmp_path)
    browser, cfg = make(tmp_path)
    tracks, data = album(kind)
    await begin(browser, cfg, server.url + "/file", have=350_000, name=f"My Album.{kind}", data=data)
    await browser.cancel_download(GUID)
    assert browser.unpack_download(GUID)
    await until(lambda: state(browser) == "paused")
    assert "3 complete files" in browser.downloads[GUID]["note"]
    out = cfg.browser_ready_dir / "My Album (incomplete)"
    got = {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*.mp3")}
    assert got == {name: tracks[name] for name in list(tracks)[:3]}
    assert browser._store.size(GUID) == 350_000  # the piece can still be continued


@needs_bsdtar
@pytest.mark.parametrize("name, have, says", [("A.zip", 50_000, "no complete file"), ("A.7z", 350_000, "at the end")])
async def test_a_piece_without_a_complete_file_says_so(tmp_path, server, name, have, says):
    reachable(tmp_path)
    browser, cfg = make(tmp_path)
    await begin(browser, cfg, server.url + "/file", have=have, name=name, data=album("zip")[1])
    await browser.cancel_download(GUID)
    browser.unpack_download(GUID)
    await until(lambda: state(browser) == "paused")
    assert says in browser.downloads[GUID]["note"]
    assert not list(cfg.browser_ready_dir.iterdir())
    assert not cfg.browser_salvage_dir.exists() or not list(cfg.browser_salvage_dir.iterdir())


@needs_bsdtar
@pytest.mark.parametrize("known", [True, False])
def test_the_cut_off_file_is_found_although_all_file_times_are_equal(tmp_path, monkeypatch, known):
    reachable(tmp_path)
    tracks, data = album("zip")
    (tmp_path / "p").write_bytes(data[:350_000])
    extract, listing = ar._run_extractor, ar._validate_bsdtar_listing

    def same_time(command, dest, *args, **kw):
        try:
            return extract(command, dest, *args, **kw)
        finally:
            for path in dest.rglob("*.mp3"):  # as on Linux when small files are written within one clock tick
                os.utime(path, (1e9, 1e9 if path.name != "00.mp3" else 1e9 - 5))

    monkeypatch.setattr(ar, "_run_extractor", same_time)
    if not known:
        monkeypatch.setattr(ar, "_validate_bsdtar_listing", lambda *a, **kw: listing(*a, **kw) and ["other"])
    count = ar.salvage(tmp_path / "p", "x.zip", tmp_path / "out")
    names = sorted(p.name for p in (tmp_path / "out").rglob("*.mp3"))
    assert names == (["00.mp3", "01.mp3", "02.mp3"] if known else ["00.mp3"]) and count == len(names)
    assert all((tmp_path / "out/Album" / n).read_bytes() == tracks[f"Album/{n}"] for n in names)


@needs_bsdtar
def test_a_piece_with_a_link_or_a_path_outside_is_refused(tmp_path):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as t:
        info = tarfile.TarInfo("../evil.mp3")
        info.size = 3
        t.addfile(info, io.BytesIO(b"abc"))
    (tmp_path / "p").write_bytes(out.getvalue())
    with pytest.raises(ar.ArchiveError):
        ar.salvage(tmp_path / "p", "x.tar", tmp_path / "out")
    assert not (tmp_path / "evil.mp3").exists()


async def test_the_routes(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "st", library_dir=tmp_path / "lib",
                 data_dir=tmp_path / "data", browser_enabled=True)
    store = bp.PartialStore(cfg.browser_partial_dir)
    store.root.mkdir(parents=True)
    store.part(GUID).write_bytes(b"abc")
    store.save({"id": GUID, "name": "A.zip", "url": "https://x.example.com/a", "referer": "", "total": 10})
    app = web.Application()
    br.register_browser_pages(app, SimpleNamespace(cfg=cfg, sources=[]))
    async with TestClient(TestServer(app)) as client:
        rows = (await (await client.get("/api/browser/downloads")).json())["downloads"]
        assert [(r["name"], r["state"], r["received"], r["total"]) for r in rows] == [("A.zip", "paused", 3, 10)]
        for path in ("cancel", "resume", "unpack", "delete"):
            assert (await client.post(f"/api/browser/downloads/{path}", json={})).status == 400
            assert (await (await client.post(f"/api/browser/downloads/{path}", json={"id": "none"})).json()) == {"ok": False}
        assert (await (await client.post("/api/browser/downloads/delete", json={"id": GUID})).json()) == {"ok": True}
        assert (await (await client.get("/api/browser/downloads")).json())["downloads"] == []


def test_open_the_page_prefers_the_feeds_link_of_the_item():
    from car_media_hub.browser_resume import page_again

    piece = {"page": "https://host.example/download", "referer": "", "url": "https://files.example/a.zip",
             "feed": "https://feed.example/item/7"}
    assert page_again(piece) == ("https://feed.example/item/7", "page")
    assert page_again({**piece, "feed": ""}) == ("https://host.example/download", "page")


async def test_the_session_limit_does_not_cut_off_a_running_download(tmp_path):
    browser = make(tmp_path)[0]
    sent = []

    class Cdp:
        async def send(self, method, params=None, session=None):
            sent.append((method, params, session))

    browser._cdp, browser._session, browser._blanked = Cdp(), "s1", False
    browser.downloads["g"] = {"state": "running"}
    assert await browser._outlive_for_download() and await browser._outlive_for_download()
    assert sent == [("Page.navigate", {"url": "about:blank"}, "s1")]
    browser.downloads["g"]["state"] = "done"
    assert not await browser._outlive_for_download()
