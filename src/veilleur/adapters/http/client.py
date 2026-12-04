# SPDX-License-Identifier: EUPL-1.2
"""The networked HTTP client of the collectors (spec EF-06, ES-08).

Every request goes through the same steps:
1. the address is checked: `http` or `https`, a host, no credentials;
2. per origin, `robots.txt` is read once a day and obeyed (RFC 9309, `robots`); one that cannot be read is
   remembered for an hour, not asked again at each request; per host, a quota is counted, a host that answered `429`
   or `503` with `Retry-After` is left alone for that long, and a delay is kept between requests: the longest of the
   host interval and the `Crawl-delay` of `robots.txt`, at most 60 s; that wait does not count in the time limit;
3. the host name is resolved, and **every** resolved address must pass the SSRF guard (`guard.is_allowed`); the
   connection is then made to one of those checked addresses, never to a name resolved again (DNS rebinding);
4. the response is capped in size and time; a redirection starts again at step 1 for its target, up to a limit;
5. the content type must be one of those the collector expects; a cached copy answers `304 Not Modified`.

Failures raise `CollectorError` with a stable code, never with detail from the network.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.parse import quote, urljoin, urlsplit

from veilleur import __version__
from veilleur.core.domain import errors
from veilleur.core.domain.errors import CollectorError
from veilleur.core.ports.http import HttpResponse
from veilleur.core.ports.server_http import CollectionScope

from . import guard, robots
from .cache import CachedResponse, HttpCache, MemoryCache

log = logging.getLogger(__name__)
REDIRECTS = frozenset({301, 302, 303, 307, 308})
ROBOTS_AGENT = "Veilleur"
ROBOTS_TTL = 86400.0
ROBOTS_RETRY = 3600.0
"""How long a `robots.txt` that cannot be read is remembered before it is asked again (ADR-0022, point 6)."""
CRAWL_DELAY_MAX = 60.0
"""Longest `Crawl-delay` obeyed; beyond, requests fail with `crawl_delay_too_long` (ADR-0026)."""
RETRY_AFTER_STATUSES = frozenset({429, 503})
_NOT_SENT = frozenset({errors.HOST_QUOTA_EXCEEDED, errors.CRAWL_DELAY_TOO_LONG})


@dataclass(frozen=True)
class Limits:
    max_bytes: int = 5_000_000
    """Largest response body, after decompression."""
    timeout: float = 30.0
    """Longest request, redirections included, in seconds."""
    max_redirects: int = 5
    host_interval: float = 1.0
    """Shortest time between two requests to the same host, in seconds."""
    host_quota: int = 200
    """Most requests to one host by one process (a round)."""


@dataclass(frozen=True)
class RawResponse:
    status: int
    headers: Mapping[str, str]
    """Header names in lower case."""
    body: bytes = field(repr=False)


class Transport(Protocol):
    """Sends one request to an address already checked. Raises `OSError` (including `TimeoutError`) on failure."""

    def request(
        self,
        *,
        scheme: str,
        address: str,
        host: str,
        port: int,
        target: str,
        headers: Mapping[str, str],
        timeout: float,
        max_bytes: int,
    ) -> RawResponse: ...


Resolver = Callable[[str, int], Sequence[str]]


def system_resolver(host: str, port: int) -> Sequence[str]:
    """Every address of `host`, IPv4 and IPv6."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


@dataclass(frozen=True)
class _Url:
    scheme: str
    host: str
    port: int
    target: str
    text: str

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)


def _parse(url: str) -> _Url:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise CollectorError(errors.BAD_URL) from exc
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise CollectorError(errors.BAD_URL)
    host = parts.hostname.rstrip(".").lower()
    if not host or any(c.isspace() or c in "\\" for c in url):
        raise CollectorError(errors.BAD_URL)
    try:
        host = host.encode("idna").decode("ascii") if not host.isascii() else host
    except UnicodeError as exc:
        raise CollectorError(errors.BAD_URL) from exc
    port = port or (443 if parts.scheme == "https" else 80)
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="/%:@!$&'()*+,;=-._~?")
    target = path + ("?" + query if query else "")
    return _Url(parts.scheme, host, port, target, url)


@dataclass(frozen=True)
class _RobotsEntry:
    read_at: float
    rules: robots.Robots | None
    """`None` when the file is missing (everything allowed) or could not be read."""
    failure: str | None = None
    """The code of the failure to read it, raised again until `ROBOTS_RETRY` has passed."""


