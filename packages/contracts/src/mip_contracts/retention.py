"""Retention classification and operator-report contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    field_validator,
    model_validator,
)

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
RetentionSubjectKind = Literal["raw_hit", "vault_artifact", "first_party_record"]


class ArtifactClass(StrEnum):
    """Recorded usefulness class for material covered by retention."""

    accepted_evidence = "accepted_evidence"
    useful_history = "useful_history"
    duplicate = "duplicate"
    temporary_work = "temporary_work"
    disposable = "disposable"


class DisposalReason(StrEnum):
    """Closed, non-age reasons that can support an attended disposal."""

    exact_duplicate_of = "exact_duplicate_of"
    superseded_temporary_work = "superseded_temporary_work"
    demonstrably_disposable = "demonstrably_disposable"
    source_deletion_requirement = "source_deletion_requirement"
    owner_deletion_request = "owner_deletion_request"


class EvidenceUnavailableReason(StrEnum):
    """Why source evidence cannot be supplied from retained history."""

    tombstoned = "tombstoned"
    expired_under_retired_timer = "expired_under_retired_timer"
    never_captured = "never_captured"


_CLASS_REASONS: Mapping[ArtifactClass, frozenset[DisposalReason]] = MappingProxyType(
    {
        ArtifactClass.accepted_evidence: frozenset(
            {
                DisposalReason.source_deletion_requirement,
                DisposalReason.owner_deletion_request,
            }
        ),
        ArtifactClass.useful_history: frozenset(
            {
                DisposalReason.source_deletion_requirement,
                DisposalReason.owner_deletion_request,
            }
        ),
        ArtifactClass.duplicate: frozenset(
            {
                DisposalReason.exact_duplicate_of,
                DisposalReason.source_deletion_requirement,
                DisposalReason.owner_deletion_request,
            }
        ),
        ArtifactClass.temporary_work: frozenset(
            {
                DisposalReason.superseded_temporary_work,
                DisposalReason.source_deletion_requirement,
                DisposalReason.owner_deletion_request,
            }
        ),
        ArtifactClass.disposable: frozenset(
            {
                DisposalReason.demonstrably_disposable,
                DisposalReason.source_deletion_requirement,
                DisposalReason.owner_deletion_request,
            }
        ),
    }
)
_DISPOSAL_CLASSES = frozenset(
    {ArtifactClass.duplicate, ArtifactClass.temporary_work, ArtifactClass.disposable}
)
_REQUIREMENT_REASONS = frozenset(
    {DisposalReason.source_deletion_requirement, DisposalReason.owner_deletion_request}
)


def is_disposal_eligible(artifact_class: ArtifactClass) -> bool:
    """Return whether a class can ordinarily be disposed with its matching reason.

    A named source or owner requirement can override an otherwise indefinite class on a
    particular decision. The decision validator records and checks that narrower case.
    """

    return artifact_class in _DISPOSAL_CLASSES


class RetentionDecision(BaseModel):
    """Immutable classification of one known retention subject.

    Omitting artifact_class is the conservative unclassified case and records the
    subject as useful history. Accepted evidence and useful history can only carry a
    disposal reason for a concrete source or owner requirement named by
    source_requirement_ref.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_kind: RetentionSubjectKind
    subject_id: NonEmpty
    artifact_class: ArtifactClass = ArtifactClass.useful_history
    disposal_reason: DisposalReason | None = None
    live_reference_count: int = Field(ge=0)
    disposal_basis_ref: NonEmpty | None = None
    source_requirement_ref: NonEmpty | None = None
    decided_at: AwareDatetime
    decided_by: NonEmpty

    @model_validator(mode="after")
    def _validate_disposal_basis(self) -> RetentionDecision:
        reason = self.disposal_reason
        if reason is None:
            if is_disposal_eligible(self.artifact_class):
                raise ValueError("a disposal-eligible artifact class requires a disposal reason")
            if self.disposal_basis_ref is not None:
                raise ValueError("disposal_basis_ref requires a disposal reason")
            if self.source_requirement_ref is not None:
                raise ValueError("source_requirement_ref requires a source or owner reason")
            return self

        if reason not in _CLASS_REASONS[self.artifact_class]:
            raise ValueError(
                f"{reason.value} is incompatible with artifact class {self.artifact_class.value}"
            )
        if self.live_reference_count != 0:
            raise ValueError("a disposal decision cannot have live references")
        if reason in _REQUIREMENT_REASONS:
            if self.source_requirement_ref is None:
                raise ValueError(
                    "a source or owner requirement must name its requirement reference"
                )
            if self.disposal_basis_ref is not None:
                raise ValueError("requirement reasons cannot carry disposal_basis_ref")
        else:
            if self.disposal_basis_ref is None:
                raise ValueError("a class-based disposal reason must name its supporting basis")
            if self.source_requirement_ref is not None:
                raise ValueError(
                    "source_requirement_ref is only valid for a source or owner reason"
                )
            if (
                reason is DisposalReason.exact_duplicate_of
                and self.disposal_basis_ref == self.subject_id
            ):
                raise ValueError("an exact duplicate must name a different surviving subject")
        return self


