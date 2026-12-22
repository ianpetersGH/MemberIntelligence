"""PostgreSQL repository for Phase 8.3 canonical first-party events."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from threading import RLock
from typing import TYPE_CHECKING, Any, cast

from psycopg.types.json import Jsonb

from mip_contracts.activation import CapabilityKey
from mip_contracts.domain import CandidateQueueRow
from mip_contracts.enums import CapabilityKind
from mip_contracts.errors import ConfigError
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
    DetectorDecision,
    DetectorPolicyVersion,
    FamilyRelationshipFact,
    FamilyRelationshipHold,
    FirstPartyFactProjection,
    FirstPartyPrincipalPosture,
    FirstPartySlotProjection,
    FirstPartySourceRegistration,
    FirstPartySubjectAssignment,
    FirstPartySubjectNode,
    canonical_binding_checksum,
    detector_policy_checksum,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope, canonical_json

from ._base import _database_target_identity

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


def _fingerprint(key: CanonicalApplyKey) -> str:
    return hashlib.sha256(canonical_json(key.model_dump(mode="json")).encode()).hexdigest()


class FirstPartyRepo(_PostgresBase):
    def first_party_target_identity(self) -> tuple[str, str, int | None]:
        return _database_target_identity(self._conn)

    def first_party_principal_posture(self) -> FirstPartyPrincipalPosture:
        row = self._fetchone(
            """SELECT session_user AS principal,
                      public.first_party_mutation_authority_allowed()
                          AS first_party_authority_allowed,
                      public.activation_runtime_authority_allowed('public')
                          AS runtime_authority_allowed"""
        )
        assert row is not None
        return FirstPartyPrincipalPosture(**row)

    def require_first_party_mutation_authority(self) -> None:
        posture = self.first_party_principal_posture()
        if not posture.first_party_authority_allowed:
            raise ConfigError(
                "canonical first-party mutation requires the separate least-privilege "
                "mutation authority login; use MIP_FIRST_PARTY_PG_DSN"
            )

    def register_first_party_source(
        self, registration: FirstPartySourceRegistration
    ) -> FirstPartySourceRegistration:
        row = self._fetchone(
            "SELECT public.first_party_register_source('public',%s) AS document",
            (Jsonb(registration.model_dump(mode="json")),),
        )
        assert row is not None
        return _model(FirstPartySourceRegistration, row["document"])

    def first_party_source(
        self, source_id: str, scope: EvidenceScope
    ) -> FirstPartySourceRegistration | None:
        row = self._fetchone(
            """SELECT registration_json FROM public.first_party_source_registration
               WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope""",
            (source_id, scope.value),
        )
        return _model(FirstPartySourceRegistration, row["registration_json"]) if row else None

    def propose_canonical_binding(
        self, binding: CanonicalMappingBinding
    ) -> CanonicalMappingBinding:
        if canonical_binding_checksum(binding) != binding.binding_checksum:
            raise ValueError("canonical binding checksum does not match its content")
        row = self._fetchone(
            "SELECT public.first_party_propose_binding('public',%s) AS document",
            (Jsonb(binding.model_dump(mode="json")),),
        )
        assert row is not None
        return _model(CanonicalMappingBinding, row["document"])

    def approve_canonical_binding(
        self, approval: CanonicalBindingApproval
    ) -> CanonicalBindingApproval:
        row = self._fetchone(
            "SELECT public.first_party_approve_binding('public',%s) AS document",
            (Jsonb(approval.model_dump(mode="json")),),
        )
        assert row is not None
        return _model(CanonicalBindingApproval, row["document"])

    def canonical_binding(self, binding_id: str) -> CanonicalMappingBinding | None:
        row = self._fetchone(
            "SELECT binding_json FROM public.canonical_mapping_binding WHERE binding_id=%s",
            (binding_id,),
        )
        return _model(CanonicalMappingBinding, row["binding_json"]) if row else None

    def canonical_binding_approval(self, binding_id: str) -> CanonicalBindingApproval | None:
        row = self._fetchone(
            """SELECT approval_id,binding_id,expected_binding_checksum,actor,decision_ref,approved_at
               FROM public.canonical_binding_approval WHERE binding_id=%s""",
            (binding_id,),
        )
        return CanonicalBindingApproval(**row) if row else None

    def claim_canonical_apply(self, receipt: CanonicalApplyReceipt) -> CanonicalApplyReceipt | None:
        if receipt.claim_token is None:
            raise ValueError("canonical apply claim token is required")
        row = self._fetchone(
            "SELECT public.first_party_claim_apply('public',%s,%s) AS document",
            (Jsonb(receipt.model_dump(mode="json")), receipt.claim_token),
        )
        assert row is not None
        stored = _model(CanonicalApplyReceipt, row["document"])
        # A different live claimant owns the row. A successful recovery adopts our start time.
        if stored.state is CanonicalApplyState.running and stored.started_at != receipt.started_at:
            return None
        return stored.model_copy(update={"claim_token": receipt.claim_token})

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
        if receipt.claim_token is None:
            raise ValueError("canonical apply completion token is required")
        row = self._fetchone(
            """SELECT public.first_party_complete_apply(
               'public',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) AS document""",
            (
                Jsonb(receipt.model_dump(mode="json")),
                receipt.claim_token,
                Jsonb([item.model_dump(mode="json") for item in subjects]),
                Jsonb([item.model_dump(mode="json") for item in events]),
                Jsonb([item.model_dump(mode="json") for item in revisions]),
                Jsonb([item.model_dump(mode="json") for item in links]),
                Jsonb([item.model_dump(mode="json") for item in quarantines]),
                Jsonb([item.model_dump(mode="json") for item in assignments]),
                Jsonb([item.model_dump(mode="json") for item in facts]),
                Jsonb([item.model_dump(mode="json") for item in slots]),
                Jsonb([item.model_dump(mode="json") for item in decisions]),
                Jsonb([item.model_dump(mode="json") for item in admissions]),
            ),
        )
        assert row is not None
        return _model(CanonicalApplyReceipt, row["document"])

    def canonical_apply(self, key: CanonicalApplyKey) -> CanonicalApplyReceipt | None:
        row = self._fetchone(
            "SELECT receipt_json FROM public.canonical_apply WHERE apply_fingerprint=%s",
            (_fingerprint(key),),
        )
        return _model(CanonicalApplyReceipt, row["receipt_json"]) if row else None

    def canonical_event(self, event_id: str) -> CanonicalLogicalEvent | None:
        row = self._fetchone(
            "SELECT event_json FROM public.canonical_first_party_event WHERE event_id=%s",
            (event_id,),
        )
        return _model(CanonicalLogicalEvent, row["event_json"]) if row else None

    def canonical_revision(self, revision_id: str) -> CanonicalEventRevision | None:
        row = self._fetchone(
            "SELECT revision_json FROM public.canonical_event_revision WHERE revision_id=%s",
            (revision_id,),
        )
        return _model(CanonicalEventRevision, row["revision_json"]) if row else None

    def canonical_revisions_as_of(
        self, source_id: str, scope: EvidenceScope, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]:
        rows = self._fetchall(
            """SELECT DISTINCT ON (event_id) revision_json
               FROM public.canonical_event_revision
               WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope
                 AND applied_at<=%s AND coalesce(observed_at,effective_at)<=%s
                 AND (provenance_json->>'mapping_approved_at')::timestamptz<=%s
                 AND (provenance_json->>'binding_approved_at')::timestamptz<=%s
                 AND EXISTS (
                   SELECT 1 FROM public.canonical_revision_observation link
                   WHERE link.revision_id=canonical_event_revision.revision_id
                     AND link.linked_at<=%s
                 )
               ORDER BY event_id,effective_at DESC,coalesce(observed_at,effective_at) DESC,
                        applied_at DESC,revision_id DESC""",
            (source_id, scope.value, cutoff, cutoff, cutoff, cutoff, cutoff),
        )
        return tuple(_model(CanonicalEventRevision, row["revision_json"]) for row in rows)

    def canonical_revisions_by_kind(
        self, event_kind: CanonicalEventKind, scope: EvidenceScope, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]:
        """Every source's current revision of one canonical kind (Phase 8.6).

        The predicate is the same one ``canonical_revisions_as_of`` applies; only the
        source filter is dropped and a ``canonical_body->>'event_kind'`` filter added,
        so the two reads cannot drift on what "current as of" means.
        """
        rows = self._fetchall(
            """SELECT DISTINCT ON (event_id) revision_json
               FROM public.canonical_event_revision
               WHERE evidence_scope=%s::public.evidence_scope
                 AND canonical_body->>'event_kind'=%s
                 AND applied_at<=%s AND coalesce(observed_at,effective_at)<=%s
                 AND (provenance_json->>'mapping_approved_at')::timestamptz<=%s
                 AND (provenance_json->>'binding_approved_at')::timestamptz<=%s
                 AND EXISTS (
                   SELECT 1 FROM public.canonical_revision_observation link
                   WHERE link.revision_id=canonical_event_revision.revision_id
                     AND link.linked_at<=%s
                 )
               ORDER BY event_id,effective_at DESC,coalesce(observed_at,effective_at) DESC,
                        applied_at DESC,revision_id DESC""",
            (scope.value, event_kind.value, cutoff, cutoff, cutoff, cutoff, cutoff),
        )
        return tuple(
            sorted(
                (_model(CanonicalEventRevision, row["revision_json"]) for row in rows),
                key=lambda revision: revision.event_id,
            )
        )

    def first_party_subject(self, subject_node_id: str) -> FirstPartySubjectNode | None:
        row = self._fetchone(
            "SELECT subject_json FROM public.first_party_subject_node WHERE subject_node_id=%s",
            (subject_node_id,),
        )
        return _model(FirstPartySubjectNode, row["subject_json"]) if row else None

    def first_party_assignment(self, subject_node_id: str) -> FirstPartySubjectAssignment | None:
        row = self._fetchone(
            """SELECT assignment_json FROM public.first_party_subject_assignment
               WHERE subject_node_id=%s ORDER BY assigned_at DESC,assignment_id DESC LIMIT 1""",
            (subject_node_id,),
        )
        return _model(FirstPartySubjectAssignment, row["assignment_json"]) if row else None

    def subject_nodes_for_person(self, person_id: PersonId) -> tuple[str, ...]:
        rows = self._fetchall(
            """SELECT subject_node_id FROM (
                   SELECT DISTINCT ON (subject_node_id)
                          subject_node_id, product_person_id
                     FROM public.first_party_subject_assignment
                    ORDER BY subject_node_id, assigned_at DESC, assignment_id DESC
               ) AS latest
               WHERE product_person_id=%s ORDER BY subject_node_id""",
            (str(person_id),),
        )
        return tuple(row["subject_node_id"] for row in rows)

    def first_party_facts(self, subject_node_id: str) -> tuple[FirstPartyFactProjection, ...]:
        rows = self._fetchall(
            "SELECT fact_json FROM public.first_party_fact_projection WHERE subject_node_id=%s ORDER BY valid_from,scoped_fact_id",
            (subject_node_id,),
        )
        return tuple(_model(FirstPartyFactProjection, row["fact_json"]) for row in rows)

    def first_party_slots(self, subject_node_id: str) -> tuple[FirstPartySlotProjection, ...]:
        rows = self._fetchall(
            "SELECT slot_json FROM public.first_party_slot_projection WHERE subject_node_id=%s ORDER BY slot_name",
            (subject_node_id,),
        )
        return tuple(_model(FirstPartySlotProjection, row["slot_json"]) for row in rows)

    def family_relationships(self, subject_node_id: str) -> tuple[FamilyRelationshipFact, ...]:
        """The **first-party** relationships for one subject node, and only those.

        ADR-0020 Open Point 7 widened ``family_relationship_fact`` to hold research-derived
        rows beside the club-declared ones. This is a first-party registry walk: its result
        feeds the Phase 8.17 projections, and a minor-touching render line is admitted on ``club_export``
        provenance. A research row must never appear here, so the origin predicate is
        explicit rather than implied by the ``subject_node_id`` columns being NULL on the
        other half — the discriminator is the guard, and it is named.
        """

        rows = self._fetchall(
            """SELECT fact_json FROM public.family_relationship_fact
               WHERE relationship_origin='first_party'
                 AND (subject_node_id=%s OR related_subject_node_id=%s)
               ORDER BY effective_at,relationship_fact_id""",
            (subject_node_id, subject_node_id),
        )
        return tuple(_model(FamilyRelationshipFact, row["fact_json"]) for row in rows)

    def family_relationship_holds(self, subject_node_id: str) -> tuple[FamilyRelationshipHold, ...]:
        """Holds on **first-party** relationships. A research edge has no hold surface:
        ``family_relationship_hold`` foreign-keys both of its subject columns into
        ``first_party_subject_node`` and 0060 did not widen it."""

        rows = self._fetchall(
            """SELECT hold.hold_json
                 FROM public.family_relationship_hold hold
                 JOIN public.family_relationship_fact fact
                   ON fact.relationship_fact_id=hold.relationship_fact_id
                  AND fact.relationship_origin='first_party'
                 JOIN LATERAL (
                     SELECT current_fact.revision_id
                       FROM public.family_relationship_fact current_fact
                      WHERE current_fact.event_id=fact.event_id
                        AND current_fact.relationship_origin='first_party'
                      ORDER BY current_fact.effective_at DESC,current_fact.revision_id DESC
                      LIMIT 1
                 ) current_revision ON current_revision.revision_id=fact.revision_id
                WHERE hold.subject_node_id=%s OR hold.related_subject_node_id=%s
                ORDER BY hold.created_at,hold.hold_id""",
            (subject_node_id, subject_node_id),
        )
        return tuple(_model(FamilyRelationshipHold, row["hold_json"]) for row in rows)

    def persist_detector_policy(self, policy: DetectorPolicyVersion) -> DetectorPolicyVersion:
        if detector_policy_checksum(policy) != policy.policy_checksum:
            raise ValueError("detector policy checksum does not match its content")
        row = self._fetchone(
            "SELECT public.first_party_persist_policy('public',%s) AS document",
            (Jsonb(policy.model_dump(mode="json")),),
        )
        assert row is not None
        return _model(DetectorPolicyVersion, row["document"])

    def persist_configured_detector_policy(
        self, policy: DetectorPolicyVersion, reviewed_config: dict[str, Any]
    ) -> DetectorPolicyVersion:
        if detector_policy_checksum(policy) != policy.policy_checksum:
            raise ValueError("detector policy checksum does not match its content")
        reviewed_config_canonical = json.dumps(
            reviewed_config,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        row = self._fetchone(
            "SELECT public.first_party_persist_configured_policy('public',%s,%s,%s) AS document",
            (
                Jsonb(policy.model_dump(mode="json")),
                Jsonb(reviewed_config),
                reviewed_config_canonical,
            ),
        )
        assert row is not None
        return _model(DetectorPolicyVersion, row["document"])

    def detector_policy(self, version: str) -> DetectorPolicyVersion | None:
        row = self._fetchone(
            "SELECT policy_json FROM public.detector_policy WHERE version=%s", (version,)
        )
        return _model(DetectorPolicyVersion, row["policy_json"]) if row else None

    def append_detector_decisions(
        self, decisions: tuple[DetectorDecision, ...]
    ) -> tuple[DetectorDecision, ...]:
        self._fetchone(
            "SELECT public.first_party_append_decisions('public',%s) AS inserted",
            (Jsonb([row.model_dump(mode="json") for row in decisions]),),
        )
        return decisions

    def detector_decisions_for(self, subject_node_id: str) -> tuple[DetectorDecision, ...]:
        rows = self._fetchall(
            """SELECT decision_json FROM public.detector_decision WHERE subject_node_id=%s
               ORDER BY decided_at,decision_id""",
            (subject_node_id,),
        )
        return tuple(_model(DetectorDecision, row["decision_json"]) for row in rows)

    def apply_candidate_admissions(
        self, admissions: tuple[CandidateAdmission, ...]
    ) -> tuple[CandidateAdmission, ...]:
        self._fetchone(
            "SELECT public.first_party_apply_admissions('public',%s) AS inserted",
            (Jsonb([row.model_dump(mode="json") for row in admissions]),),
        )
        return admissions

    def current_candidate_admissions(self) -> tuple[CandidateAdmission, ...]:
        rows = self._fetchall(
            """SELECT admission_json FROM public.current_candidate_admission
               WHERE state='eligible' ORDER BY subject_node_id"""
        )
        return tuple(_model(CandidateAdmission, row["admission_json"]) for row in rows)

    def candidate_admission_allowed(self, effect_id: str) -> bool:
        """Lock and recheck one exact effect in the caller's current transaction."""
        row = self._fetchone(
            "SELECT public.first_party_lock_and_validate_admission('public',%s) AS allowed",
            (effect_id,),
        )
        return bool(row and row["allowed"])

    def _candidate_execution_metadata(self, effect_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            """SELECT admission.subject_node_id, assignment.product_household_id,
                      assignment.assignment_method, registration.capability_kind,
                      registration.capability_instance
                 FROM public.candidate_admission_history admission
                 JOIN public.first_party_subject_node subject
                   ON subject.subject_node_id=admission.subject_node_id
                 JOIN public.first_party_source_registration registration
                   ON (registration.source_id,registration.evidence_scope)=
                      (subject.source_id,subject.evidence_scope)
                 JOIN LATERAL (
                      SELECT product_household_id,assignment_method
                        FROM public.first_party_subject_assignment candidate
                       WHERE candidate.subject_node_id=subject.subject_node_id
                       ORDER BY assigned_at DESC,assignment_id DESC LIMIT 1
                 ) assignment ON TRUE
                WHERE admission.effect_id=%s""",
            (effect_id,),
        )

    def candidate_execution_required(self, household_id: str) -> bool:
        row = self._fetchone(
            """SELECT EXISTS (
                   SELECT 1
                     FROM public.first_party_subject_assignment assignment
                     JOIN public.first_party_subject_node subject
                       ON subject.subject_node_id=assignment.subject_node_id
                    WHERE assignment.product_household_id=%s
                      AND assignment.assignment_method='source_local_provisional'
                      AND assignment.evidence_scope='production'
                      AND NOT EXISTS (
                          SELECT 1 FROM public.first_party_subject_assignment newer
                           WHERE newer.subject_node_id=assignment.subject_node_id
                             AND (newer.assigned_at,newer.assignment_id)>
                                 (assignment.assigned_at,assignment.assignment_id)
                      )
               ) AS required""",
            (household_id,),
        )
        return bool(row and row["required"])

    def candidate_effect_for_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> str | None:
        if effect_id is not None:
            metadata = self._candidate_execution_metadata(effect_id)
            if metadata is None or metadata["product_household_id"] != household_id:
                raise PermissionError("candidate effect does not authorize this household")
            return effect_id
        if not self.candidate_execution_required(household_id):
            return None
        rows = self._fetchall(
            """SELECT admission.effect_id
                 FROM public.candidate_admission_history admission
                 JOIN public.candidate_queue queue
                   ON queue.evidence_ref=admission.effect_id AND queue.status='queued'
                WHERE admission.provisional_household_id=%s
                  AND admission.state='eligible'
                ORDER BY queue.fired_at DESC,queue.queue_seq DESC""",
            (household_id,),
        )
        for row in rows:
            candidate = str(row["effect_id"])
            if self.candidate_admission_allowed(candidate):
                return candidate
        raise PermissionError(
            "source-local provisional household has no currently spendable exact admission"
        )

    def validate_candidate_execution(self, household_id: str, effect_id: str | None) -> bool:
        if effect_id is None:
            return not self.candidate_execution_required(household_id)
        metadata = self._candidate_execution_metadata(effect_id)
        return bool(
            metadata
            and metadata["product_household_id"] == household_id
            and metadata["assignment_method"] == "source_local_provisional"
            and self.candidate_admission_allowed(effect_id)
        )

    @contextmanager
    def candidate_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> Iterator[str | None]:
        """Hold activation then subject locks through every spend-capable effect.

        Activation/apply takes locks in the same order. A gate, config, or activation
        mutation therefore linearizes wholly before this claim (and is seen by validation)
        or wholly after its final provider/stage effect.
        """

        resolved = self.candidate_effect_for_execution(household_id, effect_id)
        if resolved is None:
            yield None
            return
        metadata = self._candidate_execution_metadata(resolved)
        if metadata is None:
            raise PermissionError("candidate execution admission disappeared")
        capability = CapabilityKey(
            kind=CapabilityKind(metadata["capability_kind"]),
            instance=metadata["capability_instance"],
        )
        subject_id = str(metadata["subject_node_id"])
        with self._activation_locks_guard:
            process_lock = self._first_party_execution_locks.setdefault(subject_id, RLock())
        activation_operation = cast(Any, self).activation_operation
        with activation_operation(capability), process_lock:
            self._conn.execute(
                "SELECT pg_catalog.pg_advisory_lock("
                "pg_catalog.hashtextextended('mip:first-party-subject:'||%s,0))",
                (subject_id,),
            )
            try:
                if not self.validate_candidate_execution(household_id, resolved):
                    raise PermissionError("canonical candidate admission is no longer spendable")
                yield resolved
            finally:
                try:
                    row = self._fetchone(
                        "SELECT pg_catalog.pg_advisory_unlock("
                        "pg_catalog.hashtextextended('mip:first-party-subject:'||%s,0)) "
                        "AS released",
                        (subject_id,),
                    )
                except BaseException as error:
                    self._conn.close()
                    raise RuntimeError(
                        "candidate execution failed to release its subject lock"
                    ) from error
                if row is None or not row["released"]:
                    self._conn.close()
                    raise RuntimeError("candidate execution failed to release its subject lock")

    def first_party_execution_authorizations(self) -> tuple[tuple[HouseholdId, str], ...]:
        rows = self._fetchall(
            """SELECT DISTINCT assignment.product_household_id
                 FROM public.first_party_subject_assignment assignment
                WHERE assignment.assignment_method='source_local_provisional'
                  AND assignment.evidence_scope='production'
                  AND NOT EXISTS (
                      SELECT 1 FROM public.first_party_subject_assignment newer
                       WHERE newer.subject_node_id=assignment.subject_node_id
                         AND (newer.assigned_at,newer.assignment_id)>
                             (assignment.assigned_at,assignment.assignment_id)
                  )
                ORDER BY assignment.product_household_id"""
        )
        authorizations: list[tuple[HouseholdId, str]] = []
        for row in rows:
            household = HouseholdId(str(row["product_household_id"]))
            effect = self.candidate_effect_for_execution(str(household))
            assert effect is not None
            authorizations.append((household, effect))
        return tuple(authorizations)

    def guarded_queued_candidates(self) -> list[CandidateQueueRow]:
        guarded: list[CandidateQueueRow] = []
        for row in cast(Any, self).queue:
            reference = row.evidence_ref
            if (
                reference is None
                or not reference.startswith("candidate-admission-")
                or self.validate_candidate_execution(str(row.household_id), reference)
            ):
                guarded.append(row)
        return guarded


__all__ = ["FirstPartyRepo"]
