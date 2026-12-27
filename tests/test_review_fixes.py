"""Findings of the review of 0.0.17."""
from pathlib import Path

from car_media_hub import regions_import
from car_media_hub.pipeline import _move_back, _move_tracks
from car_media_hub.hashing import sha256_file
from car_media_hub.sources.inbox import _file_snapshot


def test_known_tracks_are_set_aside_and_come_back(tmp_path):
    content, aside = tmp_path / "content", tmp_path / "aside"
    (content / "disc").mkdir(parents=True)
    (content / "disc" / "a.mp3").write_bytes(b"old")
    (content / "b.mp3").write_bytes(b"new")
    _move_tracks(content, aside, {sha256_file(content / "disc" / "a.mp3")})
    assert sorted(p.name for p in content.rglob("*")) == ["b.mp3"]
    _move_back(aside, content)
    assert (content / "disc" / "a.mp3").read_bytes() == b"old" and not aside.exists()


def test_only_desktop_litter_does_not_count_as_a_change(tmp_path):
    (tmp_path / "a.mp3").write_bytes(b"x")
    before = _file_snapshot(tmp_path)
    (tmp_path / ".DS_Store").write_bytes(b"finder")
    (tmp_path / "@eaDir").mkdir()
    (tmp_path / "@eaDir" / "thumb").write_bytes(b"nas")
    assert _file_snapshot(tmp_path) == before
    (tmp_path / ".02 New.mp3.Ab12Cd").write_bytes(b"rsync")  # still being copied
    assert _file_snapshot(tmp_path) != before
    (tmp_path / ".02 New.mp3.Ab12Cd").unlink()
    (tmp_path / "CD2").mkdir()
    assert _file_snapshot(tmp_path) != before


def test_the_import_address_is_not_kept_in_the_region_folder(tmp_path):
    path = regions_import.source_path(tmp_path / "oberpfalz", "map")
    assert path == tmp_path / ".sources" / "oberpfalz.map.json"


async def test_a_download_asked_during_a_check_is_not_dropped(tmp_path):
    import asyncio

    from car_media_hub.charger_refresh import ChargerRefresher

    ran = []
    refresher = ChargerRefresher.__new__(ChargerRefresher)
    refresher._lock, refresher._refreshing, refresher._run_task = asyncio.Lock(), False, None

    async def _refresh():
        async with refresher._lock:
            ran.append(1)

    refresher._refresh = _refresh
    async with refresher._lock:  # a check is running
        assert refresher.trigger() is True
        await asyncio.sleep(0)
        assert refresher.trigger() is False and not ran
    await refresher._run_task
    assert ran == [1]


async def test_an_old_charger_error_is_not_reported_while_a_download_runs():
    from types import SimpleNamespace

    from car_media_hub import regions_web

    async def check():
        return {"checkError": "old timeout"}

    for running, expected in ((True, None), (False, "old timeout")):
        chargers = SimpleNamespace(check=check, status=lambda running=running: {"running": running})
        request = SimpleNamespace(app={regions_web._CHARGERS: chargers})
        assert (await regions_web._check_updates(request, None))["chargerError"] == expected
