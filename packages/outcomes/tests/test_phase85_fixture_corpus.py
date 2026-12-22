"""Executable consumer checks for the Phase 8.5 effect corpus."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mip_contracts.activation import CAPABILITY_REQUIREMENTS, CapabilityKey
from mip_contracts.enums import ActivationState, CapabilityState
from mip_contracts.first_party import OriginClass
from mip_contracts.outcomes import RateDecision, RateDecisionState
from mip_contracts.source_chassis import EvidenceScope

FIXTURE = Path(__file__).parent / "fixtures/phase85_effect_matrix.json"
NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
CHECKSUM = "a" * 64


def _cases() -> list[dict[str, object]]:
    document = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert document["schema_version"] == "phase85-effect-matrix-v1"
    return document["cases"]


def _decision(case: dict[str, object]) -> RateDecision:
    return RateDecision(
        decision_id=str(case["case_id"]),
        source_id="crm-fixture",
        evidence_scope=EvidenceScope(str(case["evidence_scope"])),
        origin_class=OriginClass(str(case["origin_class"])),
        subject_node_id="subject-fixture",
        lead_event_id="event-lead-fixture",
        lead_revision_id="revision-lead-fixture",
        policy_version="phase85-fixture-v1",
        policy_checksum=CHECKSUM,
        provenance_checksum=CHECKSUM,
        source_effective_at=NOW,
        source_observed_at=NOW,
        canonical_applied_at=NOW,
        safety_checksum=CHECKSUM,
        capability_fingerprint=CHECKSUM if bool(case["production_effect"]) else None,
        state=RateDecisionState.surfaced,
        score_id="score-fixture",
        model_version="rate-fixture-v1",
        reason_input_checksum=CHECKSUM,
        production_effect=bool(case["production_effect"]),
        decided_at=NOW,
        content_checksum=CHECKSUM,
    )


def test_effect_corpus_has_eligible_ineligible_and_adversarial_rows() -> None:
    cases = _cases()
    assert {case["case_id"] for case in cases} == {
        "eligible-live-production",
        "ineligible-pending-production",
        "fixture-scope-production-effect-shape-guard",
    }

    for case in cases:
        capability = CapabilityKey.model_validate(case["capability"])
        predicates = case["predicate_results"]
        assert {row["kind"] for row in predicates} == {
            predicate.value
            for predicate in CAPABILITY_REQUIREMENTS[capability.kind][ActivationState.active]
        }
        assert all(row["inspected"] is True for row in predicates)

    eligible = next(case for case in cases if case["case_id"] == "eligible-live-production")
    assert eligible["observed_state"] == CapabilityState.active.value
    assert eligible["evidence_scope"] == EvidenceScope.production.value
    assert eligible["origin_class"] == OriginClass.live.value
    assert all(row["satisfied"] is True for row in eligible["predicate_results"])
    assert eligible["expected_effect_authorized"] is True

    pending = next(case for case in cases if case["case_id"] == "ineligible-pending-production")
    assert pending["observed_state"] == CapabilityState.pending.value
    assert any(row["satisfied"] is False for row in pending["predicate_results"])
    assert pending["expected_effect_authorized"] is False


def test_fixture_scoped_production_effect_is_rejected_by_shape_contract() -> None:
    cases = _cases()
    eligible = next(case for case in cases if case["case_id"] == "eligible-live-production")
    adversarial = next(
        case for case in cases if case["case_id"] == "fixture-scope-production-effect-shape-guard"
    )

    _decision(eligible)
    with pytest.raises(ValueError, match="only a surfaced live production Rate decision"):
        _decision(adversarial)
