from __future__ import annotations

import asyncio

from test_app import _request, _Service

from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench import WorkbenchSettings, create_app
from mip_workbench.app import PUBLIC_ROUTE_ALLOWLIST, ROUTES


def test_every_route_in_the_table_declares_auth_and_unlisted_paths_404() -> None:
    app = create_app(
        service=_Service(), reader=InMemoryStore(), settings=WorkbenchSettings(auth_token="secret")
    )
    assert all(isinstance(route.auth, bool) for route in ROUTES)
    assert all(route.handler.startswith("handle_") for route in ROUTES)
    response = asyncio.run(_request(app, "GET", "/not-a-workbench-route"))
    assert response[0]["status"] == 404


def test_public_route_allowlist_is_exactly_the_expected_set() -> None:
    assert PUBLIC_ROUTE_ALLOWLIST == {
        ("GET", "/login"),
        ("POST", "/login"),
        ("GET", "/static/workbench.js"),
        ("GET", "/static/workbench.css"),
    }
    assert {
        (route.method, route.path_pattern) for route in ROUTES if not route.auth
    } == PUBLIC_ROUTE_ALLOWLIST