class RetentionTombstone(BaseModel):
    """Append-only record that a disposal decision was carried out for its subject."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_kind: RetentionSubjectKind
    subject_id: NonEmpty
    tombstoned_at: AwareDatetime
    decision: RetentionDecision
    recoverable_from: NonEmpty | None = None

    @model_validator(mode="after")
    def _validate_decision(self) -> RetentionTombstone:
        if (self.subject_kind, self.subject_id) != (
            self.decision.subject_kind,
            self.decision.subject_id,
        ):
            raise ValueError("tombstone subject must match its retention decision")
        if self.decision.disposal_reason is None:
            raise ValueError("a tombstone requires a disposal decision")
        if not (
            is_disposal_eligible(self.decision.artifact_class)
            or self.decision.disposal_reason in _REQUIREMENT_REASONS
        ):
            raise ValueError("tombstone decision is not disposal-eligible")
        if self.tombstoned_at < self.decision.decided_at:
            raise ValueError("tombstoned_at cannot predate decided_at")
        return self


class DeletionScope(BaseModel):
    """Exactly one source or one known retention subject covered by a request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: NonEmpty | None = None
    subject_kind: RetentionSubjectKind | None = None
    subject_id: NonEmpty | None = None

    @model_validator(mode="after")
    def _validate_scope(self) -> DeletionScope:
        source_scope = self.source_id is not None
        subject_scope = self.subject_kind is not None or self.subject_id is not None
        if source_scope == subject_scope:
            raise ValueError("deletion scope must name exactly one source or subject")
        if subject_scope and (self.subject_kind is None or self.subject_id is None):
            raise ValueError("a subject deletion scope requires subject_kind and subject_id")
        return self


class DeletionRequest(BaseModel):
    """Typed paperwork for one attended source or subject deletion request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_ref: NonEmpty
    received_at: AwareDatetime
    scope: DeletionScope
    instruction_ref: NonEmpty


class EvidenceUnavailable(BaseModel):
    """A content-free record for evidence that cannot be supplied.

    Historical timer audits retained aggregate counts, not subject identities. Such a
    record therefore has subject_id=None and an honest unavailable_count rather than
    fabricated per-subject rows.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_kind: RetentionSubjectKind
    subject_id: NonEmpty | None = None
    reason: EvidenceUnavailableReason
    tombstone_ref: NonEmpty | None = None
    unavailable_count: int = Field(default=1, gt=0)
    removal_run_ref: NonEmpty | None = None

    @model_validator(mode="after")
    def _validate_evidence_reference(self) -> EvidenceUnavailable:
        if self.subject_id is None:
            if self.reason is not EvidenceUnavailableReason.expired_under_retired_timer:
                raise ValueError("only a retired-timer aggregate may omit subject_id")
            if self.removal_run_ref is None:
                raise ValueError("a retired-timer aggregate must name its removal run")
        elif self.unavailable_count != 1:
            raise ValueError("a known subject must have unavailable_count=1")

        if self.reason is EvidenceUnavailableReason.tombstoned:
            if self.subject_id is None or self.tombstone_ref is None:
                raise ValueError("tombstoned evidence must name its subject and tombstone")
        elif self.tombstone_ref is not None:
            raise ValueError("tombstone_ref is only valid for tombstoned evidence")

        if (
            self.reason is EvidenceUnavailableReason.expired_under_retired_timer
            and self.removal_run_ref is None
        ):
            raise ValueError("retired-timer evidence must name its removal run")
        if (
            self.reason is EvidenceUnavailableReason.never_captured
            and self.removal_run_ref is not None
        ):
            raise ValueError("never-captured evidence cannot name a removal run")
        return self


