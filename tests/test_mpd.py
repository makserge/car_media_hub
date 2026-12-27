import asyncio

from car_media_hub.config import load_config
from car_media_hub.mpd import MpdUpdater, find_addons, send_update


async def fake_mpd(lines, fail_first=0):
    seen = {"connections": 0}

    async def handle(reader, writer):
        seen["connections"] += 1
        writer.write(b"OK MPD 0.23.0\n" if seen["connections"] > fail_first else b"HTTP/1.1 400\n")
        while line := await reader.readline():
            lines.append(line.decode().rstrip("\n"))
            writer.write(b"updating_db: 1\nOK\n" if line == b"update\n" else b"OK\n")
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def test_password_is_quoted_and_update_sent():
    async def run():
        lines = []
        server, port = await fake_mpd(lines)
        async with server:
            await send_update("127.0.0.1", port, 'a b"c')
        assert lines == ['password "a b\\"c"', "update"]

    asyncio.run(run())


def test_burst_of_changes_is_one_update_and_a_failure_is_retried():
    async def run():
        lines = []
        server, port = await fake_mpd(lines, fail_first=1)
        async with server:
            updater = MpdUpdater("127.0.0.1", port, delay=0.05, retry_delays=(0.05,))
            for _ in range(5):
                updater.library_changed()
            await asyncio.wait_for(updater._task, 5)
        assert lines == ["update"]

    asyncio.run(run())


def test_running_mpd_addons_are_found():
    addons = [{"slug": "abc_mpd", "name": "MPD", "state": "started"}, {"slug": "x_mympd", "name": "myMPD", "state": "stopped"},
              {"slug": "core_samba", "name": "Samba share", "state": "started"}]
    answers = {"/supervisor/info": {"addons": addons}, "/addons/abc_mpd/info": {"hostname": "abc-mpd"}}

    class Response:
        def __init__(self, url):
            self.url = url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        def raise_for_status(self):
            pass

        async def json(self):
            return {"result": "ok", "data": answers[self.url.removeprefix("http://supervisor")]}

    class Session:
        def get(self, url, **kwargs):
            return Response(url)

    assert asyncio.run(find_addons(Session(), "t")) == ["abc-mpd"]


def test_found_address_is_updated():
    async def run():
        lines = []
        server, port = await fake_mpd(lines)

        async def find():
            return ["127.0.0.1"]

        async with server:
            updater = MpdUpdater("", port, find=find, delay=0.01)
            updater.library_changed()
            await asyncio.wait_for(updater._task, 5)
        assert lines == ["update"]

    asyncio.run(run())


def test_off_does_nothing():
    updater = MpdUpdater("off", find=lambda: None)
    updater.library_changed()  # no running loop needed
    assert updater._task is None
