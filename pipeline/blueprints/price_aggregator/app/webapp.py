"""Real website apps: fetch, render and price-scan a live storefront.

Two kinds of apps live in the allowlist. ``webhook`` apps push signed price
snapshots to us (see :mod:`app.webhooks`). ``web`` apps are ordinary websites
such as Amazon or Flipkart: the aggregator fetches their search page on demand,
renders it inside this app through a sandboxed read-only proxy, and extracts
prices with that app's ``price_pattern``.

Every fetch is restricted to public http(s) hosts so the render endpoint cannot
be turned into an SSRF probe. ``ALLOW_PRIVATE_HOSTS=1`` lifts that guard for
local development and tests.

Big shops protect themselves with bot management. Each fetch therefore looks
like a real browser (full header set, one cookie jar per request) and answers
Akamai's ``bm-verify`` interstitial, which asks the client to echo back a token
and a small arithmetic proof of work. Providers may also set cookies through
their allowlist entry, so the shop quotes prices in the currency that entry
declares.
"""

from __future__ import annotations

import html
import http.cookiejar
import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
# A browser sends these on a top-level navigation; shops such as Amazon answer
# bot-management challenges when any of them is missing.
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
        "image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
CHALLENGE_MARKER = "triggerInterstitialChallenge"
CHALLENGE_TOKEN = re.compile(r'"bm-verify"\s*:\s*"([^"]+)"')
CHALLENGE_POW = re.compile(r'var i = (\d+);\s*var j = i \+ Number\("(\d+)" \+ "(\d+)"\)')
CHALLENGE_RETRIES = 1
MAX_RESPONSE_BYTES = 1_500_000
FETCH_TIMEOUT_SECONDS = 8.0
MAX_OFFERS = 8
# How far back a result title may sit from its price. The window is clamped at the
# previous price, so a wider look-back cannot borrow the previous card's title.
LABEL_LOOKBACK_CHARS = 12_000
MAX_REDIRECTS = 4
CACHE_TTL_SECONDS = 60.0
# Shops occasionally answer with a page whose prices are missing (the same URL a
# moment later has them). One fresh attempt usually returns the full page.
EXTRACT_ATTEMPTS = 2
EXTRACT_RETRY_DELAY_SECONDS = 0.5
JSON_LD = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S
)
TAGS = re.compile(r"<[^>]+>")
SCRIPTS = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
ANCHOR = re.compile(r"<a\b[^>]*>(.*?)</a>", re.I | re.S)
UI_NOISE = ("Add to Compare", "Compare")
RATING_NOISE = (" Ratings", " out of 5", " Rating")

_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
_cache_lock = threading.Lock()


class WebAppError(RuntimeError):
    """A website app could not be read; carries the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def allow_private_hosts() -> bool:
    """Escape hatch for pointing a provider at a local site in development."""
    return os.environ.get("ALLOW_PRIVATE_HOSTS", "").strip().lower() in {"1", "true", "yes"}


def validate_url(url: str) -> str:
    """Allow http(s) to public hosts only: this service must not become an SSRF proxy."""
    candidate = (url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError as exc:
        raise WebAppError(400, f"invalid URL: {exc}") from exc
    if parsed.scheme not in {"http", "https"}:
        raise WebAppError(400, "only http and https URLs can be rendered")
    host = parsed.hostname
    if not host:
        raise WebAppError(400, "the URL has no host")
    if allow_private_hosts():
        return candidate
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, ValueError) as exc:
        raise WebAppError(502, f"cannot resolve {host}") from exc
    for info in addresses:
        address = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        ):
            raise WebAppError(403, f"{host} resolves to a non-public address")
    return candidate


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop so a public URL cannot bounce to localhost."""

    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 - urllib API
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _seed_cookies(jar: http.cookiejar.CookieJar, host: str, cookies: dict[str, Any] | None) -> None:
    """Pin allowlist cookies (currency, language) in front of the shop's own choices."""
    if not host or not cookies:
        return
    for name, value in cookies.items():
        jar.set_cookie(
            http.cookiejar.Cookie(
                0, str(name), str(value), None, False, host, False, True, "/", True,
                False, None, False, None, None, {},
            )
        )


