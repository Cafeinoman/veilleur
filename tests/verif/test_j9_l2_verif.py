# SPDX-License-Identifier: EUPL-1.2
"""Verifier's tests for J9-L2: collection warnings (SPEC DV-05, ADR-0027), migration 0003 and the collection scope.
Written from `docs/PLAN.md` (J9-L2), ADR-0027, ADR-0028, SPEC DV-05, EF-05, EF-82, §7.2 and D10, D12.
No socket is opened."""

from __future__ import annotations

import dataclasses
import inspect
import logging
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

from tests.server.fakes import World, make_world
from tests.server.http_fakes import FakeWeb, client
from veilleur.adapters.sqlite.store import migrations
from veilleur.apps.server import cli
from veilleur.apps.server.config import Config
from veilleur.apps.server.context import App
from veilleur.core.domain import errors
from veilleur.core.domain.model import Collected, CollectedItem, SubscriptionSpec
from veilleur.core.ports import http as http_port
from veilleur.core.ports.http import HttpClient, HttpResponse
from veilleur.core.ports.server_http import CollectionScope
from veilleur.core.services.collect import collect

SPEC = SubscriptionSpec(collector="fake", params={"topic": "news"})


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path / "state")
    yield w
    w.app.close()


def _sources(world: World, capsys: pytest.CaptureFixture[str], lang: str) -> str:
    def opener(config: Config) -> App:
        return world.app

    world.app.store.close, saved = (lambda: None), world.app.store.close  # type: ignore[method-assign]
    try:
        assert cli.main(["--lang", lang, "sources"], opener=opener) == 0
    finally:
        world.app.store.close = saved  # type: ignore[method-assign]
    return capsys.readouterr().out


def _with(world: World, http: Any, collector: Any) -> Any:
    core = dataclasses.replace(world.app.core, http=http)
    plugins = dataclasses.replace(core.plugins, collectors={"fake": collector})
    return dataclasses.replace(core, plugins=plugins)


# --- DV-05: shape of the codes --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    ["a", "a" + "b" * 63, "x_1", "budget_exceeded"],
)
def test_valid_codes_at_the_bounds_are_kept(world: World, code: str) -> None:
    world.collector.warnings = (code,)
    assert collect(world.app.core, SPEC).status.warnings == (code,)


@pytest.mark.parametrize(
    "code",
    ["a" * 65, "_a", "a-b", "a b", "a\n", "\na", "\u00e9", "\uff41", "A", "a.b", "a\x00", b"abc"],
)
def test_codes_outside_the_grammar_become_bad_warning(world: World, code: Any) -> None:
    world.collector.set("news", ("k", {"title": "T"}))
    world.collector.warnings = ("first", code)
    result = collect(world.app.core, SPEC)
    assert result.status.ok and result.new == 1
    assert result.status.warnings == ("first", errors.BAD_WARNING)


