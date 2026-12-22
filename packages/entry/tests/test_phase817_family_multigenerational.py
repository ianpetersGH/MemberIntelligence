from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from mip_contracts.first_party import (
    AgeEligibility,
    CanonicalEventKind,
    CanonicalEventRevision,
    CanonicalFamilyRelationshipObservation,
    CanonicalRosterEvent,
    DetectorKind,
    DetectorPolicyVersion,
    DetectorRule,
    FamilyDeclaredBasis,
    FamilyRelationshipClass,
    FirstPartyProvenance,
    LifeStatus,
    OriginClass,
    RosterClass,
    RosterStatus,
    detector_policy_checksum,
)
from mip_contracts.source_chassis import EvidenceScope, canonical_json
from mip_entry.first_party import FirstPartyDetectorEngine

NOW = datetime(2026, 8, 9, 12, tzinfo=UTC)
CHECKSUM = "a" * 64


def _provenance(binding: str, *, production: bool) -> FirstPartyProvenance:
    return FirstPartyProvenance(
        source_id="crm-source",
        evidence_scope=EvidenceScope.production if production else EvidenceScope.fixture,
        origin_class=OriginClass.live if production else OriginClass.synthetic,
        replay_id="replay",
        observation_id=f"observation-{binding}",
        artifact_checksum=CHECKSUM,
        row_ordinal=0,
        source_record_id=f"record-{binding}",
        mapping_id="mapping",
        mapping_version="v1",
        approved_mapping_checksum=CHECKSUM,
        binding_id=binding,
        binding_version="v1",
        binding_checksum=CHECKSUM,
        canonical_schema_version="v1",
        history_complete=True,
        mapping_approved_at=NOW - timedelta(days=2),
        binding_approved_at=NOW - timedelta(days=2),
        effective_at=NOW - timedelta(days=1),
        applied_at=NOW - timedelta(hours=1),
        content_checksum=CHECKSUM,
    )


def _revision(body, event_id: str, binding: str, *, production: bool = False, at=NOW):
    provenance = _provenance(binding, production=production).model_copy(
        update={"effective_at": at, "applied_at": at}
    )
    checksum = hashlib.sha256(canonical_json(body.model_dump(mode="json")).encode()).hexdigest()
    return CanonicalEventRevision(
        revision_id=f"revision-{event_id}-{at.timestamp()}",
        event_id=event_id,
        body=body,
        provenance=provenance,
        effective_at=at,
        applied_at=at,
        content_checksum=checksum,
    )


def _history(*, age: AgeEligibility, production: bool = False, at: datetime = NOW):
    relationship = _revision(
        CanonicalFamilyRelationshipObservation(
            logical_source_event_key="family-1",
            effective_at=at,
            relationship_key="parent-child",
            subject_node_id="parent",
            related_subject_node_id="child",
            relationship_class=FamilyRelationshipClass.parent_of,
            related_age_eligibility=age,
            declared_basis=FamilyDeclaredBasis.source_explicit_link,
        ),
        "family-event",
        "family-binding",
        production=production,
        at=at,
    )
    parent = _revision(
        CanonicalRosterEvent(
            logical_source_event_key="parent-roster",
            effective_at=at,
            subject_node_id="parent",
            roster_class=RosterClass.member,
            roster_status=RosterStatus.active,
            age_eligibility=AgeEligibility.adult,
            life_status=LifeStatus.living,
            age_band="45_54",
        ),
        "parent-roster-event",
        "roster-binding",
        production=production,
        at=at,
    )
    child = _revision(
        CanonicalRosterEvent(
            logical_source_event_key="child-roster",
            effective_at=at,
            subject_node_id="child",
            roster_class=RosterClass.prospect,
            roster_status=RosterStatus.active,
            age_eligibility=age,
            life_status=LifeStatus.living,
            age_band="18_24" if age is AgeEligibility.adult else "13_17",
        ),
        "child-roster-event",
        "roster-binding",
        production=production,
        at=at,
    )
    return relationship, parent, child


