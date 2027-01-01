"""Everything that passes the checks goes into the library by itself; map and charger updates are only announced."""
from __future__ import annotations

import os
import zipfile

from car_media_hub.config import Config
from car_media_hub.db import Database
from car_media_hub.pipeline import Controller
from car_media_hub.sources.inbox import InboxSource


class FakeHA:
    def __init__(self):
        self.titles = []

    async def persistent_create(self, nid, title, message):
        self.titles.append(title)

    async def persistent_dismiss(self, nid):
        pass

    async def notify(self, *args, **kwargs):
        pass


def make(tmp_path, **source):
    cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "staging", library_dir=tmp_path / "library",
                 data_dir=tmp_path / "data", settle_seconds=0, min_free_space_gb=0)
    for folder in (cfg.inbox_dir, cfg.staging_dir, cfg.library_dir, cfg.data_dir):
        folder.mkdir(parents=True, exist_ok=True)
    ha = FakeHA()
    inbox = InboxSource.create(cfg, None, None, source)
    return cfg, ha, Controller(cfg, Database(tmp_path / "db.sqlite"), ha, [inbox])


def drop_album(folder, name="Album"):
    album = folder / name
    album.mkdir(parents=True)
    (album / "01 Song.mp3").write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00" + os.urandom(4096))


async def scan(ctl, times=3):
    for _ in range(times):
        await ctl.scan_once()
        await ctl.add_waiting()


async def test_a_release_is_added_without_a_person(tmp_path):
    cfg, ha, ctl = make(tmp_path)
    drop_album(cfg.inbox_dir)
    await scan(ctl)
    assert [r.status for r in ctl.db.list()] == ["approved"]
    assert (cfg.library_dir / "Album" / "01 Song.mp3").is_file()
    assert any(t.startswith("New music") for t in ha.titles)


async def test_browser_downloads_are_added_too(tmp_path):
    ready = tmp_path / "ready"
    cfg, _ha, ctl = make(tmp_path, name="browser", dir=str(ready))
    drop_album(ready)
    await scan(ctl)
    assert [r.status for r in ctl.db.list()] == ["approved"]


async def test_a_release_waits_for_the_library_and_is_added_later(tmp_path):
    cfg, ha, ctl = make(tmp_path)
    ctl.db.set_state("sync:last_count", "5")  # the library had files: an empty folder now means "storage gone"
    drop_album(cfg.inbox_dir)
    await scan(ctl)
    [release] = ctl.db.list()
    assert release.status == "pending" and release.error
    assert ha.titles.count("Waiting: Album") == 1  # once, not at every scan
    ctl.confirm_empty_library()
    await ctl.add_waiting()
    [release] = ctl.db.list()
    assert release.status == "approved" and not release.error


async def test_a_wait_for_free_space_is_announced_once_although_its_figures_change(tmp_path, monkeypatch, caplog):
    from car_media_hub.diskspace import NoSpaceError

    cfg, ha, ctl = make(tmp_path)
    drop_album(cfg.inbox_dir)
    real, free = ctl.approve, [100]

    async def no_room(release_id):
        free[0] -= 1  # the free space moves a little between two scans, and it is part of the text
        raise NoSpaceError(f"not enough free space on /media: {free[0]}.0 GiB free, 200.0 GiB needed")

    monkeypatch.setattr(ctl, "approve", no_room)
    with caplog.at_level("WARNING", logger="car_media_hub.pipeline"):
        await scan(ctl, times=4)
    [release] = ctl.db.list()
    assert release.status == "pending" and f"{free[0]}.0 GiB free" in release.error  # the page shows the current figures
    assert ha.titles.count("Waiting: Album") == 1
    assert sum("is waiting to be added" in r.getMessage() for r in caplog.records) == 1
    monkeypatch.setattr(ctl, "approve", real)
    await ctl.add_waiting()
    [release] = ctl.db.list()
    assert release.status == "approved" and not release.error


async def test_a_release_with_nothing_new_says_where_the_tracks_are(tmp_path):
    from car_media_hub.web import _render_row

    cfg, _ha, ctl = make(tmp_path)
    drop_album(cfg.inbox_dir)
    await scan(ctl)
    again = cfg.inbox_dir / "Album (incomplete)"
    again.mkdir()
    (again / "07 Other name.mp3").write_bytes((cfg.library_dir / "Album" / "01 Song.mp3").read_bytes())
    await scan(ctl)
    [empty] = ctl.db.list(statuses=["empty"])
    assert empty.report["already_in"] == ["Album"] and empty.report["known_tracks"] == 1
    row = _render_row(empty)
    assert "1 tracks are in the library already: Album" in row and "nothing new" in row
    assert "0 tracks" not in row and "duplicate tracks" not in row


async def test_nothing_new_does_not_name_a_folder_that_is_gone(tmp_path):
    import shutil

    from car_media_hub.web import _render_row

    cfg, _ha, ctl = make(tmp_path)
    drop_album(cfg.inbox_dir)
    await scan(ctl)
    data = (cfg.library_dir / "Album" / "01 Song.mp3").read_bytes()
    shutil.rmtree(cfg.library_dir / "Album")
    (cfg.library_dir / "Other").mkdir()
    (cfg.library_dir / "Other" / "x.mp3").write_bytes(b"x")
    again = cfg.inbox_dir / "Again"
    again.mkdir()
    (again / "a.mp3").write_bytes(data)
    (again / "b.mp3").write_bytes(data)
    await scan(ctl)
    [empty] = ctl.db.list(statuses=["empty"])
    assert empty.report["already_in"] == [] and empty.report["known_tracks"] == 1
    assert "1 tracks are known from an earlier import" in _render_row(empty)
