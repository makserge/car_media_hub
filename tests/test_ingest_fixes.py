"""Imports must not lose music: files that arrive during an import, names with leading dots, unfinished downloads,
empty folders, a feed that is down, a file that does not fit, and items that share a link."""
from __future__ import annotations

import os
import zipfile

import aiohttp
import pytest
from aiohttp import web

from car_media_hub import diskspace
from car_media_hub.config import Config
from car_media_hub.db import Database
from car_media_hub.names import is_hidden_entry
from car_media_hub.pipeline import Controller
from car_media_hub.rss import item_key
from car_media_hub.rss.feed import FeedItem
from car_media_hub.sources.fetch import HttpClient, download_file
from car_media_hub.sources.inbox import InboxSource
from car_media_hub.sources.remote import RemoteFile, RemoteRelease, RemoteSource
from car_media_hub.sources.rss import RssSource

GB = 1024**3


class FakeHA:
    async def persistent_create(self, *args):
        pass

    async def persistent_dismiss(self, *args):
        pass

    async def notify(self, *args, **kwargs):
        pass


def make_cfg(tmp_path, **options):
    options = {"settle_seconds": 0, "min_free_space_gb": 0, **options}
    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "staging", library_dir=tmp_path / "library",
                 data_dir=tmp_path / "data", **options)
    for folder in (cfg.inbox_dir, cfg.staging_dir, cfg.library_dir, cfg.data_dir):
        folder.mkdir(parents=True, exist_ok=True)
    return cfg


def audio():
    return b"ID3\x04\x00\x00\x00\x00\x00\x00" + os.urandom(2048)


async def scan(ctl, times=2):
    for _ in range(times):
        await ctl.scan_once()


def controller(tmp_path, cfg):
    inbox = InboxSource(cfg)
    return inbox, Controller(cfg, Database(tmp_path / "db.sqlite"), FakeHA(), [inbox])


def library(cfg):
    return sorted(p.name for p in cfg.library_dir.rglob("*") if p.is_file())


# ---- inbox
def during_import(monkeypatch, inbox, action):
    """Run ``action`` once, after the first import and before its source entry is finalized."""
    real, pending = inbox.finalize, [action]

    async def finalize(cand, outcome):
        if pending:
            pending.pop()()
        await real(cand, outcome)

    monkeypatch.setattr(inbox, "finalize", finalize)


@pytest.mark.parametrize("delete_source", [True, False])
async def test_files_added_during_the_import_are_imported_too(tmp_path, monkeypatch, delete_source):
    cfg = make_cfg(tmp_path, delete_source=delete_source)
    inbox, ctl = controller(tmp_path, cfg)
    album = cfg.inbox_dir / "Album"
    album.mkdir()
    (album / "01.mp3").write_bytes(audio())
    during_import(monkeypatch, inbox, lambda: (album / "02.mp3").write_bytes(audio()))
    await scan(ctl)
    assert (album / "02.mp3").is_file()
    await scan(ctl)
    assert library(cfg) == ["01.mp3", "02.mp3"]
    assert not album.exists()


