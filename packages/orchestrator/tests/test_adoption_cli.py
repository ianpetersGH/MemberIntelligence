from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace

import pytest

from mip_contracts.adoption import (
    AcceptanceOutcome,
    CandidateSubjectKind,
    ServiceRegressionSignal,
)
from mip_contracts.testing.conformance.adoption import adoption_chain
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.cli import build_parser
from mip_orchestrator.cli import model as model_cli
from mip_orchestrator.composition import build_adoption_service

NOW = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)


def test_adoption_parsers_have_no_confirmation_argument() -> None:
    parser = build_parser()
    for argv in (
        ["adoption", "status"],
        ["adoption", "decisions", "--candidate", "a" * 64],
        ["adoption", "rollback", "--subject", "engine/v1"],
        ["model", "promote", "a" * 64],
        ["model", "rollback", "--subject", "engine/v1"],
    ):
        parsed = parser.parse_args(argv)
        assert "confirm" not in vars(parsed)

    with pytest.raises(SystemExit):
        parser.parse_args(["adoption", "status", "--confirm", "yes"])


def test_adoption_status_is_a_read_only_subject_kind_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = SimpleNamespace(
        model_dump=lambda mode="json": {
            "subject_kind": "engine_version",
            "subject_key": "engine/v1",
            "version_checksum": "a" * 64,
            "payload_ref": "b" * 64,
            "adopted_by_event_id": "adoption-event-1",
            "sequence": 1,
            "disabled": False,
        }
    )
    calls: list[object] = []
    store = SimpleNamespace(
        adoption_status=lambda kind=None: calls.append(kind) or (status,),
    )
    monkeypatch.setattr(
        model_cli,
        "build_foundation",
        lambda **_: SimpleNamespace(store=store),
    )
    args = argparse.Namespace(
        adoption_action="status",
        subject_kind=CandidateSubjectKind.engine_version.value,
        config=None,
    )
    out = StringIO()
    assert model_cli.cmd_adoption(args, out) == 0
    assert calls == [CandidateSubjectKind.engine_version]
    assert json.loads(out.getvalue())["adoptions"][0]["subject_key"] == "engine/v1"


def test_model_promote_reports_unmet_decision_without_service_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate_ref = "a" * 64
    decision = SimpleNamespace(
        outcome=AcceptanceOutcome.insufficient_evidence,
        unmet=(SimpleNamespace(value="sample_adequacy"),),
        reevaluate_when=SimpleNamespace(
            model_dump=lambda mode="json": {"kind": "new_cohort_rows", "threshold": 1}
        ),
    )
    writes: list[str] = []
    store = SimpleNamespace(
        adoption_candidate=lambda value: None,
        adoption_decisions_for_candidate=lambda value: (writes.append(value) or decision,),
    )
    monkeypatch.setattr(
        model_cli,
        "build_foundation",
        lambda **_: SimpleNamespace(store=store),
    )
    monkeypatch.setattr(
        model_cli,
        "build_adoption_service",
        lambda _store: (_ for _ in ()).throw(AssertionError("promotion must not write")),
    )
    args = argparse.Namespace(
        model_action="promote",
        candidate_version_id=candidate_ref,
        config=None,
    )
    out = StringIO()
    assert model_cli.cmd_model(args, out) == 2
    payload = json.loads(out.getvalue())
    assert payload["outcome"] == "insufficient_evidence"
    assert payload["unmet"] == ["sample_adequacy"]
    assert writes == [candidate_ref]


def test_adoption_decisions_queries_exact_candidate_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate_ref = "c" * 64
    observed: list[str] = []
    decision = SimpleNamespace(model_dump=lambda mode="json": {"outcome": "keep_incumbent"})
    store = SimpleNamespace(
        adoption_candidate=lambda value: None,
        adoption_decisions_for_candidate=lambda value: observed.append(value) or (decision,),
    )
    monkeypatch.setattr(
        model_cli,
        "build_foundation",
        lambda **_: SimpleNamespace(store=store),
    )
    args = argparse.Namespace(adoption_action="decisions", candidate=candidate_ref, config=None)
    out = StringIO()
    assert model_cli.cmd_adoption(args, out) == 0
    assert observed == [candidate_ref]
    assert json.loads(out.getvalue())["candidate_ref"] == candidate_ref


