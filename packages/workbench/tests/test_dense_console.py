from __future__ import annotations

import ast
import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from phase61_visual_fixture import render_visual_fixture

from mip_contracts.config import AppConfig
from mip_contracts.enums import EvaluationRunMode, EvaluationRunState
from mip_contracts.evaluation import WorkbenchSystemStatus
from mip_contracts.ids import EvaluationRunId, Money
from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench import WorkbenchSettings, create_app
from mip_workbench.assets import WORKBENCH_CSS, WORKBENCH_JS
from mip_workbench.commands import WorkbenchCommands
from mip_workbench.views import SLOT_EXAMPLES, _history_summary, run_lab


class _Service:
    store = object()
    config = AppConfig()

    def __getattr__(self, name: str):
        raise AssertionError(f"unexpected execution capability: {name}")


async def _request(
    app,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: tuple[tuple[bytes, bytes], ...] = (),
):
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


def _app(reader=None, commands=None):
    reader = reader or InMemoryStore()
    return create_app(
        service=_Service(),
        reader=reader,
        commands=commands,
        settings=WorkbenchSettings(auth_token="phase61-token"),
    )


def _session(app):
    response = asyncio.run(_request(app, "POST", "/login", body=b"token=phase61-token"))
    headers = dict(response[0]["headers"])
    cookie = headers[b"set-cookie"].split(b";", 1)[0]
    body = response[1]["body"].decode()
    csrf = body.split("id='csrf-token' value='", 1)[1].split("'", 1)[0].encode()
    return cookie, csrf, body


def _empty_console(status: WorkbenchSystemStatus | None = None) -> str:
    return run_lab(
        inventory=AppConfig().slot_inventory,
        csrf="csrf",
        status=status
        or WorkbenchSystemStatus(
            schema_version="0029", queued_jobs=0, running_jobs=0, attention_jobs=0
        ),
        history_rows=(),
        history_query={},
        history_next_cursor=None,
        artifact_root="/tmp/evaluations",
    )


def test_phase61_dense_signal_table_renders_every_configured_slot_in_family_order() -> None:
    page = _empty_console()
    inventory = AppConfig().slot_inventory
    assert page.count("class='slot-card'") == len(inventory) == 15
    positions = [page.index(f"data-slot='{spec.slot_name}'") for spec in inventory]
    assert positions == sorted(positions)
    assert [
        match.group(1) for match in re.finditer(r"class='family family-[^']+'[^>]*>([^<]+)", page)
    ] == ["capacity", "engagement", "affinity", "intent", "life stage"]
    assert "<table class='signal-table'>" in page
    assert "<th scope='row'>" in page and "scope='rowgroup'" in page


def test_phase61_every_blank_operator_field_has_approved_example_copy() -> None:
    page = _empty_console()
    approved = (
        "e.g. Alexandra Chen / Chen household",
        "subj_01J8… (only when cloning)",
        "auto after subject save · subj_01J8…",
        "e.g. Compare medium vs high research depth",
        "e.g. High profile improves capacity evidence without identity drift",
        "e.g. Baseline against prompt 12-v1.1; hold seed constant",
        "auto after save · subj_01J8…",
        "e.g. Alexandra Chen",
        "e.g. Brooklyn, NY · town or region",
        "e.g. 45–54",
        "e.g. Michael Chen (optional)",
        "e.g. Founder, Northstar Analytics",
        "auto after revision save · rev_01J…",
        "auto after experiment save · exp_01J… (optional)",
        "run_01J… (required for derived modes)",
        "e.g. aug-2026-r1",
        "e.g. run_01JAH9…",
        "e.g. claude-sonnet-5",
        "e.g. research_r2",
        "e.g. 0.25",
    )
    for example in (*approved, *SLOT_EXAMPLES.values()):
        assert example in page
    for field in re.findall(r"<(?:input|textarea)\b[^>]*>", page):
        if not any(
            marker in field
            for marker in (
                "type='hidden'",
                "type='radio'",
                "type='checkbox'",
                "value='0.70'",
                "type='date'",
            )
        ):
            assert "placeholder=" in field, field


