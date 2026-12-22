"""Closed contracts for Phase 8.15 cross-source identity linking.

The ledger contains opaque token hashes and exact canonical provenance.  It deliberately
contains no raw identity values and grants no fuzzy evidence merge authority.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from pydantic_core import to_jsonable_python

from .first_party import OriginClass
from .source_chassis import EvidenceScope, NonBlankText, canonical_json
from .timeutil import require_aware

Checksum = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]


class IdentityLinkTokenKind(StrEnum):
    stable_shared_key = "stable_shared_key"
    email = "email"
    phone = "phone"
    name = "name"
    municipality = "municipality"
    household = "household"
    season = "season"


class IdentityLinkEvidenceClass(StrEnum):
    stable_shared_key = "stable_shared_key"
    exact_contact = "exact_contact"
    name_change_household = "name_change_household"
    household_reshuffle = "household_reshuffle"
    seasonal_remint = "seasonal_remint"
    duplicate_guest = "duplicate_guest"
    shared_family_contact = "shared_family_contact"
    same_name_catchment = "same_name_catchment"
    insufficient = "insufficient"


EVIDENCE_CLASS_RANK: dict[IdentityLinkEvidenceClass, int] = {
    value: len(IdentityLinkEvidenceClass) - index
    for index, value in enumerate(IdentityLinkEvidenceClass)
}


class IdentityLinkStrength(StrEnum):
    authoritative = "authoritative"
    strong = "strong"
    moderate = "moderate"
    ambiguous = "ambiguous"
    insufficient = "insufficient"


class IdentityLinkOutcomeState(StrEnum):
    linked = "linked"
    held = "held"
    unlinkable = "unlinkable"


class IdentityLinkAuthority(StrEnum):
    stable_shared_key = "stable_shared_key"
    operator = "operator"


class IdentityLinkBatchState(StrEnum):
    running = "running"
    complete = "complete"
    failed = "failed"


class IdentityLinkToken(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: IdentityLinkTokenKind
    token_hash: Checksum
    authoritative: bool = False
    authority_ref: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _authority_is_stable_key_only(self) -> IdentityLinkToken:
        if self.kind is IdentityLinkTokenKind.stable_shared_key:
            if not self.authoritative or not self.authority_ref:
                raise ValueError("a stable shared key needs explicit reviewed authority")
        elif self.authoritative or self.authority_ref is not None:
            raise ValueError("proposal-only identity tokens cannot carry merge authority")
        return self


class IdentityLinkRecord(BaseModel):
    """Privacy-reduced projection of one exact canonical source subject/revision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    source_class: Literal["crm", "pos", "pms", "scan"]
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    subject_node_id: str = Field(min_length=1)
    canonical_revision_id: str = Field(min_length=1)
    provisional_person_id: str = Field(min_length=1)
    provisional_household_id: str = Field(min_length=1)
    effective_at: AwareDatetime
    observed_at: AwareDatetime
    tokens: tuple[IdentityLinkToken, ...]
    content_checksum: Checksum

    @model_validator(mode="after")
    def _scope_tokens_and_identity_are_exact(self) -> IdentityLinkRecord:
        valid = (
            self.origin_class in {OriginClass.synthetic, OriginClass.recorded_fixture}
            and self.evidence_scope is EvidenceScope.fixture
        ) or (
            self.origin_class is OriginClass.live
            and self.evidence_scope in {EvidenceScope.shadow, EvidenceScope.production}
        )
        if not valid:
            raise ValueError("identity link evidence scope/origin class is invalid")
        identities = [(token.kind, token.token_hash) for token in self.tokens]
        if len(identities) != len(set(identities)):
            raise ValueError("identity link record token identities must be unique")
        expected = identity_link_checksum(
            _without(self.model_dump(mode="json"), "record_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("identity link record content checksum mismatch")
        expected_id = f"identity-link-record-{expected}"
        if self.record_id != expected_id:
            raise ValueError("identity link record ID mismatch")
        return self


class IdentityLinkBatchKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    left_source_id: str = Field(min_length=1)
    right_source_id: str = Field(min_length=1)
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    cutoff: AwareDatetime
    policy_checksum: Checksum
    input_snapshot_checksum: Checksum

    @model_validator(mode="after")
    def _two_sources_and_valid_scope(self) -> IdentityLinkBatchKey:
        if self.left_source_id == self.right_source_id:
            raise ValueError("identity linking requires two distinct source spines")
        valid = (
            self.origin_class in {OriginClass.synthetic, OriginClass.recorded_fixture}
            and self.evidence_scope is EvidenceScope.fixture
        ) or (
            self.origin_class is OriginClass.live
            and self.evidence_scope in {EvidenceScope.shadow, EvidenceScope.production}
        )
        if not valid:
            raise ValueError("identity link batch scope/origin class is invalid")
        return self


class IdentityLinkBatchReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str = Field(min_length=1)
    key: IdentityLinkBatchKey
    state: IdentityLinkBatchState
    claim_token: Checksum | None = None
    attempt: int = Field(default=1, ge=1)
    cursor: str | None = None
    page_size: int = Field(ge=1, le=10_000)
    candidate_limit: int = Field(ge=1, le=1_000)
    processed_count: int = Field(default=0, ge=0)
    linked_count: int = Field(default=0, ge=0)
    held_count: int = Field(default=0, ge=0)
    unlinkable_count: int = Field(default=0, ge=0)
    peak_page_records: int = Field(default=0, ge=0)
    peak_candidates_per_record: int = Field(default=0, ge=0)
    started_at: AwareDatetime
    lease_expires_at: AwareDatetime | None = None
    completed_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _state_shape(self) -> IdentityLinkBatchReceipt:
        if self.batch_id != identity_link_id("batch", self.key.model_dump(mode="json")):
            raise ValueError("identity link batch ID mismatch")
        total = self.linked_count + self.held_count + self.unlinkable_count
        if total != self.processed_count:
            raise ValueError("identity link batch outcome counts do not reconcile")
        if self.state is IdentityLinkBatchState.running:
            if self.claim_token is None or self.lease_expires_at is None or self.completed_at:
                raise ValueError("running identity link batch needs a live claim and no completion")
        elif self.state is IdentityLinkBatchState.complete and (
            self.claim_token is not None or self.completed_at is None
        ):
            raise ValueError("complete identity link batch needs completion and no claim")
        return self


class IdentityLinkEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_class: IdentityLinkEvidenceClass
    strength: IdentityLinkStrength
    matched_tokens: tuple[IdentityLinkToken, ...]
    policy_checksum: Checksum
    content_checksum: Checksum

    @model_validator(mode="after")
    def _checksum_and_authority(self) -> IdentityLinkEvidence:
        if self.evidence_class is IdentityLinkEvidenceClass.stable_shared_key:
            if self.strength is not IdentityLinkStrength.authoritative:
                raise ValueError("stable shared key evidence must be authoritative")
            if not any(
                item.kind is IdentityLinkTokenKind.stable_shared_key and item.authoritative
                for item in self.matched_tokens
            ):
                raise ValueError("stable shared key evidence must name its authority token")
        elif self.strength is IdentityLinkStrength.authoritative:
            raise ValueError("fuzzy identity evidence cannot be authoritative")
        expected = identity_link_checksum(self.model_dump(mode="json"), "content_checksum")
        if self.content_checksum != expected:
            raise ValueError("identity link evidence checksum mismatch")
        return self


class IdentityLinkProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str = Field(min_length=1)
    batch_id: str = Field(min_length=1)
    left_record_id: str = Field(min_length=1)
    right_record_id: str = Field(min_length=1)
    evidence: IdentityLinkEvidence
    state: Literal[IdentityLinkOutcomeState.linked, IdentityLinkOutcomeState.held]
    authority: IdentityLinkAuthority | None = None
    created_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _state_authority_and_checksum(self) -> IdentityLinkProposal:
        if self.left_record_id == self.right_record_id:
            raise ValueError("an identity link proposal needs distinct records")
        if self.state is IdentityLinkOutcomeState.linked:
            if self.authority is not IdentityLinkAuthority.stable_shared_key:
                raise ValueError("automatic identity links require stable-key authority")
            if self.evidence.evidence_class is not IdentityLinkEvidenceClass.stable_shared_key:
                raise ValueError("automatic identity links require stable-key evidence")
        elif self.authority is not None:
            raise ValueError("held proposals carry no merge authority")
        expected = identity_link_checksum(
            _without(self.model_dump(mode="json"), "proposal_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("identity link proposal checksum mismatch")
        expected_id = f"identity-link-proposal-{expected}"
        if self.proposal_id != expected_id:
            raise ValueError("identity link proposal ID mismatch")
        return self


class IdentityLinkHold(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    hold_id: str = Field(min_length=1)
    proposal_id: str = Field(min_length=1)
    evidence_class: IdentityLinkEvidenceClass
    strength: IdentityLinkStrength
    class_rank: int = Field(ge=1)
    created_at: AwareDatetime

    @model_validator(mode="after")
    def _rank_and_id(self) -> IdentityLinkHold:
        if self.evidence_class is IdentityLinkEvidenceClass.stable_shared_key:
            raise ValueError("an authoritative unique stable key is not a hold")
        if self.class_rank != EVIDENCE_CLASS_RANK[self.evidence_class]:
            raise ValueError("identity link hold class rank mismatch")
        if self.hold_id != identity_link_id("hold", {"proposal_id": self.proposal_id}):
            raise ValueError("identity link hold ID mismatch")
        return self


class IdentityLinkResolution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: str = Field(min_length=1)
    hold_id: str = Field(min_length=1)
    decision: Literal["same_person", "different_people"]
    authority: IdentityLinkAuthority = IdentityLinkAuthority.operator
    decided_by: NonBlankText
    reason: NonBlankText
    decided_at: AwareDatetime

    @model_validator(mode="after")
    def _operator_decision_identity(self) -> IdentityLinkResolution:
        expected = identity_link_id("decision", self.model_dump(mode="json"), "decision_id")
        if self.decision_id != expected:
            raise ValueError("identity link operator decision ID mismatch")
        return self


class IdentityLinkRecordOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str = Field(min_length=1)
    left_record_id: str = Field(min_length=1)
    state: IdentityLinkOutcomeState
    proposal_ids: tuple[str, ...] = ()
    recorded_at: AwareDatetime

    @model_validator(mode="after")
    def _outcome_shape(self) -> IdentityLinkRecordOutcome:
        if self.state is IdentityLinkOutcomeState.unlinkable and self.proposal_ids:
            raise ValueError("unlinkable identity records cannot name proposals")
        if self.state is not IdentityLinkOutcomeState.unlinkable and not self.proposal_ids:
            raise ValueError("linked/held identity records must name proposals")
        return self


class IdentityLinkPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposals: tuple[IdentityLinkProposal, ...]
    holds: tuple[IdentityLinkHold, ...]
    outcomes: tuple[IdentityLinkRecordOutcome, ...]
    next_cursor: str | None
    terminal: bool
    peak_candidates_per_record: int = Field(ge=0)


class IdentityLinkClassMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_class: IdentityLinkEvidenceClass
    true_positive: int = Field(ge=0)
    false_positive: int = Field(ge=0)
    false_negative: int = Field(ge=0)
    precision: float | None = Field(default=None, ge=0, le=1)
    recall: float | None = Field(default=None, ge=0, le=1)


class IdentityLinkMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str = Field(min_length=1)
    total: int = Field(ge=0)
    linked: int = Field(ge=0)
    held: int = Field(ge=0)
    unlinkable: int = Field(ge=0)
    link_rate: float = Field(ge=0, le=1)
    hold_rate: float = Field(ge=0, le=1)
    unlinkable_rate: float = Field(ge=0, le=1)
    per_class: tuple[IdentityLinkClassMetrics, ...] = ()


class SyntheticIdentityTruth(BaseModel):
    """Fixture-only expected entity/class; never copied into runtime proposals."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: str = Field(min_length=1)
    truth_entity_id: str = Field(min_length=1)
    expected_class: IdentityLinkEvidenceClass | None = None


class IdentityLinkStore(Protocol):
    def put_identity_link_records(self, records: tuple[IdentityLinkRecord, ...]) -> None: ...
    def identity_link_record(self, record_id: str) -> IdentityLinkRecord | None: ...
    def identity_link_snapshot_checksum(self, key: IdentityLinkBatchKey) -> str: ...
    def claim_identity_link_batch(
        self, receipt: IdentityLinkBatchReceipt
    ) -> IdentityLinkBatchReceipt | None: ...
    def identity_link_batch(self, batch_id: str) -> IdentityLinkBatchReceipt | None: ...
    def identity_link_record_page(
        self, key: IdentityLinkBatchKey, cursor: str | None, limit: int
    ) -> tuple[IdentityLinkRecord, ...]: ...
    def identity_link_candidates(
        self, record: IdentityLinkRecord, key: IdentityLinkBatchKey, limit: int
    ) -> tuple[IdentityLinkRecord, ...]: ...
    def identity_link_authority_unique(
        self,
        left: IdentityLinkRecord,
        right: IdentityLinkRecord,
        key: IdentityLinkBatchKey,
    ) -> bool: ...
    def commit_identity_link_page(
        self, batch_id: str, claim_token: str, page: IdentityLinkPage
    ) -> IdentityLinkBatchReceipt: ...
    def open_identity_link_holds(
        self,
        evidence_class: IdentityLinkEvidenceClass | None = None,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> tuple[IdentityLinkHold, ...]: ...
    def resolve_identity_link_hold(
        self, resolution: IdentityLinkResolution
    ) -> IdentityLinkResolution: ...
    def sample_identity_link_holds(
        self, evidence_class: IdentityLinkEvidenceClass, *, seed: str, limit: int
    ) -> tuple[IdentityLinkHold, ...]: ...


def identity_link_checksum(document: object, excluded_key: str | None = None) -> str:
    payload = document.model_dump(mode="json") if isinstance(document, BaseModel) else document
    if excluded_key is not None and isinstance(payload, dict):
        payload = {key: value for key, value in payload.items() if key != excluded_key}
    return hashlib.sha256(canonical_json(to_jsonable_python(payload)).encode()).hexdigest()


def _without(document: dict[str, object], *keys: str) -> dict[str, object]:
    return {key: value for key, value in document.items() if key not in keys}


def identity_link_id(kind: str, document: object, excluded_key: str | None = None) -> str:
    return f"identity-link-{kind}-{identity_link_checksum(document, excluded_key)}"


def build_identity_link_record(**values: object) -> IdentityLinkRecord:
    payload = dict(values)
    checksum = identity_link_checksum(payload)
    payload["content_checksum"] = checksum
    payload["record_id"] = f"identity-link-record-{checksum}"
    return IdentityLinkRecord.model_validate(payload)


def build_identity_link_evidence(**values: object) -> IdentityLinkEvidence:
    payload = dict(values)
    payload["content_checksum"] = identity_link_checksum(payload)
    return IdentityLinkEvidence.model_validate(payload)


def build_identity_link_proposal(**values: object) -> IdentityLinkProposal:
    payload = dict(values)
    checksum = identity_link_checksum(payload)
    payload["content_checksum"] = checksum
    payload["proposal_id"] = f"identity-link-proposal-{checksum}"
    return IdentityLinkProposal.model_validate(payload)


def build_identity_link_resolution(**values: object) -> IdentityLinkResolution:
    payload = dict(values)
    payload["decision_id"] = identity_link_id("decision", payload)
    return IdentityLinkResolution.model_validate(payload)


__all__ = [
    "EVIDENCE_CLASS_RANK",
    "IdentityLinkAuthority",
    "IdentityLinkBatchKey",
    "IdentityLinkBatchReceipt",
    "IdentityLinkBatchState",
    "IdentityLinkClassMetrics",
    "IdentityLinkEvidence",
    "IdentityLinkEvidenceClass",
    "IdentityLinkHold",
    "IdentityLinkMetrics",
    "IdentityLinkOutcomeState",
    "IdentityLinkPage",
    "IdentityLinkProposal",
    "IdentityLinkRecord",
    "IdentityLinkRecordOutcome",
    "IdentityLinkResolution",
    "IdentityLinkStore",
    "IdentityLinkStrength",
    "IdentityLinkToken",
    "IdentityLinkTokenKind",
    "SyntheticIdentityTruth",
    "build_identity_link_evidence",
    "build_identity_link_proposal",
    "build_identity_link_record",
    "build_identity_link_resolution",
    "identity_link_checksum",
    "identity_link_id",
]