def _policy(*, mapped: bool = True) -> DetectorPolicyVersion:
    rule = DetectorRule(
        detector=DetectorKind.succession,
        required_event_kinds=(
            CanonicalEventKind.family_relationship,
            CanonicalEventKind.crm_roster,
        ),
        approved_binding_ids=("family-binding", "roster-binding"),
        history_window_days=3650,
        complete_history_required=True,
        entry_strength=0.8,
        cooldown_seconds=86400,
        minimum_count=1,
        normalization_rule="none",
        eligibility_age_bands=("18_24",) if mapped else (),
        eligibility_mapping_ref="fixture-junior-map-v1" if mapped else None,
    )
    candidate = DetectorPolicyVersion(
        version="phase817-fixture-v1",
        policy_checksum="0" * 64,
        applied_config_checksum="b" * 64,
        rules=(rule,),
        stronger_entry_order=(DetectorKind.succession,),
        created_at=NOW - timedelta(days=3),
    )
    return candidate.model_copy(update={"policy_checksum": detector_policy_checksum(candidate)})


def test_succession_detector_fires_only_on_adults_with_an_approved_eligibility_mapping() -> None:
    engine = FirstPartyDetectorEngine(_policy())
    adult, adult_admissions = engine.evaluate(
        _history(age=AgeEligibility.adult), cutoff=NOW, decided_at=NOW
    )
    minor, minor_admissions = engine.evaluate(
        _history(age=AgeEligibility.minor), cutoff=NOW, decided_at=NOW
    )

    assert [row.state.value for row in adult] == ["eligible"]
    assert [row.state.value for row in minor] == ["inert"]
    assert adult_admissions == ()  # Fixture evidence cannot enter the production queue.
    assert minor_admissions == ()


def test_cross_source_succession_evidence_is_held_for_link_review() -> None:
    relationship, parent, child = _history(age=AgeEligibility.adult)
    child = child.model_copy(
        update={"provenance": child.provenance.model_copy(update={"source_id": "roster-source"})}
    )

    decisions, admissions = FirstPartyDetectorEngine(_policy()).evaluate(
        (relationship, parent, child), cutoff=NOW, decided_at=NOW
    )

    assert decisions[0].state.value == "held"
    assert admissions == ()


def test_empty_junior_product_mapping_disables_succession_entirely() -> None:
    decisions, admissions = FirstPartyDetectorEngine(_policy(mapped=False)).evaluate(
        _history(age=AgeEligibility.adult), cutoff=NOW, decided_at=NOW
    )

    assert decisions == ()
    assert admissions == ()


def test_succession_candidate_is_the_adult_childs_household_with_parent_provenance() -> None:
    decisions, admissions = FirstPartyDetectorEngine(_policy()).evaluate(
        _history(age=AgeEligibility.adult, production=True),
        cutoff=NOW,
        decided_at=NOW,
        provisional_households={"child": "first-party-household-child"},
        admit_production=True,
    )

    assert decisions[0].subject_node_id == "child"
    assert admissions[0].provisional_household_id == "first-party-household-child"
    assert "Member-parent parent" in admissions[0].candidate_event.surfaced_by
    assert decisions[0].reason_inputs.relationship_revision_id


def test_child_turning_adult_in_source_data_recomputes_succession_on_apply() -> None:
    minor_at = NOW - timedelta(days=2)
    adult_at = NOW - timedelta(days=1)
    minor_history = _history(age=AgeEligibility.minor, at=minor_at)
    adult_history = _history(age=AgeEligibility.adult, at=adult_at)
    engine = FirstPartyDetectorEngine(_policy())

    before = engine.evaluate(minor_history, cutoff=NOW, decided_at=NOW)[0]
    after = engine.evaluate((*minor_history, *adult_history), cutoff=NOW, decided_at=NOW)[0]

    assert before[0].state.value == "inert"
    assert after[0].state.value == "eligible"
