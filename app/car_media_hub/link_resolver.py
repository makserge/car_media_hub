"""Finding the real page behind a feed link, without Chromium.

Feed links often point to a click tracker or an advertising redirector (feedproxy, affiliate networks, ad servers,
consent walls) that sends the browser through a chain of redirects before the article. The embedded browser used
to stop after a few redirects, or ended on the advertising page. This module works on plain text and plain HTTP, so
it is unit tested without Chromium and also serves boxes that have none:

* :func:`unwrap_target`: the target written inside a redirector address (``?url=``, ``adurl=``, ``continue=`` ...).
* :func:`is_ad_url`: addresses that are advertising, tracking or consent pages and never the page wanted.
* :func:`resolve_link`: follows the chain (HTTP redirects, ``<meta refresh>``, simple script redirects) with a hop cap
  and loop detection through a safe fetch (every host is resolved and checked by the network guard, the connection
  goes to the checked address), and prefers the page's own canonical / og:url over a redirector.
"""
from __future__ import annotations

import asyncio
import base64
import html as htmllib
import logging
import re
import socket
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

import aiohttp

from .netguard import BlockedURL, check_navigation_url, resolve_public

log = logging.getLogger(__name__)

MAX_HOPS = 15  # redirects followed while looking for the page (a sane cap; real chains are 2 to 8)
MAX_BODY = 200_000  # bytes of a page read when looking for a refresh, a script redirect or a canonical address
FETCH_TIMEOUT = 8.0  # seconds per request
TOTAL_TIMEOUT = 25.0  # seconds for a whole resolution
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

# advertising networks, ad servers and ad "shorteners": a page on one of these is never what a feed item means
AD_HOSTS = (
    "doubleclick.net", "googleadservices.com", "googlesyndication.com", "adservice.google.com", "2mdn.net", "moatads.com",
    "adnxs.com", "adsrvr.org", "taboola.com", "outbrain.com", "criteo.com", "criteo.net", "rubiconproject.com", "pubmatic.com",
    "openx.net", "amazon-adsystem.com", "adform.net", "adition.com", "mgid.com", "adskeeper.com", "revcontent.com",
    "popads.net", "propellerads.com", "exoclick.com", "trafficjunky.com", "clickadu.com", "adcash.com", "bidvertiser.com",
    "zedo.com", "smartadserver.com", "serving-sys.com", "advertising.com", "yieldmo.com", "onclickads.net", "adsterra.com",
    "popcash.net", "hilltopads.net", "juicyads.com", "ad-maven.com", "admaven.com", "adfly.com", "adf.ly", "linkvertise.com",
    "ouo.io", "shorte.st", "bc.vc", "adfoc.us", "sh.st", "exe.io", "fc.lc", "clk.sh", "shrinkme.io", "za.gl",
    "ads.yahoo.com", "advertising.yahoo.com", "ads.linkedin.com", "ads.twitter.com",
)
# click trackers and affiliate redirectors: the target is inside the address or behind a redirect; the page itself is no content
REDIRECTOR_HOSTS = (
    "feedproxy.google.com", "click.linksynergy.com", "linksynergy.com", "track.adform.net",
    "awin1.com", "tradedoubler.com", "shareasale.com", "anrdoezrs.net", "jdoqocy.com", "tkqlhce.com", "dpbolvw.net",
    "kqzyfj.com", "prf.hn", "go.redirectingat.com", "redirectingat.com", "viglink.com", "ad.atdmt.com", "mandrillapp.com",
    "sendgrid.net", "list-manage.com", "mailchi.mp", "l.facebook.com", "lm.facebook.com", "out.reddit.com",
    "l.messenger.com", "away.vk.com", "clickserve.dartsearch.net", "r.search.yahoo.com",
    "partnerize.com", "pntra.com", "pntrs.com", "pjtra.com", "pjatr.com", "evyy.net", "ojrq.net", "sjv.io", "tidd.ly",
    "go.skimresources.com",
)
# consent walls and cookie interstitials: the address to continue to is inside
CONSENT_HOSTS = (
    "consent.google.com", "consent.youtube.com", "consent.yahoo.com", "guce.yahoo.com", "guce.advertising.com",
    "consent.cmp.oath.com", "privacy-mgmt.com", "sourcepoint.com", "cmp.quantcast.com", "consent.trustarc.com",
)
# the names a redirector uses for the address it sends the browser on to (in the order they are tried)
TARGET_PARAMS = ("adurl", "dest_url", "destination_url", "dest", "destination", "url", "u", "uddg", "redirect_url", "redirect_uri",
                 "redirecturl", "redirect", "target", "target_url", "targeturl", "link", "to", "goto", "go", "out", "r", "q",
                 "continue", "return_to", "returnurl", "return", "next", "murl", "ued", "ulp")