class _Deadline:
    """The time limit of one request; a wait imposed on it (host delay, `Crawl-delay`) moves it back (ADR-0026)."""

    def __init__(self, timeout: float, monotonic: Callable[[], float], sleep: Callable[[float], None]) -> None:
        self._monotonic = monotonic
        self._sleep = sleep
        self._end = monotonic() + timeout

    def remaining(self) -> float:
        remaining = self._end - self._monotonic()
        if remaining <= 0:
            raise CollectorError(errors.TIMEOUT)
        return remaining

    def wait(self, seconds: float) -> None:
        before = self._monotonic()
        self._sleep(seconds)
        self._end += self._monotonic() - before


def _retry_after(value: str, now: datetime) -> float | None:
    """Seconds asked by a `Retry-After` header (seconds or HTTP date), or `None` if it asks for none or is invalid."""
    value = value.strip()
    if value.isascii() and value.isdigit():
        seconds = float(int(value[:12]))
    else:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - now).total_seconds()
    return seconds if seconds > 0 else None


def _media_type(headers: Mapping[str, str]) -> str:
    return headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _accepted(media_type: str, accept: Sequence[str]) -> bool:
    for wanted in accept:
        if wanted == media_type or (wanted.endswith("/*") and media_type.startswith(wanted[:-1])):
            return True
        if wanted.startswith("*+") and "/" in media_type and media_type.endswith(wanted[1:]):  # `*+json`
            return True
    return False