def _open(
    opener: urllib.request.OpenerDirector, target: str, netloc: str, timeout: float
) -> tuple[bytes, str, str]:
    request = urllib.request.Request(target, headers=BROWSER_HEADERS)
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)[:MAX_RESPONSE_BYTES]
            return body, response.geturl(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise WebAppError(502, f"{netloc} answered HTTP {exc.code}") from exc
    except WebAppError:
        raise
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        raise WebAppError(502, f"cannot reach {netloc}: {exc}") from exc


def _is_challenge(text: str) -> bool:
    return CHALLENGE_MARKER in text and "bm-verify" in text


def _solve_challenge(
    opener: urllib.request.OpenerDirector, url: str, text: str, timeout: float
) -> str | None:
    """Answer the bot interstitial; return a URL to continue at, if it named one."""
    token = CHALLENGE_TOKEN.search(text)
    proof = CHALLENGE_POW.search(text)
    if not token or not proof:
        raise WebAppError(502, "the site returned an unsupported bot challenge")
    answer = int(proof.group(1)) + int(proof.group(2) + proof.group(3))
    parts = urllib.parse.urlsplit(url)
    endpoint = f"{parts.scheme}://{parts.netloc}/_sec/verify?provider=interstitial"
    request = urllib.request.Request(
        endpoint,
        data=json.dumps({"bm-verify": token.group(1), "pow": answer}).encode("utf-8"),
        headers={**BROWSER_HEADERS, "Content-Type": "application/json", "Referer": url},
        method="POST",
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            verdict = json.loads(response.read(4096).decode("utf-8", "replace") or "{}")
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        raise WebAppError(502, f"cannot answer the bot challenge: {exc}") from exc
    if isinstance(verdict, dict) and verdict.get("location"):
        location = str(verdict["location"])
        if location.startswith("/"):
            location = f"{parts.scheme}://{parts.netloc}{location}"
        return location
    return None


def fetch(
    url: str,
    timeout: float = FETCH_TIMEOUT_SECONDS,
    cookies: dict[str, Any] | None = None,
) -> tuple[bytes, str, str]:
    """GET a public page and return ``(body, final_url, content_type)``."""
    target = validate_url(url)
    parts = urllib.parse.urlsplit(target)
    netloc = parts.netloc
    jar = http.cookiejar.CookieJar()
    _seed_cookies(jar, parts.hostname or "", cookies)
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar), _GuardedRedirect()
    )
    body, final_url, content_type = _open(opener, target, netloc, timeout)
    for _ in range(CHALLENGE_RETRIES + 1):
        text = decode(body, content_type)
        if not _is_challenge(text):
            return body, final_url, content_type
        target = _solve_challenge(opener, final_url, text, timeout) or target
        body, final_url, content_type = _open(opener, target, netloc, timeout)
    if _is_challenge(decode(body, content_type)):
        raise WebAppError(502, f"{netloc} would not let this fetch through")
    return body, final_url, content_type


def decode(body: bytes, content_type: str = "") -> str:
    """Decode a page body, honouring the charset it declares."""
    charset = "utf-8"
    match = re.search(r"charset=[\"']?([\w.:-]+)", content_type or "", re.I)
    if match:
        charset = match.group(1)
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def rendered_html(body: bytes, final_url: str) -> bytes:
    """Re-base a fetched page on its real URL so it renders inside our own page."""
    text = decode(body)
    text = re.sub(
        r"<meta[^>]+charset[^>]*>", '<meta charset="utf-8" />', text, count=1, flags=re.I
    )
    base = f'<base href="{html.escape(final_url, quote=True)}" />'
    for pattern in (r"<head[^>]*>", r"<html[^>]*>"):
        if re.search(pattern, text, re.I):
            text = re.sub(pattern, lambda match: match.group(0) + base, text, count=1, flags=re.I)
            break
    else:
        text = base + text
    return text.encode("utf-8")


def page_url(entry: dict[str, Any], query: str = "") -> str:
    """The real URL for this app: its search page when searching, else its home page."""
    query = (query or "").strip()
    template = ""
    if query:
        template = str(entry.get("search_url") or "")
    template = template or str(entry.get("home_url") or entry.get("search_url") or "")
    if not template:
        raise WebAppError(400, f"{entry['id']} has no home_url configured")
    if "{query}" in template:
        return template.replace("{query}", urllib.parse.quote_plus(query))
    return template


def _cents(raw: str) -> int | None:
    cleaned = re.sub(r"[^0-9.]", "", raw or "")
    if not cleaned.strip("."):
        return None
    try:
        return int(round(float(cleaned) * 100))
    except ValueError:
        return None


def _plain(fragment: str) -> str:
    # Embedded JSON in <script> tags must not become a result title.
    visible = SCRIPTS.sub(" ", fragment)
    return re.sub(r"\s+", " ", html.unescape(TAGS.sub(" ", visible))).strip()


def _hidden_spans(text: str) -> list[tuple[int, int]]:
    return [(match.start(), match.end()) for match in SCRIPTS.finditer(text)]


def _visible_fragment(
    text: str, start: int, end: int, hidden: list[tuple[int, int]]
) -> str:
    """Slice ``text[start:end]`` while cutting out script/style spans it overlaps."""
    pieces: list[str] = []
    cursor = start
    for hidden_start, hidden_end in hidden:
        if hidden_end <= cursor:
            continue
        if hidden_start >= end:
            break
        if hidden_start > cursor:
            pieces.append(text[cursor:hidden_start])
        cursor = max(cursor, hidden_end)
    if cursor < end:
        pieces.append(text[cursor:end])
    return " ".join(pieces)


