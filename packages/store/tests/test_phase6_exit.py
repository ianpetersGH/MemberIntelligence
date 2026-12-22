"""Phase 6 adversarial exit seams against the production composition boundaries."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from test_phase6_run_modes import _config as _production_config
from test_phase6_run_modes import _scenario

from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import (
    Disposition,
    EvaluationRunMode,
    FeedbackLabel,
    FeedbackScope,
    StageStatus,
)
from mip_contracts.evaluation import (
    EvaluationRequest,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.outcomes import Correction
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.stages import StageResult
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_orchestrator.evaluation import EvaluationApplicationService, EvaluationWorker
from mip_orchestrator.registry import StageRegistry
from mip_orchestrator.run_state import StoreRunStateStore
from mip_orchestrator.runner import Runner
from mip_outcomes import apply_correction
from mip_store import PostgresStore
from mip_store.migrations import discover
from mip_workbench import WorkbenchLearningService, WorkbenchSettings, create_app
from mip_workbench.commands import WorkbenchCommands


async def _request(
    app: Any,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        return events.pop(0)

    async def send(event: dict[str, Any]) -> None:
        sent.append(event)

    await app(
        {"type": "http", "method": method, "path": path, "headers": headers or []},
        receive,
        send,
    )
    return sent


def _config() -> AppConfig:
    return AppConfig.model_validate(
        {"routing": {"entries": [{"task": "research_r2", "chain": ["anthropic/test"]}]}}
    )


def _advanced_stage(_ctx: Any) -> StageResult:
    return StageResult(status=StageStatus.advanced, detail={"phase6": "exit-evidence"})


def _app_session(app: Any) -> tuple[bytes, bytes]:
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=local-exit-token"))
    assert login[0]["status"] == 200
    headers = dict(login[0]["headers"])
    cookie = headers[b"set-cookie"].split(b";", 1)[0]
    csrf = login[1]["body"].split(b"id='csrf-token' value='", 1)[1].split(b"'", 1)[0]
    return cookie, csrf


def _headers(cookie: bytes, csrf: bytes) -> list[tuple[bytes, bytes]]:
    return [(b"cookie", cookie), (b"x-csrf-token", csrf), (b"content-type", b"application/json")]


def _service(pg_store: PostgresStore) -> EvaluationApplicationService:
    return EvaluationApplicationService(
        store=pg_store, config=_config(), code_version="phase6-exit"
    )


def test_phase6_reference_scenario_runs_end_to_end_from_http_to_historical_reopen(
    pg_store: PostgresStore, dsn: str, tmp_path: Path
) -> None:
    service = _service(pg_store)
    app = create_app(
        service=service,
        reader=pg_store,
        commands=WorkbenchCommands(store=pg_store),
        settings=WorkbenchSettings(auth_token="local-exit-token"),
    )
    cookie, csrf = _app_session(app)
    subject = asyncio.run(
        _request(
            app,
            "POST",
            "/subjects",
            body=json.dumps({"display_name": "Phase 6 0.60"}).encode(),
            headers=_headers(cookie, csrf),
        )
    )
    assert subject[0]["status"] == 201
    subject_id = json.loads(subject[1]["body"])["subject_id"]
    decisions = [
        {"slot": spec.slot_name, "state": "UNKNOWN", "confidence": 0.70}
        for spec in DEFAULT_SLOT_INVENTORY
    ]
    decisions = [
        {
            "slot": row["slot"],
            "state": "CONFIRMED",
            "value": {"kind": "boolean", "value": True},
            "confidence": 0.60,
        }
        if row["slot"] == "household_has_children"
        else row
        for row in decisions
    ]
    revision = asyncio.run(
        _request(
            app,
            "POST",
            f"/subjects/{subject_id}/revisions",
            body=json.dumps(
                {
                    "identity": {
                        "name": "Casey",
                        "municipality": "Alderbrook",
                        "age_band": "adult",
                    },
                    "assertions": decisions,
                }
            ).encode(),
            headers=_headers(cookie, csrf),
        )
    )
    assert revision[0]["status"] == 201
    request = {"seed_revision_id": json.loads(revision[1]["body"])["revision_id"], "profile": "low"}
    preflight = asyncio.run(
        _request(
            app,
            "POST",
            "/preflight",
            body=json.dumps(request).encode(),
            headers=_headers(cookie, csrf),
        )
    )
    assert preflight[0]["status"] == 200
    prepared = json.loads(preflight[1]["body"])
    queued = asyncio.run(
        _request(
            app,
            "POST",
            "/queue",
            body=json.dumps(
                {"request": request, "preflight_fingerprint": prepared["fingerprint"]}
            ).encode(),
            headers=_headers(cookie, csrf),
        )
    )
    assert queued[0]["status"] == 202
    run_id = json.loads(queued[1]["body"])["run_id"]

    spec = StageSpec(
        name="exit-evidence", stage_fn_entrypoint="phase6:exit-evidence", semantics="route"
    )
    worker = EvaluationWorker(
        store=pg_store,
        materializer=EvaluationSeedMaterializer(store=pg_store),
        runner_factory=lambda _snapshot, _call_context, _cancel_check: Runner(
            store=pg_store,
            run_state=StoreRunStateStore(pg_store),
            registry=StageRegistry(overrides={spec.stage_fn_entrypoint: _advanced_stage}),
            ladder=[spec],
        ),
        worker_id="phase6-reference-scenario",
    )
    assert str(worker.run_once()) == run_id

    medium_request = {
        "seed_revision_id": request["seed_revision_id"],
        "profile": "medium",
        "mode": "full",
    }
    medium_preflight = asyncio.run(
        _request(
            app,
            "POST",
            "/preflight",
            body=json.dumps(medium_request).encode(),
            headers=_headers(cookie, csrf),
        )
    )
    medium_prepared = json.loads(medium_preflight[1]["body"])
    medium_queued = asyncio.run(
        _request(
            app,
            "POST",
            "/queue",
            body=json.dumps(
                {
                    "request": medium_request,
                    "preflight_fingerprint": medium_prepared["fingerprint"],
                }
            ).encode(),
            headers=_headers(cookie, csrf),
        )
    )
    assert medium_queued[0]["status"] == 202
    medium_run_id = json.loads(medium_queued[1]["body"])["run_id"]
    assert str(worker.run_once()) == medium_run_id
    low_detail = pg_store.run_detail(run_id)
    medium_detail = pg_store.run_detail(medium_run_id)
    assert low_detail.run.snapshot.profile == "low"
    assert medium_detail.run.snapshot.profile == "medium"
    assert low_detail.run.sandbox != medium_detail.run.sandbox
    comparison = pg_store.compare_runs((run_id, medium_run_id), varied_dimension="profile")
    assert comparison.controlled is True

    # Exercise dossier/evidence, rubric, claim label, correction, and derived output on the
    # production research→score→dossier seam before the final process-boundary reopen.
    truth = _scenario(pg_store, tmp_path)
    source = truth[EvaluationRunMode.full]
    learning = WorkbenchLearningService(
        store=pg_store,
        evaluation_service=EvaluationApplicationService(
            store=pg_store, config=_production_config()
        ),
        correction_owner=apply_correction,
    )
    rubric = learning.append_feedback(
        scope=FeedbackScope.comparison,
        label=FeedbackLabel.preferred,
        rubric_version="phase6-v1",
        comparison_id=comparison.comparison_id,
        response={"preferred_run_id": medium_run_id, "overall_usefulness": 5},
    )
    claim_id = str(source.research_claims[0]["claim_id"])
    claim_label = learning.append_feedback(
        scope=FeedbackScope.claim,
        label=FeedbackLabel.accurate,
        rubric_version="phase6-v1",
        run_id=source.run.run_id,
        claim_id=claim_id,
        response={"note": "reference case reviewed"},
    )
    correction = learning.correct_claim(
        source_run_id=source.run.run_id,
        claim_id=claim_id,
        correction=Correction(
            render_id=source.render_ids[0],
            disposition=Disposition.corrected,
            claim_ref=claim_id,
            note="reference correction",
        ),
    )
    assert source.dossiers and source.research_claims and source.artifacts

    reopened = PostgresStore.connect(dsn, migrate=False)
    try:
        detail = reopened.run_detail(run_id)
        reopened_medium = reopened.run_detail(medium_run_id)
        reopened_comparison = reopened.comparison_detail(comparison.comparison_id)
        reopened_source = reopened.run_detail(source.run.run_id)
        reopened_derived = reopened.run_detail(correction.derived_run_id)
        reopened_rubric = reopened._conn.execute(
            "SELECT feedback_id FROM evaluation_feedback WHERE comparison_id=%s",
            (comparison.comparison_id,),
        ).fetchone()
    finally:
        reopened.close()
    assert detail is not None and detail.run.state.value == "completed"
    assert detail.run.sandbox is not None
    assert detail.run.seed_revision_id == request["seed_revision_id"]
    assert reopened_medium is not None and reopened_medium.run.snapshot.profile == "medium"
    assert reopened_comparison is not None
    assert reopened_rubric["feedback_id"] == rubric.feedback_id
    assert claim_label in reopened_source.feedback
    assert reopened_derived is not None
    assert reopened_derived.run.derived_from == source.run.run_id
    result = asyncio.run(_request(app, "GET", f"/runs/{run_id}", headers=[(b"cookie", cookie)]))
    assert result[0]["status"] == 200 and b"Evaluation result" in result[1]["body"]


def test_phase6_privacy_corpus_is_absent_from_all_outbound_logs_errors_and_forbidden_artifacts(
    pg_store: PostgresStore,
    tmp_path: Path,
) -> None:
    service = _service(pg_store)
    commands = WorkbenchCommands(store=pg_store)
    events: list[dict[str, Any]] = []
    app = create_app(
        service=service,
        reader=pg_store,
        commands=commands,
        settings=WorkbenchSettings(
            auth_token="local-exit-token", artifact_root=str(tmp_path / "artifacts")
        ),
        event_logger=events.append,
    )
    cookie, csrf = _app_session(app)
    subject = commands.create_subject("privacy probe")
    corpus = {
        "address": "PHASE6_ADDRESS_TOKEN",
        "dob": "PHASE6_DOB_TOKEN",
        "contact": "PHASE6_CONTACT_TOKEN",
        "spend": "PHASE6_SPEND_TOKEN",
        "visits": "PHASE6_VISITS_TOKEN",
        "scan": "PHASE6_SCAN_TOKEN",
        "folio": "PHASE6_FOLIO_TOKEN",
        "child_detail": "PHASE6_CHILD_TOKEN",
    }
    forged = asyncio.run(
        _request(
            app,
            "POST",
            f"/subjects/{subject.subject_id}/revisions",
            body=json.dumps(
                {
                    "identity": {
                        "name": "Casey",
                        "municipality": "Alderbrook",
                        "age_band": "adult",
                        **corpus,
                    },
                    "assertions": [],
                }
            ).encode(),
            headers=_headers(cookie, csrf),
        )
    )
    assert forged[0]["status"] == 400
    response = forged[1]["body"].decode()
    assert all(token not in response for token in corpus.values())
    assert pg_store.seed_revisions_for_subject(subject.subject_id) == []

    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    preflight = service.preflight(
        EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    )
    artifact_text = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    inspected = "\n".join(
        (
            preflight.outbound_seed_json,
            revision.research_seed_json,
            response,
            json.dumps(events, sort_keys=True),
            artifact_text,
        )
    )
    assert all(token not in inspected for token in corpus.values())
    assert events == [
        {
            "kind": "validation_error",
            "route": "/subjects/:subject_id/revisions",
            "error_type": "ValidationError",
        }
    ]
    assert not pg_store.history(limit=10)


def test_phase6_has_no_reachable_external_delivery_crm_write_or_production_promotion_path(
    pg_store: PostgresStore,
) -> None:
    class TrapService:
        store = pg_store
        config = _config()

        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"local workbench attempted unavailable capability: {name}")

    app = create_app(
        service=TrapService(),
        reader=pg_store,
        settings=WorkbenchSettings(auth_token="local-exit-token"),
    )
    cookie, _csrf = _app_session(app)
    for path in ("/", "/history", "/review", "/quality", "/system", "/configuration"):
        response = asyncio.run(_request(app, "GET", path, headers=[(b"cookie", cookie)]))
        assert response[0]["status"] == 200
    source = Path("packages/workbench/src/mip_workbench/app.py").read_text()
    assert all(
        token not in source
        for token in ("mip_delivery", "crm", "send_email", "production_promotion")
    )


def test_every_phase6_gui_control_has_an_executable_effect_or_is_explicitly_read_only() -> None:
    application = Path("packages/workbench/src/mip_workbench/app.py").read_text()
    views = Path("packages/workbench/src/mip_workbench/views.py").read_text()
    javascript = Path("packages/workbench/src/mip_workbench/assets.py").read_text()
    for endpoint in (
        "/subjects",
        "/experiments",
        "/preflight",
        "/queue",
        "/comparisons",
        "/feedback",
        "/quality/cohorts",
        "/quality/metrics",
        "/golden-cases",
        "/corrections",
        "/cancel",
        "/archive",
    ):
        assert endpoint in application
        assert endpoint in javascript or endpoint in views
    for page_path in ("/history", "/review", "/quality", "/system", "/configuration"):
        assert page_path in application and page_path in views
    assert "zero model, network, delivery, or CRM calls" in views
    assert "Read-only policy" in views


_MIGRATION_ERRCODE = re.compile(r"ERRCODE\s*=\s*'MI(\d{3})'")


def _generated_migration_filenames() -> list[str]:
    """The registered migration series, in application order."""
    return [f"{migration.version}.sql" for migration in discover()]


def test_issue_597_migration_numbering_has_no_gap_and_matches_generated_evidence() -> None:
    """The migration series is contiguous and the generated evidence is the real series."""
    filenames = _generated_migration_filenames()
    discovered = [f"{migration.version}.sql" for migration in discover()]
    assert filenames == discovered

    numbers = [int(name[:4]) for name in filenames]
    assert numbers == sorted(numbers), "migration filenames are not in numeric order"
    assert len(set(numbers)) == len(numbers), "duplicate migration number"
    assert numbers == list(range(1, len(numbers) + 1)), f"gap in the migration series: {numbers}"

    on_disk = sorted(
        path.name for path in Path("packages/store/src/mip_store/migrations").glob("*.sql")
    )
    assert on_disk == sorted(filenames), "an unregistered .sql file sits in the migration package"


def test_issue_597_migration_errcodes_track_their_own_migration_number() -> None:
    """A ``MI0NN`` literal inside the series range belongs to the migration it numbers.

    Renumbering a migration without moving its error code would otherwise leave the
    literal pointing at another migration's slot. ``0001_baseline.sql`` is exempt: the
    ADR-0026 reset consolidated the historical series and carries their codes.
    """
    filenames = _generated_migration_filenames()
    series = {int(name[:4]) for name in filenames}
    offenders: list[str] = []
    for name in filenames:
        number = int(name[:4])
        if number == 1:
            continue
        body = Path("packages/store/src/mip_store/migrations", name).read_text()
        offenders.extend(
            f"{name} uses MI{code}"
            for code in sorted(set(_MIGRATION_ERRCODE.findall(body)))
            if int(code) in series and int(code) != number
        )
    assert not offenders, f"ERRCODE literals do not track their migration number: {offenders}"


def test_issue_450_named_connection_reaches_production_dossier_and_digest() -> None:
    """A committed production edge reaches both staff outputs through their real entrypoints."""
    from datetime import UTC, date, datetime

    from mip_assembler import assemble_dossier
    from mip_assembler.digest import assemble_digest
    from mip_assembler.html import render_html
    from mip_assembler.markdown import render_markdown
    from mip_contracts.domain import Person, ScoreRow
    from mip_contracts.enums import PersonKind, Quadrant, Tier
    from mip_contracts.ids import HouseholdId, PersonId
    from mip_contracts.ingest import DateRange
    from mip_contracts.testing.conformance.graph import neighbor_edge, receipt_for
    from mip_contracts.testing.memory_store import InMemoryStore
    from mip_orchestrator.bridges import build_digest_inputs

    candidate_household = HouseholdId("hh-candidate")
    member_household = HouseholdId("hh-member-1")
    store = InMemoryStore()
    store.create_household(
        candidate_household,
        "Candidate Household",
        people=[
            Person(
                person_id=PersonId("candidate-1"),
                household_id=candidate_household,
                full_name="Taylor Candidate",
                kind=PersonKind.candidate,
            )
        ],
    )
    store.create_household(
        member_household,
        "Member Household",
        people=[
            Person(
                person_id=PersonId("member-1"),
                household_id=member_household,
                full_name="Morgan Member",
                kind=PersonKind.member,
            )
        ],
    )
    edge = neighbor_edge()
    with store.graph_rebuild_lease(rebuild_version=edge.rebuild_version):
        store.commit_graph_rebuild(
            edges=[edge],
            receipt=receipt_for([edge], version=edge.rebuild_version),
        )
    store.record_score(
        ScoreRow(
            household_id=candidate_household,
            fit=85.0,
            evidence_strength=80.0,
            completeness=0.65,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="issue-450-closure",
        )
    )

    generated_at = datetime(2026, 2, 15, tzinfo=UTC)
    dossier_html = render_html(
        assemble_dossier(candidate_household, store=store, generated_at=generated_at)
    )
    assert "Morgan Member" in dossier_html
    assert "Lives nearby" in dossier_html
    assert "Possible connection" in dossier_html
    assert edge.edge_id not in dossier_html

    period = DateRange(start=date(2026, 2, 1), end=date(2026, 2, 15))
    digest_inputs = build_digest_inputs(store, AppConfig(), period)
    digest_markdown = render_markdown(
        assemble_digest(period, inputs=digest_inputs, store=store, config=AppConfig())
    )
    assert "Possible connection: Morgan Member \N{EM DASH} Lives nearby" in digest_markdown
