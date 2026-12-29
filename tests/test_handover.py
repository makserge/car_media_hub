"""The data of one copy of the add-on is taken by another one, completely or not at all."""
import json
import os
import sqlite3

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import handover as H
from car_media_hub.browser_partial import PartialStore
from car_media_hub.config import Config
from car_media_hub.db import Database
from car_media_hub.regions import RegionManager
from car_media_hub.regions_web import register_region_pages

GUID = "0a1b2c3d-1111-2222-3333-444455556666"


@pytest.fixture(autouse=True)
def no_reserve(monkeypatch):
    monkeypatch.setattr(H, "RESERVE_BYTES", 0)


def copy_of_addon(tmp_path, name, **kw):
    data = tmp_path / name
    data.mkdir()
    folders = {k: tmp_path / k for k in H.FOLDERS}
    cfg = Config(**{**folders, **kw}, data_dir=data)
    return cfg, H.Handover(cfg, tmp_path / "share" / ".handover")


def add_release(cfg, name="Album"):
    db = Database(cfg.data_dir / H.DB_NAME)
    db.create_release(name, name, "hash-" + name, "/x")
    db.set_state("vehicle_primary", "car")
    return db


def add_download(cfg, data=b"x" * 5000):
    store = PartialStore(cfg.browser_partial_dir)
    store.root.mkdir(parents=True)
    store.part(GUID).write_bytes(data)
    os.utime(store.part(GUID), (1000, 2000))
    store.save({"id": GUID, "name": "Album.zip", "url": "https://example.com/a?token=1"})
    return store


def names(cfg):
    db = Database(cfg.data_dir / H.DB_NAME)
    try:
        return [r[0] for r in db._conn.execute("SELECT name FROM releases ORDER BY name")]
    finally:
        db.close()


@pytest.fixture
def pair(tmp_path):
    old, new = copy_of_addon(tmp_path, "old"), copy_of_addon(tmp_path, "new")
    db = add_release(old[0])  # stays open and writing, as in the running add-on
    add_download(old[0])
    yield old, new
    db.close()


def test_everything_arrives_and_the_old_copy_keeps_it(pair):
    (old_cfg, old), (new_cfg, new) = pair
    status = old.prepare()
    assert (status["state"], status["releases"], status["downloads"]) == ("prepared", 1, 1)
    assert oct(old.root.stat().st_mode & 0o777) == "0o700"
    assert new.status()["state"] == "waiting"
    assert new.take() is True
    assert names(new_cfg) == ["Album"] and names(old_cfg) == ["Album"]
    store = PartialStore(new_cfg.browser_partial_dir)
    assert [r["name"] for r in store.load()] == ["Album.zip"]
    assert store.size(GUID) == 5000 and store.touched(GUID) == 2000  # the 30 days go on from the last data
    assert PartialStore(old_cfg.browser_partial_dir).size(GUID) == 5000
    assert not old.root.exists() and "1 releases" in new.status()["message"]
    assert H.Handover(new_cfg, new.root).take() is False


def test_the_copy_that_prepared_it_never_takes_it(pair):
    (old_cfg, old), _ = pair
    old.prepare()
    assert H.Handover(old_cfg, old.root).take() is False
    assert old.root.exists()


def test_a_copy_without_content_of_its_own_takes_it_although_it_ran(pair):
    (_, old), (new_cfg, new) = pair
    Database(new_cfg.data_dir / H.DB_NAME).close()
    old.prepare()
    assert new.take() and names(new_cfg) == ["Album"]


def test_own_data_is_only_replaced_when_a_person_agrees_and_is_kept_aside(pair):
    (_, old), (new_cfg, new) = pair
    add_release(new_cfg, "Mine").close()
    old.prepare()
    assert new.take() is False and "data of its own" in new.status()["message"]
    assert names(new_cfg) == ["Mine"] and old.root.exists()
    assert new.accept()["accepted"] is True
    assert H.Handover(new_cfg, new.root).take() is True
    assert names(new_cfg) == ["Album"]
    with sqlite3.connect(new_cfg.data_dir / (H.DB_NAME + ".replaced")) as conn:
        assert conn.execute("SELECT name FROM releases").fetchall() == [("Mine",)]


