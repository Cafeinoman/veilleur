# SPDX-License-Identifier: EUPL-1.2
"""Politeness of the HTTP client (J9-L1): `Crawl-delay` (DV-04, ADR-0026), `Retry-After`, an unreadable `robots.txt`
remembered for an hour (ADR-0022, point 6). The clock is simulated: nothing waits for real."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import pytest

from veilleur.adapters.http.client import Limits, NetworkHttpClient, RawResponse
from veilleur.core.domain.errors import CollectorError

from .http_fakes import PUBLIC, FakeWeb, client

SITE = "site.example.org"
START = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _web(robots: str | RawResponse | None = None) -> FakeWeb:
    web = FakeWeb()
    web.page(SITE, "/a", "a", "text/plain")
    web.page(SITE, "/b", "b", "text/plain")
    if isinstance(robots, str):
        web.page(SITE, "/robots.txt", robots, "text/plain")
    elif robots is not None:
        web.pages[(SITE, "/robots.txt")] = robots
    return web


def _clocked(web: FakeWeb, **limits: Any) -> NetworkHttpClient:
    return NetworkHttpClient(
        public_url="https://veille.example.org",
        limits=Limits(**limits),
        resolver=web.resolve,
        transport=web,
        monotonic=web.monotonic,
        sleep=web.sleep,
        now=lambda: START + timedelta(seconds=web.clock),
    )


def _code(http: NetworkHttpClient, url: str) -> str:
    with pytest.raises(CollectorError) as caught:
        http.get(url)
    return caught.value.code


# --- Crawl-delay (DV-04) --------------------------------------------------------------------------------------------


def test_crawl_delay_spaces_requests() -> None:
    """DV-04, criterion 1: robots.txt, then two pages, each 15 s after the previous request."""
    web = _web("User-agent: *\nCrawl-delay: 15\n")
    http = client(web)
    http.get(f"https://{SITE}/a")
    http.get(f"https://{SITE}/b")
    assert web.slept == [15.0, 15.0]


def test_ten_requests_at_crawl_delay_15_take_135_simulated_seconds() -> None:
    """`docs/TEST-STRATEGY.md`, S9: robots.txt and nine pages, nine waits, no `timeout`."""
    web = _web("User-agent: *\nCrawl-delay: 15\n")
    http = client(web)
    for _ in range(9):
        http.get(f"https://{SITE}/a")
    assert len(web.sent) == 10
    assert web.clock == sum(web.slept) == 135.0


@pytest.mark.parametrize(
    "robots",
    [None, "User-agent: *\nDisallow: /private\n", "User-agent: otherbot\nCrawl-delay: 15\n"],
    ids=["no robots.txt", "no directive", "another agent"],
)
def test_without_a_directive_for_veilleur_the_delay_stays_one_second(robots: str | None) -> None:
    """DV-04, criteria 2 and 3."""
    web = _web(robots)
    http = client(web)
    http.get(f"https://{SITE}/a")
    http.get(f"https://{SITE}/b")
    assert web.slept == [1.0, 1.0]


def test_a_crawl_delay_shorter_than_the_interval_keeps_the_interval() -> None:
    web = _web("User-agent: *\nCrawl-delay: 0.5\n")
    client(web, host_interval=2.0).get(f"https://{SITE}/a")
    assert web.slept == [2.0]


def test_a_crawl_delay_beyond_60_seconds_fails_without_waiting() -> None:
    """DV-04, criterion 4."""
    web = _web("User-agent: Veilleur\nCrawl-delay: 61\n")
    http = client(web)
    assert _code(http, f"https://{SITE}/a") == "crawl_delay_too_long"
    assert web.slept == []
    assert web.requests_to("/a") == []
    assert len(web.requests_to("/robots.txt")) == 1


def test_a_crawl_delay_of_60_seconds_is_obeyed() -> None:
    web = _web("User-agent: Veilleur\nCrawl-delay: 60\n")
    client(web).get(f"https://{SITE}/a")
    assert web.slept == [60.0]


def test_the_imposed_wait_is_not_counted_in_the_time_limit() -> None:
    """DV-04, criterion 5: a 45 s wait, then a 20 s answer, under a 30 s limit."""

    class Slow(FakeWeb):
        def request(self, **kwargs: Any) -> RawResponse:
            if kwargs["target"] == "/a":
                self.clock += 20
            return super().request(**kwargs)

    web = Slow()
    web.page(SITE, "/a", "a", "text/plain")
    web.page(SITE, "/robots.txt", "User-agent: *\nCrawl-delay: 45\n", "text/plain")
    assert client(web).get(f"https://{SITE}/a").body == b"a"
    assert web.slept == [45.0]


def test_the_time_limit_still_counts_the_request_itself() -> None:
    class Slow(FakeWeb):
        def request(self, **kwargs: Any) -> RawResponse:
            if kwargs["target"] == "/a":
                self.clock += 31
            return super().request(**kwargs)

    web = Slow()
    web.page(SITE, "/a", "a", "text/plain")
    web.page(SITE, "/robots.txt", "User-agent: *\nCrawl-delay: 10\n", "text/plain")
    assert _code(client(web), f"https://{SITE}/a") == "timeout"


def test_crawl_delay_is_kept_per_origin_but_spaced_per_host() -> None:
    web = _web("User-agent: *\nCrawl-delay: 5\n")
    http = client(web)
    http.get(f"https://{SITE}/a")
    http.get(f"http://{SITE}/b")  # another origin, same host: its own robots.txt (missing), the host's last request
    assert web.slept[0] == 5.0
    assert len(web.requests_to("/robots.txt")) == 2


# --- Retry-After ----------------------------------------------------------------------------------------------------


def test_retry_after_in_seconds_leaves_the_host_alone() -> None:
    """J9-L1, criterion 4."""
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(429, {"retry-after": "120"}, b"")
    http = _clocked(web)
    assert _code(http, f"https://{SITE}/a") == "http_429"
    sent = len(web.sent)
    web.clock += 100
    assert _code(http, f"https://{SITE}/b") == "http_429"
    assert len(web.sent) == sent  # nothing left
    web.clock += 20
    assert http.get(f"https://{SITE}/b").body == b"b"
    assert len(web.requests_to("/b")) == 1


def test_retry_after_as_an_http_date() -> None:
    web = _web()
    later = format_datetime(START + timedelta(seconds=300), usegmt=True)
    web.pages[(SITE, "/a")] = RawResponse(503, {"retry-after": later}, b"")
    http = _clocked(web)
    assert _code(http, f"https://{SITE}/a") == "http_503"
    web.clock += 250
    assert _code(http, f"https://{SITE}/b") == "http_503"
    assert web.requests_to("/b") == []
    web.clock += 60
    assert http.get(f"https://{SITE}/b").body == b"b"


@pytest.mark.parametrize("value", ["", "soon", "-5", "0", "Thu, 01 Jan 2004 00:00:00 GMT", "\uff11\uff12\uff10"])
def test_a_retry_after_that_asks_for_nothing_is_ignored(value: str) -> None:
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(429, {"retry-after": value}, b"")
    http = _clocked(web)
    assert _code(http, f"https://{SITE}/a") == "http_429"
    assert http.get(f"https://{SITE}/b").body == b"b"


def test_retry_after_is_only_read_on_429_and_503() -> None:
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(500, {"retry-after": "120"}, b"")
    http = _clocked(web)
    assert _code(http, f"https://{SITE}/a") == "http_500"
    assert http.get(f"https://{SITE}/b").body == b"b"


def test_retry_after_concerns_one_host_only() -> None:
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(429, {"retry-after": "120"}, b"")
    web.page("other.example.org", "/c", "c", "text/plain")
    http = _clocked(web)
    assert _code(http, f"https://{SITE}/a") == "http_429"
    assert http.get("https://other.example.org/c").body == b"c"


def test_a_host_left_alone_does_not_spend_its_quota() -> None:
    web = _web()
    web.pages[(SITE, "/a")] = [RawResponse(429, {"retry-after": "60"}, b""), RawResponse(200, {}, b"a")]
    http = _clocked(web, host_quota=3)  # robots.txt, the 429, then one more
    assert _code(http, f"https://{SITE}/a") == "http_429"
    for _ in range(5):
        assert _code(http, f"https://{SITE}/b") == "http_429"
    web.clock += 60
    assert http.get(f"https://{SITE}/b").body == b"b"


def test_robots_txt_left_alone_by_retry_after_is_not_remembered_as_unreadable() -> None:
    """The robots.txt request that never left says nothing of the file: once the host may be asked again, it is."""
    web = _web("User-agent: *\nDisallow:\n")
    web.pages[(SITE, "/a")] = RawResponse(429, {"retry-after": "60"}, b"")
    http = _clocked(web)
    # Another origin of the same host: its robots.txt is asked while the host is left alone.
    assert _code(http, f"https://{SITE}/a") == "http_429"
    assert _code(http, f"http://{SITE}/b") == "http_429"
    web.clock += 60
    assert http.get(f"http://{SITE}/b").body == b"b"


# --- robots.txt that cannot be read ---------------------------------------------------------------------------------


def test_an_unreadable_robots_txt_is_read_once_an_hour() -> None:
    """J9-L1, criterion 5 (ADR-0022, point 6; `docs/REPRISE.md`, E3)."""
    web = _web(RawResponse(503, {}, b""))
    http = _clocked(web)
    assert _code(http, f"https://{SITE}/a") == "robots_unavailable"
    web.clock += 3599
    assert _code(http, f"https://{SITE}/b") == "robots_unavailable"
    assert len(web.requests_to("/robots.txt")) == 1
    web.pages[(SITE, "/robots.txt")] = RawResponse(200, {"content-type": "text/plain"}, b"")
    web.clock += 1
    assert http.get(f"https://{SITE}/b").body == b"b"
    assert len(web.requests_to("/robots.txt")) == 2


def test_a_robots_txt_that_fails_on_the_network_is_remembered_too() -> None:
    class Failing(FakeWeb):
        robots_asked = 0

        def request(self, **kwargs: Any) -> RawResponse:
            if kwargs["target"] == "/robots.txt":
                self.robots_asked += 1
                raise ConnectionResetError("detail")
            return super().request(**kwargs)

    web = Failing(dns={SITE: [PUBLIC]})
    web.page(SITE, "/a", "a", "text/plain")
    http = _clocked(web)
    assert _code(http, f"https://{SITE}/a") == "network_error"
    assert _code(http, f"https://{SITE}/a") == "network_error"
    assert web.robots_asked == 1


def test_a_readable_robots_txt_is_still_read_once_a_day() -> None:
    web = _web("User-agent: *\nDisallow: /b\n")
    http = _clocked(web)
    http.get(f"https://{SITE}/a")  # robots.txt read at 0 s, the page 1 s later
    web.clock += 86398
    assert _code(http, f"https://{SITE}/b") == "robots_disallowed"
    assert len(web.requests_to("/robots.txt")) == 1
    web.clock += 2
    http.get(f"https://{SITE}/a")
    assert len(web.requests_to("/robots.txt")) == 2


def test_the_longest_rule_decides_in_the_client() -> None:
    """J9-L1, criterion 1, through the client."""
    web = _web("User-agent: *\nDisallow: /a\nAllow: /a/b\n")
    web.page(SITE, "/a/b", "ab", "text/plain")
    web.page(SITE, "/a/c", "ac", "text/plain")
    http = client(web)
    assert http.get(f"https://{SITE}/a/b").body == b"ab"
    assert _code(http, f"https://{SITE}/a/c") == "robots_disallowed"
    assert web.requests_to("/a/c") == []
