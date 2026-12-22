"""ADR-0021 contract invariants (issues #250 and #258).

These are the rails that make a repeatable evidence layer safe to add next to a singleton
scoring projection. Each one is stated as an *unrepresentable state* rather than as a rule
a caller is asked to follow, because the whole reason #250 exists is that the previous
model relied on the mapper to be careful and it was not enough.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EVIDENCE_ATTACHMENT_REASONS,
    NON_SUBJECT_ATTRIBUTIONS,
    EvidenceRecordKind,
    EvidenceResolutionState,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    content_equal,
    evidence_record_id,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.research import ResearchClaim

HH = HouseholdId("hh-evidence")
RUN = RunId("run-evidence")


def _record(**overrides):
    fields = {
        "household_id": HH,
        "run_id": RUN,
        "claim_id": ClaimId("claim-1"),
        "category": ClaimCategory.career,
        "claim": "A 2019 filing lists him as a director of the operating company.",
        "source_url": "https://www.sec.gov/Archives/edgar/data/1/2.htm",
        "source_date": date(2019, 4, 1),
        "date_status": DateStatus.dated,
        "state": ResearchClaimState.CONFIRMED,
        "confidence": ClaimConfidence.medium,
        "attachment_reason": "no_open_slot_for_category",
    }
    fields.update(overrides)
    return new_evidence_record(**fields)


def test_record_identity_is_derived_and_stable() -> None:
    """Re-mapping the same claim of the same run yields one identity, not two rows."""
    assert _record().record_id == _record().record_id
    assert _record().record_id != _record(claim_id=ClaimId("claim-2")).record_id
    assert _record().record_id == evidence_record_id(HH, RUN, ClaimId("claim-1"))
    assert _record().record_id.startswith("evidence-")


def test_a_record_can_never_be_constructed_scoring_eligible() -> None:
    """Promoting evidence into the score is issue #259's decision, not a producer's.

    The member exists in the vocabulary so the taxonomy can *name* the 1-of-101 Issue #239
    claim that wants a canonical slot. Naming it is not the same as being able to write it.
    """
    with pytest.raises(ValidationError, match="issue #259"):
        _record().model_validate(
            _record().model_dump()
            | {"scoring_eligibility": EvidenceScoringEligibility.scoring_candidate.value}
        )


def test_a_contradicted_claim_cannot_present_as_support() -> None:
    """#258: an unresolved conflict must not be laundered into current or historical fact."""
    contradicted = _record(state=ResearchClaimState.CONTRADICTED)
    assert contradicted.temporal_status is EvidenceTemporalStatus.contradicted
    assert contradicted.is_current is False
    with pytest.raises(ValidationError, match="temporal_status='contradicted'"):
        contradicted.model_validate(
            contradicted.model_dump() | {"temporal_status": EvidenceTemporalStatus.current.value}
        )


def test_a_dated_source_does_not_become_current_by_default() -> None:
    """ "Historical roles must not be presented as current" starts here (epic #260).

    The mapper has a publication date, not a statement about the present. Defaulting to
    ``unknown`` is what stops a 2019 directorship from reading as today's job.
    """
    assert _record().temporal_status is EvidenceTemporalStatus.unknown
    undated = _record(source_date=None, date_status=DateStatus.undated)
    assert undated.temporal_status is EvidenceTemporalStatus.undated


def test_a_qualifier_must_name_what_it_constrains() -> None:
    """#258: "terms were not disclosed" is a constraint, never a standalone proposition."""
    base = _record()
    with pytest.raises(ValidationError, match="must name the record it constrains"):
        base.model_validate(base.model_dump() | {"record_kind": EvidenceRecordKind.qualifier.value})
    with pytest.raises(ValidationError, match="qualifies_record_id"):
        base.model_validate(
            base.model_dump()
            | {"qualifies_record_id": evidence_record_id(HH, RUN, ClaimId("claim-other"))}
        )


def test_a_resolution_must_show_its_work_and_a_model_is_not_a_human() -> None:
    """#258: "resolved" without a rationale is indistinguishable from data loss."""
    base = _record().model_dump()
    with pytest.raises(ValidationError, match="resolution_rationale"):
        _record().model_validate(
            base | {"resolution_state": EvidenceResolutionState.resolved_by_time.value}
        )
    with pytest.raises(ValidationError, match="named human"):
        _record().model_validate(
            base
            | {
                "resolution_state": EvidenceResolutionState.human_dispositioned.value,
                "resolution_rationale": "The operator confirmed the succession filing.",
                "resolution_version": 1,
            }
        )
    resolved = _record().model_validate(
        base
        | {
            "resolution_state": EvidenceResolutionState.resolved_by_time.value,
            "resolution_rationale": "The dated 8-K supersedes the undated bio page.",
            "resolution_version": 1,
        }
    )
    assert resolved.resolution_version == 1