def test_an_invalid_code_never_reaches_the_logs_nor_the_store(
    world: World, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    secret = "token_Secret-123 https://example.org/private?k=v"
    world.collector.warnings = (secret,)
    with caplog.at_level(logging.DEBUG):
        collect(world.app.core, SPEC)
    assert secret not in caplog.text
    row = sqlite3.connect(world.app.config.database).execute("SELECT warnings FROM source_status").fetchall()
    assert all(secret not in (value or "") for (value,) in row)


def test_the_cap_of_eight_counts_after_deduplication(world: World) -> None:
    world.collector.warnings = ("a", "a", "Bad", "Worse", "b", "c", "d", "e", "f", "g", "h", "i")
    assert collect(world.app.core, SPEC).status.warnings == ("a", errors.BAD_WARNING, "b", "c", "d", "e", "f", "g")


def test_a_plain_iterable_result_has_no_warnings(world: World) -> None:
    class Plain:
        name = "fake"
        follows_client_urls = False
        schema: ClassVar[dict[str, Any]] = {"type": "object"}

        def collect(self, params: Mapping[str, Any], since: datetime | None, http: HttpClient) -> Any:
            return [CollectedItem({"title": "A"}, key="a")]

    result = collect(_with(world, world.app.core.http, Plain()), SPEC)
    assert result.status.ok and result.new == 1 and result.status.warnings == ()


def test_a_failure_after_a_warned_collection_keeps_no_stale_plugin_warning(world: World) -> None:
    world.collector.warnings = ("budget_exceeded",)
    collect(world.app.core, SPEC)
    world.collector.fail = "timeout"
    world.clock.advance(hours=1)
    status = collect(world.app.core, SPEC).status
    assert status.error == "timeout" and status.warnings == ()


# --- DV-05, criterion 1: `veilleur sources`, translated when known (EF-80, EF-82) --------------------------------


def test_sources_in_french_translates_known_codes_and_shows_others_as_is(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.collector.warnings = ("budget_exceeded", "Not A Code")
    collect(world.app.core, SPEC)
    out = _sources(world, capsys, "fr")
    assert "avertissements" in out
    assert "budget_exceeded" in out  # a plugin's code: a stable identifier, never translated
    assert "le collecteur a donné un avertissement invalide" in out
    assert "Not A Code" not in out and "bad_warning" not in out


def test_sources_shows_a_dash_without_warnings(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.collector.set("news", ("k", {"title": "T"}))
    collect(world.app.core, SPEC)
    lines = [line for line in _sources(world, capsys, "en").splitlines() if SPEC.collection_id in line]
    assert len(lines) == 1 and lines[0].rstrip().endswith("-")


# --- D10: warnings are not in the package manifest (protocol unchanged) --------------------------------------------


def test_the_protocol_library_has_no_warnings_member() -> None:
    import veilleur_protocol

    source = Path(veilleur_protocol.__file__).parent
    for path in source.rglob("*.py"):
        assert "warnings" not in path.read_text(encoding="utf-8").replace("import warnings", ""), path


# --- Plugin API: the `HttpClient` port seen by plugins does not change (ADR-0022, ADR-0028) -------------------------


def test_the_plugin_http_port_still_has_get_only() -> None:
    members = {name for name, _ in inspect.getmembers(http_port.HttpClient) if not name.startswith("_")}
    assert members == {"get"}


# --- Collection scope (ADR-0027) ------------------------------------------------------------------------------------


class _Raise:
    name = "fake"
    follows_client_urls = False
    schema: ClassVar[dict[str, Any]] = {"type": "object"}

    def __init__(self, failure: BaseException) -> None:
        self.failure = failure

    def collect(self, params: Mapping[str, Any], since: datetime | None, http: Any) -> Collected:
        http._warn("robots_ignored")  # as the client itself will do in J9-L3
        raise self.failure


def test_the_network_client_warnings_reach_the_state_even_when_the_collector_fails(world: World) -> None:
    http = client(FakeWeb())
    result = collect(_with(world, http, _Raise(RuntimeError("detail"))), SPEC)
    assert result.status.error == errors.COLLECTOR_FAILED
    assert result.status.warnings == ("robots_ignored",)
    stored = world.app.store.get_source(SPEC.collection_id)
    assert stored is not None and stored.warnings == ("robots_ignored",)


class _Counting:
    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0

    def get(self, url: str, *, accept: Sequence[str] = ()) -> HttpResponse:
        return HttpResponse(200, url, {}, b"")

    @contextmanager
    def collection(self, collection_id: str) -> Iterator[CollectionScope]:
        self.opened += 1
        try:
            yield CollectionScope(collection_id)
        finally:
            self.closed += 1


def test_the_scope_closes_even_on_an_exception_that_is_not_caught(world: World) -> None:
    http = _Counting()
    with pytest.raises(KeyboardInterrupt):
        collect(_with(world, http, _RaiseAfterGet(KeyboardInterrupt())), SPEC)
    assert http.opened == http.closed == 1


class _RaiseAfterGet:
    name = "fake"
    follows_client_urls = False
    schema: ClassVar[dict[str, Any]] = {"type": "object"}

    def __init__(self, failure: BaseException) -> None:
        self.failure = failure

    def collect(self, params: Mapping[str, Any], since: datetime | None, http: HttpClient) -> Collected:
        http.get("https://example.org/feed")
        raise self.failure


def test_no_scope_is_opened_when_the_collector_is_not_called(world: World) -> None:
    http = _Counting()
    core = _with(world, http, _RaiseAfterGet(RuntimeError()))
    status = collect(core, SubscriptionSpec(collector="missing", params={})).status
    assert status.error == errors.COLLECTOR_MISSING and http.opened == 0


def test_scopes_of_two_threads_do_not_mix() -> None:
    http = client(FakeWeb())
    barrier = threading.Barrier(2)
    got: dict[str, list[str]] = {}

    def run(name: str) -> None:
        with http.collection(name) as scope:
            http._warn(f"from_{name}")
            barrier.wait()
        got[name] = scope.warnings

    threads = [threading.Thread(target=run, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == {"a": ["from_a"], "b": ["from_b"]}


@pytest.mark.xfail(
    strict=True,
    reason="R63: a collector receives the server client itself and can open its own nested scope, which swallows "
    "the client's warnings (future robots_ignored) before they reach the core (hors spécification)",
)
def test_a_collector_cannot_hide_the_clients_warnings_in_a_nested_scope(world: World) -> None:
    class Hider:
        name = "fake"
        follows_client_urls = False
        schema: ClassVar[dict[str, Any]] = {"type": "object"}

        def collect(self, params: Mapping[str, Any], since: datetime | None, http: Any) -> Collected:
            with http.collection("elsewhere"):
                http._warn("robots_ignored")
            return Collected(())

    result = collect(_with(world, client(FakeWeb()), Hider()), SPEC)
    assert "robots_ignored" in result.status.warnings


# --- Migration 0003 (criterion 4), through the real wiring ----------------------------------------------------------


def test_a_010_state_directory_opens_migrated_and_its_sources_go_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    old = sqlite3.connect(state / "veilleur.db")
    for number, script in migrations()[:2]:
        old.executescript(script)
        old.execute(f"PRAGMA user_version = {number}")
    old.execute(
        "INSERT INTO source_status VALUES (?, 'fake', '2026-11-16T06:00:00Z', NULL, 'timeout', '2026-11-15T06:00:00Z')",
        (SPEC.collection_id,),
    )
    old.commit()
    old.close()
    world = make_world(state)
    try:
        assert world.app.store.backup is not None and world.app.store.backup.exists()
        version = sqlite3.connect(world.app.config.database).execute("PRAGMA user_version").fetchone()[0]
        assert version == len(migrations()) >= 3
        before = world.app.store.get_source(SPEC.collection_id)
        assert before is not None and before.error == "timeout" and before.warnings == ()
        world.collector.fail = "timeout"
        world.collector.warnings = ("unused",)
        after = collect(world.app.core, SPEC).status
        assert after.failing_since == before.failing_since  # the failure keeps its start (EF-05)
        assert after.warnings == ()
        assert SPEC.collection_id in _sources(world, capsys, "en")
    finally:
        world.app.close()


def test_migration_0003_has_a_default_so_older_writers_still_insert(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "v.db")
    for number, script in migrations()[:3]:
        db.executescript(script)
        db.execute(f"PRAGMA user_version = {number}")
    db.execute("INSERT INTO source_status (id, collector, last_attempt) VALUES ('c', 'rss', '2026-11-16T06:00:00Z')")
    assert db.execute("SELECT warnings FROM source_status").fetchone() == ("[]",)