class RetentionBackfillReport(BaseModel):
    """Truthful accounting for one idempotent classification pass."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_key: NonEmpty
    completed_at: AwareDatetime
    raw_hits_seen: int = Field(ge=0)
    vault_references_seen: int = Field(ge=0)
    captured_artifacts_seen: int = Field(ge=0)
    decisions_written: int = Field(ge=0)
    decisions_already_present: int = Field(ge=0)
    unavailable_written: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_decision_accounting(self) -> RetentionBackfillReport:
        total = self.raw_hits_seen + self.vault_references_seen + self.captured_artifacts_seen
        if self.decisions_written + self.decisions_already_present != total:
            raise ValueError("backfill decision accounting must reconcile with subjects seen")
        return self


class RetentionPreview(BaseModel):
    """One deterministic, immutable operator-visible retention preview."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    at: AwareDatetime
    decisions: tuple[RetentionDecision, ...]
    unclassified_subjects: tuple[str, ...] = ()
    current_live_reference_counts: Mapping[str, int] = Field(default_factory=dict)
    ineligible_disposal_reasons: Mapping[str, str] = Field(default_factory=dict)
    retained_by_class: Mapping[ArtifactClass, int]
    disposal_eligible: int = Field(ge=0)
    protected_by_live_reference: int = Field(ge=0)
    current_bytes_by_class: Mapping[ArtifactClass, int] | None = None
    growth_90d_bytes_by_class: Mapping[ArtifactClass, int] | None = None
    projected_bytes_by_class: Mapping[ArtifactClass, int] | None = None
    captured_source_bytes: int | None = Field(default=None, ge=0)
    canonical_relation_bytes: int | None = Field(default=None, ge=0)
    unallocated_relation_bytes: int | None = Field(default=None, ge=0)
    storage_measurement_detail: NonEmpty = "storage measurement unavailable"
    indefinite_classes: tuple[str, ...]
    unavailable: tuple[EvidenceUnavailable, ...] = ()

    @field_validator("retained_by_class", mode="after")
    @classmethod
    def _freeze_complete_class_counts(
        cls, value: Mapping[ArtifactClass, int]
    ) -> Mapping[ArtifactClass, int]:
        if set(value) != set(ArtifactClass):
            raise ValueError("class mappings must contain every artifact class exactly once")
        if any(count < 0 for count in value.values()):
            raise ValueError("class mapping counts must be nonnegative")
        return MappingProxyType(dict(value))

    @field_validator("current_bytes_by_class", "projected_bytes_by_class")
    @classmethod
    def _freeze_optional_complete_class_counts(
        cls, value: Mapping[ArtifactClass, int] | None
    ) -> Mapping[ArtifactClass, int] | None:
        if value is None:
            return None
        return cls._freeze_complete_class_counts(value)

    @field_validator("growth_90d_bytes_by_class")
    @classmethod
    def _freeze_optional_signed_growth(
        cls, value: Mapping[ArtifactClass, int] | None
    ) -> Mapping[ArtifactClass, int] | None:
        if value is None:
            return None
        if set(value) != set(ArtifactClass):
            raise ValueError("class mappings must contain every artifact class exactly once")
        return MappingProxyType(dict(value))

    @field_validator("current_live_reference_counts", mode="after")
    @classmethod
    def _freeze_reference_counts(cls, value: Mapping[str, int]) -> Mapping[str, int]:
        if any(not key.strip() or count < 0 for key, count in value.items()):
            raise ValueError(
                "current reference counts require non-empty keys and nonnegative values"
            )
        return MappingProxyType(dict(value))

    @field_validator("ineligible_disposal_reasons", mode="after")
    @classmethod
    def _freeze_ineligible_reasons(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        if any(not key.strip() or not reason.strip() for key, reason in value.items()):
            raise ValueError("ineligible disposal reasons require non-empty keys and reasons")
        return MappingProxyType(dict(value))

    @field_validator("decisions", mode="after")
    @classmethod
    def _validate_decision_order(
        cls, value: tuple[RetentionDecision, ...]
    ) -> tuple[RetentionDecision, ...]:
        expected = tuple(
            sorted(value, key=lambda row: (row.subject_kind, row.subject_id, row.decided_at))
        )
        if value != expected:
            raise ValueError("retention decisions must be deterministically ordered")
        subjects = {(row.subject_kind, row.subject_id) for row in value}
        if len(subjects) != len(value):
            raise ValueError("retention preview decisions must contain unique subjects")
        return value

    @field_validator("indefinite_classes", mode="after")
    @classmethod
    def _validate_indefinite_class_order(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not name.strip() for name in value):
            raise ValueError("indefinite class names must be non-empty")
        if value != tuple(sorted(set(value))):
            raise ValueError("indefinite classes must be unique and deterministically ordered")
        return value

    @field_validator("unclassified_subjects", mode="after")
    @classmethod
    def _validate_unclassified_subjects(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))) or any(not subject.strip() for subject in value):
            raise ValueError("unclassified subjects must be non-empty, unique, and ordered")
        return value

    @field_validator("unavailable", mode="after")
    @classmethod
    def _validate_unavailable_order(
        cls, value: tuple[EvidenceUnavailable, ...]
    ) -> tuple[EvidenceUnavailable, ...]:
        expected = tuple(
            sorted(
                value,
                key=lambda row: (
                    row.subject_kind,
                    row.subject_id or "",
                    row.reason.value,
                    row.tombstone_ref or "",
                    row.removal_run_ref or "",
                ),
            )
        )
        if value != expected:
            raise ValueError("unavailable evidence must be deterministically ordered")
        return value

    @model_validator(mode="after")
    def _validate_inventory_counts(self) -> RetentionPreview:
        if any(decision.decided_at > self.at for decision in self.decisions):
            raise ValueError("retention decisions cannot postdate the preview")

        retained = {artifact_class: 0 for artifact_class in ArtifactClass}
        disposal_eligible = 0
        protected = 0
        expected_reference_keys = {
            f"{decision.subject_kind}:{decision.subject_id}" for decision in self.decisions
        } | set(self.unclassified_subjects)
        decision_keys = {
            f"{decision.subject_kind}:{decision.subject_id}" for decision in self.decisions
        }
        if decision_keys.intersection(self.unclassified_subjects):
            raise ValueError("a subject cannot be both classified and unclassified")
        if not set(self.ineligible_disposal_reasons).issubset(decision_keys):
            raise ValueError("only a recorded decision can have an ineligible disposal reason")
        if (
            self.current_live_reference_counts
            and set(self.current_live_reference_counts) != expected_reference_keys
        ):
            raise ValueError(
                "current reference counts must cover every preview subject exactly once"
            )
        for decision in self.decisions:
            reference_key = f"{decision.subject_kind}:{decision.subject_id}"
            current_references = self.current_live_reference_counts.get(
                reference_key, decision.live_reference_count
            )
            if decision.disposal_reason is not None and current_references > 0:
                protected += 1
            elif (
                decision.disposal_reason is not None
                and reference_key not in self.ineligible_disposal_reasons
            ):
                disposal_eligible += 1
            else:
                retained[decision.artifact_class] += 1
        for _reference_key in self.unclassified_subjects:
            retained[ArtifactClass.useful_history] += 1
        if dict(self.retained_by_class) != retained:
            raise ValueError("retained_by_class must match the known-subject decision inventory")
        if self.disposal_eligible != disposal_eligible:
            raise ValueError("disposal_eligible must match the known-subject decision inventory")
        if self.protected_by_live_reference != protected:
            raise ValueError(
                "protected_by_live_reference must match the known-subject decision inventory"
            )
        return self

    @field_serializer("retained_by_class", "projected_bytes_by_class")
    def _serialize_class_counts(
        self, value: Mapping[ArtifactClass, int] | None
    ) -> dict[str, int] | None:
        if value is None:
            return None
        return {artifact_class.value: value[artifact_class] for artifact_class in ArtifactClass}

    @field_serializer("current_bytes_by_class", "growth_90d_bytes_by_class")
    def _serialize_optional_class_counts(
        self, value: Mapping[ArtifactClass, int] | None
    ) -> dict[str, int] | None:
        if value is None:
            return None
        return {artifact_class.value: value[artifact_class] for artifact_class in ArtifactClass}

    @field_serializer("current_live_reference_counts", "ineligible_disposal_reasons")
    def _serialize_string_mappings(self, value: Mapping[str, int | str]) -> dict[str, int | str]:
        return dict(value)

    def summary(self) -> str:
        retained = sum(self.retained_by_class.values())
        current_storage = (
            f"allocated_current_bytes={sum(self.current_bytes_by_class.values())}"
            if self.current_bytes_by_class is not None
            else "allocated_current_bytes=unavailable"
        )
        growth = (
            f"growth_90d_bytes={sum(self.growth_90d_bytes_by_class.values())}"
            if self.growth_90d_bytes_by_class is not None
            else "growth_90d_bytes=unavailable"
        )
        projection = (
            f"projected_12_month_bytes={sum(self.projected_bytes_by_class.values())}"
            if self.projected_bytes_by_class is not None
            else "projected_12_month_bytes=unavailable"
        )
        return (
            f"dry-run: retained={retained} disposal_eligible={self.disposal_eligible} "
            f"protected_by_live_reference={self.protected_by_live_reference} "
            f"{current_storage} {growth} {projection} unavailable="
            f"{sum(row.unavailable_count for row in self.unavailable)}"
            + (
                " indefinite_classes=" + ",".join(self.indefinite_classes)
                if self.indefinite_classes
                else ""
            )
        )


