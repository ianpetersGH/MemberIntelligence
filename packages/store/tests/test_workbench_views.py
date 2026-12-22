"""Phase 6.7 HTTP views over exact PostgreSQL run-scoped read models."""

from __future__ import annotations

import asyncio
import hashlib
import json

from test_evaluation_modes import _config, _scenario

from mip_contracts.enums import Disposition, EvaluationRunMode
from mip_orchestrator.evaluation import EvaluationApplicationService
from mip_outcomes import apply_correction
from mip_store import PostgresStore
from mip_workbench import WorkbenchLearningService, WorkbenchSettings, create_app


async def _request(app, method: str, path: str, *, body: bytes = b"", headers=()):
    sent = []
    query = b""
    if "?" in path:
        path, raw_query = path.split("?", 1)
        query = raw_query.encode()
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return events.pop(0)

    async def send(event):
        sent.append(event)

    await app(
        {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query,
            "headers": list(headers),
        },
        receive,
        send,
    )
    return sent


def _application(pg_store: PostgresStore, tmp_path):
    config = _config()
    service = EvaluationApplicationService(store=pg_store, config=config)
    learning = WorkbenchLearningService(
        store=pg_store, evaluation_service=service, correction_owner=apply_correction
    )
    app = create_app(
        service=service,
        reader=pg_store,
        learning=learning,
        settings=WorkbenchSettings(auth_token="view-token", artifact_root=str(tmp_path)),
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=view-token"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    html = login[1]["body"].decode()
    csrf = html.split("id='csrf-token' value='", 1)[1].split("'", 1)[0].encode()
    return (
        app,
        learning,
        ((b"cookie", cookie), (b"x-csrf-token", csrf), (b"content-type", b"application/json")),
    )


def test_completed_result_shows_dossier_evidence_score_trace_gates_calls_models_cost_and_feedback(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    app, learning, headers = _application(pg_store, tmp_path)
    learning.append_feedback(
        scope="run",
        label="accurate",
        rubric_version="phase6-v1",
        run_id=full.run.run_id,
        response={"overall_usefulness": 5},
    )
    response = asyncio.run(_request(app, "GET", f"/runs/{full.run.run_id}", headers=headers))
    body = response[1]["body"].decode()
    for text in (
        "Dossier",
        "Evidence lineage",
        "Score and reasons",
        "Identity and gates",
        "Trace and cost",
        "Provider attempts and actual models",
        "Actual cost",
        "Possible cost",
        "Human feedback",
        "accurate",
    ):
        assert text in body
    assert "producer/research" in body and "review/render" in body


def test_evidence_lineage_traces_a_sentence_to_source_review_and_provider_attempt(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    app, _learning, headers = _application(pg_store, tmp_path)
    body = asyncio.run(_request(app, "GET", f"/runs/{full.run.run_id}", headers=headers))[1][
        "body"
    ].decode()
    claim = full.research_claims[0]
    assert str(claim["claim_id"]) in body
    assert str(claim["source_url"]) in body
    assert str(claim["run_id"]) in body
    assert all(str(call.call_id) in body for call in full.calls)
    assert "research/render review" in body


def test_history_row_reopens_the_same_immutable_snapshot_and_local_artifact(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    app, _learning, headers = _application(pg_store, tmp_path)
    history = asyncio.run(_request(app, "GET", "/history", headers=headers))[1]["body"].decode()
    assert f"/runs/{full.run.run_id}" in history
    result = asyncio.run(_request(app, "GET", f"/runs/{full.run.run_id}", headers=headers))[1][
        "body"
    ].decode()
    assert full.run.snapshot.config_hash in result
    assert all(artifact.artifact_id in result for artifact in full.artifacts)


def test_compare_aligns_sections_and_never_crosses_run_boundaries(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    details = _scenario(pg_store, tmp_path)
    left, right = details[EvaluationRunMode.full], details[EvaluationRunMode.replicate]
    app, learning, headers = _application(pg_store, tmp_path)
    comparison = learning.compare((left.run.run_id, right.run.run_id), varied_dimension="cache")
    body = asyncio.run(
        _request(app, "GET", f"/compare/{comparison.comparison_id}", headers=headers)
    )[1]["body"].decode()
    for label in (
        "Dossier",
        "Claims",
        "Slots",
        "Score",
        "Gates",
        "Actual routes",
        "Cost",
        "Feedback",
    ):
        assert f">{label}<" in body
    assert str(left.run.run_id) in body and str(right.run.run_id) in body
    assert all(
        artifact.run_id == run.run.run_id for run in (left, right) for artifact in run.artifacts
    )


def test_compare_rubric_appends_feedback_and_preserves_prior_answers(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    details = _scenario(pg_store, tmp_path)
    runs = (
        details[EvaluationRunMode.full].run.run_id,
        details[EvaluationRunMode.replicate].run.run_id,
    )
    app, learning, headers = _application(pg_store, tmp_path)
    comparison = learning.compare(runs, varied_dimension="cache")
    first_payload = {
        "scope": "comparison",
        "label": "preferred",
        "rubric_version": "phase6-v1",
        "comparison_id": str(comparison.comparison_id),
        "response": {"preferred_run_id": str(runs[0]), "overall_usefulness": 4},
    }
    first = asyncio.run(
        _request(app, "POST", "/feedback", body=json.dumps(first_payload).encode(), headers=headers)
    )
    first_record = json.loads(first[1]["body"])
    second_payload = {
        **first_payload,
        "response": {"preferred_run_id": str(runs[1]), "overall_usefulness": 5},
        "supersedes": first_record["feedback_id"],
    }
    second = asyncio.run(
        _request(
            app, "POST", "/feedback", body=json.dumps(second_payload).encode(), headers=headers
        )
    )
    assert second[0]["status"] == 201
    rows = pg_store._conn.execute(
        "SELECT response,supersedes FROM evaluation_feedback ORDER BY created_at,feedback_id"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0]["response"]["preferred_run_id"] == runs[0]
    assert rows[1]["supersedes"] == first_record["feedback_id"]


def test_review_queue_correction_uses_the_existing_correction_api_and_links_derived_output(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    app, _learning, headers = _application(pg_store, tmp_path)
    claim_id = str(full.research_claims[0]["claim_id"])
    payload = {
        "run_id": str(full.run.run_id),
        "claim_id": claim_id,
        "correction": {
            "render_id": str(full.render_ids[0]),
            "disposition": Disposition.corrected.value,
            "claim_ref": claim_id,
            "note": "HTTP correction",
        },
    }
    response = asyncio.run(
        _request(app, "POST", "/corrections", body=json.dumps(payload).encode(), headers=headers)
    )
    link = json.loads(response[1]["body"])
    assert response[0]["status"] == 201 and link["derived_run_id"]
    assert (
        pg_store._conn.execute(
            "SELECT count(*) AS n FROM outreach_log WHERE render_id=%s", (full.render_ids[0],)
        ).fetchone()["n"]
        == 1
    )
    derived = pg_store.run_detail(link["derived_run_id"])
    assert derived.run.derived_from == full.run.run_id


def test_quality_view_displays_exact_cohort_denominators_and_separates_human_from_model_review(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    details = _scenario(pg_store, tmp_path)
    selected = (
        details[EvaluationRunMode.full].run.run_id,
        details[EvaluationRunMode.replay].run.run_id,
    )
    app, learning, headers = _application(pg_store, tmp_path)
    cohort = learning.create_quality_cohort(name="exact UI cohort", run_ids=selected)
    learning.append_feedback(
        scope="run",
        label="accurate",
        rubric_version="phase6-v1",
        run_id=selected[0],
        response={"overall_usefulness": 5},
    )
    metric = learning.persist_quality_metric(cohort.cohort_id)
    body = asyncio.run(
        _request(app, "GET", f"/quality?cohort_id={cohort.cohort_id}", headers=headers)
    )[1]["body"].decode()
    assert f"Persisted denominator</dt><dd>{metric.denominator}" in body
    assert f"Current human responses</dt><dd>{metric.human_feedback_count}" in body
    assert "Model and adversarial reviews never count" in body
    assert metric.denominator == 2 and metric.human_feedback_count == 1


def test_system_view_makes_zero_model_network_delivery_or_crm_calls(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    class Reader:
        def workbench_system_status(self):
            return pg_store.workbench_system_status()

        def __getattr__(self, name):
            if name in {"complete", "search", "send", "push", "write_crm", "sync_outcomes"}:
                raise AssertionError(f"System resolved forbidden collaborator {name}")
            return getattr(pg_store, name)

    service = EvaluationApplicationService(store=pg_store, config=_config())
    app = create_app(
        service=service, reader=Reader(), settings=WorkbenchSettings(auth_token="system-token")
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=system-token"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    response = asyncio.run(_request(app, "GET", "/system", headers=((b"cookie", cookie),)))
    assert response[0]["status"] == 200
    assert b"zero model, network, delivery, or CRM calls" in response[1]["body"]


def test_system_view_reports_missing_optional_feeds_as_unavailable_not_live(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    app, _learning, headers = _application(pg_store, tmp_path)
    body = asyncio.run(_request(app, "GET", "/system", headers=headers))[1]["body"].decode()
    assert "optional CRM read feed" in body and "optional public event feed" in body
    assert body.count("Unavailable") >= 2
    assert "Live" not in body


def test_local_download_checksum_matches_the_persisted_artifact_and_is_audited(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    artifact = next(row for row in full.artifacts if row.location)
    app, _learning, headers = _application(pg_store, tmp_path)
    response = asyncio.run(
        _request(
            app,
            "GET",
            f"/runs/{full.run.run_id}/artifacts/{artifact.artifact_id}/download",
            headers=headers,
        )
    )
    payload = response[1]["body"]
    returned = dict(response[0]["headers"])[b"x-content-sha256"].decode()
    assert response[0]["status"] == 200
    assert hashlib.sha256(payload).hexdigest() == returned == artifact.checksum
    audit_id = f"{full.run.run_id}:{artifact.artifact_id}"
    assert pg_store.audit_for("evaluation_artifact", audit_id)[-1].action == "local_download"