def _walk_json(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_json(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_json(value)


def _json_ld_offers(text: str) -> list[dict[str, Any]]:
    offers: list[dict[str, Any]] = []
    for block in JSON_LD.findall(text):
        try:
            payload = json.loads(html.unescape(block).strip())
        except (json.JSONDecodeError, ValueError):
            continue
        for node in _walk_json(payload):
            kinds = node.get("@type")
            kinds = kinds if isinstance(kinds, list) else [kinds]
            if not any(str(kind).lower() in {"product", "individualproduct"} for kind in kinds if kind):
                continue
            name = str(node.get("name") or "").strip()
            nested = node.get("offers")
            for offer in nested if isinstance(nested, list) else [nested]:
                if not isinstance(offer, dict):
                    continue
                price = offer.get("price", offer.get("lowPrice"))
                cents = _cents(str(price)) if price is not None else None
                if name and cents:
                    offers.append({"name": name[:200], "price_cents": cents, "in_stock": True})
            if len(offers) >= MAX_OFFERS:
                return offers
    return offers


def _tidy_label(text: str) -> str:
    """Drop the shop's own chrome (compare links, star ratings) around a title."""
    for marker in UI_NOISE:
        index = text.rfind(marker)
        if 0 <= index < len(text) - len(marker) - 1:
            text = text[index + len(marker) :]
            break
    for marker in RATING_NOISE:
        index = text.find(marker)
        if index > 0:
            text = text[:index]
    return text.strip(" -|·,.;:")[:200]


def _query_terms(query: str) -> list[str]:
    """Search words, so ``usb cable`` also finds a result titled "USB C Cable"."""
    return [term for term in re.split(r"[^0-9a-z]+", (query or "").lower()) if len(term) >= 2]


def _mentions(text: str, terms: list[str]) -> bool:
    low = text.lower()
    return bool(terms) and all(term in low for term in terms)


def _label_in(fragment: str, query: str) -> str:
    """Read the result title that precedes a price, keeping only query matches."""
    terms = _query_terms(query)
    if not terms:
        return ""
    # A product title is usually a link's own text, which is cleaner than the
    # surrounding markup; fall back to the plain text of the whole card.
    titles: list[str] = []
    for match in ANCHOR.finditer(fragment):
        text = _plain(match.group(1))
        if 3 <= len(text) <= 220 and _mentions(text, terms):
            titles.append(text)
    if titles:
        return _tidy_label(titles[-1])
    window = _plain(fragment)
    if not _mentions(window, terms):
        return ""
    low = window.lower()
    found = min(low.find(term) for term in terms if term in low)
    return _tidy_label(window[max(0, found - 40) : found + 120])


def _pattern_offers(entry: dict[str, Any], text: str, query: str) -> list[dict[str, Any]]:
    pattern = str(entry.get("price_pattern") or "")
    if not pattern:
        return []
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise WebAppError(500, f"{entry['id']} has an invalid price_pattern: {exc}") from exc
    offers: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    hidden = _hidden_spans(text)
    previous_end = 0
    for match in compiled.finditer(text):
        # Only the text since the previous price belongs to this result card, so
        # one matching title cannot claim every price on the page, and embedded
        # JSON never counts as visible text.
        card = _visible_fragment(
            text, max(previous_end, match.start() - LABEL_LOOKBACK_CHARS), match.start(), hidden
        )
        previous_end = match.end()
        group = match.group(1) if match.groups() else match.group(0)
        cents = _cents(group)
        if not cents:
            continue
        label = _label_in(card, query)
        if not label:
            continue
        key = (label.lower(), cents)
        if key in seen:
            continue
        seen.add(key)
        offers.append({"name": label[:200], "price_cents": cents, "in_stock": True})
        if len(offers) >= MAX_OFFERS:
            break
    return offers


def _cached(work, key: tuple[str, str]) -> list[dict[str, Any]]:
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECONDS:
            return [dict(row) for row in hit[1]]
    rows = work()
    with _cache_lock:
        _cache[key] = (now, rows)
    return [dict(row) for row in rows]


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def search(entry: dict[str, Any], query: str, timeout: float = FETCH_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    """Fetch this website app's search page and return normalised offers."""
    query = (query or "").strip()
    key = (str(entry["id"]), query.lower())

    def work() -> list[dict[str, Any]]:
        url = page_url(entry, query)
        final_url = url
        found: list[dict[str, Any]] = []
        for attempt in range(EXTRACT_ATTEMPTS):
            body, final_url, content_type = fetch(
                url, timeout=timeout, cookies=entry.get("cookies")
            )
            text = decode(body, content_type)
            found = _json_ld_offers(text) or _pattern_offers(entry, text, query)
            if found or attempt + 1 == EXTRACT_ATTEMPTS:
                break
            time.sleep(EXTRACT_RETRY_DELAY_SECONDS)
        stamp = time.time()
        return [
            {
                "provider_id": entry["id"],
                "sku": f"{entry['id']}-{index + 1}",
                "name": offer["name"],
                "price_cents": int(offer["price_cents"]),
                "in_stock": bool(offer.get("in_stock", True)),
                "updated_at": stamp,
                "currency": str(entry.get("currency") or "$"),
                "url": final_url,
                "source": "web",
            }
            for index, offer in enumerate(found)
        ]

    return _cached(work, key)
