"""Vehicle page of the ingress web UI: one SVG history chart per stored signal (the fallback and complement of the
Home Assistant statistics cards). Reads the database directly; every URL is relative (ingress)."""
from __future__ import annotations

import html
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote

from aiohttp import web

from car_media_hub.trips_web import _html, _page
from car_media_hub.vehicle_export import SPECS, Spec, scaled, shown

RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}
DEFAULT_RANGE = "24h"
MAX_POINTS = 360
HOUR = 3600
_GET_DB = web.AppKey("vehicle_web_db", object)
_CLOCK = web.AppKey("vehicle_web_clock", object)

_CSS = """
.vgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px;margin:8px 0}
.vcard{background:var(--card);border-radius:8px;padding:6px 10px;box-shadow:0 1px 2px rgba(0,0,0,.15)}
.vcard h3{margin:0 0 2px;font-size:.9rem;font-weight:500}.cur{font-weight:700}
.vchart{width:100%;height:auto;color:inherit;display:block}.vchart text{font-size:9px;fill:currentColor}
.vchart path{fill:none;stroke:var(--bar);stroke-width:1.5;stroke-linejoin:round;stroke-linecap:round}
.vchart path.dots{stroke-width:3.5}
.vsel{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 6px}
.vsel a{padding:6px 12px;border-radius:6px;border:1px solid var(--line);background:var(--card);color:var(--fg);text-decoration:none;font-size:.85rem}
.vsel a.on{background:var(--btn);color:#fff;border-color:transparent}.vsel .sep{flex:0 0 10px}
.vlast{margin:0 0 6px}
"""


_EMPTY = """<div class="panel"><p class="sub">No vehicle data yet. The car app sends it; to get values here:</p>
<ol>
<li>Install a current build of the car app: older ones have no vehicle export.</li>
<li>In the app, under Settings, Home Assistant sync, enter the address of Home Assistant with port 8100 and the
<b>sync_token</b> of this add-on, then switch on <b>Send vehicle values to Home Assistant</b>.</li>
<li>Set up the vehicle adapter in the app.</li>
<li>Drive or charge with the <b>Vehicle</b> screen open in the app: the car is asked for values only while it is open
(or during an EV trip).</li>
<li>Let the device join an unmetered network that reaches Home Assistant, for example the home Wi-Fi. The app uploads when it
joins the Wi-Fi and otherwise every few hours, so the first values can take a while.</li>
</ol></div>"""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _fmt(value: float) -> str:
    return f"{value:.0f}" if abs(value) >= 1000 else f"{value:.2f}".rstrip("0").rstrip(".") or "0"


def chart_svg(spec: Spec, points: list[tuple[float, float]], since: float, until: float, step: int) -> str:
    """Line chart of ``(t_ts, scaled value)`` points over ``[since, until]``; a gap longer than 3 steps breaks the line, a
    point without neighbours is a dot. A state signal is drawn as steps between its named states."""
    if not points:
        return '<p class="empty">No data in this period.</p>'
    w, h, left, bottom, top = 340, 96, 62 if spec.states else 38, 16, 8
    lo = 0 if spec.states else min(v for _, v in points)
    hi = max(v for _, v in points)
    if spec.states:
        hi = max(hi, len(spec.states) - 1)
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
    grid = ([(float(code), name) for code, name in enumerate(spec.states)] if spec.states
            else [(val, _fmt(val)) for val in (lo + (hi - lo) * frac for frac in (0, 0.5, 1))])
    for val, label in grid:
        yy = y(val)
        parts.append(f'<line x1="{left}" x2="{w}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="currentColor" opacity=".2"/>'
                     f'<text x="{left - 3}" y="{yy + 3:.1f}" text-anchor="end">{_e(label)}</text>')
    runs: list[list[tuple[float, float]]] = []
    for t, v in points:
        if runs and t - runs[-1][-1][0] <= gap:
            runs[-1].append((t, v))
        else:
            runs.append([(t, v)])
    line: list[str] = []
    dots: list[str] = []
    for run in runs:
        if len(run) == 1:  # SVG draws nothing for a lone "M"
            dots.append(f"M{x(run[0][0]):.1f} {y(run[0][1]):.1f}l0 0")
            continue
        line.append(f"M{x(run[0][0]):.1f} {y(run[0][1]):.1f}")
        for t, v in run[1:]:
            line.append(f"H{x(t):.1f}V{y(v):.1f}" if spec.states else f"L{x(t):.1f} {y(v):.1f}")
    if line:
        parts.append(f'<path d="{" ".join(line)}"/>')
    if dots:
        parts.append(f'<path class="dots" d="{" ".join(dots)}"/>')
    fmt = "%m-%d %H:%M" if span <= 2 * 86400 else "%Y-%m-%d"
    for tx, anchor, t in ((left, "start", since), (w, "end", until)):
        label = datetime.fromtimestamp(t, timezone.utc).strftime(fmt)
        parts.append(f'<text x="{tx}" y="{h - 3}" text-anchor="{anchor}">{label}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return "just now"
    if seconds < 5400:
        return f"{round(seconds / 60)} min ago"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)} h ago"
    return f"{round(seconds / 86400)} days ago"


def _time_html(ts: float) -> str:
    """UTC text that the page script of ``_page`` turns into the viewer's local time."""
    stamp = datetime.fromtimestamp(ts, timezone.utc)
    return f'<time datetime="{stamp.strftime("%Y-%m-%dT%H:%M:%SZ")}" data-t>{stamp.strftime("%Y-%m-%d %H:%M")} UTC</time>'


