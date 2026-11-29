# SPDX-License-Identifier: EUPL-1.2
"""Verifier's tests for J9-L1: the RFC 9309 `robots.txt` parser, `Crawl-delay`, `Retry-After` and an unreadable
`robots.txt` remembered for an hour. Written from `docs/PLAN.md` (J9-L1), ADR-0022, ADR-0026 and SPEC DV-04, §7.6.
The clock is simulated; no socket is opened."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from protego import Protego

from tests.server.http_fakes import PUBLIC, FakeWeb
from veilleur.adapters.http.client import Limits, NetworkHttpClient, RawResponse
from veilleur.adapters.http.robots import parse
from veilleur.core.domain import errors
from veilleur.core.domain.errors import CollectorError

SITE = "site.example.org"
OTHER = "other.example.net"
START = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _client(web: FakeWeb, **limits: Any) -> NetworkHttpClient:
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


def _web(robots: str | RawResponse | None = None) -> FakeWeb:
    web = FakeWeb()
    for target in ("/a", "/b", "/c"):
        web.page(SITE, target, target[1:], "text/plain")
    if isinstance(robots, str):
        web.page(SITE, "/robots.txt", robots, "text/plain")
    elif robots is not None:
        web.pages[(SITE, "/robots.txt")] = robots
    return web


# --- Parser (step 1, ADR-0022 point 1) -------------------------------------------------------------------------------


def test_the_deciding_rule_and_crawl_delay_are_returned() -> None:
    rules = parse(b"User-agent: Veilleur\nDisallow: /x\nAllow: /x/y\nCrawl-delay: 4.5\n", "Veilleur")
    verdict = rules.check("/x/z")
    assert not verdict.allowed and verdict.rule is not None and verdict.rule.text == "Disallow: /x"
    assert rules.check("/x/y").rule is not None and rules.check("/x/y").rule.allow  # type: ignore[union-attr]
    assert rules.crawl_delay == 4.5


def test_the_star_group_is_not_merged_with_the_veilleur_group() -> None:
    body = b"User-agent: *\nDisallow: /star\nCrawl-delay: 30\n\nUser-agent: veilleur\nDisallow: /own\n"
    rules = parse(body, "Veilleur")
    assert rules.check("/star").allowed
    assert not rules.check("/own").allowed
    assert rules.crawl_delay is None


def test_directive_names_are_case_insensitive_and_crlf_is_accepted() -> None:
    body = b"\xef\xbb\xbfUSER-AGENT: *\r\nDISALLOW: /x\r\nallow: /x/ok\r\n"
    rules = parse(body, "Veilleur")
    assert not rules.check("/x/no").allowed
    assert rules.check("/x/ok").allowed


def test_an_invalid_utf8_file_does_not_raise() -> None:
    rules = parse(b"User-agent: *\nDisallow: /\xff\xfe\nDisallow: /p\n", "Veilleur")
    assert not rules.check("/p").allowed


def test_a_pathological_pattern_is_cheap() -> None:
    pattern = "/" + "*a" * 2000 + "$"
    rules = parse(f"User-agent: *\nDisallow: {pattern}\n".encode(), "Veilleur")
    assert rules.check("/" + "a" * 3000 + "b").allowed


def test_a_file_of_exactly_500_kib_is_read_whole() -> None:
    head, tail = b"User-agent: *\n", b"Disallow: /last\n"
    body = head + b"#" * (500 * 1024 - len(head) - len(tail) - 1) + b"\n" + tail
    assert len(body) == 500 * 1024
    assert not parse(body, "Veilleur").check("/last").allowed
    assert parse(body + b"Disallow: /more\n", "Veilleur").check("/more").allowed


@pytest.mark.xfail(
    strict=True,
    reason="J9-L1 verif: the parser does not count a final `$` in the length of a rule, Protego (the oracle of D8) "
    "and Google's reference parser do; the difference is missing from the module's list of known differences",
)
@pytest.mark.parametrize(
    ("body", "target"),
    [
        ("User-agent: *\nDisallow: /a$\nAllow: /a\n", "/a"),
        ("User-agent: *\nAllow: /a/*/c\nDisallow: /a*b*c$\n", "/a/b/c"),
        ("User-agent: *\nAllow: /b$\nDisallow: /*b\n", "/b"),
    ],
)
def test_a_final_dollar_counts_in_the_length_of_a_rule_as_with_protego(body: str, target: str) -> None:
    oracle = Protego.parse(body).can_fetch(f"https://example.org{target}", "Veilleur")
    assert parse(body.encode(), "Veilleur").check(target).allowed is oracle


# --- Crawl-delay through the client (step 3, DV-04) ----------------------------------------------------------------


def test_the_veilleur_crawl_delay_wins_over_the_star_one() -> None:
    web = _web("User-agent: *\nCrawl-delay: 30\n\nUser-agent: Veilleur\nCrawl-delay: 5\n")
    http = _client(web)
    http.get(f"https://{SITE}/a")
    http.get(f"https://{SITE}/b")
    assert web.slept == [5.0, 5.0]


def test_a_too_long_crawl_delay_neither_waits_nor_spends_the_quota() -> None:
    web = _web("User-agent: *\nCrawl-delay: 60.5\n")
    http = _client(web, host_quota=2)  # robots.txt and one page
    for _ in range(5):
        assert _code(http, f"https://{SITE}/a") == errors.CRAWL_DELAY_TOO_LONG
    assert web.slept == []
    assert web.requests_to("/a") == []
    assert errors.CRAWL_DELAY_TOO_LONG in errors.CODES


def test_a_redirect_hop_waits_the_crawl_delay_without_a_timeout() -> None:
    web = _web("User-agent: *\nCrawl-delay: 25\n")
    web.pages[(SITE, "/a")] = RawResponse(302, {"location": "/b"}, b"")
    assert _client(web).get(f"https://{SITE}/a").body == b"b"
    assert web.slept == [25.0, 25.0]


def test_crawl_delay_of_zero_keeps_the_host_interval() -> None:
    web = _web("User-agent: *\nCrawl-delay: 0\n")
    _client(web).get(f"https://{SITE}/a")
    assert web.slept == [1.0]


# --- Retry-After (step 4, acceptance criterion 4) ------------------------------------------------------------------


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    "value",
    ["120", "Sun, 29 Nov 2026 12:02:00 GMT", "Sunday, 29-Nov-26 12:02:00 GMT", "Sun Nov 29 12:02:00 2026"],
    ids=["seconds", "imf-fixdate", "rfc850", "asctime"],
)
def test_retry_after_blocks_the_host_for_its_duration(status: int, value: str) -> None:
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(status, {"retry-after": value}, b"")
    http = _client(web)
    assert _code(http, f"https://{SITE}/a") == f"http_{status}"
    sent = len(web.sent)
    web.clock = 119.0
    assert _code(http, f"https://{SITE}/b") == f"http_{status}"
    assert len(web.sent) == sent
    web.clock = 121.0
    assert http.get(f"https://{SITE}/b").body == b"b"


def test_retry_after_on_a_redirect_target_blocks_that_host_only() -> None:
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(302, {"location": f"https://{OTHER}/x"}, b"")
    web.dns[OTHER] = [PUBLIC]
    web.pages[(OTHER, "/x")] = RawResponse(429, {"retry-after": "120"}, b"")
    web.page(OTHER, "/y", "y", "text/plain")
    http = _client(web)
    assert _code(http, f"https://{SITE}/a") == "http_429"
    assert http.get(f"https://{SITE}/b").body == b"b"
    assert _code(http, f"https://{OTHER}/y") == "http_429"
    assert web.requests_to("/y") == []


def test_a_huge_retry_after_does_not_raise_another_error() -> None:
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(503, {"retry-after": "9" * 40}, b"")
    http = _client(web)
    assert _code(http, f"https://{SITE}/a") == "http_503"
    assert _code(http, f"https://{SITE}/b") == "http_503"


def test_the_block_ends_with_the_client() -> None:
    """« plafonné à la fin du processus »: a new client (a new round) is not blocked."""
    web = _web()
    web.pages[(SITE, "/a")] = RawResponse(429, {"retry-after": "86400"}, b"")
    assert _code(_client(web), f"https://{SITE}/a") == "http_429"
    assert _client(web).get(f"https://{SITE}/b").body == b"b"


def test_a_robots_txt_answering_503_with_retry_after_is_neither_reread_nor_followed_by_a_request() -> None:
    web = _web(RawResponse(503, {"retry-after": "60"}, b""))
    http = _client(web)
    assert _code(http, f"https://{SITE}/a") == errors.ROBOTS_UNAVAILABLE
    web.clock = 120.0
    assert _code(http, f"https://{SITE}/b") == errors.ROBOTS_UNAVAILABLE
    assert len(web.sent) == 1


# --- Unreadable robots.txt (step 5, acceptance criterion 5) --------------------------------------------------------


def test_an_unreadable_robots_txt_is_remembered_per_origin() -> None:
    web = _web(RawResponse(500, {}, b""))
    http = _client(web)
    assert _code(http, f"https://{SITE}/a") == errors.ROBOTS_UNAVAILABLE
    assert _code(http, f"https://{SITE}/b") == errors.ROBOTS_UNAVAILABLE
    assert _code(http, f"http://{SITE}/a") == errors.ROBOTS_UNAVAILABLE  # another origin asks its own
    assert len(web.requests_to("/robots.txt")) == 2


def test_an_unreadable_robots_txt_does_not_spend_the_quota_again() -> None:
    """`docs/REPRISE.md` E3: the quota is no longer spent at each request."""
    web = _web(RawResponse(503, {}, b""))
    http = _client(web, host_quota=3)  # robots.txt now, robots.txt again in an hour, one page
    for _ in range(10):
        assert _code(http, f"https://{SITE}/a") == errors.ROBOTS_UNAVAILABLE
    web.pages[(SITE, "/robots.txt")] = RawResponse(200, {"content-type": "text/plain"}, b"")
    web.clock = 3600.0
    assert http.get(f"https://{SITE}/a").body == b"a"


def test_a_robots_txt_that_times_out_is_remembered() -> None:
    class Slow(FakeWeb):
        def request(self, **kwargs: Any) -> RawResponse:
            if kwargs["target"] == "/robots.txt":
                self.sent.append(None)  # type: ignore[arg-type]
                raise TimeoutError
            return super().request(**kwargs)

    web = Slow(dns={SITE: [PUBLIC]})
    web.page(SITE, "/a", "a", "text/plain")
    http = _client(web)
    assert _code(http, f"https://{SITE}/a") == errors.TIMEOUT
    assert _code(http, f"https://{SITE}/a") == errors.TIMEOUT
    assert len(web.sent) == 1


def test_a_percent_encoded_address_is_matched_like_its_decoded_form() -> None:
    web = _web("User-agent: *\nDisallow: /~private\n")
    web.page(SITE, "/~private/x", "p", "text/plain")
    http = _client(web)
    assert _code(http, f"https://{SITE}/%7Eprivate/x") == errors.ROBOTS_DISALLOWED
    assert _code(http, f"https://{SITE}/~private/x") == errors.ROBOTS_DISALLOWED


def test_the_client_docstring_no_longer_says_once_per_process() -> None:
    """`docs/REPRISE.md` E2."""
    from veilleur.adapters.http import client

    assert "once per process" not in (client.__doc__ or "")