CONSENT_PARAMS = ("continue", "url", "redirect", "redirect_uri", "redirecturl", "return_to", "returnurl", "dest", "next")
# a path that says "this address only sends you on"
_REDIRECT_PATH = re.compile(r"(?:^|/)(?:url|redirect|redir|click|clk|out|go|goto|away|jump|link|l|r|ck|track|trk|tracking|"
                            r"aclk|pcs|pagead|ads?|adclick|interstitial|exit|leave|outbound|visit|cl|ls|ml)(?:/|$|\.)", re.I)
_AD_PATH = re.compile(r"/(?:aclk|adclick|pagead|interstitial|adserver|ad-click|adframe)(?:/|$)", re.I)
_URL_VALUE = re.compile(r"^https?://", re.I)
_META_REFRESH = re.compile(r"""<meta[^>]+http-equiv\s*=\s*["']?refresh["']?[^>]*>""", re.I)
_META_CONTENT = re.compile(r"""content\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_REFRESH_URL = re.compile(r"""^\s*(\d+(?:\.\d+)?)?\s*[;,]?\s*(?:url\s*=\s*)?["']?(.*?)["']?\s*$""", re.I | re.S)
_JS_LOCATION = re.compile(
    r"""(?:(?:window|document|top|self|parent)\s*\.\s*)?location(?:\s*\.\s*(?:href|replace|assign))?\s*(?:=|\()\s*["']([^"'\s]{4,2048})["']""",
    re.I)
_LINK_TAG = re.compile(r"<link\b[^>]*>", re.I)
_META_TAG = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
_TAGS = re.compile(r"<script\b.*?</script>|<style\b.*?</style>|<!--.*?-->|<[^>]+>", re.I | re.S)
_AD_TEXT = re.compile(r"skip\s+ad|advertisement|sponsored\s+(?:link|content)|please\s+wait\s+\d+\s*seconds?|continue\s+to\s+(?:the\s+)?(?:site|website|link)"
                      r"|your\s+link\s+is\s+(?:almost\s+)?ready|ad\s?blocker", re.I)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _in(host: str, names: tuple[str, ...]) -> bool:
    return any(host == n or host.endswith("." + n) for n in names)


def is_ad_url(url: str) -> bool:
    """An advertising, ad-redirect or ad-"shortener" address: never the page a feed item stands for."""
    host = _host(url)
    if not host:
        return False
    if _in(host, AD_HOSTS):
        return True
    if host.startswith(("ads.", "adserver.", "adclick.", "pagead.")) and host.count(".") >= 2:
        return True
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    return (host == "google.com" or host.endswith(".google.com")) and "/pagead/" in path and bool(_AD_PATH.search(path))


def is_consent_url(url: str) -> bool:
    host = _host(url)
    return bool(host) and (_in(host, CONSENT_HOSTS) or host.startswith("consent."))


def is_redirector_url(url: str) -> bool:
    host = _host(url)
    return bool(host) and (_in(host, REDIRECTOR_HOSTS) or is_ad_url(url) or is_consent_url(url))


def _decode_value(value: str) -> str | None:
    value = value.strip()
    for _ in range(3):  # a value that was escaped twice
        if _URL_VALUE.match(value):
            return value
        value = unquote(value)
    if _URL_VALUE.match(value):
        return value
    if value.startswith("a1") and len(value) > 8:  # bing.com/ck/a?u=a1<base64 of the address>
        try:
            raw = value[2:]
            decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "strict")
            if _URL_VALUE.match(decoded):
                return decoded
        except (ValueError, UnicodeError):
            pass
    return None


def unwrap_target(url: str) -> str | None:
    """The address a redirector / tracker / consent wall address names inside itself, or None.

    A parameter such as ``url=``, ``u=``, ``redirect=`` or ``adurl=`` only counts when its value is a whole http(s) address
    (possibly escaped, or Bing's ``a1`` form) and the address is a redirector: a known host or a path that says it only
    sends on (``/url``, ``/click``, ``/out``, ``/aclk`` ...). A normal page that happens to carry ``?u=https://...``
    on its own host is left alone."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or not parts.query:
        return None
    known = is_redirector_url(url)
    if not (known or _REDIRECT_PATH.search(parts.path or "/")):
        return None
    wanted = CONSENT_PARAMS if is_consent_url(url) else TARGET_PARAMS
    pairs = parse_qsl(parts.query, keep_blank_values=False)
    for name in wanted:
        for key, value in pairs:
            if key.lower() != name:
                continue
            target = _decode_value(value)
            if not target or target == url:
                continue
            if _host(target) == host and not known:
                continue  # the same site: an ordinary parameter, not a way out
            return target
    return None


def unwrap_fully(url: str, limit: int = 8) -> str:
    """:func:`unwrap_target` repeated (a tracker inside a tracker); the address itself when nothing is wrapped."""
    seen = {url}
    for _ in range(limit):
        inner = unwrap_target(url)
        if not inner or inner in seen:
            break
        seen.add(inner)
        url = inner
    return url


def _attrs(tag: str) -> dict[str, str]:
    return {m.group(1).lower(): htmllib.unescape(m.group(2) or m.group(3) or m.group(4) or "") for m in _ATTR.finditer(tag)}


def meta_refresh_target(text: str, base: str) -> str | None:
    """The address of a ``<meta http-equiv=refresh content="N; url=...">`` that fires within 15 seconds."""
    for tag in _META_REFRESH.findall(text):
        m = _META_CONTENT.search(tag)
        if not m:
            continue
        content = htmllib.unescape(m.group(1) or m.group(2) or m.group(3) or "")
        r = _REFRESH_URL.match(content)
        if r and r.group(2) and (r.group(1) is None or float(r.group(1)) <= 15):
            return urljoin(base, r.group(2).strip())
    return None


def script_redirect_target(text: str, base: str) -> str | None:
    """The address of the first ``location = "..."`` / ``location.replace("...")`` in a SHORT page (a redirect stub).
    A long page with such a line is a real page whose script does something else, so it is not followed."""
    visible = _TAGS.sub(" ", text)
    if len(visible.strip()) > 600:
        return None
    m = _JS_LOCATION.search(text)
    if not m:
        return None
    value = m.group(1).replace("\\/", "/").replace("\\u0026", "&").replace("\\x26", "&")
    if value.startswith(("javascript:", "data:", "about:", "#")):
        return None
    return urljoin(base, value)


def page_addresses(text: str, base: str) -> dict[str, str]:
    """``canonical`` and ``og`` (og:url) of a page (absolute, if present)."""
    found: dict[str, str] = {}
    for tag in _LINK_TAG.findall(text):
        a = _attrs(tag)
        if "canonical" in a.get("rel", "").lower().split() and a.get("href") and "canonical" not in found:
            found["canonical"] = urljoin(base, a["href"].strip())
    for tag in _META_TAG.findall(text):
        a = _attrs(tag)
        if a.get("property", a.get("name", "")).lower() == "og:url" and a.get("content") and "og" not in found:
            found["og"] = urljoin(base, a["content"].strip())
    return found


def looks_like_interstitial(text: str, url: str) -> bool:
    """A page that is only a wait / ad / consent screen on the way to the real one."""
    if is_ad_url(url) or is_consent_url(url):
        return True
    visible = _TAGS.sub(" ", text)
    return len(visible.strip()) < 1500 and bool(_AD_TEXT.search(visible))


def _decode_body(raw: bytes, charset: str | None) -> str:
    """Text of a page read without aiohttp's own guessing (which refuses a body that was only partly read);
    an unknown or missing charset means utf-8."""
    for enc in (charset, "utf-8"):
        if not enc:
            continue
        try:
            return raw.decode(enc, "replace")
        except (LookupError, ValueError):
            continue
    return raw.decode("latin-1")


@dataclass
class Fetched:
    status: int = 200
    location: str = ""
    content_type: str = ""
    body: str = ""


Fetch = Callable[[str], Awaitable[Fetched]]


class SafeFetcher:
    """GET without following redirects, through the network guard: a host is resolved and checked, then the connection goes
    to the checked address itself (no second DNS answer). The caller checks every redirect hop again."""

    def __init__(self, resolve: Callable[[str, int], Awaitable[str]] = resolve_public) -> None:
        self._resolve = resolve
        self.reset()

    def reset(self) -> None:
        """A new resolution starts: an empty cookie jar (cookies are kept across the hops of ONE link only, so a consent or
        "set a cookie and come back" redirect can finish, and nothing leaks from one feed item to the next) and no referer."""
        self._jar: aiohttp.CookieJar | None = None  # made on first use (needs the running loop); unsafe=True: also IP-literal hosts
        self.referer = ""

    def cookie_state(self) -> str:
        """The cookies held now (names and values): the same address with other cookies is a new step, not a loop."""
        return "&".join(sorted(f"{c.key}={c.value}" for c in self._jar)) if self._jar is not None else ""

    def _resolver(self) -> aiohttp.abc.AbstractResolver:
        outer = self._resolve

        class _Guard(aiohttp.abc.AbstractResolver):
            async def resolve(self, host: str, port: int = 0, family: int = 0) -> list[dict]:
                try:
                    address = await outer(host, port)
                except BlockedURL as exc:
                    raise OSError(str(exc)) from None
                return [{"hostname": host, "host": address, "port": port,
                         "family": socket.AF_INET6 if ":" in address else socket.AF_INET, "proto": 0, "flags": 0}]

            async def close(self) -> None:
                return None

        return _Guard()

    async def __call__(self, url: str) -> Fetched:
        if self._jar is None:
            self._jar = aiohttp.CookieJar(unsafe=True)
        connector = aiohttp.TCPConnector(resolver=self._resolver(), use_dns_cache=False, force_close=True)
        timeout = aiohttp.ClientTimeout(total=FETCH_TIMEOUT)
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                   "Accept-Language": "en-US,en;q=0.9,de;q=0.7", "Upgrade-Insecure-Requests": "1", "Sec-Fetch-Dest": "document",
                   "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "cross-site" if self.referer else "none", "Sec-Fetch-User": "?1"}
        if self.referer:  # a hop that a page made (refresh, script) names that page, as a browser does
            headers["Referer"] = self.referer
        # connector_owner stays True: the session closes the connector; the jar is ours and outlives the session
        async with aiohttp.ClientSession(connector=connector, timeout=timeout, headers=headers, trust_env=False,
                                         cookie_jar=self._jar) as session:
            async with session.get(url, allow_redirects=False) as resp:
                ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
                body = ""
                if 200 <= resp.status < 300 and ctype in ("text/html", "application/xhtml+xml", ""):
                    raw = await resp.content.read(MAX_BODY)
                    body = _decode_body(raw, resp.charset) if raw else ""
                location = resp.headers.get("Location", "") if 300 <= resp.status < 400 else ""
                return Fetched(resp.status, location, ctype, body)


@dataclass
class Resolution:
    url: str  # the address to open
    chain: list[str] = field(default_factory=list)  # every address looked at, in order
    reason: str = ""  # what happened, in words (shown to the person when the page cannot be opened)
    ad: bool = False  # the best address found is still an advertising / tracking / consent page
    changed: bool = False  # url differs from the link that was asked for


def _good(url: str, allow: Callable[[str], str]) -> bool:
    try:
        allow(url)
        return True
    except BlockedURL:
        return False


async def resolve_link(url: str, fetch: Fetch | None = None, *, allow: Callable[[str], str] = check_navigation_url,
                       max_hops: int = MAX_HOPS) -> Resolution:
    """Find the page a feed link really leads to. Never raises for a network problem: the best address known is returned
    with the reason. ``allow`` raises BlockedURL for an address that must not be opened (default: the network guard)."""
    start = url.strip()
    fetch = fetch or SafeFetcher()
    reset = getattr(fetch, "reset", None)
    if reset:
        reset()  # one cookie jar per resolution
    try:
        return await asyncio.wait_for(_resolve(start, fetch, allow, max_hops), TOTAL_TIMEOUT)
    except asyncio.TimeoutError:
        inner = unwrap_fully(start)
        return Resolution(inner, [start], "resolving the link took too long", is_ad_url(inner), inner != start)


async def _resolve(start: str, fetch: Fetch, allow: Callable[[str], str], max_hops: int) -> Resolution:
    chain: list[str] = []
    seen: set[tuple[str, str]] = set()
    state = getattr(fetch, "cookie_state", None)
    cur = start
    last_good = start if not is_redirector_url(start) else ""  # the newest address that is a real page candidate
    reason = ""
    hops = 0
    page_url, page_text = "", ""
    referer = ""
    while True:
        cur = unwrap_fully(cur)
        key = (cur, state() if state else "")  # the same address with other cookies is progress (consent wall), not a loop
        if key in seen:
            reason = f"redirect loop at {cur}"
            break
        seen.add(key)
        chain.append(cur)
        if not _good(cur, allow):
            reason = f"{cur} is not allowed (private, local or not http/https)"
            break
        if not is_redirector_url(cur):
            last_good = cur
        if hops >= max_hops:
            reason = f"more than {max_hops} redirects"
            break
        if hasattr(fetch, "referer"):
            fetch.referer = referer
        try:
            got = await fetch(cur)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, RuntimeError, LookupError) as exc:
            reason = f"{cur} could not be fetched ({str(exc) or type(exc).__name__})"
            break
        nxt = ""
        if got.location:
            nxt = urljoin(cur, got.location.strip())
        elif got.body:
            nxt = meta_refresh_target(got.body, cur) or ""
            if not nxt and (is_redirector_url(cur) or looks_like_interstitial(got.body, cur)):
                nxt = script_redirect_target(got.body, cur) or ""
            if not nxt:
                page_url, page_text = cur, got.body
                if looks_like_interstitial(got.body, cur) and not is_redirector_url(cur):
                    reason = f"{cur} looks like a wait or advertising page"
                break
        elif got.status >= 400:
            reason = f"{cur} answered {got.status}"
            break
        else:
            break
        if not re.match(r"https?://", nxt, re.I):
            break
        hops += 1
        referer = "" if got.location else cur  # an HTTP redirect keeps the referer of the click; a refresh / script names its page
        cur = nxt
    final = cur
    if page_text:  # the page's own canonical / og:url beats an address that only led here (a redirector, tracking parameters)
        found = page_addresses(page_text, page_url)
        for key in ("canonical", "og"):
            cand = found.get(key, "")
            if cand and re.match(r"https?://", cand, re.I) and not is_redirector_url(cand) and _good(cand, allow) \
                    and (is_redirector_url(start) or _same_site(cand, page_url)):
                final = cand
                break
    if is_redirector_url(final) or not _good(final, allow):
        # the chain ended on an ad / tracker / refused address: the item's own link or the newest real page is better
        if last_good and _good(last_good, allow):
            final = last_good
        elif not is_redirector_url(start) and _good(start, allow):
            final = start
    return Resolution(final, chain, reason, is_ad_url(final) or is_consent_url(final), final != start)


def _same_site(a: str, b: str) -> bool:
    """The same registrable-looking domain (last two labels): a canonical address on the page's own site is trusted."""
    ha, hb = _host(a).split("."), _host(b).split(".")
    return len(ha) >= 2 and ha[-2:] == hb[-2:]