def test_an_unresolved_record_cannot_carry_a_rationale() -> None:
    """The audit trail says what happened; claiming both states misstates it."""
    with pytest.raises(ValidationError, match="unresolved record carries no rationale"):
        _record().model_validate(
            _record().model_dump() | {"resolution_rationale": "decided offline"}
        )


def test_a_record_may_carry_contact_detail_in_prose() -> None:
    record = _record(claim="He can be reached at 202-555-0142 in Alderbrook.")
    assert "202-555-0142" in record.claim


def test_a_record_may_carry_a_street_address() -> None:
    """ADR-0029: a recorded residence is public-record evidence, not a contact detail."""
    record = _record(claim="He lives at 14 Mill Street in Alderbrook.")
    assert record.claim == "He lives at 14 Mill Street in Alderbrook."


def test_the_attachment_reason_vocabulary_is_closed() -> None:
    """The reviewer loop reads these strings back; an ad-hoc string is unreadable."""
    assert set(EVIDENCE_ATTACHMENT_REASONS) == {
        "no_open_slot_for_category",
        # Additive, issue #280: a subject-specific slot named by a claim that identifies a
        # relative and not the subject. The record is retained; it resolves nothing.
        "claim_attributes_to_relative_not_subject",
        # Additive, issue #252: the two remaining #251 retention reasons, representable so
        # a record can name why it was kept. No producer writes either one — the mapper
        # still quarantines both, and routing them is ADR-0021 §7's owed matcher slice.
        "category_ambiguous_without_slot",
        "named_slot_semantic_mismatch",
        # Additive, issue #256. The first is the mapper's only new *routing* reason since
        # ADR-0021: a category that maps to no slot **by design** — education — so the
        # absence is not a defect in the claim and quarantining it would discard sourced
        # evidence for conforming to the design. Deliberately distinct from
        # `category_ambiguous_without_slot`, where a slot exists and the producer named
        # none. The second is §3.2's identity rail: an education claim whose source does
        # not tie the schooling to this profiled adult is retained, household-attached and
        # naming nobody, rather than being accepted onto a profile or thrown away.
        "category_has_no_canonical_slot",
        "education_identity_not_anchored_to_profile",
        # Issue #525 B6: retrieval evidence is admitted only after the exact linked rerun
        # confirms the profile, then remains structurally non-scoring and slot-free.
        "retrieval_supporting_evidence",
        # Issue #598 S2: private, source-bound note context has no canonical slot and
        # cannot score through the generic evidence path.
        "sourced_staff_note_context",
    }
    with pytest.raises(ValidationError, match="unknown attachment_reason"):
        _record(attachment_reason="seemed_useful")


def test_related_party_attributions_are_never_subject_attributed() -> None:
    """Firm, fund, foundation, spouse, parent and adult-child evidence stays theirs."""
    for attribution in NON_SUBJECT_ATTRIBUTIONS:
        assert _record(subject_attribution=attribution).is_subject_attributed is False
    assert (
        _record(subject_attribution=EvidenceSubjectAttribution.primary_person).is_subject_attributed
        is True
    )


def test_a_record_is_frozen_and_content_equality_ignores_the_append_stamp() -> None:
    """Append-only in the type, and re-append comparison that a store stamp cannot break."""
    record = _record()
    with pytest.raises(ValidationError):
        record.claim = "something else"  # type: ignore[misc]
    stamped = record.model_copy(update={"recorded_at": datetime(2026, 8, 14, tzinfo=UTC)})
    assert content_equal(record, stamped)
    assert record != stamped
    assert not content_equal(record, record.model_copy(update={"claim": "different"}))


def test_a_claim_cannot_be_both_mapped_and_retained() -> None:
    """The two layers stay separate on the claim as well as in the store (ADR-0021)."""
    fields = {
        "claim_id": ClaimId("claim-1"),
        "run_id": RUN,
        "category": ClaimCategory.career,
        "state": ResearchClaimState.CONFIRMED,
        "claim": "A 2019 filing lists him as a director.",
        "source_url": "https://example.org/a",
        "source_date": date(2019, 4, 1),
        "date_status": DateStatus.dated,
        "confidence": ClaimConfidence.medium,
        "evidence_record_id": evidence_record_id(HH, RUN, ClaimId("claim-1")),
    }
    with pytest.raises(ValidationError, match="two layers are separate"):
        ResearchClaim(**fields, mapped_slot="exec_or_founder_role")
    with pytest.raises(ValidationError, match="retained claim is not quarantined"):
        ResearchClaim(**fields, quarantine_reason="no_open_slot_for_category")
    retained = ResearchClaim(**fields)
    assert retained.mapped_slot is None