async def test_files_added_to_a_duplicate_are_not_deleted(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    inbox, _ctl = controller(tmp_path, cfg)
    album = cfg.inbox_dir / "Album"
    album.mkdir()
    (album / "01.mp3").write_bytes(audio())
    await inbox.poll()
    [cand] = await inbox.poll()
    (album / "02.mp3").write_bytes(audio())
    await inbox.finalize(cand, "duplicate")
    assert (album / "02.mp3").is_file()


async def test_an_archive_completed_during_its_failed_import_is_tried_again(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    inbox, ctl = controller(tmp_path, cfg)
    archive = cfg.inbox_dir / "A.zip"
    archive.write_bytes(b"PK half a file")

    def complete():
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("01.mp3", audio())

    during_import(monkeypatch, inbox, complete)
    await scan(ctl)
    assert library(cfg) == []
    await scan(ctl)
    assert library(cfg) == ["01.mp3"]


async def test_a_failed_archive_that_did_not_change_is_left_alone(tmp_path):
    cfg = make_cfg(tmp_path)
    inbox, _ctl = controller(tmp_path, cfg)
    (cfg.inbox_dir / "A.zip").write_bytes(b"broken")
    await inbox.poll()
    [cand] = await inbox.poll()
    await inbox.finalize(cand, "failed")
    assert await inbox.poll() == [] and await inbox.poll() == []
    assert "1 left in place" in inbox.status()["last_result"]


@pytest.mark.parametrize("content, sibling", [(b"", None), (b"PK", ".part"), (b"PK", ".crdownload")])
async def test_an_unfinished_download_is_not_offered(tmp_path, content, sibling):
    cfg = make_cfg(tmp_path)
    inbox, _ctl = controller(tmp_path, cfg)
    (cfg.inbox_dir / "A.zip").write_bytes(content)
    if sibling:
        (cfg.inbox_dir / f"A.zip{sibling}").write_bytes(b"x")
    for _ in range(3):
        assert await inbox.poll() == []
    assert inbox.status()["last_result"] == "1 still downloading"


async def test_an_empty_folder_waits_for_its_files(tmp_path):
    cfg = make_cfg(tmp_path)
    inbox, ctl = controller(tmp_path, cfg)
    album = cfg.inbox_dir / "New Album"
    (album / "CD1").mkdir(parents=True)
    (album / ".DS_Store").write_bytes(b"x")
    await scan(ctl, 3)
    assert album.is_dir() and ctl.db.list() == []
    assert inbox.status()["last_result"] == "1 empty folder"
    (album / "CD1" / "01.mp3").write_bytes(audio())
    await scan(ctl)
    assert library(cfg) == ["01.mp3"]


# ---- names with leading dots
@pytest.mark.parametrize("name, hidden", [
    ("...And Justice for All", False), ("..x", False), (".38 Special.mp3", False), ("Album", False),
    (".DS_Store", True), ("._01.mp3", True), (".mp3", True), (".hidden", True), ("...", True), ("__MACOSX", True),
])
def test_hidden_rule(name, hidden):
    assert is_hidden_entry(name) is hidden


async def test_albums_and_tracks_with_leading_dots_are_imported(tmp_path):
    cfg = make_cfg(tmp_path)
    _inbox, ctl = controller(tmp_path, cfg)
    with zipfile.ZipFile(cfg.inbox_dir / "...Metallica.zip", "w") as zf:
        zf.writestr("Metallica/...And Justice for All/01 Blackened.mp3", audio())
        zf.writestr("Metallica/Ride/...02 x.mp3", audio())
        zf.writestr("Metallica/Ride/.03 y.mp3", audio())
        zf.writestr("Metallica/Ride/._03 y.mp3", b"AppleDouble")
    await scan(ctl)
    assert sorted(p.relative_to(cfg.library_dir).as_posix() for p in cfg.library_dir.rglob("*.mp3")) == [
        "Metallica/And Justice for All/01 Blackened.mp3", "Metallica/Ride/02 x.mp3", "Metallica/Ride/03 y.mp3"]


async def test_a_nested_archive_with_leading_dots_is_extracted(tmp_path):
    cfg = make_cfg(tmp_path)
    _inbox, ctl = controller(tmp_path, cfg)
    album = cfg.inbox_dir / "Album"
    album.mkdir()
    with zipfile.ZipFile(album / "...And Justice.zip", "w") as zf:
        zf.writestr("01.mp3", audio())
    await scan(ctl)
    assert library(cfg) == ["01.mp3"]


# ---- remote sources
class Listing(RemoteSource):
    name = "listing"
    down = False
    sizes: dict = {}

    async def list_releases(self):
        if self.down:
            raise RuntimeError("no network")
        return [RemoteRelease(rid, rid) for rid in self.sizes]

    async def list_files(self, release):
        return [RemoteFile(f"{release.id}.mp3", f"{self.api_base}/{release.id}.mp3")]


async def test_a_failed_listing_is_tried_again_soon(tmp_path):
    now = [1_700_000_000.0]
    db = Database(tmp_path / "db.sqlite")
    source = Listing(make_cfg(tmp_path), db, None, {"poll_minutes": 1440}, clock=lambda: now[0])
    await source.poll()
    good = now[0]
    assert source.status()["last_success_at"] == good
    now[0] += 86400
    source.down = True
    for minutes in (5, 15, 60, 60):
        await source.poll()
        assert source.next_poll_at() == now[0] + minutes * 60
        assert source.status()["last_poll_at"] == now[0] and source.status()["last_success_at"] == good
        now[0] += minutes * 60
    source.down = False
    await source.poll()
    assert source.next_poll_at() == now[0] + 86400
    again = Listing(make_cfg(tmp_path), db, None, {}, clock=lambda: now[0])
    assert again.status()["last_success_at"] == now[0]


async def test_the_retry_never_delays_the_normal_schedule(tmp_path):
    source = Listing(make_cfg(tmp_path), Database(tmp_path / "db.sqlite"), None, {"poll_minutes": 2}, clock=lambda: 1000.0)
    source.down = True
    await source.poll()
    assert source.next_poll_at() == 1120.0


@pytest.fixture
async def files():
    """A server of ``/<name>.mp3``: 3 MiB for "big" (without a Content-Length when ``chunked``), else 1 KiB."""
    state = {"hits": [], "chunked": False}

    async def handler(request: web.Request) -> web.StreamResponse:
        state["hits"].append(request.path)
        body = b"x" * (3 << 20 if "big" in request.path else 1024)
        if not state["chunked"]:
            return web.Response(body=body, content_type="audio/mpeg")
        resp = web.StreamResponse(headers={"Content-Type": "audio/mpeg"})
        await resp.prepare(request)
        await resp.write(body)
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_get("/{name}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    state["url"] = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    yield state
    await runner.cleanup()


@pytest.fixture
def disk(tmp_path, monkeypatch):
    """A disk of ``disk["size"]`` bytes that holds only the staging folder."""
    state = {"size": 0}

    def free(_path):
        root = tmp_path / "staging"
        return state["size"] - sum(p.stat().st_size for p in root.rglob("*") if p.is_file())

    monkeypatch.setattr(diskspace, "free_bytes", free)
    return state


@pytest.mark.parametrize("chunked", [False, True])
async def test_a_file_that_does_not_fit_does_not_block_the_others(tmp_path, files, disk, chunked):
    files["chunked"] = chunked
    disk["size"] = GB + (2 << 20)
    async with aiohttp.ClientSession() as session:
        source = Listing(make_cfg(tmp_path, min_free_space_gb=1), Database(tmp_path / "db.sqlite"), session, api_base=files["url"])
        source.sizes = {"big": 0, "small": 0}
        [cand] = await source.poll()
        assert cand.name == "small" and source.waiting_for_space
        await source.finalize(cand, "done")
        source.force_poll()
        assert await source.poll() == []
        assert files["hits"].count("/big.mp3") == 1  # not started again in vain
        assert source.waiting_for_space
        disk["size"] = GB + (4 << 20)
        source.force_poll()
        [cand] = await source.poll()
        assert cand.name == "big" and not source.waiting_for_space


async def test_a_full_disk_stops_the_poll_before_any_download(tmp_path, files, disk):
    disk["size"] = GB - 1
    async with aiohttp.ClientSession() as session:
        source = Listing(make_cfg(tmp_path, min_free_space_gb=1), Database(tmp_path / "db.sqlite"), session, api_base=files["url"])
        source.sizes = {"a": 0, "b": 0}
        assert await source.poll() == []
        assert files["hits"] == [] and "waiting for free space" in source.status()["last_result"]


async def test_the_part_of_an_earlier_attempt_does_not_count_as_used_space(tmp_path, files, disk):
    folder = tmp_path / "staging"
    folder.mkdir()
    (folder / "big.mp3.part").write_bytes(b"x" * (2 << 20))
    disk["size"] = 4 << 20
    async with aiohttp.ClientSession() as session:
        assert await download_file(HttpClient(session), f"{files['url']}/big.mp3", folder, "big.mp3", GB) == 3 << 20


# ---- feed items without guid that share a link
def feed(title):
    return (f'<rss version="2.0"><channel><item><title>{title}</title><link>https://example.com/</link>'
            f'<enclosure url="https://example.com/{title}.mp3"/></item></channel></rss>')


async def test_marking_one_item_done_does_not_skip_the_next_under_the_same_link(tmp_path, monkeypatch):
    source = RssSource(make_cfg(tmp_path), Database(tmp_path / "db.sqlite"), None, {"feed_url": "https://example.com/feed"})
    current = ["one"]

    async def get_text(url, what, **_kwargs):
        return feed(current[0]), url

    monkeypatch.setattr(source.http, "get_text", get_text)

    async def state():
        source._items = {}  # what poll() does first
        [item] = await source.feed_items()
        return item["handled"], len(await source.list_releases())

    for title in ("one", "two", "three"):
        current[0] = title
        assert await state() == (False, 1), title
        source.mark_handled("https://example.com/")
        assert await state() == (True, 0), title
    current[0] = "one"
    assert await state() == (True, 0)  # still remembered


async def test_an_automatic_download_marks_only_its_own_item(tmp_path, monkeypatch):
    source = RssSource(make_cfg(tmp_path), Database(tmp_path / "db.sqlite"), None, {"feed_url": "https://example.com/feed"})
    item = FeedItem("https://example.com/", "one", "https://example.com/", ["https://example.com/one.mp3"], link_id=True)
    source._db.set_state(item_key(source._prefix, item.id), source._handled_mark(item))
    current = ["one"]

    async def get_text(url, what, **_kwargs):
        return feed(current[0]), url

    monkeypatch.setattr(source.http, "get_text", get_text)
    assert [i["handled"] for i in await source.feed_items()] == [True]
    current[0] = "two"
    assert [i["handled"] for i in await source.feed_items()] == [False]
