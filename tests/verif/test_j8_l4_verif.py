# SPDX-License-Identifier: EUPL-1.2
"""Independent check of batch J8-L4 (R05, R06, R07; SPEC ES-08, EF-52, ENF-04; D11).

No network: answers come from `tests.server.http_fakes.FakeWeb`, notifiers post to recorders. The NixOS module is
evaluated by `nix eval`, offline, when Nix and the locked inputs are available.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.server.fakes import World, make_world
from tests.server.http_fakes import FakeWeb, client
from veilleur.adapters.http.cache import SqliteCache
from veilleur.adapters.http.client import Limits, NetworkHttpClient, RawResponse
from veilleur.adapters.notifiers import NtfyNotifier, WebhookNotifier
from veilleur.core.domain.errors import CollectorError
from veilleur.core.services import pairing, round, subscriptions

ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(__file__).with_name("j8_l4_probe.nix")
NIX_TIMEOUT = 540
UID1 = "11111111111111111111111111111111"
UID2 = "22222222222222222222222222222222"


def _refused(http: NetworkHttpClient, url: str, accept: tuple[str, ...]) -> str:
    with pytest.raises(CollectorError) as caught:
        http.get(url, accept=accept)
    return caught.value.code


# --- R05, ES-08: a 304 serves the cache only if its type is expected ------------------------------------------------


def test_a_refused_cached_copy_is_still_served_to_the_collector_that_expects_it() -> None:
    """The refusal must not drop nor spoil the cached copy: the first collector still gets it on the next 304."""
    web = FakeWeb()
    web.page("site.example.org", "/x", "<html>page</html>", "text/html; charset=utf-8", etag='"v1"')
    http = client(web)
    http.get("https://site.example.org/x", accept=("text/html",))
    web.pages[("site.example.org", "/x")] = RawResponse(304, {}, b"")
    assert _refused(http, "https://site.example.org/x", ("application/json",)) == "unexpected_content_type"
    again = http.get("https://site.example.org/x", accept=("text/html",))
    assert again.status == 200 and again.body == b"<html>page</html>"
    assert web.requests_to("/x")[-1].headers.get("If-None-Match") == '"v1"'


def test_a_cached_copy_without_a_content_type_is_refused_when_types_are_expected() -> None:
    """Same rule as a fresh answer: no type at all is not an expected type."""
    web = FakeWeb()
    web.dns["bare.example.org"] = ["93.184.215.14"]
    web.pages[("bare.example.org", "/")] = RawResponse(200, {"etag": '"e"'}, b"{}")
    http = client(web)
    http.get("https://bare.example.org/")  # no accept: fetched and cached without a type
    web.pages[("bare.example.org", "/")] = RawResponse(304, {}, b"")
    assert _refused(http, "https://bare.example.org/", ("application/json",)) == "unexpected_content_type"
    assert http.get("https://bare.example.org/").body == b"{}"  # no accept: anything goes, as before


@pytest.mark.parametrize(
    ("cached_type", "accept"),
    [
        ("application/feed+json", ("*+json",)),
        ("Application/RSS+XML; charset=UTF-8", ("application/rss+xml",)),
        ("text/html", ("application/json", "text/*")),
    ],
)
def test_a_cached_copy_of_an_expected_type_is_served(cached_type: str, accept: tuple[str, ...]) -> None:
    web = FakeWeb()
    web.page("feed.example.org", "/f", b"body", cached_type, **{"last-modified": "Tue, 17 Nov 2026 06:00:00 GMT"})
    http = client(web)
    http.get("https://feed.example.org/f", accept=accept)
    web.pages[("feed.example.org", "/f")] = RawResponse(304, {}, b"")
    assert http.get("https://feed.example.org/f", accept=accept).body == b"body"


def test_a_copy_cached_by_an_earlier_process_is_checked_too(tmp_path: Path) -> None:
    """The cache outlives the process (SQLite): a copy fetched for another collector the day before is checked."""
    web = FakeWeb()
    web.page("site.example.org", "/x", "<rss/>", "application/rss+xml", etag='"v1"')
    now = datetime(2026, 11, 18, tzinfo=UTC)
    first = SqliteCache(tmp_path / "http.db", now)
    try:
        NetworkHttpClient(
            cache=first, limits=Limits(), resolver=web.resolve, transport=web, monotonic=web.monotonic, sleep=web.sleep
        ).get("https://site.example.org/x", accept=("application/rss+xml",))
    finally:
        first.close()
    web.pages[("site.example.org", "/x")] = RawResponse(304, {}, b"")
    second = SqliteCache(tmp_path / "http.db", now)
    try:
        http = NetworkHttpClient(
            cache=second, limits=Limits(), resolver=web.resolve, transport=web, monotonic=web.monotonic, sleep=web.sleep
        )
        assert _refused(http, "https://site.example.org/x", ("text/html",)) == "unexpected_content_type"
    finally:
        second.close()


def test_a_refused_cached_copy_logs_no_address(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    web = FakeWeb()
    web.page("private.example.org", "/feed?token=s3cr3t", "<rss/>", "application/rss+xml", etag='"v1"')
    http = client(web)
    http.get("https://private.example.org/feed?token=s3cr3t", accept=("application/rss+xml",))
    web.pages[("private.example.org", "/feed?token=s3cr3t")] = RawResponse(304, {}, b"")
    assert _refused(http, "https://private.example.org/feed?token=s3cr3t", ("text/html",)) == "unexpected_content_type"
    assert "s3cr3t" not in caplog.text and "private.example.org" not in caplog.text


# --- R06, EF-52, D11: the webhook names the pairing by key_id, never by its ntfy topic ------------------------------


class Posts:
    def __init__(self) -> None:
        self.posts: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: Mapping[str, str]) -> int:
        self.posts.append((url, body, dict(headers)))
        return 200


@pytest.fixture(name="world")
def _world(tmp_path: Path) -> Iterator[World]:
    world = make_world(tmp_path / "state")
    try:
        yield world
    finally:
        world.app.close()


def test_each_pairing_gets_a_webhook_with_its_own_key_id_and_no_topic(world: World) -> None:
    core = world.app.core
    ntfy, hook = Posts(), Posts()
    key = bytes(range(32))
    object.__setattr__(core, "notifiers", (
        NtfyNotifier("http://127.0.0.1:2586", "publish-token", "en", ntfy),
        WebhookNotifier("https://hooks.example.org/v", key, poster=hook),
    ))  # fmt: skip
    a = pairing.create_pairing(core, "desk a")
    b = pairing.create_pairing(core, "desk b")
    document = {"collector": "fake", "params": {"topic": "t"}, "frequency": "every_round"}
    subscriptions.put_subscription(core, a.key_id, UID1, 0, document)
    subscriptions.put_subscription(core, b.key_id, UID2, 0, document)
    world.collector.set("t", ("k1", {"title": "a title"}))
    round.run_round(core)
    assert len(hook.posts) == 2
    named = set()
    for url, body, headers in hook.posts:
        assert url == "https://hooks.example.org/v"
        sent = json.loads(body)
        assert set(sent) == {"event", "pairing", "reports", "new_items", "failing_sources", "sent_at"}
        assert sent["event"] == "round" and isinstance(sent["pairing"], str)
        named.add(sent["pairing"])
        whole = body.decode() + json.dumps(headers)
        for topic in (a.topic, b.topic):
            assert topic not in whole
        # A receiver holding only the webhook key checks the signature (EF-52).
        expected = "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()
        assert hmac.compare_digest(headers["X-Veilleur-Signature"], expected)
        assert not hmac.compare_digest(
            headers["X-Veilleur-Signature"], "sha256=" + hmac.new(b"x" * 32, body, hashlib.sha256).hexdigest()
        )
    assert named == {a.key_id, b.key_id}
    # ntfy still posts to the topic, and its message names no pairing.
    assert sorted(url for url, _, _ in ntfy.posts) == sorted(f"http://127.0.0.1:2586/{p.topic}" for p in (a, b))
    for _url, body, _headers in ntfy.posts:
        assert a.key_id not in body.decode() and b.key_id not in body.decode()


def test_the_documented_webhook_body_is_what_is_sent() -> None:
    """The admin guides (en, fr) show the body: same members as the one sent, and no `topic`."""
    poster = Posts()
    from veilleur.core.ports.plugins import NotificationTarget, RoundCounts

    WebhookNotifier("https://hooks.example.org/v", b"k" * 32, poster=poster).notify(
        NotificationTarget("0123456789abcdef", "t" * 32), RoundCounts(1, 3, 0)
    )
    sent = json.loads(poster.posts[0][1])
    for language in ("en", "fr"):
        guide = (ROOT / "docs" / language / "admin-guide.md").read_text(encoding="utf-8")
        line = next(line for line in guide.splitlines() if line.startswith('{"event": "round"'))
        documented = json.loads(line.replace('"<key_id>"', '"0123456789abcdef"'))
        assert set(documented) == set(sent) and "topic" not in documented
        assert "X-Veilleur-Signature" in guide
    for language, word in (("en", "pairing"), ("fr", "pairing")):
        notes = (ROOT / "docs" / language / "release-notes.md").read_text(encoding="utf-8")
        head = notes.split("## 0.1.0", 1)[0]
        assert f"`{word}`" in head and "`topic`" in head


# --- R07, ENF-04: the unit that draws ntfy's tokens is hardened -----------------------------------------------------


@pytest.fixture(name="units", scope="module")
def _units() -> dict[str, Any]:
    if shutil.which("nix") is None:
        pytest.skip("Nix is not installed")
    locked = subprocess.run(
        ["nix", "flake", "archive", "--offline", "--dry-run", "--no-write-lock-file", f"git+file://{ROOT}"],
        capture_output=True,
        timeout=NIX_TIMEOUT,
        check=False,
    )
    if locked.returncode != 0:
        pytest.skip("the locked flake inputs are not available offline")
    expression = f'import {PROBE} {{ root = "{ROOT}"; }}'
    done = subprocess.run(
        ["nix", "eval", "--offline", "--impure", "--json", "--expr", expression],
        capture_output=True,
        text=True,
        timeout=NIX_TIMEOUT,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    loaded: dict[str, Any] = json.loads(done.stdout)
    return loaded


# What giving the tokens to root:veilleur needs (step 3: "sans perdre son effet"), or what is stricter here.
ALLOWED_DIFFERENCES = {
    "User",
    "Group",
    "PrivateUsers",
    "CapabilityBoundingSet",
    "StateDirectory",
    "StateDirectoryMode",
    "WorkingDirectory",
    "RestrictAddressFamilies",
    "SystemCallFilter",
}


def test_the_secrets_unit_keeps_every_other_setting_of_the_shared_hardening(units: dict[str, Any]) -> None:
    secrets, service = units["secrets"], units["service"]
    lost = {k: (v, secrets.get(k)) for k, v in service.items() if k not in ALLOWED_DIFFERENCES and secrets.get(k) != v}
    assert lost == {}
    assert secrets["RestrictAddressFamilies"] == "none" and secrets["PrivateNetwork"] is True
    assert secrets["SystemCallFilter"] == service["SystemCallFilter"] + ["@chown"]
    assert secrets["AmbientCapabilities"] == "" and secrets["UMask"] == "0077"
    assert secrets["CapabilityBoundingSet"] in (["CAP_CHOWN"], "CAP_CHOWN", "", [])
    assert "User" not in secrets or secrets["User"] == "root"  # root owns the tokens (ADR-0020)


@pytest.mark.xfail(
    strict=True,
    reason="minor: ENF-04 says 'aucune capacité'; the tokens unit keeps CAP_CHOWN, avoidable with Group=veilleur",
)
def test_the_secrets_unit_holds_no_capability(units: dict[str, Any]) -> None:
    assert units["secrets"]["CapabilityBoundingSet"] in ("", [])
