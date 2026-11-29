# SPDX-License-Identifier: EUPL-1.2
"""The `robots.txt` parser after RFC 9309 (ADR-0022, point 1), checked against the RFC and against Protego (D8)."""

from __future__ import annotations

import itertools

import pytest
from protego import Protego

from veilleur.adapters.http.robots import MAX_BYTES, RULE_TEXT_MAX, Rule, normalise, parse


def _allowed(body: str, agent: str, target: str) -> bool:
    return parse(body.encode(), agent).check(target).allowed


def test_a_longer_allow_wins_over_a_shorter_disallow() -> None:
    """J9-L1, criterion 1: `urllib.robotparser` refused `/a/b` here (first rule wins)."""
    body = "User-agent: *\nDisallow: /a\nAllow: /a/b\n"
    rules = parse(body.encode(), "Veilleur")
    assert rules.check("/a/b").allowed
    refused = rules.check("/a/c")
    assert not refused.allowed
    assert refused.rule == Rule(False, "/a")
    assert refused.rule.text == "Disallow: /a"


RFC_5_1 = """\
User-Agent: *
Disallow: *.gif$
Disallow: /example/
Allow: /publications/

User-Agent: foobot
Disallow:/
Allow:/example/page.html
Allow:/example/allowed.gif

User-Agent: barbot
User-Agent: bazbot
Disallow: /example/page.html

User-Agent: quxbot

EOF
"""


@pytest.mark.parametrize(
    ("agent", "target", "allowed"),
    [
        # `*`: /publications/ allowed, /example/ and every .gif refused, `*` matching `/` too
        ("otherbot", "/publications/report.html", True),
        ("otherbot", "/example/page.html", False),
        ("otherbot", "/images/logo.gif", False),
        ("otherbot", "/logo.gif", False),
        ("otherbot", "/logo.gif?size=2", True),  # `$` anchors the end: a query follows
        ("otherbot", "/about.html", True),
        # foobot: only two prefixes, rules written without the optional space
        ("foobot", "/example/page.html", True),
        ("foobot", "/example/allowed.gif", True),
        ("foobot", "/example/other.html", False),
        ("foobot", "/", False),
        ("FooBot", "/example/page.html", True),  # agents compared without case
        # barbot and bazbot share a group, and not the `*` one
        ("barbot", "/example/page.html", False),
        ("bazbot", "/example/page.html", False),
        ("barbot", "/example/other.html", True),
        ("bazbot", "/logo.gif", True),
        # quxbot: an empty group at the end, everything allowed
        ("quxbot", "/example/page.html", True),
        ("quxbot", "/logo.gif", True),
    ],
)
def test_rfc_9309_simple_example(agent: str, target: str, allowed: bool) -> None:
    """RFC 9309 §5.1."""
    assert _allowed(RFC_5_1, agent, target) is allowed


def test_rfc_9309_longest_match_example() -> None:
    """RFC 9309 §5.2. The RFC names the address `/example/page/disallow.gif`, which the rule `disallowed.gif` does not
    match: a slip of the text; the address the rule names is the one meant."""
    body = "User-Agent: foobot\nAllow: /example/page/\nDisallow: /example/page/disallowed.gif\n"
    assert _allowed(body, "foobot", "/example/page/")
    assert _allowed(body, "foobot", "/example/page/other.gif")
    assert not _allowed(body, "foobot", "/example/page/disallowed.gif")


def test_allow_wins_a_tie() -> None:
    body = "User-agent: *\nDisallow: /page\nAllow: /page\n"
    verdict = parse(body.encode(), "Veilleur").check("/page")
    assert verdict.allowed and verdict.rule == Rule(True, "/page")


def test_the_veilleur_group_replaces_the_star_group_and_groups_merge() -> None:
    body = (
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: Veilleur\nDisallow: /a\n\n"
        "User-agent: other\nDisallow: /b\n\n"
        "User-agent: veilleur/2.0\nDisallow: /c\n"
    )
    rules = parse(body.encode(), "Veilleur")
    assert rules.check("/").allowed
    assert not rules.check("/a").allowed
    assert rules.check("/b").allowed
    assert not rules.check("/c").allowed  # product token read before `/version`, groups merged


def test_rules_before_any_group_and_unknown_lines_are_ignored() -> None:
    body = "Disallow: /early\nnonsense line\nSitemap: https://example.org/s.xml\nUser-agent: *\nDisallow: /late # x\n"
    rules = parse(body.encode(), "Veilleur")
    assert rules.check("/early").allowed
    assert not rules.check("/late").allowed


def test_a_sitemap_line_does_not_end_the_agent_lines() -> None:
    body = "User-agent: a\nSitemap: https://example.org/s.xml\nUser-agent: Veilleur\nDisallow: /x\n"
    assert not _allowed(body, "a", "/x")
    assert not _allowed(body, "Veilleur", "/x")


def test_an_empty_disallow_allows_everything() -> None:
    assert _allowed("User-agent: *\nDisallow:\n", "Veilleur", "/anything")


def test_robots_txt_is_always_allowed() -> None:
    assert _allowed("User-agent: *\nDisallow: /\n", "Veilleur", "/robots.txt")
    assert not _allowed("User-agent: *\nDisallow: /\n", "Veilleur", "/robots.txt.bak")


