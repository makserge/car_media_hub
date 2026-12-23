"""File links of an RSS feed must not reach the own network unless ``rss_allow_local_network`` is on."""
from __future__ import annotations

import aiohttp
import pytest
from aiohttp import web

from car_media_hub.config import Config
from car_media_hub.db import Database
from car_media_hub.sources import rss
from car_media_hub.sources.fetch import PermanentError

FEED = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><guid>1</guid><title>One</title><enclosure url="http://127.0.0.1:{port}/a.mp3" type="audio/mpeg"/></item>
</channel></rss>"""


@pytest.fixture
async def server():
    """A server on this machine: a feed, a file, and a redirect to the same file under a local name."""
    hits: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        hits.append(request.path)
        port = request.url.port
        if request.path == "/feed":
            return web.Response(text=FEED.format(port=port), content_type="application/rss+xml")
        if request.path == "/hop":
            raise web.HTTPFound(f"http://localhost:{port}/a.mp3")
        return web.Response(body=b"ID3 audio", content_type="audio/mpeg")

    app = web.Application()
    app.router.add_get("/{name}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    yield site._server.sockets[0].getsockname()[1], hits
    await runner.cleanup()


@pytest.fixture
async def make(tmp_path):
    async with aiohttp.ClientSession() as session:

        def build(port: int, **option) -> rss.RssSource:
            cfg = Config(inbox_dir=tmp_path / "inbox", staging_dir=tmp_path / "st", library_dir=tmp_path / "lib",
                         data_dir=tmp_path / "data", min_free_space_gb=0, **option)
            source = rss.RssSource(cfg, Database(tmp_path / "state.db"), session,
                                   {"feed_url": f"http://127.0.0.1:{port}/feed"})
            source.retry_delay = 0
            return source

        yield build


async def fetch(source: rss.RssSource, url: str) -> bytes:
    async with source.download_client() as client:
        async with client.get(url) as resp:
            return await resp.read()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "127.1", "[::1]"])
async def test_local_links_are_refused(server, make, host):
    port, hits = server
    with pytest.raises(PermanentError):
        await fetch(make(port), f"http://{host}:{port}/a.mp3")
    assert hits == []


async def test_a_name_that_resolves_to_a_local_address_is_refused(server, make, monkeypatch):
    port, hits = server

    async def resolve(self, host, port_=0, family=0):
        return [{"hostname": host, "host": "127.0.0.1", "port": port_, "family": 2, "proto": 0, "flags": 0}]

    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", resolve)
    with pytest.raises(PermanentError):
        await fetch(make(port), f"http://files.example.com:{port}/a.mp3")
    assert hits == []


async def test_a_redirect_into_the_local_network_is_refused(server, make, monkeypatch):
    port, hits = server
    real = rss.host_problem  # let the first hop through, as if it were a public server
    monkeypatch.setattr(rss, "host_problem", lambda host: None if host == "127.0.0.1" else real(host))
    with pytest.raises(PermanentError):
        await fetch(make(port), f"http://127.0.0.1:{port}/hop")
    assert hits == ["/hop"]


async def test_poll_reads_a_local_feed_but_does_not_download_local_files(server, make):
    port, hits = server
    assert await make(port).poll() == []
    assert hits == ["/feed"]


async def test_the_option_allows_local_files(server, make):
    port, hits = server
    found = await make(port, rss_allow_local_network=True).poll()
    assert len(found) == 1
    assert hits == ["/feed", "/a.mp3"]