def test_rollback_event_projection_names_the_restored_version() -> None:
    event = SimpleNamespace(
        event_id="adoption-event-rollback",
        kind=SimpleNamespace(value="rollback"),
        sequence=2,
        subject_kind=CandidateSubjectKind.engine_version,
        subject_key="engine/v1",
        prior_version_checksum="b" * 64,
        new_version_checksum="a" * 64,
    )
    out = StringIO()

    model_cli._print_adoption_event(event, out)

    payload = json.loads(out.getvalue())
    assert payload["rollback_target"] == event.new_version_checksum


def test_cli_healthy_rollback_does_not_claim_the_subject_disappeared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SimpleNamespace()
    service = SimpleNamespace(rollback_subject=lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        model_cli,
        "build_foundation",
        lambda **_values: SimpleNamespace(store=store),
    )
    monkeypatch.setattr(model_cli, "build_adoption_service", lambda _store: service)
    out = StringIO()

    assert (
        model_cli.cmd_adoption(
            argparse.Namespace(
                adoption_action="rollback",
                subject="engine/v1",
                subject_kind=None,
                affected_version=None,
                evidence_ref=None,
                config=None,
            ),
            out,
        )
        == 0
    )
    assert "no rollback was required" in out.getvalue()
    assert "no longer live" not in out.getvalue()


def _real_cli_fixture():
    store = InMemoryStore()
    candidate, preregistration, integrity, evaluation, evidence, decision, _ = adoption_chain(
        subject_kind=CandidateSubjectKind.engine_version,
        subject_key="engine/cli",
        payload_ref="a" * 64,
        incumbent_ref="b" * 64,
        seed="cli-integration",
    )
    for writer, record in zip(
        (
            store.put_adoption_candidate,
            store.put_preregistration,
            store.put_integrity_floor_result,
            store.put_evaluation,
            store.put_acceptance_evidence,
            store.put_acceptance_decision,
        ),
        (candidate, preregistration, integrity, evaluation, evidence, decision),
        strict=True,
    ):
        writer(record)

    documents = {
        "a" * 64: {"content_checksum": "a" * 64, "operation": "candidate"},
        "b" * 64: {"content_checksum": "b" * 64, "operation": "incumbent"},
    }
    now = [NOW]

    class Canary:
        def execute(self, **values: object):
            return tuple((unit, "ok") for unit in values["unit_refs"])

    class Regression:
        def observe(self, **_values: object):
            return {
                ServiceRegressionSignal.review_pass_rate: 0.0,
                ServiceRegressionSignal.measured_cost: 1.0,
                ServiceRegressionSignal.latency_p95: 1.0,
                ServiceRegressionSignal.error_rate: 1.0,
            }

    service = build_adoption_service(
        store,
        artifact_readers={CandidateSubjectKind.engine_version: lambda ref: documents.get(ref)},
        canary_executor=Canary(),
        regression_monitor=Regression(),
        clock=lambda: now[0],
    )
    service._evaluator = lambda *_values: decision

    class PassingRunner:
        def run(self, *_args: object, **_kwargs: object):
            return integrity

    service._integrity_runner = PassingRunner()
    return store, service, candidate, preregistration, decision, now