@pytest.mark.parametrize(
    ("pattern", "target", "matches"),
    [
        ("/*.php$", "/index.php", True),
        ("/*.php$", "/index.php?x=1", False),
        ("/*.php", "/index.php?x=1", True),
        ("/a*b*c", "/a-b-c-d", True),
        ("/a*b*c$", "/abcbc", True),
        ("/a*b*c$", "/abcd", False),
        ("/fish*", "/fish", True),
        ("*", "/anything", True),
        ("/a$b", "/a$b", True),  # a `$` inside the pattern is an ordinary character
        ("/caf%C3%A9", "/café", True),
        ("/café", "/caf%c3%a9", True),
        ("/%7Euser", "/~user", True),  # an escaped unreserved character is decoded
        ("/a%2Fb", "/a/b", False),  # an escaped reserved character is not
        ("/Page", "/page", False),  # paths compared with their case
    ],
)
def test_patterns(pattern: str, target: str, matches: bool) -> None:
    assert _allowed(f"User-agent: *\nDisallow: {pattern}\n", "Veilleur", target) is not matches


def test_normalise() -> None:
    assert normalise("/%7e%2f%c3%A9 é") == "/~%2F%C3%A9%20%C3%A9"
    assert normalise("/100%") == "/100%25"  # a lone `%` is no escape: encoded, on both sides alike


def test_only_500_kib_are_read_and_the_digest_covers_them() -> None:
    padding = "# " + "x" * (MAX_BYTES + 10) + "\n"
    body = ("User-agent: *\n" + padding + "Disallow: /late\n").encode()
    rules = parse(body, "Veilleur")
    assert rules.check("/late").allowed
    assert rules.digest == parse(body[:MAX_BYTES], "Veilleur").digest
    assert rules.digest != parse(body[: MAX_BYTES - 1], "Veilleur").digest


def test_a_long_rule_text_is_cut() -> None:
    rule = Rule(False, "/" + "a" * 500)
    assert len(rule.text) == RULE_TEXT_MAX


@pytest.mark.parametrize(
    ("lines", "delay"),
    [
        ("User-agent: *\nCrawl-delay: 15\n", 15.0),
        ("User-agent: *\nCrawl-delay: 2.5\n", 2.5),
        ("User-agent: *\nCrawl-delay: soon\n", None),
        ("User-agent: *\nCrawl-delay: -3\n", None),
        ("User-agent: *\nCrawl-delay: inf\n", None),
        ("User-agent: other\nCrawl-delay: 15\n", None),  # another agent's directive (DV-04, criterion 3)
        ("User-agent: *\nCrawl-delay: 5\n\nUser-agent: Veilleur\nDisallow: /x\n", None),
        ("User-agent: Veilleur\nCrawl-delay: 5\nCrawl-delay: 7\n", 7.0),
        ("Crawl-delay: 5\nUser-agent: *\n", None),
    ],
)
def test_crawl_delay(lines: str, delay: float | None) -> None:
    assert parse(lines.encode(), "Veilleur").crawl_delay == delay


# --- Differential test against Protego (D8) ----------------------------------------------------------------------

CORPUS = [
    "",
    "User-agent: *\nDisallow: /\n",
    "User-agent: *\nDisallow: /a\nAllow: /a/b\n",
    "User-agent: *\nAllow: /\nDisallow: /private/\nDisallow: /*.pdf$\n",
    "User-agent: Veilleur\nDisallow: /search\nAllow: /search/about\nCrawl-delay: 3\n\nUser-agent: *\nDisallow: /\n",
    "user-agent: VEILLEUR\ndisallow: /tmp\n",
    "User-agent: googlebot\nDisallow: /\n\nUser-agent: *\nDisallow: /cgi-bin/\nCrawl-delay: 10\n",
    "User-agent: *\nDisallow: /*?\nAllow: /*?page=\n",
    "User-agent: *\nDisallow: /a*b$\nDisallow: /c*\nAllow: /c/d*e\n",
    "# comment only\nUser-agent: * # all\nDisallow: /x # not this\n",
    "User-agent: a\nUser-agent: Veilleur\nDisallow: /shared\n\nUser-agent: Veilleur\nDisallow: /more\n",
    "User-agent: *\nDisallow: /caf%C3%A9\nDisallow: /~tilde\nDisallow: /%7Eother\n",
    "User-agent: *\nDisallow: /page\nAllow: /page\nDisallow: /dir/\nAllow: /dir/$\n",
    "Sitemap: https://example.org/s.xml\nUser-agent: *\nDisallow: /fish\nCrawl-delay: 0.5\n",
]
TARGETS = [
    "/",
    "/a",
    "/a/b",
    "/a/c",
    "/private/x",
    "/doc.pdf",
    "/doc.pdf?v=1",
    "/search",
    "/search/about",
    "/tmp/file",
    "/cgi-bin/run",
    "/list?page=2",
    "/list?sort=up",
    "/axxb",
    "/axxbz",
    "/c/d/e",
    "/c/x",
    "/x",
    "/shared/1",
    "/more",
    "/café",
    "/caf%C3%A9/menu",
    "/~tilde",
    "/~other",
    "/page",
    "/dir/",
    "/dir/sub",
    "/fish.html",
    "/Fish",
]


@pytest.mark.parametrize(("body", "target"), list(itertools.product(CORPUS, TARGETS)))
def test_same_verdict_as_protego(body: str, target: str) -> None:
    oracle = Protego.parse(body)
    assert _allowed(body, "Veilleur", target) is oracle.can_fetch(f"https://example.org{target}", "Veilleur")


@pytest.mark.parametrize("body", CORPUS)
def test_same_crawl_delay_as_protego(body: str) -> None:
    assert parse(body.encode(), "Veilleur").crawl_delay == Protego.parse(body).crawl_delay("Veilleur")