class NetworkHttpClient:
    """The HTTP client of collections. Thread-safe: requests are serialised (the service has one worker thread)."""

    def __init__(
        self,
        *,
        public_url: str = "folder:",
        cache: HttpCache | None = None,
        limits: Limits = Limits(),
        resolver: Resolver = system_resolver,
        transport: Transport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        contact = f" (+{public_url})" if public_url.startswith("https://") else ""
        self.user_agent = f"Veilleur/{__version__}{contact}"
        self.cache = cache if cache is not None else MemoryCache()
        self.limits = limits
        self._resolve = resolver
        if transport is None:
            from .transport import SocketTransport

            transport = SocketTransport()
        self._transport = transport
        self._monotonic = monotonic
        self._sleep = sleep
        self._now = now
        self._lock = threading.RLock()
        self._last_request: dict[str, float] = {}
        self._requests: dict[str, int] = {}
        self._robots: dict[tuple[str, str, int], _RobotsEntry] = {}
        self._blocked: dict[str, tuple[float, int]] = {}
        """Per host, until when (monotonic) it is left alone after a `Retry-After`, and the status that asked. Kept in
        memory only, so never beyond the process: a round (ADR-0026)."""
        self._scope = threading.local()
        """The collection the current thread's requests belong to, and its warnings so far (ADR-0027)."""

    # --- Ports ------------------------------------------------------------------------------------------------

    @contextmanager
    def collection(self, collection_id: str) -> Iterator[CollectionScope]:
        """Scope of one collection (`ServerHttp`): on exit, even after an exception, the warnings the client gave
        while it was open are handed to the core, in the scope it yielded."""
        handed = CollectionScope(collection_id)
        outer = getattr(self._scope, "current", None)
        self._scope.current = CollectionScope(collection_id)
        try:
            yield handed
        finally:
            handed.warnings.extend(self._scope.current.warnings)
            self._scope.current = outer

    def _warn(self, code: str) -> None:
        """Note a warning for the open collection, once; outside a collection, it has nowhere to go."""
        scope: CollectionScope | None = getattr(self._scope, "current", None)
        if scope is not None and code not in scope.warnings:
            scope.warnings.append(code)

    def get(self, url: str, *, accept: Sequence[str] = ()) -> HttpResponse:
        with self._lock:
            start = _Deadline(self.limits.timeout, self._monotonic, self._sleep)
            first = _parse(url)
            cached = self.cache.get(first.text)
            current = first
            for _ in range(self.limits.max_redirects + 1):
                self._check_robots(current, start)
                headers = {"Accept": ", ".join(accept) if accept else "*/*"}
                if cached is not None and current is first:
                    if cached.etag:
                        headers["If-None-Match"] = cached.etag
                    if cached.last_modified:
                        headers["If-Modified-Since"] = cached.last_modified
                raw = self._send(current, headers, start)
                if raw.status in REDIRECTS:
                    location = raw.headers.get("location")
                    if not location:
                        raise CollectorError(errors.BAD_RESPONSE)
                    current = _parse(urljoin(current.text, location.strip()))
                    continue
                if raw.status == 304 and cached is not None and current is first:
                    # The copy may have been fetched for another collector, expecting other types (ES-08).
                    if accept and not _accepted(_media_type(cached.headers), accept):
                        raise CollectorError(errors.UNEXPECTED_CONTENT_TYPE)
                    return HttpResponse(200, cached.url, dict(cached.headers), cached.body)
                if raw.status >= 400:
                    raise CollectorError(f"http_{raw.status}" if 400 <= raw.status <= 599 else errors.BAD_RESPONSE)
                if not 200 <= raw.status < 300:
                    raise CollectorError(errors.BAD_RESPONSE)
                if accept and not _accepted(_media_type(raw.headers), accept):
                    raise CollectorError(errors.UNEXPECTED_CONTENT_TYPE)
                kept = {k: v for k, v in raw.headers.items() if k in ("content-type", "etag", "last-modified")}
                if current is first and ("etag" in kept or "last-modified" in kept):
                    self.cache.put(
                        first.text,
                        CachedResponse(
                            current.text, kept, raw.body, kept.get("etag"), kept.get("last-modified"), self._now()
                        ),
                    )
                return HttpResponse(raw.status, current.text, kept, raw.body)
            raise CollectorError(errors.TOO_MANY_REDIRECTS)

    # --- Steps ------------------------------------------------------------------------------------------------

    def _interval(self, url: _Url) -> float:
        """Delay kept before a request to `url`: the host interval, or the origin's `Crawl-delay` when longer (DV-04).

        `robots.txt` itself is paced with a `Crawl-delay` already known, but never refused for it."""
        known = self._robots.get(url.origin)
        delay = known.rules.crawl_delay if known is not None and known.rules is not None else None
        if delay is None:
            return self.limits.host_interval
        if delay > CRAWL_DELAY_MAX:
            if url.target.split("?", 1)[0] != "/robots.txt":
                raise CollectorError(errors.CRAWL_DELAY_TOO_LONG)
            delay = CRAWL_DELAY_MAX
        return max(self.limits.host_interval, delay)

    def _pace(self, url: _Url, start: _Deadline) -> None:
        """Refuse a host left alone after `Retry-After`, count the request against the host's quota and keep the delay
        since its previous request."""
        host = url.host
        blocked = self._blocked.get(host)
        if blocked is not None:
            if self._monotonic() < blocked[0]:
                raise CollectorError(f"http_{blocked[1]}")
            del self._blocked[host]
        interval = self._interval(url)
        count = self._requests.get(host, 0)
        if count >= self.limits.host_quota:
            raise CollectorError(errors.HOST_QUOTA_EXCEEDED)
        self._requests[host] = count + 1
        last = self._last_request.get(host)
        if last is not None:
            wait = interval - (self._monotonic() - last)
            if wait > 0:
                start.wait(wait)
        self._last_request[host] = self._monotonic()

    def _note_retry_after(self, host: str, raw: RawResponse) -> None:
        if raw.status not in RETRY_AFTER_STATUSES:
            return
        seconds = _retry_after(raw.headers.get("retry-after", ""), self._now())
        if seconds is not None:
            self._blocked[host] = (self._monotonic() + seconds, raw.status)

    def _addresses(self, url: _Url) -> list[str]:
        try:
            resolved = list(self._resolve(url.host, url.port))
        except (OSError, UnicodeError) as exc:
            raise CollectorError(errors.DNS_FAILED) from exc
        if not resolved:
            raise CollectorError(errors.DNS_FAILED)
        allowed = [guard.parse_allowed(text) for text in resolved]
        if any(address is None for address in allowed):
            # One refused address is enough: a name pointing to both a public and a private address is a trap.
            raise CollectorError(errors.ADDRESS_REFUSED)
        return [str(address) for address in allowed]

    def _send(self, url: _Url, headers: Mapping[str, str], start: _Deadline) -> RawResponse:
        self._pace(url, start)
        addresses = self._addresses(url)
        sent = {
            **headers,
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, identity",
            "Connection": "close",
        }
        last_error: CollectorError | None = None
        for address in addresses:
            try:
                raw = self._transport.request(
                    scheme=url.scheme,
                    address=address,
                    host=url.host,
                    port=url.port,
                    target=url.target,
                    headers=sent,
                    timeout=start.remaining(),
                    max_bytes=self.limits.max_bytes,
                )
            except TimeoutError as exc:
                raise CollectorError(errors.TIMEOUT) from exc
            except OSError as exc:
                log.info("request failed: %s", type(exc).__name__)
                last_error = CollectorError(errors.NETWORK_ERROR)
                continue
            self._note_retry_after(url.host, raw)
            start.remaining()
            return self._decoded(raw)
        assert last_error is not None
        raise last_error

    def _decoded(self, raw: RawResponse) -> RawResponse:
        body = raw.body
        if len(body) > self.limits.max_bytes:
            raise CollectorError(errors.RESPONSE_TOO_LARGE)
        encoding = raw.headers.get("content-encoding", "identity").strip().lower()
        if encoding in ("gzip", "x-gzip"):
            inflater = zlib.decompressobj(wbits=31)
            try:
                body = inflater.decompress(body, self.limits.max_bytes + 1)
            except zlib.error as exc:
                raise CollectorError(errors.BAD_RESPONSE) from exc
            if len(body) > self.limits.max_bytes or inflater.unconsumed_tail:
                raise CollectorError(errors.RESPONSE_TOO_LARGE)
        elif encoding not in ("", "identity"):
            raise CollectorError(errors.BAD_RESPONSE)
        headers = {k: v for k, v in raw.headers.items() if k != "content-encoding"}
        return RawResponse(raw.status, headers, body)

    # --- robots.txt -------------------------------------------------------------------------------------------

    def _check_robots(self, url: _Url, start: _Deadline) -> None:
        if url.target.split("?", 1)[0] == "/robots.txt":
            return
        rules = self._robots_for(url, start)
        if rules is not None and not rules.check(url.target).allowed:
            raise CollectorError(errors.ROBOTS_DISALLOWED)

    def _robots_for(self, url: _Url, start: _Deadline) -> robots.Robots | None:
        """Rules of the origin, read once a day: a missing `robots.txt` (4xx) allows everything; one that cannot be
        read (5xx, network failure) refuses the request, as the robots exclusion protocol asks (RFC 9309), and is
        asked again only after `ROBOTS_RETRY`."""
        known = self._robots.get(url.origin)
        if known is not None:
            age = self._monotonic() - known.read_at
            if known.failure is not None and age < ROBOTS_RETRY:
                raise CollectorError(known.failure)
            if known.failure is None and age < ROBOTS_TTL:
                return known.rules
        try:
            rules = self._read_robots(url, start)
        except CollectorError as exc:
            # A request that never left (quota, host left alone after `Retry-After`) says nothing of the file.
            if exc.code not in _NOT_SENT and not exc.code.startswith("http_"):
                self._robots[url.origin] = _RobotsEntry(self._monotonic(), None, exc.code)
            raise
        self._robots[url.origin] = _RobotsEntry(self._monotonic(), rules)
        return rules

    def _read_robots(self, url: _Url, start: _Deadline) -> robots.Robots | None:
        default_port = 443 if url.scheme == "https" else 80
        netloc = url.host if url.port == default_port else f"{url.host}:{url.port}"
        if ":" in url.host:
            netloc = f"[{url.host}]" if url.port == default_port else f"[{url.host}]:{url.port}"
        current = _parse(f"{url.scheme}://{netloc}/robots.txt")
        for _ in range(self.limits.max_redirects + 1):
            try:
                raw = self._send(current, {"Accept": "text/plain, */*"}, start)
            except CollectorError as exc:  # a network failure keeps its own code
                if exc.code in (errors.RESPONSE_TOO_LARGE, errors.BAD_RESPONSE):
                    raise CollectorError(errors.ROBOTS_UNAVAILABLE) from exc
                raise
            if raw.status in REDIRECTS and raw.headers.get("location"):
                current = _parse(urljoin(current.text, raw.headers["location"].strip()))
                continue
            if 400 <= raw.status < 500:
                return None
            if raw.status != 200:
                raise CollectorError(errors.ROBOTS_UNAVAILABLE)
            return robots.parse(raw.body, ROBOTS_AGENT)
        raise CollectorError(errors.ROBOTS_UNAVAILABLE)