def last_data_ts(db: Any, vehicle: str, latest: dict[str, tuple[float, float]], now: float) -> float | None:
    """When the newest value of the vehicle arrived: from the raw samples, else (they are pruned) from the hourly values."""
    if latest:
        return max(t for t, _ in latest.values())
    newest: float | None = None
    for key in db.vehicle_keys(vehicle):
        rows = db.vehicle_hourly_series(vehicle, key, 0, now)
        if rows:
            newest = max(newest or 0.0, float(rows[-1]["hour_ts"]))
    return newest


def pick_range(requested: str | None, age: float) -> str | None:
    """The range to show: the requested one when it contains the newest value, else the shortest range that does.
    None: the newest value is older than every range."""
    if requested in RANGES and RANGES[requested] >= age:
        return requested
    return next((name for name, span in RANGES.items() if span >= age), None)


def series(db: Any, vehicle: str, key: str, since: float, until: float, step: int) -> tuple[list[tuple[float, float]], int]:
    """``([(t_ts, raw value)], step of the points)``: the raw samples, and before the oldest of them (they are kept for
    ``vehicle_raw_days`` only) the hourly means, so a long range is not cut off at the raw retention. A state code is
    never averaged: a point is the last state of its bucket."""
    codes = key in SPECS and bool(SPECS[key].states)
    raw = db.vehicle_series(vehicle, key, since, until, step, last=codes)
    if until - since <= 2 * 86400 and raw:
        return raw, step
    upto = raw[0][0] - HOUR if raw else until
    buckets: dict[int, list[float]] = {}
    width = max(step, HOUR)
    for row in db.vehicle_hourly_series(vehicle, key, since, upto):
        value = row["last"] if codes else row["mean"]
        if value is not None:
            buckets.setdefault(int(row["hour_ts"] // width), []).append(float(value))
    old = [(b * width + width / 2, v[-1] if codes else sum(v) / len(v)) for b, v in sorted(buckets.items())]
    old = [(t, v) for t, v in old if since <= t <= upto + HOUR]
    return (old + raw, width) if old else (raw, step)


def render(db: Any, vehicle: str | None, vehicles: list[str], requested: str | None, now: float) -> str:
    if vehicle is None:  # nothing was ever sent: one explanation, no range links and no empty charts
        return _page("Vehicle", "./", "vehicle", _EMPTY)
    latest = db.latest_vehicle_values(vehicle)
    last = last_data_ts(db, vehicle, latest, now)
    age = now - last if last is not None else float("inf")
    range_name = pick_range(requested, age)
    note = ""
    if range_name is None:  # older than the longest range: the 30 days up to the newest value
        range_name, until = "30d", (last if last is not None else now)
        note = "This is older than 90 days: the charts show the 30 days before it."
    else:
        until = now
        if requested in RANGES and requested != range_name:
            note = f"No data in the last {_e(requested)}: showing {range_name}."
    span = RANGES[range_name]
    since = until - span
    step = max(1, int(span / MAX_POINTS))
    q_vehicle = "&amp;vehicle=" + _e(quote(vehicle, safe="")) if len(vehicles) > 1 else ""
    sel = "".join(f'<a href="vehicle?range={r}{q_vehicle}"{" class=on" if r == range_name else ""}>{r}</a>' for r in RANGES)
    if len(vehicles) > 1:
        sel += '<span class="sep"></span>' + "".join(
            f'<a href="vehicle?range={range_name}&amp;vehicle={_e(quote(v, safe=""))}"{" class=on" if v == vehicle else ""}>{_e(v)}</a>'
            for v in vehicles)
    when = f"Last data: {_time_html(last)} ({_ago(age)}). " if last is not None else ""
    body = [f'<p class="vsel">{sel}</p><p class="sub vlast">{when}{note}</p>']
    cards: list[str] = []
    quiet: list[str] = []
    have = set(db.vehicle_keys(vehicle))
    for key, spec in SPECS.items():
        if key not in have:
            continue
        raw, point_step = series(db, vehicle, key, since, until, step)
        pts = [(t, scaled(spec, v)) for t, v in raw]
        cur = ""
        if key in latest:
            t, v = latest[key]
            old = f' <span class="sub">{_e(_ago(now - t))}</span>' if now - t > HOUR else ""
            cur = f' <span class="cur">{_e(shown(spec, v))} {_e(spec.unit or "")}</span>{old}'
        if pts:
            cards.append(f'<div class="vcard"><h3>{_e(spec.name)}{cur}</h3>{chart_svg(spec, pts, since, until, point_step)}</div>')
        else:
            quiet.append(f"{_e(spec.name)}{cur}")
    if cards:
        body.append(f'<div class="vgrid">{"".join(cards)}</div>')
    else:
        body.append('<p class="empty">No data in this period.</p>')
    if quiet and cards:  # one line instead of a card with an empty chart for each of them
        body.append(f'<p class="sub">No data in this period: {", ".join(quiet)}</p>')
    return _page("Vehicle", "./", "vehicle", "\n".join(body), head=f"<style>{_CSS}</style>")


async def vehicle_page(request: web.Request) -> web.Response:
    db = request.app[_GET_DB]()
    now = request.app[_CLOCK]()
    requested = request.query.get("range")
    if requested not in RANGES:
        requested = None  # no or an unknown range: the shortest one that has data
    vehicles = db.vehicles()
    vehicle = request.query.get("vehicle")
    if vehicle not in vehicles:
        vehicle = vehicles[0] if vehicles else None
    return _html(render(db, vehicle, vehicles, requested, now))


def register_vehicle_pages(app: web.Application, get_db: Callable[[], Any],
                           clock: Callable[[], float] = time.time) -> None:
    app[_GET_DB] = get_db
    app[_CLOCK] = clock
    app.router.add_get("/vehicle", vehicle_page)
