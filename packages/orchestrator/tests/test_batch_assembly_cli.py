from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from io import StringIO
from types import SimpleNamespace

import pytest
from mip_learning.batches import LabelCandidate

from mip_contracts.first_party import OriginClass
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.learning import TrainingFeature
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorTransition,
    OutcomeAppearance,
    OutcomeAttributionState,
    RateDecision,
    RateDecisionState,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing.conformance import conformance_batch_spec
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.cli import model as model_cli

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _candidate(household: str, label: BehaviorClass) -> LabelCandidate:
    label_at = datetime(2025, 6, 1, tzinfo=UTC)
    appeared_at = datetime(2025, 5, 1, tzinfo=UTC)
    decided_at = datetime(2025, 4, 30, tzinfo=UTC)
    transition = BehaviorTransition(
        transition_id=f"transition-{household}",
        source_id="fixture-crm",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        subject_node_id=f"subject-{household}",
        assignment_id=f"assignment-{household}",
        product_household_id=HouseholdId(household),
        product_person_id=f"person-{household}",
        canonical_event_id=f"event-{household}",
        canonical_revision_id=f"revision-{household}",
        lead_event_id=f"lead-{household}",
        lead_revision_id=f"lead-revision-{household}",
        source_pipeline_class="converted" if label is BehaviorClass.converted else "declined",
        behavior_class=label,
        source_event_at=label_at,
        observed_at=label_at,
        canonical_revision_effective_at=label_at,
        canonical_revision_observed_at=label_at,
        canonical_revision_applied_at=label_at,
        mapping_version="fixture-mapping-v1",
        mapping_checksum="a" * 64,
        provenance_checksum="b" * 64,
        appearance_id=f"appearance-{household}",
        attribution_state=OutcomeAttributionState.attributed,
        interpreted_at=label_at,
        content_checksum="c" * 64,
    )
    appearance = OutcomeAppearance(
        appearance_id=f"appearance-{household}",
        household_id=HouseholdId(household),
        render_id=RenderId("render-cli-fixture"),
        render_checksum="d" * 64,
        section="net_new",
        row_ordinal=0,
        row_checksum="e" * 64,
        delivery_key=f"delivery-{household}",
        rate_decision_id=f"rate-{household}",
        lead_event_id=f"lead-{household}",
        lead_revision_id=f"lead-revision-{household}",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        attribution_eligible=False,
        appeared_at=appeared_at,
        content_checksum="f" * 64,
    )
    decision = RateDecision(
        decision_id=f"rate-{household}",
        source_id="fixture-crm",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        subject_node_id=f"subject-{household}",
        assignment_id=f"assignment-{household}",
        product_household_id=HouseholdId(household),
        product_person_id=f"person-{household}",
        lead_event_id=f"lead-{household}",
        lead_revision_id=f"lead-revision-{household}",
        policy_version="fixture-mapping-v1",
        policy_checksum="1" * 64,
        provenance_checksum="2" * 64,
        source_effective_at=decided_at,
        source_observed_at=decided_at,
        canonical_applied_at=decided_at,
        safety_checksum="3" * 64,
        state=RateDecisionState.surfaced,
        score_id=f"score-{household}",
        model_version="fixture-score-v1",
        reason_input_checksum="4" * 64,
        decided_at=decided_at,
        content_checksum="5" * 64,
    )
    return LabelCandidate(
        transition=transition,
        appearance=appearance,
        rate_decision=decision,
        features=(TrainingFeature(name="capacity", value=0.5, research_contributed=False),),
    )


def _args(spec_path: str) -> argparse.Namespace:
    return argparse.Namespace(
        learn_action="batch",
        spec=spec_path,
        store_scope="fixture",
        claim_token="9" * 64,
        actor="cli-test",
        config=None,
    )


def _setup(monkeypatch: pytest.MonkeyPatch, tmp_path):
    store = InMemoryStore()
    spec = conformance_batch_spec()
    path = tmp_path / "batch-spec.json"
    path.write_text(json.dumps(spec.model_dump(mode="json")), encoding="utf-8")
    rows = [
        _candidate("hh-cli-converted", BehaviorClass.converted),
        _candidate("hh-cli-declined", BehaviorClass.declined),
        _candidate("hh-cli-excluded", BehaviorClass.converted),
    ]
    rows[2] = LabelCandidate(transition=rows[2].transition, appearance=None)
    monkeypatch.setattr(model_cli, "build_foundation", lambda **_: SimpleNamespace(store=store))
    monkeypatch.setattr(model_cli, "_label_candidates", lambda _store, _spec: rows)
    return store, spec, path


def test_batch_cli_persists_and_prints_the_actual_report_with_its_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    store, _, path = _setup(monkeypatch, tmp_path)
    out = StringIO()
    assert model_cli.cmd_learn(_args(str(path)), out) == 0
    document = json.loads(out.getvalue())
    report = document["assembly_report"]
    batch = store.training_batch(document["batch_id"])
    assert batch is not None
    assert report["batch_ref"] == batch.content_checksum
    assert report["admitted_count"] == 2
    assert report["counts_by_reason"]["no_appearance"] == 1
    assert store.batch_assembly_report(report["report_id"]).model_dump(mode="json") == report
    assert store.batch_assembly_report_for_batch(batch.content_checksum) is not None


def test_batch_cli_rolls_back_the_terminal_when_report_persistence_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    store, spec, path = _setup(monkeypatch, tmp_path)
    captured = []

    def fail(report):
        captured.append(report)
        raise RuntimeError("seeded report write failure")

    monkeypatch.setattr(store, "put_batch_assembly_report", fail)
    with pytest.raises(RuntimeError, match="seeded report write failure"):
        model_cli.cmd_learn(_args(str(path)), StringIO())
    report = captured[0]
    assert report.batch_ref is not None
    assert store.training_batch(f"training-batch-{report.batch_ref}") is None
    assert store.outcome_batch_spec(spec.batch_spec_id) is None
