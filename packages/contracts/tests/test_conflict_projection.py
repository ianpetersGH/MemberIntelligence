"""The conflict-set projection (ADR-0021 §6, §9; issues #250 and #258).

The corpus below is an invented example: two dated sources disagreeing about how many garages
Pinwheel Garages operated at acquisition. The properties
asserted here are the ones a rendering surface would otherwise be free to break quietly:
nothing is netted, one record is not a conflict, and a resolution is read rather than
inferred.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.conflict_projection import (
    conflict_sets,
    proposition_group_sizes,
    uncontested,
    unresolved_conflict_sets,
)
from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceResolutionState,
    evidence_record_id,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, RunId

HH = HouseholdId("hh-conflict")
RUN = RunId("run-conflict")

SCALE = "proposition-pinwheel-garages-scale-at-acquisition"
SUCCESSION = "proposition-larkmoor-coo-succession"


def _record(claim_id: str, **overrides) -> EvidenceRecord:
    fields: dict[str, object] = {
        "household_id": HH,
        "run_id": RUN,
        "claim_id": ClaimId(claim_id),
        "category": ClaimCategory.career,
        "claim": "A trade profile puts the chain at 41 garages when it was acquired.",
        "source_url": f"https://example.org/{claim_id}",
        "source_date": date(2026, 2, 1),
        "date_status": DateStatus.dated,
        "state": ResearchClaimState.CONFIRMED,
        "confidence": ClaimConfidence.medium,
        "candidate_slot": "liquidity_event",
        "attachment_reason": "no_open_slot_for_category",
        "recorded_at": datetime(2026, 3, 1, 12, tzinfo=UTC),
    }
    updates = {key: overrides.pop(key) for key in list(overrides) if key in fields}
    fields.update(updates)
    record = new_evidence_record(**fields)  # type: ignore[arg-type]
    return record.model_copy(update=overrides) if overrides else record


def _pair() -> tuple[EvidenceRecord, EvidenceRecord]:
    first = _record(
        "claim-scale-15",
        proposition_key=SCALE,
        disputed_field="garage_count",
        underlying_event_key="event-pinwheel-garages-acquisition",
    )
    second = _record(
        "claim-scale-16",
        claim="A retrospective puts the chain at 43 garages when it was acquired.",
        source_date=date(2026, 2, 8),
        recorded_at=datetime(2026, 3, 2, 12, tzinfo=UTC),
        proposition_key=SCALE,
        disputed_field="garage_count",
        underlying_event_key="event-pinwheel-garages-acquisition",
    )
    return first, second


def test_two_records_under_one_proposition_are_one_conflict_set() -> None:
    first, second = _pair()
    (conflict,) = conflict_sets([first, second])
    assert conflict.proposition_key == SCALE
    assert conflict.size == 2
    assert conflict.disputed_fields == ("garage_count",)
    assert conflict.candidate_slots == ("liquidity_event",)
    assert conflict.underlying_event_keys == ("event-pinwheel-garages-acquisition",)
    assert conflict.distinct_sources == (first.source_url, second.source_url)


def test_no_record_is_dropped_or_preferred() -> None:
    """The projection may not net a group down to a reading (ADR-0021 §6).

    A surface that showed one of these two would state a fact the evidence does not support,
    and the reader would have no way to see that the other record existed.
    """
    first, second = _pair()
    (conflict,) = conflict_sets([second, first])
    assert [record.record_id for record in conflict.records] == [
        first.record_id,
        second.record_id,
    ], "records must read back oldest-first regardless of input order"
    assert conflict.resolution is None
    assert conflict.resolution_state is EvidenceResolutionState.unresolved


def test_a_lone_proposition_key_is_not_a_conflict() -> None:
    """One record is a proposition that could be contested and is not."""
    lone = _record("claim-alone", proposition_key=SCALE)
    assert conflict_sets([lone]) == ()
    assert uncontested([lone]) == (lone,)
    assert proposition_group_sizes([lone]) == {SCALE: 1}


def test_records_without_a_proposition_key_are_uncontested() -> None:
    plain = _record("claim-plain")
    first, second = _pair()
    assert uncontested([plain, first, second]) == (plain,)
    assert proposition_group_sizes([plain]) == {}


def test_a_conflict_holds_across_claim_categories() -> None:
    """A contradiction does not stop being one when its records land in two categories."""
    first, second = _pair()
    regional = second.model_copy(update={"category": ClaimCategory.regional})
    (conflict,) = conflict_sets([first, regional])
    assert conflict.size == 2


def test_resolution_is_read_from_an_appended_record_never_inferred() -> None:
    """Only a record carrying a settled state settles the set.

    Recency, source count and confidence are all deliberately absent from the rule: each one
    would be a machine taking the judgment ADR-0021 §6 reserves for an appended record with a
    written rationale.
    """
    first, second = _pair()
    assert unresolved_conflict_sets([first, second])[0].proposition_key == SCALE

    resolution = second.model_copy(
        update={
            "record_id": evidence_record_id(HH, RUN, ClaimId("claim-scale-resolved")),
            "claim_id": ClaimId("claim-scale-resolved"),
            "record_kind": EvidenceRecordKind.correction,
            "resolution_state": EvidenceResolutionState.human_dispositioned,
            "resolution_rationale": "The 10-K's own store count is authoritative over the profile.",
            "resolution_version": 1,
            "resolved_by_human": "Test Operator",
            "recorded_at": datetime(2026, 3, 3, 12, tzinfo=UTC),
        }
    )
    (conflict,) = conflict_sets([first, second, resolution])
    assert conflict.is_resolved
    assert conflict.resolution is not None
    assert conflict.resolution.record_id == resolution.record_id
    assert conflict.resolution.resolved_by_human == "Test Operator"
    assert conflict.size == 3, "resolving a conflict does not remove the records it settled"
    assert unresolved_conflict_sets([first, second, resolution]) == ()


def test_the_highest_resolution_version_wins_and_ties_are_total() -> None:
    first, second = _pair()
    early = second.model_copy(
        update={
            "record_id": evidence_record_id(HH, RUN, ClaimId("claim-res-1")),
            "claim_id": ClaimId("claim-res-1"),
            "resolution_state": EvidenceResolutionState.resolved_by_time,
            "resolution_rationale": "A later filing restates the count.",
            "resolution_version": 1,
            "recorded_at": datetime(2026, 3, 4, 12, tzinfo=UTC),
        }
    )
    later = early.model_copy(
        update={
            "record_id": evidence_record_id(HH, RUN, ClaimId("claim-res-2")),
            "claim_id": ClaimId("claim-res-2"),
            "resolution_state": EvidenceResolutionState.corrected,
            "resolution_rationale": "The restatement itself was corrected.",
            "resolution_version": 2,
            "recorded_at": datetime(2026, 3, 5, 12, tzinfo=UTC),
        }
    )
    (conflict,) = conflict_sets([first, second, later, early])
    assert conflict.resolution is not None
    assert conflict.resolution.record_id == later.record_id
    assert conflict.resolution_state is EvidenceResolutionState.corrected


def test_unresolved_sets_sort_first_and_ordering_is_reproducible() -> None:
    first, second = _pair()
    settled_a = _record(
        "claim-succession-a",
        claim="An 8-K dates the chief investment officer transition to June 2025.",
        proposition_key=SUCCESSION,
    )
    settled_b = _record(
        "claim-succession-b",
        claim="An undated bio page still names the prior chief investment officer.",
        proposition_key=SUCCESSION,
        recorded_at=datetime(2026, 3, 6, 12, tzinfo=UTC),
    ).model_copy(
        update={
            "resolution_state": EvidenceResolutionState.resolved_by_time,
            "resolution_rationale": "A dated filing is preferred to an undated bio, stated here.",
            "resolution_version": 1,
        }
    )
    records = [settled_a, first, settled_b, second]
    keys = [conflict.proposition_key for conflict in conflict_sets(records)]
    assert keys == [SCALE, SUCCESSION], "unresolved sets come first, then proposition key"
    assert keys == [conflict.proposition_key for conflict in conflict_sets(list(reversed(records)))]


def test_contradicted_records_are_counted_not_hidden() -> None:
    first, second = _pair()
    contradicted = _record(
        "claim-scale-contradicted",
        claim="A profile from the same year gives a materially different count.",
        state=ResearchClaimState.CONTRADICTED,
        proposition_key=SCALE,
        recorded_at=datetime(2026, 3, 7, 12, tzinfo=UTC),
    )
    (conflict,) = conflict_sets([first, second, contradicted])
    assert conflict.contradicted_count == 1
    assert contradicted in conflict.records


def test_group_sizes_count_every_record_under_a_proposition() -> None:
    """The count the dossier's supporting-evidence block reads (``assembler`` delegates here)."""
    first, second = _pair()
    assert proposition_group_sizes([first, second, _record("claim-plain")]) == {SCALE: 2}