def test_phase61_placeholder_copy_is_never_submitted_or_persisted() -> None:
    store = InMemoryStore()
    app = _app(reader=store, commands=WorkbenchCommands(store=store))
    cookie, csrf, page = _session(app)
    assert "value='e.g. Alexandra Chen / Chen household'" not in page
    response = asyncio.run(
        _request(
            app,
            "POST",
            "/subjects",
            body=b'{"display_name":""}',
            headers=(
                (b"cookie", cookie),
                (b"x-csrf-token", csrf),
                (b"content-type", b"application/json"),
            ),
        )
    )
    assert response[0]["status"] == 400
    assert store.evaluation_subjects == {}
    assert "placeholder" not in re.search(
        r"post\('/subjects',\{display_name:value\(form,'display_name'\)\}\)", WORKBENCH_JS
    ).group(0)


def test_phase61_choice_boolean_and_date_controls_expose_examples_without_fake_values() -> None:
    page = _empty_console()
    assert "<option value='' selected disabled>Select Yes / No</option>" in page
    assert "<option value='' selected disabled>Select…</option>" in page
    assert "type='date'" in page and "aria-describedby='absence-date-example'" in page
    assert "Yes / No · no child details" in page
    assert "value='Yes / No · no child details'" not in page
    assert "sourceRun.disabled=!derived" in WORKBENCH_JS
    assert "sourceRun.required=derived" in WORKBENCH_JS
    assert "sourceRun&&!sourceRun.disabled&&value(form,'source_run_id')" in WORKBENCH_JS


def test_phase61_system_summary_uses_the_same_persisted_projection_as_system_page() -> None:
    status = WorkbenchSystemStatus(
        schema_version="phase61-schema",
        queued_jobs=3,
        running_jobs=1,
        attention_jobs=2,
        active_worker="worker-local-1",
    )

    class Reader(InMemoryStore):
        def workbench_system_status(self):
            return status

    app = _app(reader=Reader())
    cookie, _csrf, shell = _session(app)
    dedicated = asyncio.run(_request(app, "GET", "/system", headers=((b"cookie", cookie),)))[1][
        "body"
    ].decode()
    rail = json.loads(
        asyncio.run(_request(app, "GET", "/rail", headers=((b"cookie", cookie),)))[1]["body"]
    )["system_html"]
    for truth in ("phase61-schema", "worker-local-1", "<dd>3</dd>", "<dd>1</dd>", "<dd>2</dd>"):
        assert truth in shell and truth in dedicated and truth in rail
    assert "zero model, network, delivery, or CRM calls" in dedicated


def test_phase61_history_summary_uses_exact_run_ids_actual_models_and_stable_pagination() -> None:
    created = datetime(2026, 8, 2, 12, 0, tzinfo=UTC)

    def row(run_id: str, label: str, model: str):
        return SimpleNamespace(
            run=SimpleNamespace(
                run_id=EvaluationRunId(run_id),
                seed_revision_id="rev-fixed",
                created_at=created,
                state=EvaluationRunState.completed,
                mode=EvaluationRunMode.full,
                snapshot=SimpleNamespace(profile="medium"),
            ),
            subject_id="subject-fixed",
            subject_label=label,
            actual_models=(model,),
            actual_cost=Money("0.25"),
            possible_cost=Money("0"),
        )

    html = _history_summary(
        rows=(
            row("run-exact-a", "Alexandra", "actual/model-a"),
            row("run-exact-b", "Chen household", "actual/model-b"),
        ),
        query={"profile": "medium"},
        next_cursor=f"{created.isoformat()}|run-exact-b",
    )
    assert "href='/runs/run-exact-a'" in html and "href='/runs/run-exact-b'" in html
    assert "actual/model-a" in html and "actual/model-b" in html
    assert "cursor=" in html and "profile=medium" in html


def test_phase61_active_progress_never_invents_a_percentage_from_stage_ordinal() -> None:
    page = _empty_console(
        WorkbenchSystemStatus(
            schema_version="0029",
            queued_jobs=0,
            running_jobs=1,
            attention_jobs=0,
            active_run_id=EvaluationRunId("run-progress-exact"),
            current_stage="research_r2",
            completed_stage_count=4,
        )
    )
    assert "run-progress-exact" in page
    assert "research r2" in page
    assert "4 completed stages · persisted stage progress" in page
    assert "%" not in re.search(r"<div class='active-run'>.*?</div>", page, re.S).group(0)


