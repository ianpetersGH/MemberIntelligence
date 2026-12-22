from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from mip_contracts.config import AppConfig
from mip_contracts.enums import EvaluationRunMode, EvaluationRunState
from mip_contracts.ids import EvaluationRunId, Money
from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench import WorkbenchSettings, create_app
from mip_workbench.commands import WorkbenchCommands


class _Service:
    store = object()

    def __init__(self, config=None):
        self.config = config


async def _request(
    app,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
):
    sent = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return events.pop(0)

    async def send(event):
        sent.append(event)

    await app(
        {"type": "http", "method": method, "path": path, "headers": headers or []}, receive, send
    )
    return sent


def test_state_changes_require_authenticated_csrf_session() -> None:
    app = create_app(
        service=_Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="secret"),
    )
    unauthenticated = asyncio.run(_request(app, "POST", "/queue", body=b"{}"))
    assert unauthenticated[0]["status"] == 303

    login = asyncio.run(_request(app, "POST", "/login", body=b"token=secret"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    forbidden = asyncio.run(
        _request(app, "POST", "/queue", body=b"{}", headers=[(b"cookie", cookie)])
    )
    assert forbidden[0]["status"] == 403


def test_candidate_queue_endpoint_requires_and_propagates_the_seed_bound_effect() -> None:
    effect_id = "candidate-effect-1"

    class Service(_Service):
        def __init__(self):
            super().__init__(AppConfig())
            self.queued = None

        def queue_candidate(self, request, fingerprint, candidate_effect_id):
            self.queued = (request, fingerprint, candidate_effect_id)
            return EvaluationRunId("candidate-run-1")

    class Reader(InMemoryStore):
        def seed_revision(self, revision):
            return SimpleNamespace(candidate_effect_id=effect_id)

    service = Service()
    app = create_app(
        service=service,
        reader=Reader(),
        settings=WorkbenchSettings(auth_token="secret"),
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=secret"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    html = login[1]["body"].decode()
    csrf = html.split("id='csrf-token' value='", 1)[1].split("'", 1)[0]
    headers = [
        (b"cookie", cookie),
        (b"x-csrf-token", csrf.encode()),
        (b"content-type", b"application/json"),
    ]
    payload = {
        "request": {
            "seed_revision_id": "candidate-seed-1",
            "profile": "low",
            "mode": "full",
        },
        "preflight_fingerprint": "a" * 64,
        "candidate_effect_id": effect_id,
    }
    response = asyncio.run(
        _request(
            app,
            "POST",
            "/queue/candidate",
            body=json.dumps(payload).encode(),
            headers=headers,
        )
    )
    assert response[0]["status"] == 202
    assert service.queued is not None and service.queued[2] == effect_id

    payload.pop("candidate_effect_id")
    refused = asyncio.run(
        _request(
            app,
            "POST",
            "/queue/candidate",
            body=json.dumps(payload).encode(),
            headers=headers,
        )
    )
    assert refused[0]["status"] == 400


def test_authenticated_seed_creation_and_read_only_pages_are_real_routes() -> None:
    store = InMemoryStore()
    app = create_app(
        service=_Service(),
        reader=store,
        commands=WorkbenchCommands(store=store),
        settings=WorkbenchSettings(auth_token="secret"),
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=secret"))
    login_headers = dict(login[0]["headers"])
    cookie = login_headers[b"set-cookie"].split(b";", 1)[0]
    html = login[1]["body"].decode()
    csrf = html.split("id='csrf-token' value='", 1)[1].split("'", 1)[0]
    assert "name='execution' value='remote'" in html
    assert "name='execution' value='local'" in html
    subject = asyncio.run(
        _request(
            app,
            "POST",
            "/subjects",
            body=json.dumps({"display_name": "Casey"}).encode(),
            headers=[
                (b"cookie", cookie),
                (b"x-csrf-token", csrf.encode()),
                (b"content-type", b"application/json"),
            ],
        )
    )
    assert subject[0]["status"] == 201
    for path in ("/history", "/review", "/quality", "/system", "/configuration"):
        response = asyncio.run(_request(app, "GET", path, headers=[(b"cookie", cookie)]))
        assert response[0]["status"] == 200


def test_run_lab_renders_typed_inventory_metadata_without_hard_coded_slots() -> None:
    store = InMemoryStore()
    app = create_app(
        service=_Service(AppConfig()), reader=store, settings=WorkbenchSettings(auth_token="secret")
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=secret"))
    page = login[1]["body"].decode()
    assert "Household has children" in page
    assert "household_has_children.state" in page
    assert "Confidence" in page
    assert "value='UNKNOWN' selected" in page
    assert "subject-form" in page and "queue-run" in page
    asset = asyncio.run(_request(app, "GET", "/static/workbench.js"))
    assert asset[0]["status"] == 200
    assert b"/preflight" in asset[1]["body"] and b"/queue" in asset[1]["body"]


def test_possible_provider_spend_is_not_displayed_as_known_zero_or_known_actual() -> None:
    run_id = EvaluationRunId("unknown-provider-outcome")

    class Reader(InMemoryStore):
        def run_detail(self, requested):
            assert requested == run_id
            return SimpleNamespace(
                run=SimpleNamespace(
                    run_id=run_id,
                    state=EvaluationRunState.attention_required,
                    mode=EvaluationRunMode.full,
                ),
                actual_cost=Money("0.00"),
                possible_cost=Money("2.50"),
                stages=(),
                calls=(),
                artifacts=(),
            )

    app = create_app(
        service=_Service(), reader=Reader(), settings=WorkbenchSettings(auth_token="secret")
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=secret"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    result = asyncio.run(_request(app, "GET", f"/runs/{run_id}", headers=[(b"cookie", cookie)]))
    body = result[1]["body"].decode()
    assert "Actual cost</dt><dd>0.00" in body
    assert "Possible cost</dt><dd>2.50" in body
    assert "attention_required" in body