def test_other_folders_in_the_options_are_named_and_nothing_is_taken(pair, tmp_path):
    (_, old), _ = pair
    old.prepare()
    cfg, other = copy_of_addon(tmp_path, "third", library_dir=tmp_path / "elsewhere")
    assert other.take() is False
    assert "library_dir" in other.status()["message"] and not (cfg.data_dir / H.DB_NAME).exists()


@pytest.mark.parametrize("damage", ["short", "link", "database"])
def test_damaged_data_is_refused_and_leaves_nothing_behind(pair, damage):
    (_, old), (new_cfg, new) = pair
    old.prepare()
    part, db = old.root / f"{GUID}.part", old.root / H.DB_NAME
    if damage == "short":
        part.write_bytes(b"x")
    elif damage == "link":
        part.unlink()
        part.symlink_to("/etc/hosts")
    else:
        db.write_bytes(b"y" * db.stat().st_size)
    assert new.take() is False and "Not taken over" in new.status()["message"]
    assert not [n for n in os.listdir(new_cfg.data_dir) if n.startswith(H.DB_NAME)]


def test_names_that_leave_the_folder_are_not_accepted(pair):
    (_, old), (_, new) = pair
    old.prepare()
    path = old.root / "manifest.json"
    data = json.loads(path.read_text())
    data["files"]["../../evil.part"] = 1
    path.write_text(json.dumps(data))
    assert new.status()["state"] == "none" and new.take() is False


def test_too_little_space_is_said_before_anything_is_written(pair, monkeypatch):
    (_, old), (new_cfg, new) = pair
    monkeypatch.setattr(H, "free_bytes", lambda path: 10)
    with pytest.raises(H.HandoverError, match="free space"):
        old.prepare()
    assert not old.root.exists()
    monkeypatch.undo()
    monkeypatch.setattr(H, "RESERVE_BYTES", 0)
    old.prepare()
    monkeypatch.setattr(H, "free_bytes", lambda path: 10)
    assert new.take() is False and not (new_cfg.data_dir / H.DB_NAME).exists()


def test_a_finished_download_must_be_in_the_library_first(pair):
    (old_cfg, old), _ = pair
    old_cfg.browser_ready_dir.mkdir()
    (old_cfg.browser_ready_dir / "Album.zip").write_bytes(b"1")
    with pytest.raises(H.HandoverError, match="still being added"):
        old.prepare()


def test_waiting_data_of_another_copy_is_not_overwritten(pair):
    (_, old), (new_cfg, new) = pair
    add_release(new_cfg, "Mine").close()
    old.prepare()
    with pytest.raises(H.HandoverError, match="another copy"):
        new.prepare()
    new.discard()
    assert new.prepare()["state"] == "prepared"


async def test_the_page_prepares_and_deletes(pair, tmp_path):
    (_, old), _ = pair
    manager = RegionManager(tmp_path / "regions", 1024, min_free=0)
    app = web.Application()
    register_region_pages(app, manager, handover=old)
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/regions/api/handover/prepare", json={})).status == 400  # not from the page
        headers = {"X-Requested-With": "car-media-hub"}
        answer = await (await client.post("/regions/api/handover/prepare", json={}, headers=headers)).json()
        assert answer["handover"]["state"] == "prepared"
        assert (await (await client.get("/regions/api/list")).json())["handover"]["downloads"] == 1
        assert (await client.post("/regions/api/handover/accept", json={}, headers=headers)).status == 409
        answer = await (await client.post("/regions/api/handover/discard", json={}, headers=headers)).json()
        assert answer["handover"]["state"] == "none"
        assert 'id="ho-prepare"' in await (await client.get("/regions")).text()
