"""0.0.12: ping route, JSON errors, the shared session script on every page, in-page links and JS downloads."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from car_media_hub import web as webmod
from car_media_hub.config import Config
from car_media_hub.db import Database
from car_media_hub.session_guard import SESSION_GUARD_JS

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CAR_MEDIA_HUB_ALLOW_ANY_IP", "1")
    db = Database(tmp_path / "t.db")
    cfg = Config(inbox_dir=tmp_path, staging_dir=tmp_path, library_dir=tmp_path)
    controller = SimpleNamespace(db=db, cfg=cfg, sources=[])
    c = TestClient(TestServer(webmod.create_app(controller)))
    await c.start_server()
    yield c
    await c.close()


async def test_ping_get_head_json_no_store(client):
    r = await client.get("/ping")
    assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
    assert await r.json() == {"ok": True}
    assert (await client.head("/ping")).status == 200


async def test_foreign_address_gets_json_403_not_401(client, monkeypatch):
    monkeypatch.delenv("CAR_MEDIA_HUB_ALLOW_ANY_IP")
    for path in ("/ping", "/api/status", "/trips"):
        r = await client.get(path)
        assert r.status == 403 and r.content_type == "application/json"
        assert (await r.json())["ok"] is False


async def test_api_errors_are_json(client):
    r = await client.get("/api/nothing-here")
    assert r.status == 404 and r.content_type == "application/json"
    assert (await r.json())["ok"] is False
    r = await client.post("/api/status")  # wrong method
    assert r.status == 405 and r.content_type == "application/json"


@pytest.mark.parametrize("path", ["/", "/trips", "/vehicle", "/regions"])
async def test_every_page_has_the_script_and_no_internal_blank(client, path):
    r = await client.get(path)
    assert r.status == 200
    text = await r.text()
    assert SESSION_GUARD_JS in text
    assert "S.download=" in text and "S.view=" in text and "'ping?_='" in text.replace('root()+', "")
    # internal links never open a new window (the Companion app would use an external browser without the cookie)
    for tag in re.findall(r"<a\b[^>]*>", text):
        if 'target="_blank"' in tag:
            assert re.search(r'href="https?://', tag), tag


def test_trip_detail_declares_its_root():
    assert 'name="cmh-root" content="../"' in (ROOT / "app/car_media_hub/trips_web.py").read_text(encoding="utf-8")


def test_csv_links_are_downloads_with_filename():
    text = (ROOT / "app/car_media_hub/trips_web.py").read_text(encoding="utf-8")
    assert 'href="trips.csv" download' in text and 'filename="trips.csv"' in text


def test_media_feed_link_uses_the_page_not_a_new_window():
    text = (ROOT / "app/car_media_hub/web.py").read_text(encoding="utf-8")
    assert "a.target = '_blank'" not in text  # api/feed/go is internal
    assert "openFeedItem" in text and "'&json=1'" in text


def test_snippet_recovery_rules():
    js = SESSION_GUARD_JS
    assert "MAXTRY=5" in js and "Math.pow(2,st.n)" in js and "HIDDEN_MS=180000" in js
    for ev in ("visibilitychange", "'focus'", "'online'", "pageshow"):
        assert ev in js
    assert "document.hidden" in js and "_cmh" in js and "sessionStorage" in js
    assert "text/html" in js and "r.status===403" in js
    assert "createObjectURL" in js and "a[download]" in js and "target==='_blank'" in js


async def test_feed_go_json_mode():
    from car_media_hub import feed_web

    class Src:
        type_name = "rss"
        name = "s"
        async def feed_items(self):
            return [{"id": "1", "link": "https://example.org/a"}]

    class Fetch:
        pass

    ctrl = SimpleNamespace(sources=[Src()], cfg=SimpleNamespace(browser_enabled=False))
    req = SimpleNamespace(query={"src": "s", "item": "1", "json": "1"})
    from car_media_hub import link_resolver
    orig = feed_web.resolve_link
    async def fake(link, fetch):
        return SimpleNamespace(url="https://example.org/real", ad=False, reason="")
    feed_web.resolve_link = fake
    try:
        r = await feed_web._feed_go(ctrl, req, fetch=Fetch())
    finally:
        feed_web.resolve_link = orig
    import json
    assert json.loads(r.text)["url"] == "https://example.org/real"
