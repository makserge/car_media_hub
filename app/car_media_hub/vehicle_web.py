"""Vehicle page of the ingress web UI: one SVG history chart per stored signal (the fallback and complement of the
Home Assistant statistics cards). Reads the database directly; every URL is relative (ingress)."""
from __future__ import annotations

import html
import time
from datetime import datetime, timezone
from typing import Any, Callable

from aiohttp import web

from car_media_hub.trips_web import _html, _page
from car_media_hub.vehicle_export import SPECS, Spec, scaled

RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}
DEFAULT_RANGE = "24h"
MAX_POINTS = 360
_GET_DB = web.AppKey("vehicle_web_db", object)
_CLOCK = web.AppKey("vehicle_web_clock", object)

_CSS = """
.vgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:12px;margin:12px 0}
.vcard{border:1px solid rgba(128,128,128,.35);border-radius:8px;padding:8px 10px}
.vcard h3{margin:0 0 4px;font-size:.95rem}.vcard .cur{font-weight:600}
.vchart{width:100%;height:auto;color:inherit}.vchart text{font-size:9px;fill:currentColor}
.vchart path{fill:none;stroke:#3b82f6;stroke-width:1.5;stroke-linejoin:round}
.vsel a{margin-right:10px}.vsel a.on{font-weight:700;text-decoration:underline}
"""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _fmt(value: float) -> str:
    return f"{value:.0f}" if abs(value) >= 1000 else f"{value:.2f}".rstrip("0").rstrip(".") or "0"


def chart_svg(spec: Spec, points: list[tuple[float, float]], since: float, until: float, step: int) -> str:
    """Line chart of ``(t_ts, scaled value)`` points over ``[since, until]``; a gap longer than 3 steps breaks the line."""
    if not points:
        return '<p class="empty">No data in this period.</p>'
    w, h, left, bottom, top = 340, 120, 38, 16, 8
    lo = min(v for _, v in points)
    hi = max(v for _, v in points)
    if hi - lo < 1e-9:
        lo, hi = lo - 1, hi + 1
    pad = (hi - lo) * 0.08
    lo, hi = lo - pad, hi + pad
    span = max(until - since, 1.0)
    gap = max(step * 3, 600)

    def x(t: float) -> float:
        return left + (w - left) * (t - since) / span

    def y(v: float) -> float:
        return top + (h - top - bottom) * (1 - (v - lo) / (hi - lo))

    parts = [f'<svg class="vchart" viewBox="0 0 {w} {h}" role="img" aria-label="{_e(spec.name)}">']
    for frac in (0, 0.5, 1):
        val = lo + (hi - lo) * frac
        yy = y(val)
        parts.append(f'<line x1="{left}" x2="{w}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="currentColor" opacity=".2"/>'
                     f'<text x="{left - 3}" y="{yy + 3:.1f}" text-anchor="end">{_e(_fmt(val))}</text>')
    d: list[str] = []
    prev: float | None = None
    for t, v in points:
        cmd = "L" if prev is not None and t - prev <= gap else "M"
        d.append(f"{cmd}{x(t):.1f} {y(v):.1f}")
        prev = t
    if len(points) == 1:  # a single point is a dot
        d.append("l0.1 0")
    parts.append(f'<path d="{" ".join(d)}"/>')
    fmt = "%m-%d %H:%M" if span <= 2 * 86400 else "%Y-%m-%d"
    for tx, anchor, t in ((left, "start", since), (w, "end", until)):
        label = datetime.fromtimestamp(t, timezone.utc).strftime(fmt)
        parts.append(f'<text x="{tx}" y="{h - 3}" text-anchor="{anchor}">{label}</text>')
    parts.append("</svg>")
    return "".join(parts)


def render(db: Any, vehicle: str | None, vehicles: list[str], range_name: str, now: float) -> str:
    span = RANGES[range_name]
    since, until = now - span, now
    step = max(1, int(span / MAX_POINTS))
    sel = "".join(f'<a href="vehicle?range={r}{"&vehicle=" + _e(vehicle) if vehicle else ""}"'
                  f'{" class=on" if r == range_name else ""}>{r}</a>' for r in RANGES)
    body = [f'<h2>Vehicle</h2><p class="vsel">{sel}</p>']
    if len(vehicles) > 1:
        body.append('<p class="vsel">' + "".join(
            f'<a href="vehicle?range={range_name}&amp;vehicle={_e(v)}"{" class=on" if v == vehicle else ""}>{_e(v)}</a>'
            for v in vehicles) + "</p>")
    cards: list[str] = []
    if vehicle is not None:
        have = set(db.vehicle_keys(vehicle))
        latest = db.latest_vehicle_values(vehicle)
        for key, spec in SPECS.items():
            if key not in have:
                continue
            pts = [(t, scaled(spec, v)) for t, v in db.vehicle_series(vehicle, key, since, until, step)]
            cur = ""
            if key in latest:
                t, v = latest[key]
                cur = f' <span class="cur">{_e(scaled(spec, v))} {_e(spec.unit or "")}</span>'
            cards.append(f'<div class="vcard"><h3>{_e(spec.name)}{cur}</h3>{chart_svg(spec, pts, since, until, step)}</div>')
    if cards:
        body.append(f'<div class="vgrid">{"".join(cards)}</div>')
    else:
        body.append('<p class="empty">No vehicle data yet. Switch on "Send vehicle values to Home Assistant" in the car app.</p>')
    return _page("Vehicle", "./", "vehicle", "\n".join(body), head=f"<style>{_CSS}</style>")


async def vehicle_page(request: web.Request) -> web.Response:
    db = request.app[_GET_DB]()
    now = request.app[_CLOCK]()
    range_name = request.query.get("range", DEFAULT_RANGE)
    if range_name not in RANGES:
        range_name = DEFAULT_RANGE
    vehicles = db.vehicles()
    vehicle = request.query.get("vehicle")
    if vehicle not in vehicles:
        vehicle = vehicles[0] if vehicles else None
    return _html(render(db, vehicle, vehicles, range_name, now))


def register_vehicle_pages(app: web.Application, get_db: Callable[[], Any],
                           clock: Callable[[], float] = time.time) -> None:
    app[_GET_DB] = get_db
    app[_CLOCK] = clock
    app.router.add_get("/vehicle", vehicle_page)
