from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from mip_contracts.config import AppConfig
from mip_contracts.evaluation import unknown_evaluation_assertions
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench import WorkbenchSettings, create_app
from mip_workbench.commands import WorkbenchCommands
from mip_workbench.server import _safe_route, serve


class Service:
    store = object()
    config = AppConfig()

    def __getattr__(self, name):
        raise AssertionError(f"unexpected service capability {name}")


async def _request(app, method: str, path: str, *, body: bytes = b"", headers=()):
    sent = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return events.pop(0)

    async def send(event):
        sent.append(event)

    await app(
        {"type": "http", "method": method, "path": path, "headers": list(headers)},
        receive,
        send,
    )
    return sent


def _session(app):
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=security-token"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    page = login[1]["body"].decode()
    csrf = page.split("id='csrf-token' value='", 1)[1].split("'", 1)[0].encode()
    return cookie, csrf, page


def test_run_lab_renders_every_configured_slot_from_typed_inventory_metadata() -> None:
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    _cookie, _csrf, page = _session(app)
    for spec in Service.config.slot_inventory:
        assert f"data-slot='{spec.slot_name}'" in page
        assert spec.ui.label in page
        assert spec.ui.help_text in page
        assert f"data-value-kind='{spec.ui.value_schema.kind}'" in page
    assert page.count("class='slot-card'") == len(Service.config.slot_inventory)


def test_has_children_confidence_point_six_is_keyboard_enterable_and_explains_scoring_truth() -> (
    None
):
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    _cookie, _csrf, page = _session(app)
    start = page.index("data-slot='household_has_children'")
    card = page[start : page.index("</fieldset>", start)]
    assert "type='number'" in card and "min='0' max='1' step='0.01'" in card
    assert "data-confidence='0.60'" in card
    assert "Confidence is preserved with provenance and does not change the current score" in card


def test_high_renders_as_an_ordinary_profile_without_alias_warning_or_badge() -> None:
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    _cookie, _csrf, page = _session(app)
    for profile in ("low", "medium", "high"):
        assert page.count(f"name='profile' value='{profile}'") == 1
    assert "alias" not in page.lower()
    assert "high warning" not in page.lower()
    assert page.count("<label><input type='radio' name='profile'") == 3


def test_state_changing_requests_require_authentication_and_csrf() -> None:
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    cookie, _csrf, _page = _session(app)
    paths = (
        "/preflight",
        "/queue",
        "/subjects",
        "/subjects/opaque/revisions",
        "/experiments",
        "/comparisons",
        "/feedback",
        "/quality/cohorts",
        "/quality/metrics",
        "/golden-cases",
        "/golden-cases/opaque/execute",
        "/corrections",
        "/runs/opaque/archive",
        "/runs/opaque/cancel",
    )
    for path in paths:
        unauthenticated = asyncio.run(_request(app, "POST", path, body=b"{}"))
        forbidden = asyncio.run(
            _request(
                app,
                "POST",
                path,
                body=b"{}",
                headers=((b"cookie", cookie), (b"content-type", b"application/json")),
            )
        )
        assert unauthenticated[0]["status"] == 303, path
        assert forbidden[0]["status"] == 403, path


def test_a_forged_http_payload_cannot_bypass_seed_or_research_schema_validation() -> None:
    store = InMemoryStore()
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("forgery target")
    app = create_app(
        service=Service(),
        reader=store,
        commands=commands,
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    cookie, csrf, _page = _session(app)
    headers = (
        (b"cookie", cookie),
        (b"x-csrf-token", csrf),
        (b"content-type", b"application/json"),
    )
    assertions = [
        row.model_dump(mode="json") for row in unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY)
    ]
    forged = {
        "identity": {
            "name": "Casey",
            "municipality": "12 Main Street",
            "age_band": "adult",
            "email": "private@example.test",
        },
        "assertions": assertions + [{"slot": "private_spend", "state": "UNKNOWN"}],
    }
    response = asyncio.run(
        _request(
            app,
            "POST",
            f"/subjects/{subject.subject_id}/revisions",
            body=json.dumps(forged).encode(),
            headers=headers,
        )
    )
    assert response[0]["status"] == 400
    assert store.seed_revisions_for_subject(subject.subject_id) == []