def test_cli_promote_and_rollback_use_the_real_service_and_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, service, candidate, preregistration, decision, now = _real_cli_fixture()
    monkeypatch.setattr(
        model_cli,
        "build_foundation",
        lambda **_values: SimpleNamespace(store=store),
    )
    monkeypatch.setattr(model_cli, "build_adoption_service", lambda _store: service)

    promote_out = StringIO()
    assert (
        model_cli.cmd_model(
            argparse.Namespace(
                model_action="promote",
                candidate_version_id=candidate.candidate_id,
                config=None,
            ),
            promote_out,
        )
        == 0
    )
    assert json.loads(promote_out.getvalue())["kind"] == "promotion"

    service.open_canary(
        decision.decision_id,
        household_refs=tuple(f"household-{index}" for index in range(5)),
        closes_at=NOW + timedelta(hours=1),
    )
    now[0] = NOW + timedelta(hours=2)
    rollback_out = StringIO()
    assert (
        model_cli.cmd_adoption(
            argparse.Namespace(
                adoption_action="rollback",
                subject=candidate.subject_key,
                subject_kind=candidate.subject_kind.value,
                affected_version=candidate.payload_ref,
                evidence_ref=None,
                config=None,
            ),
            rollback_out,
        )
        == 0
    )
    rollback_payload = json.loads(rollback_out.getvalue())
    assert rollback_payload["kind"] == "rollback"
    assert rollback_payload["rollback_target"] == preregistration.incumbent_ref


def _wire_real_cli(monkeypatch: pytest.MonkeyPatch, store: InMemoryStore, service: object) -> None:
    monkeypatch.setattr(
        model_cli,
        "build_foundation",
        lambda **_values: SimpleNamespace(store=store),
    )
    monkeypatch.setattr(model_cli, "build_adoption_service", lambda _store: service)


def _promote_real_cli_fixture(
    monkeypatch: pytest.MonkeyPatch,
):
    store, service, candidate, preregistration, decision, now = _real_cli_fixture()
    _wire_real_cli(monkeypatch, store, service)
    out = StringIO()
    assert (
        model_cli.cmd_model(
            argparse.Namespace(
                model_action="promote",
                candidate_version_id=candidate.candidate_id,
                config=None,
            ),
            out,
        )
        == 0
    )
    return store, service, candidate, preregistration, decision, now


@pytest.mark.parametrize(
    ("subject", "affected_version", "evidence_ref", "expected_text"),
    (
        ("engine/missing", None, None, "subject does not identify one active adoption ledger"),
        ("engine/cli", "f" * 64, None, "affected subject version is no longer live"),
        ("engine/cli", None, "f" * 64, "affected subject evidence does not match"),
    ),
)
def test_cli_rollback_refuses_unknown_or_mismatched_scope_without_a_write(
    monkeypatch: pytest.MonkeyPatch,
    subject: str,
    affected_version: str | None,
    evidence_ref: str | None,
    expected_text: str,
) -> None:
    store, _service, candidate, _preregistration, _decision, _now = _promote_real_cli_fixture(
        monkeypatch
    )
    before = store.adoption_events(candidate.subject_key)
    out = StringIO()

    assert (
        model_cli.cmd_adoption(
            argparse.Namespace(
                adoption_action="rollback",
                subject=subject,
                subject_kind=CandidateSubjectKind.engine_version.value,
                affected_version=affected_version,
                evidence_ref=evidence_ref,
                config=None,
            ),
            out,
        )
        == 2
    )
    assert expected_text in out.getvalue()
    assert store.adoption_events(candidate.subject_key) == before


@pytest.mark.parametrize("open_canary", (False, True))
def test_cli_rollback_reports_unavailable_canary_without_a_write(
    monkeypatch: pytest.MonkeyPatch,
    open_canary: bool,
) -> None:
    store, service, candidate, _preregistration, decision, now = _promote_real_cli_fixture(
        monkeypatch
    )
    if open_canary:
        service.open_canary(
            decision.decision_id,
            household_refs=tuple(f"household-{index}" for index in range(5)),
            closes_at=NOW + timedelta(hours=1),
        )
    before = store.adoption_events(candidate.subject_key)
    out = StringIO()

    assert (
        model_cli.cmd_adoption(
            argparse.Namespace(
                adoption_action="rollback",
                subject=candidate.subject_key,
                subject_kind=candidate.subject_kind.value,
                affected_version=candidate.payload_ref,
                evidence_ref=None,
                config=None,
            ),
            out,
        )
        == 2
    )
    expected = "canary window has not closed" if open_canary else "no canary window yet"
    assert expected in out.getvalue()
    assert store.adoption_events(candidate.subject_key) == before
    assert now[0] == NOW
