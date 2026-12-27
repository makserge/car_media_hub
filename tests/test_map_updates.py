"""An imported map file is checked for a newer version at its address; only the person's click downloads it."""
from __future__ import annotations

from car_media_hub.map_updates import MapUpdateChecker

from test_regions import pmtiles, root  # noqa: F401  (root is a fixture)
from test_regions_import import LOCAL, imgr, origin, run_task, url_of  # noqa: F401  (fixtures)


async def test_a_newer_file_is_announced_and_not_downloaded(imgr, origin, root):  # noqa: F811
    server, data, calls = origin
    await run_task(imgr.start_import("imp-1", "map", url_of(server, "/whole")))
    told = []

    async def tell(message):
        told.append(message)

    checker = MapUpdateChecker(imgr, 7, on_update=tell)
    assert await checker.check() == 0
    record = root / ".sources" / "imp-1.map.json"
    record.write_text(record.read_text().replace('\\"v1\\"', '\\"v0\\"'))  # as if the server had a newer file
    installed = (root / "imp-1" / "map.pmtiles").stat().st_mtime_ns
    assert await checker.check() == 1 and await checker.check() == 1
    assert (await checker.state())["imp-1"]["map"]["update"] is True
    assert len(told) == 1 and "imp-1" in told[0]
    assert (root / "imp-1" / "map.pmtiles").stat().st_mtime_ns == installed
    assert checker.address("imp-1", "map") == url_of(server, "/whole")


async def test_a_removed_or_replaced_file_is_not_checked(imgr, origin, root):  # noqa: F811
    server, _data, _calls = origin
    await run_task(imgr.start_import("imp-1", "map", url_of(server, "/whole")))
    checker = MapUpdateChecker(imgr, 7)
    (root / "imp-1" / "map.pmtiles").write_bytes(pmtiles(1000))  # copied over by hand
    assert await checker.state() == {}
    await imgr.delete_file("imp-1", "map")
    assert not (root / ".sources" / "imp-1.map.json").exists()