@runtime_checkable
class RetentionClassificationStore(Protocol):
    """Staged persistence boundary implemented by both stores in #621 S7."""

    def append_retention_decisions(
        self, decisions: tuple[RetentionDecision, ...]
    ) -> tuple[RetentionDecision, ...]: ...

    def retention_decision(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> RetentionDecision | None: ...

    def retention_decisions(
        self,
        subject_kind: RetentionSubjectKind | None = None,
        subject_id: str | None = None,
    ) -> tuple[RetentionDecision, ...]: ...

    def backfill_retention_classifications(
        self, *, operation_key: str, decided_at: datetime, decided_by: str
    ) -> RetentionBackfillReport: ...

    def append_retention_tombstones(
        self, tombstones: tuple[RetentionTombstone, ...]
    ) -> tuple[RetentionTombstone, ...]: ...

    def retention_tombstone(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> RetentionTombstone | None: ...

    def unavailable_evidence(self) -> tuple[EvidenceUnavailable, ...]: ...

    def retention_preview(self, *, at: datetime) -> RetentionPreview: ...


@dataclass(frozen=True)
class VaultRetentionReference:
    """A DB provenance row whose vault artifact can be tombstoned after deletion."""

    reference_id: str
    path: str
    owner_kind: Literal[
        "territorial_deed",
        "captured_artifact",
        "source_replay",
        "source_checkpoint",
        "source_profile",
        "source_observation_occurrence",
        "source_quarantine",
        "attributed_note",
        "research_evidence",
        "note_import_checkpoint",
    ] = "territorial_deed"
    subject_kind: RetentionSubjectKind | None = None
    subject_id: str | None = None


@dataclass(frozen=True)
class RetentionCandidates:
    """A dry-run retention snapshot.

    vault_references contains provenance rows with a recorded concrete disposal basis.
    active_vault_references contains every non-tombstoned provenance row so the
    orchestrator can refuse to delete an artifact that any live row still references.
    ``dnt_hits`` remains for compatibility with historical candidate snapshots and is
    zero for all new retention producers.
    """

    raw_hits: int
    dnt_hits: int
    vault_references: tuple[VaultRetentionReference, ...]
    active_vault_references: tuple[VaultRetentionReference, ...] = ()
    raw_hit_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RetentionReport:
    """One operator-visible retention outcome, including dry-runs and failures.

    ``indefinite_classes`` names the retained classification classes in every current report.
    They are listed rather than silently absent so that a reader can tell "the planner
    has no rule for these" from "the planner forgot these" — the two look identical in a
    report that only prints what it plans to delete.

    ``dnt_hits`` remains for read compatibility with historical report rows. Category
    retention is retired, so new reports always expose it as zero.
    """

    dry_run: bool
    raw_hits: int = 0
    dnt_hits: int = 0
    vault_references: int = 0
    vault_files: int = 0
    vault_unreferenced_files: int = 0
    failed: bool = False
    detail: str = ""
    at: datetime | None = None
    #: ADR-0018 classes, named in every report. Never a deletion candidate.
    indefinite_classes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Keep the legacy field readable while preventing a retired category timer from
        # being reintroduced by a stale caller.
        object.__setattr__(self, "dnt_hits", 0)

    def summary(self) -> str:
        state = "failed" if self.failed else ("dry-run" if self.dry_run else "applied")
        return (
            f"{state}: raw_hits={self.raw_hits} dnt_hits={self.dnt_hits} "
            f"vault_references={self.vault_references} vault_files={self.vault_files} "
            f"vault_unreferenced_files={self.vault_unreferenced_files}"
            + (
                " indefinite_classes=" + ",".join(self.indefinite_classes)
                if self.indefinite_classes
                else ""
            )
        )


__all__ = [
    "ArtifactClass",
    "DeletionRequest",
    "DeletionScope",
    "DisposalReason",
    "EvidenceUnavailable",
    "EvidenceUnavailableReason",
    "RetentionCandidates",
    "RetentionClassificationStore",
    "RetentionDecision",
    "RetentionBackfillReport",
    "RetentionPreview",
    "RetentionReport",
    "RetentionSubjectKind",
    "RetentionTombstone",
    "VaultRetentionReference",
    "is_disposal_eligible",
]
