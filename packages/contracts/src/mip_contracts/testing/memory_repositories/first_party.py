"""In-memory conformance repository for canonical first-party events."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING

from mip_contracts.activation import CAPABILITY_REQUIREMENTS, ActivationState
from mip_contracts.domain import CandidateQueueRow, Household, Person
from mip_contracts.enums import CapabilityState, PersonKind
from mip_contracts.first_party import (
    CandidateAdmission,
    CanonicalApplyKey,
    CanonicalApplyQuarantine,
    CanonicalApplyReceipt,
    CanonicalApplyState,
    CanonicalBindingApproval,
    CanonicalEventKind,
    CanonicalEventRevision,
    CanonicalLogicalEvent,
    CanonicalMappingBinding,
    CanonicalRevisionObservation,
    CanonicalSupersession,
    DetectorDecision,
    DetectorPolicyVersion,
    FamilyRelationshipFact,
    FamilyRelationshipHold,
    FirstPartyFactProjection,
    FirstPartySlotProjection,
    FirstPartySourceRegistration,
    FirstPartySubjectAssignment,
    FirstPartySubjectNode,
    OriginClass,
    canonical_binding_checksum,
    detector_policy_checksum,
    project_family_composition,
    project_family_relationships,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope, canonical_json

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _apply_fingerprint(key: CanonicalApplyKey) -> str:
    return hashlib.sha256(canonical_json(key.model_dump(mode="json")).encode()).hexdigest()


def _slot_name_of(revision: CanonicalEventRevision) -> str:
    """Which slot this revision competes for.

    Phase 8.16: a supersession competes for the slot it *retires*, not for a slot named
    after itself. Without this the current-support check would compare a retirement
    against the record it retires, find them in different slots, and conclude the slot was
    stale — which is how "the source deleted it" ends up unrepresentable.
    """

    body = revision.body
    if isinstance(body, CanonicalSupersession):
        return body.superseded_event_kind.value
    return body.event_kind.value


class FirstPartyRepo(_InMemoryBase):
    def _first_party_state(self) -> None:
        if hasattr(self, "_first_party_lock"):
            return
        self._first_party_lock = RLock()
        self._first_party_sources: dict[
            tuple[str, EvidenceScope], FirstPartySourceRegistration
        ] = {}
        self._canonical_bindings: dict[str, CanonicalMappingBinding] = {}
        self._canonical_binding_approvals: dict[str, CanonicalBindingApproval] = {}
        self._canonical_applies: dict[str, CanonicalApplyReceipt] = {}
        self._first_party_subjects: dict[str, FirstPartySubjectNode] = {}
        self._first_party_assignments: dict[str, FirstPartySubjectAssignment] = {}
        self._first_party_facts: dict[str, FirstPartyFactProjection] = {}
        self._first_party_slots: dict[tuple[str, str, EvidenceScope], FirstPartySlotProjection] = {}
        self._family_relationships: dict[str, FamilyRelationshipFact] = {}
        self._family_relationship_holds: dict[str, FamilyRelationshipHold] = {}
        self._canonical_events: dict[str, CanonicalLogicalEvent] = {}
        self._canonical_revisions: dict[str, CanonicalEventRevision] = {}
        self._canonical_revision_links: dict[tuple[str, str], CanonicalRevisionObservation] = {}
        self._canonical_quarantines: dict[tuple[str, str], CanonicalApplyQuarantine] = {}
        self._detector_policies: dict[str, DetectorPolicyVersion] = {}
        self._detector_decisions: dict[str, DetectorDecision] = {}
        self._candidate_admissions: dict[str, CandidateAdmission] = {}

    def register_first_party_source(
        self, registration: FirstPartySourceRegistration
    ) -> FirstPartySourceRegistration:
        self._first_party_state()
        key = (registration.source_id, registration.evidence_scope)
        with self._first_party_lock:
            existing = self._first_party_sources.get(key)
            if existing is not None and existing != registration:
                raise ValueError("first-party source registration is immutable")
            self._first_party_sources[key] = registration
            return existing or registration

    def first_party_source(
        self, source_id: str, scope: EvidenceScope
    ) -> FirstPartySourceRegistration | None:
        self._first_party_state()
        return self._first_party_sources.get((source_id, scope))

    def propose_canonical_binding(
        self, binding: CanonicalMappingBinding
    ) -> CanonicalMappingBinding:
        self._first_party_state()
        if canonical_binding_checksum(binding) != binding.binding_checksum:
            raise ValueError("canonical binding checksum does not match its content")
        with self._first_party_lock:
            existing = self._canonical_bindings.get(binding.binding_id)
            if existing is not None and existing != binding:
                raise ValueError("canonical binding is immutable")
            duplicate = next(
                (
                    row
                    for row in self._canonical_bindings.values()
                    if (row.source_id, row.evidence_scope, row.version)
                    == (binding.source_id, binding.evidence_scope, binding.version)
                ),
                None,
            )
            if duplicate is not None and duplicate.binding_checksum != binding.binding_checksum:
                raise ValueError("canonical binding version already has different content")
            self._canonical_bindings[binding.binding_id] = binding
            return duplicate or existing or binding

    def approve_canonical_binding(
        self, approval: CanonicalBindingApproval
    ) -> CanonicalBindingApproval:
        self._first_party_state()
        binding = self._canonical_bindings.get(approval.binding_id)
        if binding is None:
            raise ValueError("canonical binding does not exist")
        if not hmac.compare_digest(binding.binding_checksum, approval.expected_binding_checksum):
            raise ValueError("canonical binding approval checksum mismatch")
        with self._first_party_lock:
            existing = self._canonical_binding_approvals.get(approval.binding_id)
            if existing is not None and existing != approval:
                raise ValueError("canonical binding approval is immutable")
            self._canonical_binding_approvals[approval.binding_id] = approval
            return existing or approval

    def canonical_binding(self, binding_id: str) -> CanonicalMappingBinding | None:
        self._first_party_state()
        return self._canonical_bindings.get(binding_id)

    def canonical_binding_approval(self, binding_id: str) -> CanonicalBindingApproval | None:
        self._first_party_state()
        return self._canonical_binding_approvals.get(binding_id)

    def claim_canonical_apply(self, receipt: CanonicalApplyReceipt) -> CanonicalApplyReceipt | None:
        self._first_party_state()
        if (
            receipt.state is not CanonicalApplyState.running
            or receipt.claim_token is None
            or receipt.lease_expires_at is None
            or receipt.lease_expires_at <= receipt.started_at
        ):
            raise ValueError("canonical apply claim requires a live lease and secret token")
        fingerprint = _apply_fingerprint(receipt.key)
        with self._first_party_lock:
            current = self._canonical_applies.get(fingerprint)
            if current is None:
                self._canonical_applies[fingerprint] = receipt
                return receipt
            if current.state is CanonicalApplyState.complete:
                return current
            if (
                current.lease_expires_at is not None
                and current.lease_expires_at > receipt.started_at
            ):
                return None
            recovered = receipt.model_copy(
                update={"apply_id": current.apply_id, "attempt": current.attempt + 1}
            )
            self._canonical_applies[fingerprint] = recovered
            return recovered

    def complete_canonical_apply(
        self,
        receipt: CanonicalApplyReceipt,
        subjects: tuple[FirstPartySubjectNode, ...],
        events: tuple[CanonicalLogicalEvent, ...],
        revisions: tuple[CanonicalEventRevision, ...],
        links: tuple[CanonicalRevisionObservation, ...],
        quarantines: tuple[CanonicalApplyQuarantine, ...],
        assignments: tuple[FirstPartySubjectAssignment, ...] = (),
        facts: tuple[FirstPartyFactProjection, ...] = (),
        slots: tuple[FirstPartySlotProjection, ...] = (),
        decisions: tuple[DetectorDecision, ...] = (),
        admissions: tuple[CandidateAdmission, ...] = (),
    ) -> CanonicalApplyReceipt:
        self._first_party_state()
        fingerprint = _apply_fingerprint(receipt.key)
        with self._first_party_lock:
            current = self._canonical_applies.get(fingerprint)
            if current is None:
                raise ValueError("canonical apply was not claimed")
            if current.state is CanonicalApplyState.complete:
                return current
            if current.claim_token is None or not hmac.compare_digest(
                current.claim_token, receipt.claim_token or ""
            ):
                raise ValueError("canonical apply completion token mismatch")
            if receipt.state is not CanonicalApplyState.complete or receipt.completed_at is None:
                raise ValueError("canonical apply completion requires terminal receipt")
            unique_events = {row.event_id: row for row in events}
            unique_revisions = {row.revision_id: row for row in revisions}
            if (receipt.event_count, receipt.revision_count, receipt.quarantine_count) != (
                len(unique_events),
                len(unique_revisions),
                len(quarantines),
            ):
                raise ValueError("canonical apply receipt counts do not match children")
            expected_counts = (
                receipt.subject_count,
                receipt.observation_link_count,
                receipt.assignment_count,
                receipt.fact_count,
                receipt.slot_count,
                receipt.decision_count,
                receipt.admission_count,
            )
            actual_counts = (
                len({row.subject_node_id for row in subjects}),
                len({(row.revision_id, row.observation_id) for row in links}),
                len({row.assignment_id for row in assignments}),
                len({row.scoped_fact_id for row in facts}),
                len({(row.subject_node_id, row.slot_name, row.evidence_scope) for row in slots}),
                len({row.decision_id for row in decisions}),
                len({row.effect_id for row in admissions}),
            )
            if expected_counts != actual_counts:
                raise ValueError("canonical apply receipt projection counts do not match children")
            manifest = {
                "subjects": sorted(row.subject_node_id for row in subjects),
                "events": sorted(row.event_id for row in events),
                "revisions": sorted(row.revision_id for row in revisions),
                "links": sorted(f"{row.revision_id}:{row.observation_id}" for row in links),
                "quarantines": sorted(row.observation_id for row in quarantines),
                "assignments": sorted(row.assignment_id for row in assignments),
                "facts": sorted(row.scoped_fact_id for row in facts),
                "slots": sorted(f"{row.subject_node_id}:{row.slot_name}" for row in slots),
                "decisions": sorted(row.decision_id for row in decisions),
                "admissions": sorted(row.effect_id for row in admissions),
            }
            manifest_checksum = hashlib.sha256(canonical_json(manifest).encode()).hexdigest()
            if (
                receipt.child_manifest_checksum != manifest_checksum
                or receipt.content_checksum != manifest_checksum
            ):
                raise ValueError("canonical apply child manifest checksum mismatch")
            new_subjects = deepcopy(self._first_party_subjects)
            new_events = deepcopy(self._canonical_events)
            new_revisions = deepcopy(self._canonical_revisions)
            new_links = deepcopy(self._canonical_revision_links)
            new_quarantines = deepcopy(self._canonical_quarantines)
            new_decisions = deepcopy(self._detector_decisions)
            new_admissions = deepcopy(self._candidate_admissions)
            new_assignments = deepcopy(self._first_party_assignments)
            new_facts = deepcopy(self._first_party_facts)
            new_slots = deepcopy(self._first_party_slots)
            new_family_relationships = deepcopy(self._family_relationships)
            new_family_holds = deepcopy(self._family_relationship_holds)
            for subject in subjects:
                old = new_subjects.get(subject.subject_node_id)
                if old is not None and old != subject:
                    raise ValueError("first-party subject node is immutable")
                new_subjects[subject.subject_node_id] = subject
            for event in events:
                old = new_events.get(event.event_id)
                if old is not None and old != event:
                    raise ValueError("canonical logical event is immutable")
                new_events[event.event_id] = event
            for revision in revisions:
                if revision.event_id not in new_events:
                    raise ValueError("canonical revision references an absent logical event")
                old = new_revisions.get(revision.revision_id)
                if old is not None and old != revision:
                    raise ValueError("canonical event revision is immutable")
                new_revisions[revision.revision_id] = revision
            for link in links:
                if link.revision_id not in new_revisions:
                    raise ValueError("revision observation link references an absent revision")
                link_key = (link.revision_id, link.observation_id)
                old = new_links.get(link_key)
                if old is not None and old != link:
                    raise ValueError("revision observation link is immutable")
                new_links[link_key] = link
            for row in quarantines:
                new_quarantines[(row.apply_id, row.observation_id)] = row
            for assignment in assignments:
                subject = new_subjects.get(assignment.subject_node_id)
                if subject is None:
                    raise ValueError("assignment references an absent subject")
                old = new_assignments.get(assignment.assignment_id)
                if old is not None and old != assignment:
                    raise ValueError("first-party assignment ID collision")
                new_assignments[assignment.assignment_id] = assignment
            for fact in facts:
                if fact.revision_id not in new_revisions:
                    raise ValueError("fact projection references an absent revision")
                old = new_facts.get(fact.scoped_fact_id)
                if old is not None and old != fact:
                    raise ValueError("first-party fact ID collision")
                new_facts[fact.scoped_fact_id] = fact
            for slot in slots:
                if slot.state == "UNKNOWN" and slot.supporting_revision_id is None:
                    new_slots[(slot.subject_node_id, slot.slot_name, slot.evidence_scope)] = slot
                    continue
                if slot.supporting_revision_id not in new_revisions:
                    raise ValueError("slot projection references an absent revision")
                support = new_revisions[slot.supporting_revision_id]
                support_subject = next(
                    (
                        str(value)
                        for field in (
                            "subject_node_id",
                            "purchaser_subject_node_id",
                            "beneficiary_subject_node_id",
                            "booker_subject_node_id",
                        )
                        if (value := getattr(support.body, field, None))
                    ),
                    None,
                )
                if support_subject != slot.subject_node_id:
                    raise ValueError("slot projection subject does not match its revision")
                candidates = tuple(
                    row
                    for row in new_revisions.values()
                    if row.provenance.evidence_scope is slot.evidence_scope
                    and _slot_name_of(row) == slot.slot_name
                    and next(
                        (
                            str(value)
                            for field in (
                                "subject_node_id",
                                "purchaser_subject_node_id",
                                "beneficiary_subject_node_id",
                                "booker_subject_node_id",
                            )
                            if (value := getattr(row.body, field, None))
                        ),
                        None,
                    )
                    == support_subject
                )
                current_support = max(
                    candidates,
                    key=lambda row: (
                        row.effective_at,
                        row.observed_at or row.effective_at,
                        row.applied_at,
                        row.revision_id,
                    ),
                )
                if support.revision_id != current_support.revision_id:
                    raise ValueError("slot projection must use the current canonical revision")
                new_slots[(slot.subject_node_id, slot.slot_name, slot.evidence_scope)] = slot
            relationship_facts, relationship_holds = project_family_relationships(
                tuple(new_revisions.values()), new_subjects
            )
            family_facts, family_slots = project_family_composition(
                tuple(new_revisions.values()),
                new_subjects,
                computed_at=receipt.completed_at,
            )
            for relationship in relationship_facts:
                old = new_family_relationships.get(relationship.relationship_fact_id)
                if old is not None and old != relationship:
                    raise ValueError("family relationship fact ID collision")
                new_family_relationships[relationship.relationship_fact_id] = relationship
            for hold in relationship_holds:
                old = new_family_holds.get(hold.hold_id)
                if old is not None and old != hold:
                    raise ValueError("family relationship hold ID collision")
                new_family_holds[hold.hold_id] = hold
            for fact in family_facts:
                old = new_facts.get(fact.scoped_fact_id)
                if old is not None and old != fact:
                    raise ValueError("family composition fact ID collision")
                new_facts[fact.scoped_fact_id] = fact
            for slot in family_slots:
                new_slots[(slot.subject_node_id, slot.slot_name, slot.evidence_scope)] = slot
            for decision in decisions:
                old = new_decisions.get(decision.decision_id)
                if old is not None and old != decision:
                    raise ValueError("detector decision is immutable")
                new_decisions[decision.decision_id] = decision
            for admission in admissions:
                old = new_admissions.get(admission.effect_id)
                if old is not None and old != admission:
                    raise ValueError("candidate admission history is immutable")
                if not self._candidate_admission_allowed_from_state(
                    admission,
                    admissions=new_admissions,
                    subjects=new_subjects,
                    assignments=new_assignments,
                    revisions=new_revisions,
                    decisions=new_decisions,
                ):
                    raise ValueError(
                        "candidate admission lacks live production evidence, "
                        "eligible decision, or active source"
                    )
                new_admissions[admission.effect_id] = admission
            self._first_party_subjects = new_subjects
            self._canonical_events = new_events
            self._canonical_revisions = new_revisions
            self._canonical_revision_links = new_links
            self._canonical_quarantines = new_quarantines
            self._detector_decisions = new_decisions
            self._candidate_admissions = new_admissions
            self._first_party_assignments = new_assignments
            self._first_party_facts = new_facts
            self._first_party_slots = new_slots
            self._family_relationships = new_family_relationships
            self._family_relationship_holds = new_family_holds
            self._canonical_applies[fingerprint] = receipt.model_copy(update={"claim_token": None})
            for admission in admissions:
                if admission.state != "eligible":
                    for queued in self.queue:
                        if str(queued.evidence_ref) == admission.withdraws_effect_id:
                            queued.status = "withdrawn"
                    continue
                subject = new_subjects[admission.subject_node_id]
                household_id = HouseholdId(subject.provisional_household_id)
                person_id = PersonId(subject.provisional_person_id)
                if household_id not in self.households:
                    self.households[household_id] = Household(
                        household_id=household_id,
                        label=f"Source-local provisional {subject.subject_node_id}",
                    )
                if person_id not in self.people:
                    self.people[person_id] = Person(
                        person_id=person_id,
                        household_id=household_id,
                        full_name=f"Source-local provisional {subject.source_subject_key}",
                        kind=PersonKind.prospect,
                    )
                self.fire(admission.candidate_event)
            return self._canonical_applies[fingerprint]

    def canonical_apply(self, key: CanonicalApplyKey) -> CanonicalApplyReceipt | None:
        self._first_party_state()
        return self._canonical_applies.get(_apply_fingerprint(key))

    def canonical_event(self, event_id: str) -> CanonicalLogicalEvent | None:
        self._first_party_state()
        return self._canonical_events.get(event_id)

    def canonical_revision(self, revision_id: str) -> CanonicalEventRevision | None:
        self._first_party_state()
        return self._canonical_revisions.get(revision_id)

    def canonical_revisions_as_of(
        self, source_id: str, scope: EvidenceScope, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]:
        return self._canonical_revisions_as_of(scope, cutoff, source_id=source_id)

    def canonical_revisions_by_kind(
        self, event_kind: CanonicalEventKind, scope: EvidenceScope, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]:
        """Every source's current revision of one canonical kind (Phase 8.6).

        Identical as-of semantics to :meth:`canonical_revisions_as_of` — same approval,
        link and observation cutoffs — widened across sources and narrowed to one kind.
        """
        return self._canonical_revisions_as_of(scope, cutoff, event_kind=event_kind)

    def _canonical_revisions_as_of(
        self,
        scope: EvidenceScope,
        cutoff: datetime,
        *,
        source_id: str | None = None,
        event_kind: CanonicalEventKind | None = None,
    ) -> tuple[CanonicalEventRevision, ...]:
        self._first_party_state()
        selected: dict[str, CanonicalEventRevision] = {}
        for revision in self._canonical_revisions.values():
            provenance = revision.provenance
            observation_time = revision.observed_at or revision.effective_at
            if (
                (source_id is not None and provenance.source_id != source_id)
                or (event_kind is not None and revision.body.event_kind is not event_kind)
                or provenance.evidence_scope is not scope
                or revision.applied_at > cutoff
                or observation_time > cutoff
                or provenance.mapping_approved_at > cutoff
                or provenance.binding_approved_at > cutoff
                or not any(
                    link.revision_id == revision.revision_id and link.linked_at <= cutoff
                    for link in self._canonical_revision_links.values()
                )
            ):
                continue
            previous = selected.get(revision.event_id)
            key = (
                revision.effective_at,
                observation_time,
                revision.applied_at,
                revision.revision_id,
            )
            if previous is None:
                selected[revision.event_id] = revision
            else:
                previous_observed = previous.observed_at or previous.effective_at
                previous_key = (
                    previous.effective_at,
                    previous_observed,
                    previous.applied_at,
                    previous.revision_id,
                )
                if key > previous_key:
                    selected[revision.event_id] = revision
        return tuple(sorted(selected.values(), key=lambda row: row.event_id))

    def first_party_subject(self, subject_node_id: str) -> FirstPartySubjectNode | None:
        self._first_party_state()
        return self._first_party_subjects.get(subject_node_id)

    def first_party_assignment(self, subject_node_id: str) -> FirstPartySubjectAssignment | None:
        self._first_party_state()
        rows = [
            row
            for row in self._first_party_assignments.values()
            if row.subject_node_id == subject_node_id
        ]
        return max(rows, key=lambda row: (row.assigned_at, row.assignment_id), default=None)

    def subject_nodes_for_person(self, person_id: PersonId) -> tuple[str, ...]:
        self._first_party_state()
        latest: dict[str, FirstPartySubjectAssignment] = {}
        for row in self._first_party_assignments.values():
            previous = latest.get(row.subject_node_id)
            if previous is None or (row.assigned_at, row.assignment_id) > (
                previous.assigned_at,
                previous.assignment_id,
            ):
                latest[row.subject_node_id] = row
        return tuple(
            sorted(
                subject_node_id
                for subject_node_id, row in latest.items()
                if row.product_person_id == str(person_id)
            )
        )

    def first_party_facts(self, subject_node_id: str) -> tuple[FirstPartyFactProjection, ...]:
        self._first_party_state()
        return tuple(
            row
            for row in self._first_party_facts.values()
            if row.subject_node_id == subject_node_id
        )

    def first_party_slots(self, subject_node_id: str) -> tuple[FirstPartySlotProjection, ...]:
        self._first_party_state()
        return tuple(
            row
            for row in self._first_party_slots.values()
            if row.subject_node_id == subject_node_id
        )

    def family_relationships(self, subject_node_id: str) -> tuple[FamilyRelationshipFact, ...]:
        self._first_party_state()
        return tuple(
            sorted(
                (
                    row
                    for row in self._family_relationships.values()
                    if subject_node_id in {row.subject_node_id, row.related_subject_node_id}
                ),
                key=lambda row: (row.effective_at, row.relationship_fact_id),
            )
        )

    def family_relationship_holds(self, subject_node_id: str) -> tuple[FamilyRelationshipHold, ...]:
        self._first_party_state()
        current_by_event: dict[str, CanonicalEventRevision] = {}
        for revision in self._canonical_revisions.values():
            if revision.body.event_kind.value != "family_relationship":
                continue
            old = current_by_event.get(revision.event_id)
            if old is None or self._revision_order(revision) > self._revision_order(old):
                current_by_event[revision.event_id] = revision
        current_fact_ids = {
            row.relationship_fact_id
            for row in self._family_relationships.values()
            if row.revision_id in {revision.revision_id for revision in current_by_event.values()}
        }
        return tuple(
            sorted(
                (
                    row
                    for row in self._family_relationship_holds.values()
                    if row.relationship_fact_id in current_fact_ids
                    and subject_node_id in {row.subject_node_id, row.related_subject_node_id}
                ),
                key=lambda row: (row.created_at, row.hold_id),
            )
        )

    def persist_detector_policy(self, policy: DetectorPolicyVersion) -> DetectorPolicyVersion:
        self._first_party_state()
        if detector_policy_checksum(policy) != policy.policy_checksum:
            raise ValueError("detector policy checksum does not match its content")
        with self._first_party_lock:
            old = self._detector_policies.get(policy.version)
            if old is not None and old != policy:
                raise ValueError("detector policy version is immutable")
            self._detector_policies[policy.version] = policy
            return old or policy

    def persist_configured_detector_policy(
        self, policy: DetectorPolicyVersion, reviewed_config: dict[str, object]
    ) -> DetectorPolicyVersion:
        config_checksum = hashlib.sha256(
            json.dumps(
                reviewed_config,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        configured = reviewed_config.get("first_party")
        if not isinstance(configured, dict):
            raise ValueError("reviewed config lacks first_party policy")
        if (
            policy.applied_config_checksum != config_checksum
            or policy.version != configured.get("policy_version")
            or policy.model_dump(mode="json")["rules"] != configured.get("rules")
            or policy.model_dump(mode="json")["stronger_entry_order"]
            != configured.get("stronger_entry_order")
            or policy.model_dump(mode="json")["created_at"] != configured.get("policy_created_at")
        ):
            raise ValueError("detector policy does not match reviewed full configuration")
        return self.persist_detector_policy(policy)

    def detector_policy(self, version: str) -> DetectorPolicyVersion | None:
        self._first_party_state()
        return self._detector_policies.get(version)

    def append_detector_decisions(
        self, decisions: tuple[DetectorDecision, ...]
    ) -> tuple[DetectorDecision, ...]:
        self._first_party_state()
        with self._first_party_lock:
            result = []
            for decision in decisions:
                old = self._detector_decisions.get(decision.decision_id)
                if old is not None and old != decision:
                    raise ValueError("detector decision is immutable")
                self._detector_decisions[decision.decision_id] = decision
                result.append(old or decision)
            return tuple(result)

    def detector_decisions_for(self, subject_node_id: str) -> tuple[DetectorDecision, ...]:
        self._first_party_state()
        return tuple(
            sorted(
                (
                    row
                    for row in self._detector_decisions.values()
                    if row.subject_node_id == subject_node_id
                ),
                key=lambda row: (row.decided_at, row.decision_id),
            )
        )

    def apply_candidate_admissions(
        self, admissions: tuple[CandidateAdmission, ...]
    ) -> tuple[CandidateAdmission, ...]:
        self._first_party_state()
        with self._first_party_lock:
            # Validate the entire statement against a staged projection before
            # mutating durable history or queue state. PostgreSQL provides this
            # rollback boundary transactionally; the conformance store must do
            # the same for a failing later row.
            new_admissions = deepcopy(self._candidate_admissions)
            for admission in admissions:
                if (
                    admission.evidence_scope is not EvidenceScope.production
                    or admission.origin_class is not OriginClass.live
                ):
                    raise ValueError("only live production evidence may enter candidate admission")
                if admission.decision_id not in self._detector_decisions:
                    raise ValueError("candidate admission requires a durable detector decision")
                old = new_admissions.get(admission.effect_id)
                if old is not None and old != admission:
                    raise ValueError("candidate admission history is immutable")
                if not self._candidate_admission_allowed_from_state(
                    admission,
                    admissions=new_admissions,
                    subjects=self._first_party_subjects,
                    assignments=self._first_party_assignments,
                    revisions=self._canonical_revisions,
                    decisions=self._detector_decisions,
                ):
                    raise ValueError(
                        "candidate admission lacks live production evidence, "
                        "eligible decision, or active source"
                    )
                new_admissions[admission.effect_id] = admission
            for admission in admissions:
                if admission.state == "withdrawn":
                    for queued in self.queue:
                        if str(queued.evidence_ref) == admission.withdraws_effect_id:
                            queued.status = "withdrawn"
                else:
                    subject = self._first_party_subjects[admission.subject_node_id]
                    household_id = HouseholdId(subject.provisional_household_id)
                    person_id = PersonId(subject.provisional_person_id)
                    if household_id not in self.households:
                        self.households[household_id] = Household(
                            household_id=household_id,
                            label=f"Source-local provisional {subject.source_subject_key}",
                        )
                    if person_id not in self.people:
                        self.people[person_id] = Person(
                            person_id=person_id,
                            household_id=household_id,
                            full_name=f"Source-local provisional {subject.source_subject_key}",
                            kind=PersonKind.prospect,
                        )
                    self.fire(admission.candidate_event)
            self._candidate_admissions = new_admissions
            return admissions

    def current_candidate_admissions(self) -> tuple[CandidateAdmission, ...]:
        self._first_party_state()
        withdrawn = {
            row.withdraws_effect_id
            for row in self._candidate_admissions.values()
            if row.state == "withdrawn"
        }
        return tuple(
            sorted(
                (
                    row
                    for row in self._candidate_admissions.values()
                    if row.state == "eligible" and row.effect_id not in withdrawn
                ),
                key=lambda row: (row.subject_node_id, row.admitted_at, row.effect_id),
            )
        )

    def candidate_admission_allowed(self, effect_id: str) -> bool:
        """Recheck one exact effect while the caller holds ``_first_party_lock``."""
        self._first_party_state()
        admission = self._candidate_admissions.get(effect_id)
        return bool(
            admission
            and admission.state == "eligible"
            and any(
                row.status == "queued" and str(row.evidence_ref) == effect_id for row in self.queue
            )
            and self._candidate_admission_allowed_from_state(
                admission,
                admissions=self._candidate_admissions,
                subjects=self._first_party_subjects,
                assignments=self._first_party_assignments,
                revisions=self._canonical_revisions,
                decisions=self._detector_decisions,
            )
        )

    @staticmethod
    def _revision_order(
        revision: CanonicalEventRevision,
    ) -> tuple[datetime, datetime, datetime, str]:
        return (
            revision.effective_at,
            revision.observed_at or revision.effective_at,
            revision.applied_at,
            revision.revision_id,
        )

    def _candidate_admission_allowed_from_state(
        self,
        admission: CandidateAdmission,
        *,
        admissions: dict[str, CandidateAdmission],
        subjects: dict[str, FirstPartySubjectNode],
        assignments: dict[str, FirstPartySubjectAssignment],
        revisions: dict[str, CanonicalEventRevision],
        decisions: dict[str, DetectorDecision],
    ) -> bool:
        """Mirror PostgreSQL's live guard against an explicit staged projection."""

        if (
            admission.evidence_scope is not EvidenceScope.production
            or admission.origin_class is not OriginClass.live
        ):
            return False
        decision = decisions.get(admission.decision_id)
        if decision is None:
            return False
        if admission.state == "withdrawn":
            prior = admissions.get(admission.withdraws_effect_id or "")
            return bool(
                decision.state.value == "withdrawn"
                and decision.subject_node_id == admission.subject_node_id
                and prior is not None
                and prior.state == "eligible"
                and prior.subject_node_id == decision.subject_node_id
                and decision.prior_decision_id == prior.decision_id
                and decision.applied_config_checksum == admission.applied_config_checksum
                and admission.withdrawn_at is not None
            )
        if admission.state != "eligible":
            return False
        subject = subjects.get(admission.subject_node_id)
        policy = self._detector_policies.get(decision.policy_version)
        assignment = max(
            (
                row
                for row in assignments.values()
                if row.subject_node_id == admission.subject_node_id
            ),
            key=lambda row: (row.assigned_at, row.assignment_id),
            default=None,
        )
        if subject is None or policy is None or assignment is None:
            return False
        if (
            decision.state.value != "eligible"
            or decision.subject_node_id != admission.subject_node_id
            or decision.evidence_scope is not EvidenceScope.production
            or decision.origin_class is not OriginClass.live
            or decision.applied_config_checksum != admission.applied_config_checksum
            or policy.policy_checksum != decision.policy_checksum
            or policy.applied_config_checksum != decision.applied_config_checksum
            or admission.candidate_event.kind.value != decision.detector.value
            or admission.candidate_event.strength != decision.strength
            or assignment.assignment_method != "source_local_provisional"
            or assignment.product_household_id != admission.provisional_household_id
            or assignment.product_person_id != str(admission.candidate_event.person)
        ):
            return False
        registration = self._first_party_sources.get((subject.source_id, subject.evidence_scope))
        if registration is None:
            return False
        latest_transition = self.latest_activation_transition(registration.capability)
        if (
            latest_transition is None
            or latest_transition.new_state is not ActivationState.active
            or latest_transition.observed_state is not CapabilityState.active
            or latest_transition.capability_fingerprint is None
            or admission.capability_fingerprint is None
            or not hmac.compare_digest(
                latest_transition.capability_fingerprint,
                admission.capability_fingerprint,
            )
        ):
            return False
        if any(
            (observation := self.latest_requirement_observation(registration.capability, predicate))
            is None
            or observation.satisfied is not True
            or observation.observed_at > datetime.now(tz=UTC)
            for predicate in CAPABILITY_REQUIREMENTS[registration.capability.kind][
                latest_transition.new_state
            ]
        ):
            return False
        withdrawn = {
            row.withdraws_effect_id for row in admissions.values() if row.state == "withdrawn"
        }
        if admission.effect_id in withdrawn:
            return False
        if any(
            row.status == "withdrawn" and str(row.evidence_ref) == admission.effect_id
            for row in self.queue
        ):
            return False
        for revision_id in decision.reason_inputs.revision_ids:
            used = revisions.get(revision_id)
            if used is None:
                continue
            if any(
                row.event_id == used.event_id
                and self._revision_order(row) > self._revision_order(used)
                for row in revisions.values()
            ):
                return False
        return True

    def _latest_first_party_assignment(
        self, subject_node_id: str
    ) -> FirstPartySubjectAssignment | None:
        rows = [
            row
            for row in self._first_party_assignments.values()
            if row.subject_node_id == subject_node_id
        ]
        return max(rows, key=lambda row: (row.assigned_at, row.assignment_id), default=None)

    def candidate_execution_required(self, household_id: str) -> bool:
        self._first_party_state()
        return any(
            assignment.product_household_id == household_id
            and assignment.assignment_method == "source_local_provisional"
            and assignment.evidence_scope is EvidenceScope.production
            and assignment == self._latest_first_party_assignment(assignment.subject_node_id)
            for assignment in self._first_party_assignments.values()
        )

    def candidate_effect_for_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> str | None:
        self._first_party_state()
        if effect_id is not None:
            admission = self._candidate_admissions.get(effect_id)
            assignment = (
                None
                if admission is None
                else self._latest_first_party_assignment(admission.subject_node_id)
            )
            if assignment is None or assignment.product_household_id != household_id:
                raise PermissionError("candidate effect does not authorize this household")
            return effect_id
        if not self.candidate_execution_required(household_id):
            return None
        rows = sorted(
            (
                row
                for row in self.queue
                if str(row.household_id) == household_id
                and row.status == "queued"
                and row.evidence_ref is not None
                and row.evidence_ref.startswith("candidate-admission-")
            ),
            key=lambda row: row.fired_at,
            reverse=True,
        )
        for row in rows:
            assert row.evidence_ref is not None
            if self.candidate_admission_allowed(row.evidence_ref):
                return row.evidence_ref
        raise PermissionError(
            "source-local provisional household has no currently spendable exact admission"
        )

    def validate_candidate_execution(self, household_id: str, effect_id: str | None) -> bool:
        self._first_party_state()
        if effect_id is None:
            return not self.candidate_execution_required(household_id)
        admission = self._candidate_admissions.get(effect_id)
        assignment = (
            None
            if admission is None
            else self._latest_first_party_assignment(admission.subject_node_id)
        )
        return bool(
            assignment
            and assignment.product_household_id == household_id
            and assignment.assignment_method == "source_local_provisional"
            and self.candidate_admission_allowed(effect_id)
        )

    @contextmanager
    def candidate_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> Iterator[str | None]:
        self._first_party_state()
        resolved = self.candidate_effect_for_execution(household_id, effect_id)
        if resolved is None:
            yield None
            return
        admission = self._candidate_admissions.get(resolved)
        subject = (
            None if admission is None else self._first_party_subjects.get(admission.subject_node_id)
        )
        registration = (
            None
            if subject is None
            else self._first_party_sources.get((subject.source_id, subject.evidence_scope))
        )
        if registration is None:
            raise PermissionError("candidate execution source registration disappeared")
        with self.activation_operation(registration.capability), self._first_party_lock:
            if not self.validate_candidate_execution(household_id, resolved):
                raise PermissionError("canonical candidate admission is no longer spendable")
            yield resolved

    def first_party_execution_authorizations(self) -> tuple[tuple[HouseholdId, str], ...]:
        self._first_party_state()
        households = sorted(
            {
                assignment.product_household_id
                for assignment in self._first_party_assignments.values()
                if assignment.assignment_method == "source_local_provisional"
                and assignment.evidence_scope is EvidenceScope.production
                and assignment == self._latest_first_party_assignment(assignment.subject_node_id)
            }
        )
        authorizations: list[tuple[HouseholdId, str]] = []
        for household in households:
            effect = self.candidate_effect_for_execution(household)
            assert effect is not None
            authorizations.append((HouseholdId(household), effect))
        return tuple(authorizations)

    def guarded_queued_candidates(self) -> list[CandidateQueueRow]:
        self._first_party_state()
        return [
            row
            for row in self.queue
            if row.evidence_ref is None
            or not row.evidence_ref.startswith("candidate-admission-")
            or self.validate_candidate_execution(str(row.household_id), row.evidence_ref)
        ]


__all__ = ["FirstPartyRepo"]