def test_phase61_low_medium_and_high_remain_equal_semantic_controls() -> None:
    page = _empty_console()
    controls = re.findall(
        r"<label><input type='radio' name='profile' value='([^']+)'[^>]*><span>([^<]+)</span></label>",
        page,
    )
    assert controls == [("low", "Low"), ("medium", "Medium"), ("high", "High")]
    assert page.count("profile-selector label:has(input:checked)") == 0
    assert "alias" not in page.lower() and "high warning" not in page.lower()


def _relative_luminance(color: str) -> float:
    channels = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [
        value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        for value in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(left: str, right: str) -> float:
    values = sorted((_relative_luminance(left), _relative_luminance(right)), reverse=True)
    return (values[0] + 0.05) / (values[1] + 0.05)


def test_phase61_dark_theme_text_status_and_focus_indicators_meet_wcag_aa_contrast() -> None:
    tokens = dict(re.findall(r"--([\w-]+):(#[0-9a-fA-F]{6})", WORKBENCH_CSS))
    for foreground in (
        "text",
        "muted",
        "subdued",
        "accent",
        "success",
        "warning",
        "danger",
        "focus",
    ):
        assert _contrast(tokens[foreground], tokens["panel"]) >= 4.5, foreground
    assert "outline:2px solid var(--focus)" in WORKBENCH_CSS
    assert "color MUST NOT" not in WORKBENCH_CSS


def test_phase61_dedicated_history_and_system_routes_remain_reachable() -> None:
    app = _app()
    cookie, _csrf, shell = _session(app)
    assert "href='/history'" in shell and "href='/system'" in shell
    for path, heading in (("/history", "<h1>History</h1>"), ("/system", "<h1>System</h1>")):
        response = asyncio.run(_request(app, "GET", path, headers=((b"cookie", cookie),)))
        assert response[0]["status"] == 200
        assert heading in response[1]["body"].decode()


def test_phase61_development_visual_fixture_uses_typed_production_template() -> None:
    page = render_visual_fixture()
    assert "worker-mbp-01" in page
    assert "run_phase61_fixture_01" in page
    assert "Alexandra Chen" in page and "claude" in page
    assert page.count("class='slot-card'") == 15


def test_required_phase61_acceptance_names_exist_exactly_once() -> None:
    required = {
        "test_phase61_run_lab_uses_two_thirds_workspace_and_one_third_operations_rail_at_desktop",
        "test_phase61_dense_signal_table_renders_every_configured_slot_in_family_order",
        "test_phase61_every_blank_operator_field_has_approved_example_copy",
        "test_phase61_placeholder_copy_is_never_submitted_or_persisted",
        "test_phase61_choice_boolean_and_date_controls_expose_examples_without_fake_values",
        "test_phase61_system_summary_uses_the_same_persisted_projection_as_system_page",
        "test_phase61_history_summary_uses_exact_run_ids_actual_models_and_stable_pagination",
        "test_phase61_periodic_refresh_preserves_focus_dirty_values_and_current_preflight",
        "test_phase61_active_progress_never_invents_a_percentage_from_stage_ordinal",
        "test_phase61_low_medium_and_high_remain_equal_semantic_controls",
        "test_phase61_dense_console_is_keyboard_operable_at_desktop_and_narrow_widths",
        "test_phase61_dense_console_has_no_document_overflow_at_supported_breakpoints",
        "test_phase61_dark_theme_text_status_and_focus_indicators_meet_wcag_aa_contrast",
        "test_phase61_dedicated_history_and_system_routes_remain_reachable",
        "test_phase61_composite_page_makes_no_external_asset_or_provider_probe_requests",
    }
    root = Path(__file__).resolve().parents[3]
    counts = {name: 0 for name in required}
    for path in (root / "packages").glob("*/tests/test_*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in counts:
                counts[node.name] += 1
    assert counts == dict.fromkeys(required, 1)
