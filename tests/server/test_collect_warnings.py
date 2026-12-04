# SPDX-License-Identifier: EUPL-1.2
"""Warnings of a collection (spec DV-05, ADR-0027) and the client's collection scope."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

from veilleur.adapters.http import OfflineHttpClient
from veilleur.adapters.sqlite.store import SqliteStore, migrations
from veilleur.core.domain import errors
from veilleur.core.domain.errors import CollectorError
from veilleur.core.domain.model import Collected, CollectedItem, SubscriptionSpec
from veilleur.core.ports.http import HttpClient, HttpResponse
from veilleur.core.ports.server_http import CollectionScope, ServerHttp
from veilleur.core.services.collect import collect

from .fakes import START, World
from .http_fakes import FakeWeb, client
from .test_cli_admin import run

SPEC = SubscriptionSpec(collector="fake", params={"topic": "news"})


def _status(world: World) -> Any:
    status = world.app.store.get_source(SPEC.collection_id)
    assert status is not None
    return status


# --- DV-05, criteria 1 to 3 -----------------------------------------------------------------------------------------


def test_warnings_are_kept_in_the_state_of_the_source_and_shown(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.collector.set("news", ("a", {"title": "A"}))
    world.collector.complete = False
    world.collector.warnings = ("budget_exceeded", "page_limit")
    result = collect(world.app.core, SPEC)
    assert result.status.warnings == ("budget_exceeded", "page_limit")
    assert _status(world).warnings == ("budget_exceeded", "page_limit")
    code, out, _ = run(world, capsys, "sources")
    assert code == 0 and "budget_exceeded; page_limit" in out


def test_an_invalid_code_is_set_aside_and_the_collection_succeeds(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.collector.set("news", ("a", {"title": "A"}))
    world.collector.warnings = ("Budget Exceeded",)
    result = collect(world.app.core, SPEC)
    assert result.status.ok and result.new == 1
    assert _status(world).warnings == (errors.BAD_WARNING,)
    code, out, _ = run(world, capsys, "sources")
    assert code == 0 and "Budget Exceeded" not in out and "the collector gave an invalid warning" in out


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        (("ok_code", "Bad", "x" * 65, "", 3, None, "9lives"), ("ok_code", errors.BAD_WARNING)),
        (("a", "a", "b"), ("a", "b")),
        (tuple(f"w{n}" for n in range(20)), tuple(f"w{n}" for n in range(8))),
        ("budget_exceeded", ("budget_exceeded",)),  # a lone string: one code, not read letter by letter
        (["budget_exceeded"], ("budget_exceeded",)),
        (None, (errors.BAD_WARNING,)),
    ],
)
def test_codes_are_checked_deduplicated_and_capped(world: World, given: Any, kept: tuple[str, ...]) -> None:
    world.collector.warnings = given
    result = collect(world.app.core, SPEC)
    assert result.status.ok and result.status.warnings == kept


def test_a_collector_without_warnings_behaves_as_before(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.collector.set("news", ("a", {"title": "A"}))
    result = collect(world.app.core, SPEC)
    assert result.status.ok and result.status.warnings == () and result.new == 1
    _, out, _ = run(world, capsys, "sources")
    assert "ok" in out


def test_older_forms_of_collected_stay_valid() -> None:
    item = CollectedItem({"title": "A"})
    assert Collected((item,)) == Collected((item,), True, ())
    assert Collected((item,), False).warnings == ()


def test_warnings_of_an_earlier_collection_do_not_linger(world: World) -> None:
    world.collector.warnings = ("budget_exceeded",)
    collect(world.app.core, SPEC)
    world.collector.warnings = ()
    world.clock.advance(hours=1)
    collect(world.app.core, SPEC)
    assert _status(world).warnings == ()


# --- Collection scope (ADR-0027) ------------------------------------------------------------------------------------


class ScopedClient:
    """A `ServerHttp` that counts its scopes and gives one warning per request."""

    def __init__(self) -> None:
        self.opened: list[str] = []
        self.closed: list[str] = []
        self.requests = 0
        self._current: CollectionScope | None = None

    def get(self, url: str, *, accept: Sequence[str] = ()) -> HttpResponse:
        self.requests += 1
        assert self._current is not None, "a request made outside a collection scope"
        self._current.warnings.append("robots_ignored")
        return HttpResponse(200, url, {}, b"")

    @contextmanager
    def collection(self, collection_id: str) -> Iterator[CollectionScope]:
        self.opened.append(collection_id)
        self._current = CollectionScope(collection_id)
        try:
            yield self._current
        finally:
            self.closed.append(collection_id)
            self._current = None


class RequestThenRaise:
    name = "fake"
    follows_client_urls = False
    schema: ClassVar[dict[str, Any]] = {"type": "object"}

    def __init__(self, failure: Exception) -> None:
        self.failure = failure

    def collect(self, params: Mapping[str, Any], since: datetime | None, http: HttpClient) -> Collected:
        http.get("https://example.org/feed")
        raise self.failure


def _with(world: World, http: Any, collector: Any = None) -> Any:
    core = dataclasses.replace(world.app.core, http=http)
    if collector is not None:
        plugins = dataclasses.replace(core.plugins, collectors={"fake": collector})
        core = dataclasses.replace(core, plugins=plugins)
    return core


def test_the_server_clients_implement_the_scope() -> None:
    assert isinstance(OfflineHttpClient(), ServerHttp)
    assert isinstance(client(FakeWeb()), ServerHttp)


@pytest.mark.parametrize("failure", [RuntimeError("detail"), CollectorError("network_error")])
def test_the_scope_is_closed_when_the_collector_raises_after_a_request(world: World, failure: Exception) -> None:
    http = ScopedClient()
    result = collect(_with(world, http, RequestThenRaise(failure)), SPEC)
    assert http.requests == 1
    assert http.opened == http.closed == [SPEC.collection_id]
    assert result.status.error is not None
    assert result.status.warnings == ("robots_ignored",)  # the client's warnings survive the failure


def test_the_servers_warnings_come_before_the_plugins(world: World) -> None:
    class Busy:
        name = "fake"
        follows_client_urls = False
        schema: ClassVar[dict[str, Any]] = {"type": "object"}

        def collect(self, params: Mapping[str, Any], since: datetime | None, http: HttpClient) -> Collected:
            http.get("https://example.org/feed")
            return Collected((), warnings=tuple(f"p{n}" for n in range(8)))

    result = collect(_with(world, ScopedClient(), Busy()), SPEC)
    assert result.status.warnings == ("robots_ignored", "p0", "p1", "p2", "p3", "p4", "p5", "p6")


def test_a_plain_http_client_still_works(world: World) -> None:
    class Plain:
        def get(self, url: str, *, accept: Sequence[str] = ()) -> HttpResponse:
            raise CollectorError(errors.NETWORK_UNAVAILABLE)

    world.collector.set("news", ("a", {"title": "A"}))
    assert collect(_with(world, Plain()), SPEC).status.ok


def test_the_network_client_hands_its_warnings_back_on_exit() -> None:
    http = client(FakeWeb())
    http._warn("outside")  # no collection: nowhere to go
    with pytest.raises(RuntimeError), http.collection("c1") as scope:
        http._warn("robots_ignored")
        http._warn("robots_ignored")
        assert scope.warnings == []  # handed on exit only
        raise RuntimeError
    assert scope.warnings == ["robots_ignored"]
    with http.collection("c2") as second:
        pass
    assert second.warnings == []


# --- Migration 0003 -------------------------------------------------------------------------------------------------


def test_a_010_database_is_migrated_with_a_backup_and_keeps_its_sources(tmp_path: Path) -> None:
    path = tmp_path / "v.db"
    old = sqlite3.connect(path)
    for number, script in migrations()[:2]:  # the schema of Veilleur 0.1.0
        old.executescript(script)
        old.execute(f"PRAGMA user_version = {number}")
    old.execute(
        "INSERT INTO source_status VALUES ('c1', 'rss', '2026-11-16T06:00:00Z', '2026-11-16T06:00:00Z', NULL, NULL)"
    )
    old.execute(
        "INSERT INTO source_status VALUES ('c2', 'rss', '2026-11-16T06:00:00Z', NULL, 'timeout', "
        "'2026-11-15T06:00:00Z')"
    )
    old.commit()
    old.close()
    store = SqliteStore(path, backup_dir=tmp_path / "backups", now=START)
    try:
        assert store.backup is not None and store.backup.exists()
        copy = sqlite3.connect(store.backup)
        assert copy.execute("PRAGMA user_version").fetchone() == (2,)
        copy.close()
        first, second = store.list_sources()
        assert first.ok and first.warnings == () and first.last_success == START.replace(day=16)
        assert second.error == "timeout" and second.failing_since == START.replace(day=15)
        assert second.warnings == ()
    finally:
        store.close()
