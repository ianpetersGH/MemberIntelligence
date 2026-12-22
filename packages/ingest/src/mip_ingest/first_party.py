"""Approved Phase-8.2 observation to canonical first-party event materialization."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from pydantic import ValidationError

from mip_contracts.activation import CapabilityKey
from mip_contracts.enums import ProductionEffect
from mip_contracts.first_party import (
    CANONICAL_MODEL_BY_KIND,
    CandidateAdmission,
    CanonicalApplyKey,
    CanonicalApplyQuarantine,
    CanonicalApplyReceipt,
    CanonicalApplyState,
    CanonicalEventRevision,
    CanonicalLogicalEvent,
    CanonicalMappingBinding,
    CanonicalPOSLineItem,
    CanonicalPOSReversal,
    CanonicalPOSTransaction,
    CanonicalRevisionObservation,
    CanonicalSupersession,
    DetectorDecision,
    FirstPartyFactProjection,
    FirstPartyProvenance,
    FirstPartySlotProjection,
    FirstPartySourceRegistration,
    FirstPartyStore,
    FirstPartySubjectAssignment,
    FirstPartySubjectNode,
    OriginClass,
    SupersessionKind,
    SupersessionSignalDeclaration,
    SupersessionSignalStyle,
    canonical_binding_checksum,
    first_party_event_id,
    first_party_revision_id,
)
from mip_contracts.source_chassis import (
    CanonicalObservation,
    EvidenceScope,
    ReplayReceipt,
    ReplayState,
    SourceChassisStore,
    canonical_json,
    mapping_proposal_checksum,
)


class CanonicalMappingRefused(ValueError):
    """The exact approved structural/semantic mapping chain is unavailable or changed."""


DecisionBuilder = Callable[
    [tuple[CanonicalEventRevision, ...], datetime, dict[str, str]],
    tuple[tuple[DetectorDecision, ...], tuple[CandidateAdmission, ...]],
]


class FirstPartyActivationContext(Protocol):
    capability: CapabilityKey

    def construct_nonproduction(self, factory: Callable[[], Any]) -> Any: ...

    def effect_operation(self, effect: ProductionEffect) -> AbstractContextManager[None]: ...

    def authorized_fingerprint(self) -> str: ...


def _checksum(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _deterministic_id(prefix: str, value: object) -> str:
    return prefix + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _at_path(document: Mapping[str, object], path: str) -> object:
    value: object = document
    for component in path.split("."):
        if not isinstance(value, Mapping) or component not in value:
            raise KeyError(path)
        value = value[component]
    return value


def _subject(
    binding: CanonicalMappingBinding,
    observation: CanonicalObservation,
    origin: OriginClass,
    applied_at: datetime,
) -> FirstPartySubjectNode | None:
    if binding.subject_key_field is None:
        return None
    source_subject_key = str(_at_path(observation.canonical_fields, binding.subject_key_field))
    if not source_subject_key.strip():
        raise KeyError(binding.subject_key_field)
    identity = [
        observation.source_id,
        observation.evidence_scope.value,
        str(origin),
        source_subject_key,
    ]
    node_id = _deterministic_id("first-party-subject-", identity)
    return FirstPartySubjectNode(
        subject_node_id=node_id,
        source_id=observation.source_id,
        evidence_scope=observation.evidence_scope,
        origin_class=origin,
        source_subject_key=source_subject_key,
        provisional_person_id=_deterministic_id("first-party-person-", identity),
        provisional_household_id=_deterministic_id("first-party-household-", identity),
        created_at=applied_at,
    )


def _related_subject(
    binding: CanonicalMappingBinding,
    observation: CanonicalObservation,
    origin: OriginClass,
    applied_at: datetime,
) -> FirstPartySubjectNode | None:
    """Build the second node of a declared family relationship from the same source spine."""
    if binding.related_subject_key_field is None:
        return None
    source_subject_key = str(
        _at_path(observation.canonical_fields, binding.related_subject_key_field)
    )
    if not source_subject_key.strip():
        raise KeyError(binding.related_subject_key_field)
    identity = [
        observation.source_id,
        observation.evidence_scope.value,
        str(origin),
        source_subject_key,
    ]
    return FirstPartySubjectNode(
        subject_node_id=_deterministic_id("first-party-subject-", identity),
        source_id=observation.source_id,
        evidence_scope=observation.evidence_scope,
        origin_class=origin,
        source_subject_key=source_subject_key,
        provisional_person_id=_deterministic_id("first-party-person-", identity),
        provisional_household_id=_deterministic_id("first-party-household-", identity),
        created_at=applied_at,
    )


def _body_subject(revision: CanonicalEventRevision) -> str | None:
    for field in (
        "subject_node_id",
        "purchaser_subject_node_id",
        "beneficiary_subject_node_id",
        "booker_subject_node_id",
    ):
        value = getattr(revision.body, field, None)
        if value:
            return str(value)
    return None


_TRUTHY_TOMBSTONE = frozenset({"true", "t", "yes", "y", "1", "deleted", "merged"})


def _is_truthy_flag(value: object) -> bool:
    """Did the source mark this row deleted?

    Deliberately narrow. A source that writes ``"false"`` or ``0`` or nothing at all in
    its deletion column means "not deleted", and a permissive reading of that column is
    the difference between superseding one record and superseding a whole batch.
    """

    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_TOMBSTONE
    return False


def _is_tombstone(signal: SupersessionSignalDeclaration, observation: CanonicalObservation) -> bool:
    if signal.style is not SupersessionSignalStyle.tombstone_row:
        return False
    assert signal.deletion_flag_field is not None
    try:
        flag = _at_path(observation.canonical_fields, signal.deletion_flag_field)
    except KeyError:
        return False
    return _is_truthy_flag(flag)


def superseded_event_ids(revisions: tuple[CanonicalEventRevision, ...]) -> frozenset[str]:
    """Which events a revision set says are no longer current at source (spec §3.2).

    Read from the revisions themselves rather than from a flag on the event row, because
    §3.1 forbids editing the event: a supersession is a new revision, and "is superseded"
    is therefore a question about the revision history, not a column anyone can set.
    """

    return frozenset(
        revision.body.superseded_event_id
        for revision in revisions
        if isinstance(revision.body, CanonicalSupersession)
    )


def current_revisions_excluding_superseded(
    revisions: tuple[CanonicalEventRevision, ...],
) -> tuple[CanonicalEventRevision, ...]:
    """The reader every product surface gets: current, minus what stopped being current.

    The supersession revisions themselves are dropped too. They are evidence about the
    ledger, not business records — a detector handed one would be handed an event that
    never happened.
    """

    retired = superseded_event_ids(revisions)
    return tuple(
        revision
        for revision in revisions
        if revision.event_id not in retired and not isinstance(revision.body, CanonicalSupersession)
    )


def _projections(
    revisions: tuple[CanonicalEventRevision, ...],
    now: datetime,
    *,
    slot_revisions: tuple[CanonicalEventRevision, ...] | None = None,
) -> tuple[
    tuple[FirstPartyFactProjection, ...],
    tuple[FirstPartySlotProjection, ...],
]:
    facts: list[FirstPartyFactProjection] = []
    latest: dict[tuple[str, str, EvidenceScope], CanonicalEventRevision] = {}
    for revision in revisions:
        subject = _body_subject(revision)
        if subject is None:
            continue
        kind = revision.body.event_kind.value
        facts.append(
            FirstPartyFactProjection(
                scoped_fact_id=_deterministic_id(
                    "first-party-fact-", [revision.revision_id, subject, kind]
                ),
                revision_id=revision.revision_id,
                source_id=revision.provenance.source_id,
                evidence_scope=revision.provenance.evidence_scope,
                origin_class=revision.provenance.origin_class,
                subject_node_id=subject,
                fact_name=kind,
                fact_value=revision.body.model_dump(mode="json"),
                valid_from=revision.effective_at,
            )
        )
    for revision in slot_revisions or revisions:
        subject = _body_subject(revision)
        if subject is None:
            continue
        body = revision.body
        # A supersession competes for the slot it *retires*, not for a slot of its own.
        # Doing it here rather than in a later pass is what makes re-add work: a source
        # that deletes a lead and sends it again produces a newer business revision, and
        # ordinary recency then decides, with no special case for undoing a retirement.
        slot_name = (
            body.superseded_event_kind.value
            if isinstance(body, CanonicalSupersession)
            else body.event_kind.value
        )
        key = (
            subject,
            slot_name,
            revision.provenance.evidence_scope,
        )
        old = latest.get(key)
        observed = revision.observed_at or revision.effective_at
        if old is None or (
            revision.effective_at,
            observed,
            revision.applied_at,
            revision.revision_id,
        ) > (
            old.effective_at,
            old.observed_at or old.effective_at,
            old.applied_at,
            old.revision_id,
        ):
            latest[key] = revision
    # A retired slot goes to UNKNOWN, not ABSENT, deliberately. The source stopped
    # carrying the record; it did not tell us the thing is false. F2.6's rule is the whole
    # reason the state exists — a slot is never implicitly empty and never implicitly zero
    # — and "the source deleted its copy" is a statement about the source, not the member.
    # The retiring supersession stays the supporting revision, so an operator reading the
    # slot can see *why* it went unknown without joining anything.
    slots = tuple(
        FirstPartySlotProjection(
            subject_node_id=key[0],
            slot_name=key[1],
            evidence_scope=key[2],
            state="UNKNOWN" if isinstance(revision.body, CanonicalSupersession) else "CONFIRMED",
            supporting_revision_id=revision.revision_id,
            computed_at=now,
        )
        for key, revision in sorted(latest.items())
    )
    return tuple(facts), slots


class CanonicalFirstPartyMaterializer:
    """Validate exact mapping lineage and complete one restart-safe canonical batch."""

    def __init__(self, store: SourceChassisStore | FirstPartyStore) -> None:
        self.store = store

    def _validated_binding(self, binding_id: str, replay_id: str) -> CanonicalMappingBinding:
        binding = self.store.canonical_binding(binding_id)
        approval = self.store.canonical_binding_approval(binding_id)
        if binding is None or approval is None:
            raise CanonicalMappingRefused("canonical binding is absent or unapproved")
        if canonical_binding_checksum(binding) != binding.binding_checksum:
            raise CanonicalMappingRefused("canonical binding content changed after approval")
        if approval.expected_binding_checksum != binding.binding_checksum:
            raise CanonicalMappingRefused("canonical binding approval checksum is stale")
        proposal = self.store.mapping_proposal(binding.mapping_id)
        mapping_approval = self.store.mapping_approval(binding.mapping_id)
        replay = self.store.replay_receipt_by_id(replay_id)
        if proposal is None or mapping_approval is None or replay is None:
            raise CanonicalMappingRefused("approved Phase 8.2 replay lineage is incomplete")
        if replay.state is not ReplayState.complete:
            raise CanonicalMappingRefused("Phase 8.2 replay is not complete")
        if mapping_proposal_checksum(proposal) != proposal.proposal_checksum:
            raise CanonicalMappingRefused("Phase 8.2 mapping content changed after approval")
        if mapping_approval.expected_proposal_checksum != proposal.proposal_checksum:
            raise CanonicalMappingRefused("Phase 8.2 mapping approval checksum is stale")
        if binding.approved_mapping_checksum != proposal.proposal_checksum:
            raise CanonicalMappingRefused("binding does not pin the approved Phase 8.2 mapping")
        if (
            replay.mapping_id != binding.mapping_id
            or replay.key.approved_proposal_checksum != proposal.proposal_checksum
        ):
            raise CanonicalMappingRefused("replay does not use the binding's approved mapping")
        if (binding.source_id, binding.evidence_scope) != (
            proposal.source_id,
            proposal.evidence_scope,
        ):
            raise CanonicalMappingRefused("binding source or scope differs from structural mapping")
        if (
            binding.state_map != proposal.state_values
            or binding.product_map != proposal.product_values
        ):
            raise CanonicalMappingRefused(
                "binding semantic maps differ from approved structural mapping"
            )
        if (proposal.schema_fingerprint, proposal.parser_version) != (
            replay.schema_fingerprint,
            replay.key.parser_version,
        ):
            raise CanonicalMappingRefused("replay schema/parser differs from approved mapping")
        return binding

    def apply(
        self,
        *,
        replay_id: str,
        binding_id: str,
        origin_class: OriginClass,
        effective_cutoff: datetime,
        applied_at: datetime | None = None,
        lease_seconds: int = 300,
        decision_builder: DecisionBuilder | None = None,
        activation_context: FirstPartyActivationContext | None = None,
    ) -> CanonicalApplyReceipt:
        binding = self._validated_binding(binding_id, replay_id)
        registration = self.store.first_party_source(binding.source_id, binding.evidence_scope)
        if registration is None or registration.origin_class is not origin_class:
            raise CanonicalMappingRefused("source registration is absent or origin does not match")

        def operation(capability_fingerprint: str | None = None) -> CanonicalApplyReceipt:
            return self._apply_authorized(
                replay_id=replay_id,
                binding_id=binding_id,
                origin_class=origin_class,
                effective_cutoff=effective_cutoff,
                applied_at=applied_at,
                lease_seconds=lease_seconds,
                decision_builder=decision_builder,
                capability_fingerprint=capability_fingerprint,
            )

        if registration.evidence_scope is EvidenceScope.fixture:
            if registration.origin_class not in {
                OriginClass.synthetic,
                OriginClass.recorded_fixture,
            }:
                raise CanonicalMappingRefused("fixture apply requires a fixture origin")
            if activation_context is None:
                return operation()
            self._matching_capability(registration, activation_context)
            return activation_context.construct_nonproduction(operation)
        if activation_context is None:
            raise CanonicalMappingRefused(
                "live shadow/production apply requires activation context"
            )
        self._matching_capability(registration, activation_context)
        if registration.evidence_scope is EvidenceScope.shadow:
            return activation_context.construct_nonproduction(operation)
        if decision_builder is None:
            raise CanonicalMappingRefused(
                "production canonical apply requires atomic detector recomputation"
            )
        with activation_context.effect_operation(ProductionEffect.queue):
            return operation(activation_context.authorized_fingerprint())

    @staticmethod
    def _matching_capability(
        registration: FirstPartySourceRegistration,
        activation_context: FirstPartyActivationContext,
    ) -> None:
        if activation_context.capability != registration.capability:
            raise CanonicalMappingRefused("activation context does not match source registration")

    def _supersessions(
        self,
        *,
        binding: CanonicalMappingBinding,
        signal: SupersessionSignalDeclaration,
        replay: ReplayReceipt,
        origin_class: OriginClass,
        tombstones: list[CanonicalObservation],
        present_observations: tuple[CanonicalObservation, ...],
        current_by_event: dict[str, CanonicalEventRevision],
        effective_cutoff: datetime,
        now: datetime,
        apply_id: str,
        mapping_approved_at: datetime,
        binding_approved_at: datetime,
    ) -> tuple[
        list[tuple[CanonicalEventRevision, CanonicalObservation]],
        list[CanonicalApplyQuarantine],
    ]:
        """Turn this batch's declared deletion signal into supersession revisions.

        Both styles land on the same shape — a new revision on the *affected* logical
        event, never an edit and never a delete — which is what makes §3.3 free: an as-of
        reader before the supersession's effective time still resolves the original
        revision, because the original revision is still there.

        Refusals are quarantined rather than raised. A tombstone for a record we never
        received is a mapping or ordering problem in one row; failing the whole apply for
        it would make a source's own housekeeping able to stop its ingest.
        """

        artifact_checksum = replay.key.artifact_checksum
        artifact = self.store.captured_artifact_by_checksum(
            binding.source_id, binding.evidence_scope, artifact_checksum
        )
        effective_at = artifact.received_at if artifact is not None else now
        derived: list[tuple[CanonicalEventRevision, CanonicalObservation]] = []
        quarantines: list[CanonicalApplyQuarantine] = []
        if effective_at > effective_cutoff:
            return derived, quarantines

        def event_of(logical_key: str) -> str:
            return first_party_event_id(
                binding.source_id,
                binding.evidence_scope,
                origin_class,
                binding.event_kind,
                logical_key,
            )

        def target_subject(event_id: str) -> str | None:
            current = current_by_event.get(event_id)
            if current is None or isinstance(current.body, CanonicalSupersession):
                return None
            return _body_subject(current)

        def refuse(observation: CanonicalObservation, reason: str) -> None:
            quarantines.append(
                CanonicalApplyQuarantine(
                    apply_id=apply_id,
                    observation_id=observation.observation_id,
                    reason=reason,
                    recorded_at=now,
                )
            )

        targets: list[tuple[str, str | None, CanonicalObservation]] = []
        if signal.style is SupersessionSignalStyle.tombstone_row:
            for observation in tombstones:
                try:
                    logical_key = str(
                        _at_path(observation.canonical_fields, binding.logical_event_key_field)
                    )
                except KeyError:
                    refuse(observation, "missing_identity_key")
                    continue
                survivor_key: str | None = None
                if signal.merge_survivor_key_field is not None:
                    try:
                        raw = _at_path(
                            observation.canonical_fields, signal.merge_survivor_key_field
                        )
                    except KeyError:
                        raw = None
                    survivor_key = str(raw) if raw not in (None, "") else None
                targets.append((logical_key, survivor_key, observation))
        else:
            # Absence is only evidence when the batch *declared* it was everything. A
            # partial batch read as a full snapshot supersedes every record it happened
            # not to carry, which is the one failure in this phase that loses data at
            # product-read time rather than merely being wrong.
            if artifact is None or artifact.completeness != "complete":
                return derived, quarantines
            if not present_observations:
                # No row of the batch can carry the provenance for an absence, and an
                # empty "full snapshot" is far more likely to be a broken export than a
                # source that deleted everything. Offboarding is the path for that.
                return derived, quarantines
            anchor = min(present_observations, key=lambda row: row.row_ordinal)
            present: set[str] = set()
            for observation in present_observations:
                try:
                    present.add(
                        str(_at_path(observation.canonical_fields, binding.logical_event_key_field))
                    )
                except KeyError:
                    continue
            for event_id, current in sorted(current_by_event.items()):
                if isinstance(current.body, CanonicalSupersession):
                    continue
                if current.body.event_kind is not binding.event_kind:
                    continue
                if current.provenance.source_id != binding.source_id:
                    continue
                key = current.body.logical_source_event_key
                if key in present:
                    continue
                del event_id
                targets.append((key, None, anchor))

        for logical_key, survivor_key, observation in targets:
            event_id = event_of(logical_key)
            subject_node_id = target_subject(event_id)
            if subject_node_id is None:
                # Nothing to supersede: either the record was never received, or it is
                # already superseded and this is a duplicate signal.
                refuse(observation, "supersession_target_absent")
                continue
            survivor_event_id: str | None = None
            survivor_subject: str | None = None
            if survivor_key is not None:
                survivor_event_id = event_of(survivor_key)
                survivor_subject = target_subject(survivor_event_id)
                if survivor_subject is None:
                    refuse(observation, "supersession_target_absent")
                    continue
            body = CanonicalSupersession(
                logical_source_event_key=logical_key,
                effective_at=effective_at,
                supersession_key=f"{logical_key}@{artifact_checksum[:12]}",
                superseded_event_id=event_id,
                superseded_event_kind=binding.event_kind,
                subject_node_id=subject_node_id,
                supersession_kind=(
                    SupersessionKind.source_merge
                    if survivor_event_id is not None
                    else SupersessionKind.source_deletion
                ),
                signal_style=signal.style,
                signal_artifact_checksum=artifact_checksum,
                signal_replay_id=replay.replay_id,
                survivor_event_id=survivor_event_id,
                survivor_subject_node_id=survivor_subject,
            )
            revision_id = first_party_revision_id(
                event_id,
                binding.canonical_schema_version,
                binding.binding_id,
                binding.binding_checksum,
                binding.approved_mapping_checksum,
                body.effective_at,
                body,
            )
            body_checksum = _checksum(body.model_dump(mode="json"))
            provenance = FirstPartyProvenance(
                source_id=observation.source_id,
                evidence_scope=observation.evidence_scope,
                origin_class=origin_class,
                replay_id=observation.replay_id,
                observation_id=observation.observation_id,
                artifact_checksum=observation.artifact_checksum,
                row_ordinal=observation.row_ordinal,
                source_record_id=observation.source_record_id,
                mapping_id=binding.mapping_id,
                mapping_version=observation.mapping_version,
                approved_mapping_checksum=binding.approved_mapping_checksum,
                binding_id=binding.binding_id,
                binding_version=binding.version,
                binding_checksum=binding.binding_checksum,
                canonical_schema_version=binding.canonical_schema_version,
                history_complete=binding.history_complete,
                mapping_approved_at=mapping_approved_at,
                binding_approved_at=binding_approved_at,
                observed_at=observation.observed_at,
                effective_at=body.effective_at,
                applied_at=now,
                content_checksum=_checksum(
                    {
                        "observation_id": observation.observation_id,
                        "revision_id": revision_id,
                        "body_checksum": body_checksum,
                    }
                ),
            )
            derived.append(
                (
                    CanonicalEventRevision(
                        revision_id=revision_id,
                        event_id=event_id,
                        body=body,
                        provenance=provenance,
                        effective_at=body.effective_at,
                        observed_at=observation.observed_at,
                        applied_at=now,
                        content_checksum=body_checksum,
                    ),
                    observation,
                )
            )
        return derived, quarantines

    def _apply_authorized(
        self,
        *,
        replay_id: str,
        binding_id: str,
        origin_class: OriginClass,
        effective_cutoff: datetime,
        applied_at: datetime | None = None,
        lease_seconds: int = 300,
        decision_builder: DecisionBuilder | None = None,
        capability_fingerprint: str | None = None,
    ) -> CanonicalApplyReceipt:
        now = applied_at or datetime.now(tz=UTC)
        binding = self._validated_binding(binding_id, replay_id)
        registration = self.store.first_party_source(binding.source_id, binding.evidence_scope)
        if registration is None or registration.origin_class != origin_class:
            raise CanonicalMappingRefused("source registration is absent or origin does not match")
        replay = self.store.replay_receipt_by_id(replay_id)
        assert replay is not None
        mapping_approval = self.store.mapping_approval(binding.mapping_id)
        binding_approval = self.store.canonical_binding_approval(binding.binding_id)
        assert mapping_approval is not None and binding_approval is not None
        key = CanonicalApplyKey(
            replay_id=replay_id,
            binding_id=binding.binding_id,
            binding_checksum=binding.binding_checksum,
            canonical_schema_version=binding.canonical_schema_version,
            effective_cutoff=effective_cutoff,
            origin_class=origin_class,
        )
        apply_id = _deterministic_id("canonical-apply-", key.model_dump(mode="json"))
        claim = CanonicalApplyReceipt(
            apply_id=apply_id,
            key=key,
            state=CanonicalApplyState.running,
            claim_token=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
            attempt=1,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            event_count=0,
            revision_count=0,
            quarantine_count=0,
            started_at=now,
        )
        claimed = self.store.claim_canonical_apply(claim)
        if claimed is None:
            raise ValueError("canonical apply is already running under an active lease")
        if claimed.state is CanonicalApplyState.complete:
            return claimed

        subjects: dict[str, FirstPartySubjectNode] = {}
        events: dict[str, CanonicalLogicalEvent] = {}
        revisions: dict[str, CanonicalEventRevision] = {}
        links: dict[tuple[str, str], CanonicalRevisionObservation] = {}
        quarantines: list[CanonicalApplyQuarantine] = []
        observations = tuple(
            row
            for row in self.store.observations_for_source(binding.source_id, binding.evidence_scope)
            if row.replay_id == replay_id
        )
        signal = binding.supersession_signal
        tombstones: list[CanonicalObservation] = []
        for observation in observations:
            if signal is not None and _is_tombstone(signal, observation):
                # A tombstone is not a business record with a missing field; it is the
                # source saying the record is gone. Canonicalizing it as an ordinary body
                # would quarantine it for the fields a deleted row no longer carries, and
                # the deletion signal would be lost in the quarantine noise.
                tombstones.append(observation)
                continue
            try:
                subject = _subject(binding, observation, origin_class, now)
                if subject is not None:
                    stored_subject = self.store.first_party_subject(subject.subject_node_id)
                    subject = stored_subject or subject
                    subjects[subject.subject_node_id] = subject
                related_subject = _related_subject(binding, observation, origin_class, now)
                if related_subject is not None:
                    stored_related = self.store.first_party_subject(related_subject.subject_node_id)
                    related_subject = stored_related or related_subject
                    subjects[related_subject.subject_node_id] = related_subject
                logical_key = str(
                    _at_path(observation.canonical_fields, binding.logical_event_key_field)
                )
                if not logical_key.strip():
                    raise KeyError(binding.logical_event_key_field)
                body_document: dict[str, Any] = {
                    target: _at_path(observation.canonical_fields, source)
                    for target, source in binding.field_map.items()
                }
                body_document["logical_source_event_key"] = logical_key
                body_document["event_kind"] = binding.event_kind.value
                if subject is not None and binding.subject_target_field is not None:
                    body_document[binding.subject_target_field] = subject.subject_node_id
                if related_subject is not None and binding.related_subject_target_field is not None:
                    body_document[binding.related_subject_target_field] = (
                        related_subject.subject_node_id
                    )
                body = CANONICAL_MODEL_BY_KIND[binding.event_kind].model_validate(body_document)
                if body.effective_at > effective_cutoff:
                    continue
                event_id = first_party_event_id(
                    observation.source_id,
                    observation.evidence_scope,
                    origin_class,
                    binding.event_kind,
                    logical_key,
                )
                event = CanonicalLogicalEvent(
                    event_id=event_id,
                    source_id=observation.source_id,
                    evidence_scope=observation.evidence_scope,
                    origin_class=origin_class,
                    event_kind=binding.event_kind,
                    logical_source_event_key=logical_key,
                    created_at=now,
                )
                event = self.store.canonical_event(event_id) or event
                events[event_id] = event
                revision_id = first_party_revision_id(
                    event_id,
                    binding.canonical_schema_version,
                    binding.binding_id,
                    binding.binding_checksum,
                    binding.approved_mapping_checksum,
                    body.effective_at,
                    body,
                )
                body_checksum = _checksum(body.model_dump(mode="json"))
                provenance_document = {
                    "observation_id": observation.observation_id,
                    "revision_id": revision_id,
                    "body_checksum": body_checksum,
                }
                provenance = FirstPartyProvenance(
                    source_id=observation.source_id,
                    evidence_scope=observation.evidence_scope,
                    origin_class=origin_class,
                    replay_id=observation.replay_id,
                    observation_id=observation.observation_id,
                    artifact_checksum=observation.artifact_checksum,
                    row_ordinal=observation.row_ordinal,
                    source_record_id=observation.source_record_id,
                    mapping_id=binding.mapping_id,
                    mapping_version=observation.mapping_version,
                    approved_mapping_checksum=binding.approved_mapping_checksum,
                    binding_id=binding.binding_id,
                    binding_version=binding.version,
                    binding_checksum=binding.binding_checksum,
                    canonical_schema_version=binding.canonical_schema_version,
                    history_complete=binding.history_complete,
                    mapping_approved_at=mapping_approval.approved_at,
                    binding_approved_at=binding_approval.approved_at,
                    observed_at=observation.observed_at,
                    effective_at=body.effective_at,
                    applied_at=now,
                    content_checksum=_checksum(provenance_document),
                )
                revision = CanonicalEventRevision(
                    revision_id=revision_id,
                    event_id=event_id,
                    body=body,
                    provenance=provenance,
                    effective_at=body.effective_at,
                    observed_at=observation.observed_at,
                    applied_at=now,
                    content_checksum=body_checksum,
                )
                revision = self.store.canonical_revision(revision_id) or revision
                revisions[revision_id] = revision
                link = CanonicalRevisionObservation(
                    revision_id=revision_id,
                    observation_id=observation.observation_id,
                    replay_id=observation.replay_id,
                    linked_at=now,
                )
                links[(revision_id, observation.observation_id)] = link
            except (KeyError, TypeError, ValidationError, ValueError):
                quarantines.append(
                    CanonicalApplyQuarantine(
                        apply_id=apply_id,
                        observation_id=observation.observation_id,
                        reason="missing_identity_key"
                        if binding.logical_event_key_field not in observation.canonical_fields
                        else "invalid_canonical_body",
                        recorded_at=now,
                    )
                )
        existing_snapshot = self.store.canonical_revisions_as_of(
            binding.source_id, binding.evidence_scope, effective_cutoff
        )
        candidate_snapshot = {
            row.revision_id: row for row in (*existing_snapshot, *revisions.values())
        }
        current_by_event: dict[str, CanonicalEventRevision] = {}
        for row in candidate_snapshot.values():
            old = current_by_event.get(row.event_id)
            order = (
                row.effective_at,
                row.observed_at or row.effective_at,
                row.applied_at,
                row.revision_id,
            )
            if old is None or order > (
                old.effective_at,
                old.observed_at or old.effective_at,
                old.applied_at,
                old.revision_id,
            ):
                current_by_event[row.event_id] = row
        if signal is not None:
            # Same transaction as the ordinary apply (spec §7): the supersession
            # revisions join ``revisions`` here, so the projections, decisions and
            # withdrawals below all recompute from a snapshot that already knows.
            derived, refused = self._supersessions(
                binding=binding,
                signal=signal,
                replay=replay,
                origin_class=origin_class,
                tombstones=tombstones,
                present_observations=observations,
                current_by_event=current_by_event,
                effective_cutoff=effective_cutoff,
                now=now,
                apply_id=apply_id,
                mapping_approved_at=mapping_approval.approved_at,
                binding_approved_at=binding_approval.approved_at,
            )
            quarantines.extend(refused)
            for revision, observation in derived:
                revisions[revision.revision_id] = revision
                links[(revision.revision_id, observation.observation_id)] = (
                    CanonicalRevisionObservation(
                        revision_id=revision.revision_id,
                        observation_id=observation.observation_id,
                        replay_id=observation.replay_id,
                        linked_at=now,
                    )
                )
                current_by_event[revision.event_id] = revision
        invalid: dict[str, str] = {}
        current_reversals = tuple(
            row for row in current_by_event.values() if isinstance(row.body, CanonicalPOSReversal)
        )
        current_lines = tuple(
            row for row in current_by_event.values() if isinstance(row.body, CanonicalPOSLineItem)
        )
        for revision in tuple(revisions.values()):
            body = revision.body
            inconsistent = False
            if isinstance(body, CanonicalPOSLineItem):
                target = current_by_event.get(body.transaction_event_id)
                inconsistent = (
                    target is None
                    or not isinstance(target.body, CanonicalPOSTransaction)
                    or target.effective_at > revision.effective_at
                    or target.body.currency != body.currency
                    or target.provenance.source_id != revision.provenance.source_id
                    or target.provenance.evidence_scope is not revision.provenance.evidence_scope
                )
            elif isinstance(body, CanonicalPOSReversal):
                target_id = body.target_line_item_event_id or body.target_transaction_event_id
                target = current_by_event.get(str(target_id))
                if body.target_line_item_event_id:
                    target_lines = (
                        (target,)
                        if target is not None and isinstance(target.body, CanonicalPOSLineItem)
                        else ()
                    )
                else:
                    target_lines = tuple(
                        row
                        for row in current_lines
                        if row.body.transaction_event_id == body.target_transaction_event_id
                    )
                reversible = sum(
                    row.body.net_minor_units
                    for row in target_lines
                    if isinstance(row.body, CanonicalPOSLineItem)
                )
                if (
                    reversible == 0
                    and body.target_transaction_event_id is not None
                    and target is not None
                    and isinstance(target.body, CanonicalPOSTransaction)
                ):
                    reversible = target.body.gross_minor_units
                reversed_total = sum(
                    row.body.reversed_minor_units
                    for row in current_reversals
                    if (
                        row.body.target_line_item_event_id == body.target_line_item_event_id
                        and body.target_line_item_event_id is not None
                    )
                    or (
                        row.body.target_transaction_event_id == body.target_transaction_event_id
                        and body.target_transaction_event_id is not None
                    )
                )
                inconsistent = (
                    target is None
                    or (
                        body.target_line_item_event_id is not None
                        and not isinstance(target.body, CanonicalPOSLineItem)
                    )
                    or (
                        body.target_transaction_event_id is not None
                        and not isinstance(target.body, CanonicalPOSTransaction)
                    )
                    or target.effective_at > revision.effective_at
                    or getattr(target.body, "currency", None) != body.currency
                    or target.provenance.source_id != revision.provenance.source_id
                    or target.provenance.evidence_scope is not revision.provenance.evidence_scope
                    or reversible <= 0
                    or reversed_total > reversible
                )
            if inconsistent:
                invalid[revision.revision_id] = revision.event_id
                quarantines.append(
                    CanonicalApplyQuarantine(
                        apply_id=apply_id,
                        observation_id=revision.provenance.observation_id,
                        reason="reversal_inconsistency",
                        recorded_at=now,
                    )
                )
        for revision_id, event_id in invalid.items():
            revisions.pop(revision_id, None)
            for key in tuple(links):
                if key[0] == revision_id:
                    links.pop(key)
            if (
                not any(row.event_id == event_id for row in revisions.values())
                and self.store.canonical_event(event_id) is None
            ):
                events.pop(event_id, None)
        snapshot = {row.revision_id: row for row in (*existing_snapshot, *revisions.values())}
        # Spec §3.2: from the supersession's effective time no detector reads the
        # superseded record as current. The filter is applied once, here, at the seam
        # where the ledger becomes an engine input — rather than asking every detector to
        # remember, which is the version that eventually forgets.
        readable = current_revisions_excluding_superseded(tuple(snapshot.values()))
        decision_rows: tuple[DetectorDecision, ...] = ()
        admission_rows: tuple[CandidateAdmission, ...] = ()
        if decision_builder is not None:
            provisional_households = {
                subject_id: subject.provisional_household_id
                for subject_id, subject in subjects.items()
            }
            for revision in snapshot.values():
                subject_id = _body_subject(revision)
                if subject_id is None or subject_id in provisional_households:
                    continue
                durable_subject = self.store.first_party_subject(subject_id)
                if durable_subject is not None:
                    provisional_households[subject_id] = durable_subject.provisional_household_id
            decision_rows, admission_rows = decision_builder(
                readable, effective_cutoff, provisional_households
            )
            durable_decisions = {
                row.decision_id: row
                for subject in {row.subject_node_id for row in decision_rows}
                for row in self.store.detector_decisions_for(subject)
            }
            normalized_decisions: list[DetectorDecision] = []
            for decision in decision_rows:
                durable = durable_decisions.get(decision.decision_id)
                if durable is None:
                    normalized_decisions.append(decision)
                    continue
                if durable.model_dump(exclude={"decided_at"}) != decision.model_dump(
                    exclude={"decided_at"}
                ):
                    raise ValueError("detector decision identity collision")
                normalized_decisions.append(durable)
            decision_rows = tuple(normalized_decisions)
        if binding.evidence_scope is EvidenceScope.production:
            affected_subjects = {
                subject
                for revision in revisions.values()
                if (subject := _body_subject(revision)) is not None
            }
            for revision in revisions.values():
                if not isinstance(revision.body, CanonicalPOSReversal):
                    continue
                target_id = (
                    revision.body.target_line_item_event_id
                    or revision.body.target_transaction_event_id
                )
                target = next((row for row in snapshot.values() if row.event_id == target_id), None)
                if target is not None and (subject := _body_subject(target)) is not None:
                    affected_subjects.add(subject)
            current_admissions = {
                row.effect_id: row
                for row in self.store.current_candidate_admissions()
                if row.subject_node_id in affected_subjects
            }
            decision_by_id = {
                row.decision_id: row
                for subject in affected_subjects
                for row in self.store.detector_decisions_for(subject)
            }
            for admission in current_admissions.values():
                prior = decision_by_id.get(admission.decision_id)
                if prior is None:
                    raise ValueError("current admission has no reconstructible decision")
                replacements = tuple(
                    row
                    for row in decision_rows
                    if row.subject_node_id == admission.subject_node_id
                    and row.detector is prior.detector
                )
                if not replacements:
                    raise ValueError("production apply omitted an affected detector recomputation")
                withdrawal = next(
                    (
                        row
                        for row in replacements
                        if row.state.value == "withdrawn"
                        and row.prior_decision_id == prior.decision_id
                    ),
                    None,
                )
                if withdrawal is not None and not any(
                    row.decision_id == withdrawal.decision_id
                    and row.state == "withdrawn"
                    and row.withdraws_effect_id == admission.effect_id
                    for row in admission_rows
                ):
                    raise ValueError("production apply omitted an affected queue withdrawal")
        assignments: list[FirstPartySubjectAssignment] = []
        normalized_admissions: list[CandidateAdmission] = []
        for admission in admission_rows:
            subject = subjects.get(admission.subject_node_id) or self.store.first_party_subject(
                admission.subject_node_id
            )
            if subject is None:
                raise ValueError("candidate admission references an absent source-local subject")
            event = admission.candidate_event.model_copy(
                update={
                    "household": subject.provisional_household_id,
                    "person": subject.provisional_person_id,
                    "evidence_ref": admission.effect_id,
                }
            )
            normalized = admission.model_copy(
                update={
                    "provisional_household_id": subject.provisional_household_id,
                    "candidate_event": event,
                    "capability_fingerprint": capability_fingerprint,
                }
            )
            normalized_admissions.append(normalized)
            assignments.append(
                FirstPartySubjectAssignment(
                    assignment_id=_deterministic_id(
                        "first-party-assignment-",
                        [subject.subject_node_id, admission.effect_id, "source_local_provisional"],
                    ),
                    subject_node_id=subject.subject_node_id,
                    assignment_method="source_local_provisional",
                    product_person_id=subject.provisional_person_id,
                    product_household_id=subject.provisional_household_id,
                    evidence_scope=subject.evidence_scope,
                    evidence_ref=admission.effect_id,
                    assigned_at=admission.admitted_at,
                )
            )
        admission_rows = tuple(normalized_admissions)
        # Detector truth is point-in-time at ``effective_cutoff``.  The slot table is a
        # different projection: it is the globally-current cache over all durable
        # revisions.  Keeping these snapshots separate lets a late historical apply
        # append immutable evidence without regressing a newer cached slot.
        global_existing = self.store.canonical_revisions_as_of(
            binding.source_id, binding.evidence_scope, datetime.max.replace(tzinfo=UTC)
        )
        global_slot_snapshot = {
            row.revision_id: row for row in (*global_existing, *revisions.values())
        }
        facts, slots = _projections(
            tuple(revisions.values()),
            now,
            slot_revisions=tuple(global_slot_snapshot.values()),
        )
        child_manifest = {
            "subjects": sorted(subjects),
            "events": sorted(events),
            "revisions": sorted(revisions),
            "links": sorted(f"{a}:{b}" for a, b in links),
            "quarantines": sorted(row.observation_id for row in quarantines),
            "assignments": sorted(row.assignment_id for row in assignments),
            "facts": sorted(row.scoped_fact_id for row in facts),
            "slots": sorted(f"{row.subject_node_id}:{row.slot_name}" for row in slots),
            "decisions": sorted(row.decision_id for row in decision_rows),
            "admissions": sorted(row.effect_id for row in admission_rows),
        }
        content_checksum = _checksum(child_manifest)
        completed = claimed.model_copy(
            update={
                "state": CanonicalApplyState.complete,
                "event_count": len(events),
                "revision_count": len(revisions),
                "quarantine_count": len(quarantines),
                "subject_count": len(subjects),
                "observation_link_count": len(links),
                "assignment_count": len(assignments),
                "fact_count": len(facts),
                "slot_count": len(slots),
                "decision_count": len(decision_rows),
                "admission_count": len(admission_rows),
                "child_manifest_checksum": content_checksum,
                "content_checksum": content_checksum,
                "completed_at": now,
            }
        )
        return self.store.complete_canonical_apply(
            completed,
            tuple(subjects.values()),
            tuple(events.values()),
            tuple(revisions.values()),
            tuple(links.values()),
            tuple(quarantines),
            tuple(assignments),
            facts,
            slots,
            decision_rows,
            admission_rows,
        )


__all__ = ["CanonicalFirstPartyMaterializer", "CanonicalMappingRefused", "DecisionBuilder"]
