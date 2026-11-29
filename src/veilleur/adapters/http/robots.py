# SPDX-License-Identifier: EUPL-1.2
"""A `robots.txt` parser after RFC 9309 (ADR-0022, point 1; ADR-0026).

`urllib.robotparser` applies the first rule that matches, not the longest, and does not say which rule decided; the
alert of a request made against `robots.txt` (EF-07) needs that rule. This parser:

- reads the groups of the file: one or more `User-agent` lines, then their rules; a rule before any group is ignored;
- keeps the groups whose product token equals the agent's, compared without case, merged into one; without any, the
  `*` group; without either, no rule at all;
- applies the longest matching rule, counted in octets after normalisation, `Allow` winning a tie; `*` matches any
  sequence, a final `$` anchors the end; `/robots.txt` is always allowed;
- compares paths after normalising their percent-encoding the same way on both sides: an escaped unreserved character
  is decoded, any other escape is kept in upper case, a non-ASCII or unsafe character is encoded;
- reads at most 500 KiB of the file, and the `Crawl-delay` of the chosen group (the last valid one; decimals allowed,
  a negative or malformed value ignored).

Known differences with Protego, the oracle of the differential tests (D8): Protego tolerates misspelled directives
(`User agent`, `Dissalow`), matches an agent token inside a longer name (`veil` applies to `Veilleur`) and allows `/`
when `/index.html` is allowed; this parser does none of these, keeping to the RFC.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from functools import cached_property

MAX_BYTES = 500 * 1024
"""Largest part of a `robots.txt` analysed (RFC 9309 §2.5: at least 500 KiB)."""
RULE_TEXT_MAX = 200
"""Longest rule text kept for an alert (ADR-0022, point 4)."""

_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_KEPT = _UNRESERVED | frozenset(":/?#[]@!$&'()*+,;=")
_HEX = frozenset("0123456789abcdefABCDEF")
_TOKEN = re.compile(r"[A-Za-z_-]+")


def normalise(text: str) -> str:
    """`text` with its percent-encoding normalised for comparison (RFC 9309 §2.2.2)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "%" and i + 2 < len(text) and text[i + 1] in _HEX and text[i + 2] in _HEX:
            decoded = chr(int(text[i + 1 : i + 3], 16))
            out.append(decoded if decoded in _UNRESERVED else "%" + text[i + 1 : i + 3].upper())
            i += 3
            continue
        if char in _KEPT:
            out.append(char)
        else:
            out.extend(f"%{byte:02X}" for byte in char.encode("utf-8", "replace"))
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class Rule:
    allow: bool
    pattern: str
    """As written in the file."""

    @property
    def text(self) -> str:
        """`Allow: <pattern>` or `Disallow: <pattern>`, cut to `RULE_TEXT_MAX` characters."""
        return f"{'Allow' if self.allow else 'Disallow'}: {self.pattern}"[:RULE_TEXT_MAX]


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    rule: Rule | None
    """The rule that decided, or `None` when none matched."""


class _Matcher:
    def __init__(self, rule: Rule) -> None:
        self.rule = rule
        pattern = normalise(rule.pattern)
        self.anchored = pattern.endswith("$")
        if self.anchored:
            pattern = pattern[:-1]
        self.length = len(pattern)
        self.parts = pattern.split("*")

    def matches(self, path: str) -> bool:
        parts = self.parts
        if len(parts) == 1:
            return path == parts[0] if self.anchored else path.startswith(parts[0])
        if not path.startswith(parts[0]):
            return False
        position = len(parts[0])
        middle, last = parts[1:-1], parts[-1]
        for part in middle:
            found = path.find(part, position)
            if found < 0:
                return False
            position = found + len(part)
        if self.anchored:
            return len(path) - position >= len(last) and path.endswith(last)
        return path.find(last, position) >= 0


@dataclass(frozen=True)
class Robots:
    """The rules of one `robots.txt` for one agent."""

    rules: tuple[Rule, ...]
    crawl_delay: float | None
    """Seconds, or `None` when the chosen group has no valid `Crawl-delay`."""
    digest: str
    """SHA-256 of the octets analysed (ADR-0022, point 3)."""

    def check(self, target: str) -> Verdict:
        """Whether `target` (path and query, starting with `/`) may be requested."""
        path = normalise(target if target.startswith("/") else "/" + target)
        if path.split("?", 1)[0] == "/robots.txt":
            return Verdict(True, None)
        best: _Matcher | None = None
        for matcher in self._matchers:
            if not matcher.matches(path):
                continue
            if best is None or matcher.length > best.length or (matcher.length == best.length and matcher.rule.allow):
                best = matcher
        if best is None:
            return Verdict(True, None)
        return Verdict(best.rule.allow, best.rule)

    @cached_property
    def _matchers(self) -> tuple[_Matcher, ...]:
        return tuple(_Matcher(rule) for rule in self.rules)


def _directive(line: str) -> tuple[str, str] | None:
    line = line.split("#", 1)[0].strip()
    if ":" not in line:
        return None
    field, value = line.split(":", 1)
    return field.strip().lower(), value.strip()


def _product_token(value: str) -> str | None:
    if value == "*":
        return "*"
    found = _TOKEN.match(value)
    return found.group(0).lower() if found else None


def _delay(value: str) -> float | None:
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def parse(body: bytes, agent: str) -> Robots:
    """The rules that `body`, a `robots.txt`, gives to `agent` (a product token such as `Veilleur`)."""
    data = body[:MAX_BYTES]
    text = data.decode("utf-8", "replace").removeprefix("\ufeff")
    wanted = agent.lower()
    # Each group: its tokens, its rules, its last valid Crawl-delay.
    groups: list[tuple[set[str], list[Rule], list[float]]] = []
    in_agents = False
    for line in text.splitlines():
        parsed = _directive(line)
        if parsed is None:
            continue
        field, value = parsed
        if field == "user-agent":
            if not in_agents:
                groups.append((set(), [], []))
                in_agents = True
            token = _product_token(value)
            if token:
                groups[-1][0].add(token)
            continue
        if field == "sitemap":  # site-wide: does not end the agent lines of a group
            continue
        in_agents = False
        if not groups:
            continue
        if field in ("allow", "disallow") and value:
            groups[-1][1].append(Rule(field == "allow", value))
        elif field == "crawl-delay":
            delay = _delay(value)
            if delay is not None:
                groups[-1][2].append(delay)
    chosen = [g for g in groups if wanted in g[0]] or [g for g in groups if "*" in g[0]]
    rules = tuple(rule for g in chosen for rule in g[1])
    delays = [delay for g in chosen for delay in g[2]]
    return Robots(rules, delays[-1] if delays else None, hashlib.sha256(data).hexdigest())
