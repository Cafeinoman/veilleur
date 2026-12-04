# SPDX-License-Identifier: EUPL-1.2
"""HTTP client of the offline mode (spec EF-06): every request fails with `network_unavailable`.

The networked client is `client.NetworkHttpClient`.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from veilleur.core.domain import errors
from veilleur.core.domain.errors import CollectorError
from veilleur.core.ports.http import HttpResponse
from veilleur.core.ports.server_http import CollectionScope


class OfflineHttpClient:
    def get(self, url: str, *, accept: Sequence[str] = ()) -> HttpResponse:
        raise CollectorError(errors.NETWORK_UNAVAILABLE)

    @contextmanager
    def collection(self, collection_id: str) -> Iterator[CollectionScope]:
        """No request is made, so no warning is given (`ServerHttp`)."""
        yield CollectionScope(collection_id)