def test_access_and_error_logs_contain_no_subject_values_prompt_bodies_secrets_or_forbidden_fields() -> (
    None
):
    events = []
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        event_logger=events.append,
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    cookie, csrf, _page = _session(app)
    secrets = ("Casey Secret", "private@example.test", "12 Main Street", "prompt body")
    response = asyncio.run(
        _request(
            app,
            "POST",
            "/subjects",
            body=json.dumps({"display_name": secrets[0], "prompt": secrets[-1]}).encode(),
            headers=(
                (b"cookie", cookie),
                (b"x-csrf-token", csrf),
                (b"content-type", b"text/plain"),
            ),
        )
    )
    assert response[0]["status"] == 400
    serialized = json.dumps(events)
    assert events == [
        {"kind": "validation_error", "route": "/subjects", "error_type": "ValueError"}
    ]
    assert not any(
        value in serialized or value.encode() in response[1]["body"] for value in secrets
    )
    assert _safe_route("/runs/private-id/artifacts/secret-file/download") == (
        "/runs/:run_id/artifacts/:artifact_id/download"
    )


def test_workbench_startup_refuses_inmemory_store_and_binds_localhost_by_default() -> None:
    with pytest.raises(RuntimeError, match="InMemoryStore"):
        create_app(
            service=SimpleNamespace(store=InMemoryStore(), config=AppConfig()),
            reader=InMemoryStore(),
            settings=WorkbenchSettings(auth_token="security-token"),
        )
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    assert app is not None
    assert WorkbenchSettings(auth_token="security-token").bind_host == "127.0.0.1"
    with pytest.raises(ValueError, match="localhost"):
        WorkbenchSettings(auth_token="security-token", bind_host="0.0.0.0")
    with pytest.raises(ValueError, match="localhost"):
        serve(application=object(), host="0.0.0.0", port=8765)


def test_no_http_route_or_hidden_parameter_can_request_external_delivery_or_production_promotion() -> (
    None
):
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    cookie, csrf, _page = _session(app)
    headers = (
        (b"cookie", cookie),
        (b"x-csrf-token", csrf),
        (b"content-type", b"application/json"),
    )
    for path in ("/delivery", "/crm", "/promote", "/email", "/push"):
        assert (
            asyncio.run(_request(app, "POST", path, body=b"{}", headers=headers))[0]["status"]
            == 404
        )
    forged = {
        "request": {
            "seed_revision_id": "seed",
            "profile": "low",
            "mode": "full",
            "external_delivery": True,
            "promote_to_production": True,
        },
        "preflight_fingerprint": "0" * 64,
    }
    assert (
        asyncio.run(
            _request(app, "POST", "/queue", body=json.dumps(forged).encode(), headers=headers)
        )[0]["status"]
        == 400
    )


def test_validation_error_contract_preserves_safe_inputs_and_focuses_the_first_invalid_field() -> (
    None
):
    app = create_app(
        service=Service(),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="security-token"),
    )
    cookie, csrf, page = _session(app)
    assert "novalidate" in page
    assert (
        "form.reportValidity()"
        in asyncio.run(_request(app, "GET", "/static/workbench.js"))[1]["body"].decode()
    )
    script = asyncio.run(_request(app, "GET", "/static/workbench.js"))[1]["body"].decode()
    assert "const invalid = form.querySelector(':invalid'); if (invalid) invalid.focus()" in script
    response = asyncio.run(
        _request(
            app,
            "POST",
            "/subjects",
            body=b'{"display_name":"Safe Casey"}',
            headers=(
                (b"cookie", cookie),
                (b"x-csrf-token", csrf),
                (b"content-type", b"application/json"),
            ),
        )
    )[1]["body"].decode()
    assert "Safe form values remain in your browser" in response
    assert "data-focus-error" in response
    assert "Safe Casey" not in response
