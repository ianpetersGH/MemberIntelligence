"""Contract tests for #621 S1 retention classifications and records."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from pydantic import ValidationError

import mip_contracts.retention as retention_contracts
from mip_contracts.retention import (
    ArtifactClass,
    DeletionRequest,
    DeletionScope,
    DisposalReason,
    EvidenceUnavailable,
    EvidenceUnavailableReason,
    RetentionBackfillReport,
    RetentionCandidates,
    RetentionClassificationStore,
    RetentionDecision,
    RetentionPreview,
    RetentionReport,
    RetentionTombstone,
    VaultRetentionReference,
    is_disposal_eligible,
)

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def _decision(**updates: object) -> RetentionDecision:
    values: dict[str, object] = {
        "subject_kind": "vault_artifact",
        "subject_id": "artifact-001",
        "artifact_class": ArtifactClass.duplicate,
        "disposal_reason": DisposalReason.exact_duplicate_of,
        "live_reference_count": 0,
        "disposal_basis_ref": "artifact-survivor-001",
        "source_requirement_ref": None,
        "decided_at": NOW,
        "decided_by": "retention-test",
    }
    values.update(updates)
    return RetentionDecision.model_validate(values)


def _class_counts(**updates: int) -> dict[ArtifactClass, int]:
    values = {artifact_class: 0 for artifact_class in ArtifactClass}
    values.update({ArtifactClass(key): value for key, value in updates.items()})
    return values


def _preview(**updates: object) -> RetentionPreview:
    retained = RetentionDecision(
        subject_kind="first_party_record",
        subject_id="member-001",
        artifact_class=ArtifactClass.accepted_evidence,
        live_reference_count=0,
        decided_at=NOW,
        decided_by="retention-test",
    )
    protected = RetentionDecision(
        subject_kind="raw_hit",
        subject_id="hit-001",
        artifact_class=ArtifactClass.disposable,
        disposal_reason=DisposalReason.demonstrably_disposable,
        disposal_basis_ref="operator-record:hit-001",
        live_reference_count=0,
        decided_at=NOW,
        decided_by="retention-test",
    )
    values: dict[str, object] = {
        "at": NOW,
        "decisions": (retained, protected, _decision()),
        "current_live_reference_counts": {
            "first_party_record:member-001": 0,
            "raw_hit:hit-001": 2,
            "vault_artifact:artifact-001": 0,
        },
        "retained_by_class": _class_counts(accepted_evidence=1),
        "disposal_eligible": 1,
        "protected_by_live_reference": 1,
        "projected_bytes_by_class": _class_counts(useful_history=1_024, duplicate=128),
        "indefinite_classes": ("accepted_evidence", "useful_history"),
        "unavailable": (),
    }
    values.update(updates)
    return RetentionPreview.model_validate(values)


class _ProtocolFixture:
    def __init__(self) -> None:
        self.decisions: dict[tuple[str, str], RetentionDecision] = {}
        self.tombstones: dict[tuple[str, str], RetentionTombstone] = {}

    def append_retention_decisions(
        self, decisions: tuple[RetentionDecision, ...]
    ) -> tuple[RetentionDecision, ...]:
        for decision in decisions:
            self.decisions[(decision.subject_kind, decision.subject_id)] = decision
        return decisions

    def retention_decision(self, subject_kind: str, subject_id: str) -> RetentionDecision | None:
        return self.decisions.get((subject_kind, subject_id))

    def retention_decisions(
        self, subject_kind: str | None = None, subject_id: str | None = None
    ) -> tuple[RetentionDecision, ...]:
        return tuple(
            decision
            for (kind, identifier), decision in sorted(self.decisions.items())
            if (subject_kind is None or kind == subject_kind)
            and (subject_id is None or identifier == subject_id)
        )

    def backfill_retention_classifications(
        self, *, operation_key: str, decided_at: datetime, decided_by: str
    ) -> RetentionBackfillReport:
        _ = decided_by
        return RetentionBackfillReport(
            operation_key=operation_key,
            completed_at=decided_at,
            raw_hits_seen=len(self.decisions),
            vault_references_seen=0,
            captured_artifacts_seen=0,
            decisions_written=0,
            decisions_already_present=len(self.decisions),
            unavailable_written=0,
        )

    def append_retention_tombstones(
        self, tombstones: tuple[RetentionTombstone, ...]
    ) -> tuple[RetentionTombstone, ...]:
        for tombstone in tombstones:
            self.tombstones[(tombstone.subject_kind, tombstone.subject_id)] = tombstone
        return tombstones

    def retention_tombstone(self, subject_kind: str, subject_id: str) -> RetentionTombstone | None:
        return self.tombstones.get((subject_kind, subject_id))

    def unavailable_evidence(self) -> tuple[EvidenceUnavailable, ...]:
        return ()

    def retention_preview(self, *, at: datetime) -> RetentionPreview:
        return _preview(at=at)


def test_artifact_classes_and_disposal_eligibility_are_closed() -> None:
    assert {member.value for member in ArtifactClass} == {
        "accepted_evidence",
        "useful_history",
        "duplicate",
        "temporary_work",
        "disposable",
    }
    assert not is_disposal_eligible(ArtifactClass.accepted_evidence)
    assert not is_disposal_eligible(ArtifactClass.useful_history)
    assert is_disposal_eligible(ArtifactClass.duplicate)
    assert is_disposal_eligible(ArtifactClass.temporary_work)
    assert is_disposal_eligible(ArtifactClass.disposable)


def test_disposal_reasons_have_no_age_member() -> None:
    assert "age" not in {member.value for member in DisposalReason}
    with pytest.raises(ValueError):
        DisposalReason("age_elapsed")


def test_retention_module_exports_new_and_legacy_contracts() -> None:
    required = {
        "ArtifactClass",
        "DeletionRequest",
        "DisposalReason",
        "EvidenceUnavailable",
        "RetentionCandidates",
        "RetentionDecision",
        "RetentionPreview",
        "RetentionReport",
        "RetentionTombstone",
    }
    assert required <= set(retention_contracts.__all__)

    reference = VaultRetentionReference(reference_id="ref-001", path="vault/item")
    candidates = RetentionCandidates(
        raw_hits=1,
        dnt_hits=2,
        vault_references=(reference,),
    )
    report = RetentionReport(dry_run=True, raw_hits=1, dnt_hits=2)
    assert candidates.dnt_hits == 2
    assert report.dnt_hits == 0
    assert report.summary().startswith("dry-run: raw_hits=1 dnt_hits=0")


def test_retention_decision_defaults_unclassified_material_to_useful_history() -> None:
    decision = RetentionDecision(
        subject_kind="raw_hit",
        subject_id=" hit-001 ",
        live_reference_count=3,
        decided_at=NOW,
        decided_by=" classifier ",
    )

    assert decision.artifact_class is ArtifactClass.useful_history
    assert decision.disposal_reason is None
    assert decision.subject_id == "hit-001"
    assert decision.decided_by == "classifier"
    with pytest.raises(ValidationError):
        RetentionDecision.model_validate(
            {
                "subject_kind": "unknown",
                "subject_id": "hit-001",
                "live_reference_count": 0,
                "decided_at": NOW,
                "decided_by": "classifier",
            }
        )
    with pytest.raises(ValidationError):
        RetentionDecision(
            subject_kind="raw_hit",
            subject_id=" ",
            live_reference_count=0,
            decided_at=NOW,
            decided_by="classifier",
        )


@pytest.mark.parametrize(
    ("artifact_class", "reason"),
    [
        (ArtifactClass.duplicate, DisposalReason.exact_duplicate_of),
        (ArtifactClass.temporary_work, DisposalReason.superseded_temporary_work),
        (ArtifactClass.disposable, DisposalReason.demonstrably_disposable),
    ],
)
def test_disposal_classes_accept_only_their_concrete_reason(
    artifact_class: ArtifactClass,
    reason: DisposalReason,
) -> None:
    decision = _decision(artifact_class=artifact_class, disposal_reason=reason)
    assert decision.artifact_class is artifact_class
    assert decision.disposal_reason is reason


@pytest.mark.parametrize(
    ("artifact_class", "reason"),
    [
        (ArtifactClass.accepted_evidence, DisposalReason.demonstrably_disposable),
        (ArtifactClass.useful_history, DisposalReason.exact_duplicate_of),
        (ArtifactClass.duplicate, DisposalReason.superseded_temporary_work),
        (ArtifactClass.temporary_work, DisposalReason.demonstrably_disposable),
        (ArtifactClass.disposable, DisposalReason.exact_duplicate_of),
    ],
)
def test_retention_decision_rejects_incompatible_class_and_reason(
    artifact_class: ArtifactClass,
    reason: DisposalReason,
) -> None:
    with pytest.raises(ValidationError, match="incompatible with artifact class"):
        _decision(artifact_class=artifact_class, disposal_reason=reason)


@pytest.mark.parametrize(
    "artifact_class",
    [ArtifactClass.accepted_evidence, ArtifactClass.useful_history],
)
@pytest.mark.parametrize(
    "reason",
    [DisposalReason.source_deletion_requirement, DisposalReason.owner_deletion_request],
)
def test_named_requirements_can_apply_to_indefinite_classes(
    artifact_class: ArtifactClass,
    reason: DisposalReason,
) -> None:
    decision = _decision(
        artifact_class=artifact_class,
        disposal_reason=reason,
        disposal_basis_ref=None,
        source_requirement_ref="source-license-clause-7",
    )
    assert decision.source_requirement_ref == "source-license-clause-7"


def test_retention_decision_requires_reason_and_named_requirement_consistency() -> None:
    with pytest.raises(ValidationError, match="requires a disposal reason"):
        _decision(disposal_reason=None)
    with pytest.raises(ValidationError, match="must name its requirement reference"):
        _decision(
            artifact_class=ArtifactClass.accepted_evidence,
            disposal_reason=DisposalReason.source_deletion_requirement,
            disposal_basis_ref=None,
        )
    with pytest.raises(ValidationError, match="must name its supporting basis"):
        _decision(disposal_basis_ref=None)
    with pytest.raises(ValidationError, match="different surviving subject"):
        _decision(disposal_basis_ref="artifact-001")
    with pytest.raises(ValidationError, match="cannot carry disposal_basis_ref"):
        _decision(
            artifact_class=ArtifactClass.useful_history,
            disposal_reason=DisposalReason.owner_deletion_request,
            source_requirement_ref="owner-request-001",
        )
    with pytest.raises(ValidationError, match="only valid for a source or owner reason"):
        _decision(source_requirement_ref="unrelated-reference")
    with pytest.raises(ValidationError, match="requires a source or owner reason"):
        RetentionDecision(
            subject_kind="raw_hit",
            subject_id="hit-001",
            live_reference_count=0,
            source_requirement_ref="unrelated-reference",
            decided_at=NOW,
            decided_by="retention-test",
        )


def test_retention_decision_rejects_live_references_negative_counts_and_naive_time() -> None:
    with pytest.raises(ValidationError, match="cannot have live references"):
        _decision(live_reference_count=1)
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        _decision(live_reference_count=-1)
    with pytest.raises(ValidationError):
        _decision(decided_at=NOW.replace(tzinfo=None))


def test_retention_tombstone_matches_a_disposal_decision_and_orders_time() -> None:
    decision = _decision()
    tombstone = RetentionTombstone(
        subject_kind=decision.subject_kind,
        subject_id=decision.subject_id,
        tombstoned_at=NOW + timedelta(seconds=1),
        decision=decision,
        recoverable_from="backup:2026-09-08",
    )
    assert tombstone.decision == decision
    requirement_decision = _decision(
        artifact_class=ArtifactClass.accepted_evidence,
        disposal_reason=DisposalReason.source_deletion_requirement,
        disposal_basis_ref=None,
        source_requirement_ref="license:clause-7",
    )
    requirement_tombstone = RetentionTombstone(
        subject_kind=requirement_decision.subject_kind,
        subject_id=requirement_decision.subject_id,
        tombstoned_at=NOW,
        decision=requirement_decision,
    )
    assert requirement_tombstone.decision.source_requirement_ref == "license:clause-7"

    with pytest.raises(ValidationError, match="subject must match"):
        RetentionTombstone(
            subject_kind=decision.subject_kind,
            subject_id="artifact-002",
            tombstoned_at=NOW,
            decision=decision,
        )
    with pytest.raises(ValidationError, match="cannot predate"):
        RetentionTombstone(
            subject_kind=decision.subject_kind,
            subject_id=decision.subject_id,
            tombstoned_at=NOW - timedelta(seconds=1),
            decision=decision,
        )


def test_retention_tombstone_rejects_retain_decisions_and_naive_time() -> None:
    retain = _decision(
        artifact_class=ArtifactClass.useful_history,
        disposal_reason=None,
        disposal_basis_ref=None,
    )
    with pytest.raises(ValidationError, match="requires a disposal decision"):
        RetentionTombstone(
            subject_kind=retain.subject_kind,
            subject_id=retain.subject_id,
            tombstoned_at=NOW,
            decision=retain,
        )
    with pytest.raises(ValidationError):
        RetentionTombstone(
            subject_kind="vault_artifact",
            subject_id="artifact-001",
            tombstoned_at=NOW.replace(tzinfo=None),
            decision=_decision(),
        )


def test_deletion_request_is_frozen_nonempty_and_time_aware() -> None:
    request = DeletionRequest(
        request_ref=" request-001 ",
        received_at=NOW,
        scope=DeletionScope(source_id="club-roster"),
        instruction_ref="ticket:123",
    )
    assert request.request_ref == "request-001"
    with pytest.raises(ValidationError, match="frozen"):
        request.scope = DeletionScope(source_id="other")
    with pytest.raises(ValidationError):
        DeletionRequest(
            request_ref=" ",
            received_at=NOW,
            scope=DeletionScope(source_id="club-roster"),
            instruction_ref="ticket:123",
        )
    with pytest.raises(ValidationError):
        request.model_validate({**request.model_dump(), "received_at": NOW.replace(tzinfo=None)})


def test_deletion_scope_requires_exactly_one_complete_source_or_subject() -> None:
    source = DeletionScope(source_id="source-001")
    subject = DeletionScope(subject_kind="raw_hit", subject_id="hit-001")
    assert source.source_id == "source-001"
    assert subject.subject_id == "hit-001"

    with pytest.raises(ValidationError, match="exactly one source or subject"):
        DeletionScope()
    with pytest.raises(ValidationError, match="exactly one source or subject"):
        DeletionScope(
            source_id="source-001",
            subject_kind="raw_hit",
            subject_id="hit-001",
        )
    with pytest.raises(ValidationError, match="requires subject_kind and subject_id"):
        DeletionScope(subject_kind="raw_hit")


def test_evidence_unavailable_supports_known_and_honest_aggregate_records() -> None:
    tombstoned = EvidenceUnavailable(
        subject_kind="vault_artifact",
        subject_id="artifact-001",
        reason=EvidenceUnavailableReason.tombstoned,
        tombstone_ref="tombstone-001",
    )
    aggregate = EvidenceUnavailable(
        subject_kind="raw_hit",
        reason=EvidenceUnavailableReason.expired_under_retired_timer,
        unavailable_count=17,
        removal_run_ref="audit:retention-run-001",
    )
    never_captured = EvidenceUnavailable(
        subject_kind="first_party_record",
        subject_id="member-001",
        reason=EvidenceUnavailableReason.never_captured,
    )

    assert tombstoned.unavailable_count == 1
    assert aggregate.subject_id is None
    assert aggregate.unavailable_count == 17
    assert not hasattr(aggregate, "content")
    assert never_captured.tombstone_ref is None


def test_evidence_unavailable_rejects_dishonest_identity_count_and_references() -> None:
    with pytest.raises(ValidationError, match="only a retired-timer aggregate"):
        EvidenceUnavailable(
            subject_kind="vault_artifact",
            reason=EvidenceUnavailableReason.never_captured,
        )
    with pytest.raises(ValidationError, match="unavailable_count=1"):
        EvidenceUnavailable(
            subject_kind="raw_hit",
            subject_id="hit-001",
            reason=EvidenceUnavailableReason.expired_under_retired_timer,
            unavailable_count=2,
            removal_run_ref="audit:run-001",
        )
    with pytest.raises(ValidationError, match="must name its subject and tombstone"):
        EvidenceUnavailable(
            subject_kind="vault_artifact",
            subject_id="artifact-001",
            reason=EvidenceUnavailableReason.tombstoned,
        )
    with pytest.raises(ValidationError, match="must name its removal run"):
        EvidenceUnavailable(
            subject_kind="raw_hit",
            subject_id="hit-001",
            reason=EvidenceUnavailableReason.expired_under_retired_timer,
        )
    with pytest.raises(ValidationError, match="only valid for tombstoned evidence"):
        EvidenceUnavailable(
            subject_kind="first_party_record",
            subject_id="member-001",
            reason=EvidenceUnavailableReason.never_captured,
            tombstone_ref="invented-tombstone",
        )
    with pytest.raises(ValidationError, match="cannot name a removal run"):
        EvidenceUnavailable(
            subject_kind="first_party_record",
            subject_id="member-001",
            reason=EvidenceUnavailableReason.never_captured,
            removal_run_ref="invented-run",
        )
    with pytest.raises(ValidationError, match="greater than 0"):
        EvidenceUnavailable(
            subject_kind="raw_hit",
            reason=EvidenceUnavailableReason.expired_under_retired_timer,
            unavailable_count=0,
            removal_run_ref="audit:run-001",
        )


def test_retention_preview_is_deterministic_deeply_frozen_and_summarized() -> None:
    unavailable = EvidenceUnavailable(
        subject_kind="raw_hit",
        reason=EvidenceUnavailableReason.expired_under_retired_timer,
        unavailable_count=3,
        removal_run_ref="audit:run-001",
    )
    preview = _preview(unavailable=(unavailable,))

    assert preview.summary() == (
        "dry-run: retained=1 disposal_eligible=1 protected_by_live_reference=1 "
        "allocated_current_bytes=unavailable growth_90d_bytes=unavailable "
        "projected_12_month_bytes=1152 unavailable=3 "
        "indefinite_classes=accepted_evidence,useful_history"
    )
    assert list(preview.model_dump(mode="json")["retained_by_class"]) == [
        artifact_class.value for artifact_class in ArtifactClass
    ]
    with pytest.raises(TypeError):
        cast(dict[ArtifactClass, int], preview.retained_by_class)[ArtifactClass.useful_history] = 0
    with pytest.raises(ValidationError, match="frozen"):
        preview.disposal_eligible = 0


def test_retention_preview_rejects_incomplete_negative_or_unordered_records() -> None:
    with pytest.raises(ValidationError, match="every artifact class"):
        _preview(retained_by_class={ArtifactClass.useful_history: 1})
    with pytest.raises(ValidationError, match="counts must be nonnegative"):
        _preview(projected_bytes_by_class=_class_counts(duplicate=-1))
    preview_with_net_reduction = _preview(growth_90d_bytes_by_class=_class_counts(duplicate=-128))
    assert preview_with_net_reduction.growth_90d_bytes_by_class is not None
    assert preview_with_net_reduction.growth_90d_bytes_by_class[ArtifactClass.duplicate] == -128

    later_subject = _decision(subject_id="artifact-002")
    earlier_subject = _decision(subject_id="artifact-001")
    with pytest.raises(ValidationError, match="deterministically ordered"):
        _preview(decisions=(later_subject, earlier_subject))
    with pytest.raises(ValidationError, match="unique subjects"):
        _preview(decisions=(earlier_subject, earlier_subject))
    with pytest.raises(ValidationError, match="indefinite classes"):
        _preview(indefinite_classes=("useful_history", "accepted_evidence"))

    known = EvidenceUnavailable(
        subject_kind="vault_artifact",
        subject_id="artifact-001",
        reason=EvidenceUnavailableReason.tombstoned,
        tombstone_ref="tombstone-001",
    )
    aggregate = EvidenceUnavailable(
        subject_kind="raw_hit",
        reason=EvidenceUnavailableReason.expired_under_retired_timer,
        unavailable_count=2,
        removal_run_ref="audit:run-001",
    )
    with pytest.raises(ValidationError, match="unavailable evidence"):
        _preview(unavailable=(known, aggregate))


def test_retention_preview_counts_are_derived_from_current_decisions() -> None:
    with pytest.raises(ValidationError, match="retained_by_class"):
        _preview(retained_by_class=_class_counts(useful_history=1))
    with pytest.raises(ValidationError, match="disposal_eligible"):
        _preview(disposal_eligible=2)
    with pytest.raises(ValidationError, match="protected_by_live_reference"):
        _preview(protected_by_live_reference=0)
    with pytest.raises(ValidationError, match="cannot postdate"):
        _preview(at=NOW - timedelta(seconds=1))


def test_retention_classification_store_protocol_is_separate_and_deterministic() -> None:
    store = _ProtocolFixture()
    decision = _decision()
    tombstone = RetentionTombstone(
        subject_kind=decision.subject_kind,
        subject_id=decision.subject_id,
        tombstoned_at=NOW,
        decision=decision,
    )

    assert isinstance(store, RetentionClassificationStore)
    assert store.append_retention_decisions((decision,)) == (decision,)
    assert store.retention_decision(decision.subject_kind, decision.subject_id) == decision
    assert store.append_retention_tombstones((tombstone,)) == (tombstone,)
    assert store.retention_tombstone(decision.subject_kind, decision.subject_id) == tombstone
    assert store.unavailable_evidence() == ()
