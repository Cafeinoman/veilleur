# SPDX-License-Identifier: EUPL-1.2
"""What the core sees of the server's HTTP client, beyond what plugins see (ADR-0027).

Not part of the plugin API (ADR-0028): collectors keep receiving a plain `HttpClient`.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from veilleur.core.ports.http import HttpClient


@dataclass
class CollectionScope:
    """What the client hands back when a collection's scope closes: its warnings (spec DV-05), filled on exit."""

    collection_id: str
    warnings: list[str] = field(default_factory=list)


@runtime_checkable
class ServerHttp(HttpClient, Protocol):
    def collection(self, collection_id: str) -> AbstractContextManager[CollectionScope]:
        """Scope of one collection: requests made inside it belong to `collection_id`. On exit, even after an
        exception, the scope holds the client's warnings for that collection."""
        ...
