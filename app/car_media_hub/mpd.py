"""Tells an MPD server to rescan its music folder after the library changed (MPD's "update" command)."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import aiohttp

log = logging.getLogger(__name__)

DELAY = 5.0  # a burst of library changes becomes one update
TIMEOUT = 10.0  # one whole exchange with the server
RETRY_DELAYS = (30.0, 120.0, 600.0)  # MPD restarting or not up yet


class MpdError(Exception):
    pass


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def _command(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, line: str, name: str) -> None:
    writer.write((line + "\n").encode())
    await writer.drain()
    while True:
        reply = (await reader.readline()).decode(errors="replace").rstrip("\n")
        if reply == "OK":
            return
        if reply.startswith("ACK") or not reply:
            # never the line itself: it may hold the password
            raise MpdError(f"{name} refused: {reply or 'connection closed'}")


async def send_update(host: str, port: int, password: str = "") -> None:
    async def talk() -> None:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            if not (await reader.readline()).startswith(b"OK MPD "):
                raise MpdError("this is not an MPD server")
            if password:
                await _command(reader, writer, "password " + _quoted(password), "password")
            await _command(reader, writer, "update", "update")
        finally:
            writer.close()

    await asyncio.wait_for(talk(), TIMEOUT)


async def find_addons(session: aiohttp.ClientSession, token: str, base: str = "http://supervisor") -> list[str]:
    """Addresses of the running add-ons that look like MPD, as the Supervisor lists them."""

    async def info(path: str) -> dict:
        async with session.get(base + path, headers={"Authorization": f"Bearer {token}"},
                               timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as response:
            response.raise_for_status()
            return (await response.json())["data"]

    hosts = []
    for addon in (await info("/supervisor/info")).get("addons", []):
        slug = addon.get("slug", "")
        label = f"{slug} {addon.get('name', '')}".lower()
        if addon.get("state") != "started" or not ("mpd" in label or "music player daemon" in label):
            continue
        try:
            details = await info(f"/addons/{slug}/info")
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError):
            details = {}
        # an add-on's DNS name is its slug with "-" for "_"
        hosts.append(details.get("ip_address") or details.get("hostname") or slug.replace("_", "-"))
    return hosts


class MpdUpdater:
    """``library_changed`` is the controller hook. ``host`` "off": nothing happens; empty or "auto": ``find`` is
    asked at every update, so a reinstalled MPD add-on is found again."""

    def __init__(self, host: str, port: int = 6600, password: str = "", *,
                 find: Callable[[], Awaitable[list[str]]] | None = None,
                 delay: float = DELAY, retry_delays: tuple[float, ...] = RETRY_DELAYS) -> None:
        auto = host.lower() in ("", "auto")
        self._host = "" if auto or host.lower() == "off" else host
        self._find = find if auto else None
        self._port, self._password = port, password
        self._delay, self._retry_delays = delay, retry_delays
        self._dirty = False
        self._task: asyncio.Task[None] | None = None

    def library_changed(self) -> None:
        if not self._host and self._find is None:
            return
        self._dirty = True
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        failures = 0
        while self._dirty:
            await asyncio.sleep(self._retry_delays[failures - 1] if failures else self._delay)
            self._dirty = False  # a change from here on asks for another update
            try:
                await self._update()
            except (OSError, asyncio.TimeoutError, MpdError, ValueError, KeyError, aiohttp.ClientError) as exc:
                failures += 1
                log.warning("MPD was not updated: %s", exc or type(exc).__name__)
                if failures > len(self._retry_delays):
                    return  # the next library change tries again
                self._dirty = True
            else:
                failures = 0

    async def _update(self) -> None:
        hosts = [self._host] if self._host else await self._find()
        if not hosts:
            log.info("No running MPD add-on found; set mpd_host if MPD runs elsewhere")
            return
        errors = []
        for host in hosts:  # a web client such as myMPD matches the name too: one success is enough
            try:
                await send_update(host, self._port, self._password)
            except (OSError, asyncio.TimeoutError, MpdError) as exc:
                errors.append(f"{host}:{self._port}: {exc or type(exc).__name__}")
            else:
                log.info("MPD at %s:%d: update started", host, self._port)
        if len(errors) == len(hosts):
            raise MpdError("; ".join(errors))
