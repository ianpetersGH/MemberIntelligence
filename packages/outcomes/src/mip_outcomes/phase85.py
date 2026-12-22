"""Phase 8.5 source-neutral Rate, outcome replay, folio, and pre-tour engine."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from mip_contracts.first_party import (
    CanonicalCRMLead,
    CanonicalCRMPipelineEvent,
    CanonicalEventRevision,
    CanonicalRosterEvent,
    FirstPartySubjectAssignment,
    OriginClass,
)
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorMappingVersion,
    BehaviorTransition,
    CanonicalCRMReadSource,
    CoverageMetric,
    CoverageState,
    CurrentSafetySnapshot,
    FolioEntry,
    OutcomeAttributionState,
    OutcomeQuarantine,
    PreTourRequest,
    PreTourRequestState,
    RateDecision,
    RateDecisionState,
    RateOutcomeBaseline,
    RateProcessor,
    behavior_mapping_checksum,
    safety_snapshot_checksum,
)
from mip_contracts.source_chassis import EvidenceScope, canonical_json
from mip_contracts.timeutil import require_aware

EffectAuthorizer = Callable[[CanonicalEventRevision], tuple[bool, str]]
DeliveryAuthorizer = Callable[[], tuple[bool, str]]
SafetyReader = Callable[[str, CanonicalEventRevision], CurrentSafetySnapshot]


def _hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _checksum_model(model: Any, field: str = "content_checksum") -> str:
    return _hash(model.model_dump(mode="json", exclude={field}))


@contextmanager
def _effect_operation(authorizer: Any) -> Iterator[None]:
    operation = getattr(authorizer, "effect_operation", None)
    if operation is None:
        yield
        return
    with operation():
        yield


def _current_revisions(
    revisions: tuple[CanonicalEventRevision, ...], cutoff: datetime
) -> tuple[CanonicalEventRevision, ...]:
    selected: dict[str, CanonicalEventRevision] = {}
    for row in revisions:
        observed = row.observed_at or row.effective_at
        if (
            row.effective_at > cutoff
            or observed > cutoff
            or row.applied_at > cutoff
            or row.provenance.mapping_approved_at > cutoff
            or row.provenance.binding_approved_at > cutoff
        ):
            continue
        old = selected.get(row.event_id)
        key = (row.effective_at, observed, row.applied_at, row.revision_id)
        if old is None:
            selected[row.event_id] = row
            continue
        old_observed = old.observed_at or old.effective_at
        if key > (old.effective_at, old_observed, old.applied_at, old.revision_id):
            selected[row.event_id] = row
    return tuple(selected[key] for key in sorted(selected))


def _pipeline_order(row: CanonicalEventRevision) -> tuple[datetime, str, str]:
    body = row.body
    if not isinstance(body, CanonicalCRMPipelineEvent):
        raise TypeError("pipeline ordering requires a canonical CRM pipeline revision")
    return body.occurred_at, row.event_id, row.revision_id


def _lead_order(row: CanonicalEventRevision) -> tuple[datetime, str, str]:
    body = row.body
    if not isinstance(body, CanonicalCRMLead):
        raise TypeError("lead ordering requires a canonical CRM lead revision")
    return body.received_at, row.event_id, row.revision_id


def build_safety_reader(
    assignments: dict[str, FirstPartySubjectAssignment],
    *,
    effect_authorizer: EffectAuthorizer,
    evaluated_at: datetime,
) -> SafetyReader:
    """Build a current-state reader; callers invoke it twice around Rate processing."""

    class BoundSafetyReader:
        def __call__(self, subject: str, lead: CanonicalEventRevision) -> CurrentSafetySnapshot:
            body = lead.body
            if not isinstance(body, CanonicalCRMLead):
                raise TypeError("Rate safety requires a canonical CRM lead")
            assignment = assignments.get(subject)
            authorized, gate_checksum = effect_authorizer(lead)
            snapshot = CurrentSafetySnapshot(
                subject_node_id=subject,
                assignment_id=assignment.assignment_id if assignment else None,
                product_household_id=(
                    HouseholdId(assignment.product_household_id) if assignment else None
                ),
                product_person_id=assignment.product_person_id if assignment else None,
                lead_revision_id=lead.revision_id,
                identity_known=assignment is not None,
                source_effect_authorized=authorized,
                gate_checksum=gate_checksum,
                evaluated_at=evaluated_at,
                content_checksum="0" * 64,
            )
            return snapshot.model_copy(
                update={"content_checksum": safety_snapshot_checksum(snapshot)}
            )

        @contextmanager
        def effect_operation(self) -> Iterator[None]:
            operation = getattr(effect_authorizer, "effect_operation", None)
            if operation is None:
                yield
                return
            with operation():
                yield

    return BoundSafetyReader()


def _rate_state(
    snapshot: CurrentSafetySnapshot, *, scope: EvidenceScope, origin: OriginClass
) -> tuple[RateDecisionState | None, str]:
    if not snapshot.identity_known:
        return RateDecisionState.held, "product assignment is unknown"
    if (
        scope is EvidenceScope.production
        and origin is OriginClass.live
        and not snapshot.source_effect_authorized
    ):
        return RateDecisionState.held, "production source effect is not currently authorized"
    return None, ""


class RateOutcomeEngine:
    """One deterministic orchestration unit over a read-only canonical CRM source."""

    def __init__(
        self,
        mapping: BehaviorMappingVersion,
        *,
        store: Any,
        source: CanonicalCRMReadSource,
        rate_processor: RateProcessor,
        safety_reader: SafetyReader,
        delivery_authorizer: DeliveryAuthorizer | None = None,
    ) -> None:
        if behavior_mapping_checksum(mapping) != mapping.mapping_checksum:
            raise ValueError("behavior mapping checksum does not match content")
        self.mapping = mapping
        self.store = store
        self.source = source
        self.rate_processor = rate_processor
        self.safety_reader = safety_reader
        self.delivery_authorizer = delivery_authorizer

    def sync(self, *, cutoff: datetime, interpreted_at: datetime) -> RateOutcomeBaseline:
        require_aware(cutoff)
        require_aware(interpreted_at)
        revisions = self.source.read_canonical_crm_revisions(cutoff=cutoff)
        current = _current_revisions(revisions, cutoff)
        if any(
            not isinstance(
                row.body,
                (
                    CanonicalCRMLead,
                    CanonicalCRMPipelineEvent,
                    CanonicalRosterEvent,
                ),
            )
            for row in current
        ):
            raise ValueError("Phase 8.5 accepts canonical CRM revisions only")
        classes = {
            (row.provenance.source_id, row.provenance.evidence_scope, row.provenance.origin_class)
            for row in current
        }
        if len(classes) > 1:
            raise ValueError("one Phase 8.5 sync cannot mix source, scope, or origin")
        expected = (self.source.source_id, self.source.evidence_scope, self.source.origin_class)
        if classes and classes != {expected}:
            raise ValueError("canonical rows do not match the registered source identity")
        with (
            _effect_operation(self.safety_reader),
            _effect_operation(self.delivery_authorizer),
            self.store.transaction(),
        ):
            self.store.persist_behavior_mapping(self.mapping)
            decisions = self._rate(current)
            transitions, quarantines = self._interpret(current)
            entries, requests = self._accrete_folios(current, transitions)
            self.store.complete_rate_outcome_sync(
                source_id=self.source.source_id,
                evidence_scope=self.source.evidence_scope,
                origin_class=self.source.origin_class,
                mapping_version=self.mapping.version,
                cutoff=cutoff,
                decisions=decisions,
                transitions=transitions,
                quarantines=quarantines,
                folio_entries=entries,
                pretour_requests=requests,
            )
            return self._baseline(current)

    def _rate(self, current: tuple[CanonicalEventRevision, ...]) -> tuple[RateDecision, ...]:
        decisions: list[RateDecision] = []
        for lead in sorted(
            (row for row in current if isinstance(row.body, CanonicalCRMLead)),
            key=_lead_order,
        ):
            body = lead.body
            assert isinstance(body, CanonicalCRMLead)
            before = self.safety_reader(body.subject_node_id, lead)
            initial_id = "rate-decision-" + _hash(
                [
                    self.mapping.mapping_checksum,
                    lead.event_id,
                    lead.revision_id,
                    before.content_checksum,
                ]
            )
            if self.store.rate_decision(initial_id) is not None:
                continue
            state, reason = _rate_state(
                before,
                scope=lead.provenance.evidence_scope,
                origin=lead.provenance.origin_class,
            )
            result = None
            if state is None:
                assert before.product_household_id is not None
                try:
                    result = self.rate_processor.process_rate_lead(
                        before.product_household_id, lead_revision_id=lead.revision_id
                    )
                except Exception as exc:
                    state = RateDecisionState.failed
                    reason = f"Rate processor failed: {type(exc).__name__}"
                else:
                    after = self.safety_reader(body.subject_node_id, lead)
                    state, reason = _rate_state(
                        after,
                        scope=lead.provenance.evidence_scope,
                        origin=lead.provenance.origin_class,
                    )
                    if state is None and after.content_checksum != before.content_checksum:
                        state = RateDecisionState.held
                        reason = (
                            "current identity or capability fingerprint changed during "
                            "Rate processing"
                        )
                    if state is not None:
                        result = None
                    before = after
                    if state is None:
                        state = RateDecisionState.surfaced
            identity = [
                self.mapping.mapping_checksum,
                lead.event_id,
                lead.revision_id,
                before.content_checksum,
            ]
            decision_id = "rate-decision-" + _hash(identity)
            if self.store.rate_decision(decision_id) is not None:
                continue
            decision = RateDecision(
                decision_id=decision_id,
                source_id=lead.provenance.source_id,
                evidence_scope=lead.provenance.evidence_scope,
                origin_class=lead.provenance.origin_class,
                subject_node_id=body.subject_node_id,
                assignment_id=before.assignment_id,
                product_household_id=before.product_household_id,
                product_person_id=before.product_person_id,
                lead_event_id=lead.event_id,
                lead_revision_id=lead.revision_id,
                policy_version=self.mapping.version,
                policy_checksum=self.mapping.mapping_checksum,
                provenance_checksum=_hash(lead.provenance.model_dump(mode="json")),
                source_effective_at=lead.effective_at,
                source_observed_at=lead.observed_at or lead.effective_at,
                canonical_applied_at=lead.applied_at,
                safety_checksum=before.content_checksum,
                capability_fingerprint=(
                    before.gate_checksum
                    if state is RateDecisionState.surfaced
                    and lead.provenance.evidence_scope is EvidenceScope.production
                    and lead.provenance.origin_class is OriginClass.live
                    and before.source_effect_authorized
                    else None
                ),
                state=state or RateDecisionState.held,
                score_id=result.score_id
                if result and state is RateDecisionState.surfaced
                else None,
                model_version=(
                    result.model_version if result and state is RateDecisionState.surfaced else None
                ),
                reason_input_checksum=(
                    result.reason_input_checksum
                    if result and state is RateDecisionState.surfaced
                    else None
                ),
                production_effect=(
                    state is RateDecisionState.surfaced
                    and lead.provenance.evidence_scope is EvidenceScope.production
                    and lead.provenance.origin_class is OriginClass.live
                    and before.source_effect_authorized
                ),
                decided_at=lead.applied_at,
                content_checksum="0" * 64,
                reason=reason,
            )
            decision = decision.model_copy(update={"content_checksum": _checksum_model(decision)})
            decisions.append(decision)
        return tuple(decisions)

    def _interpret(
        self, current: tuple[CanonicalEventRevision, ...]
    ) -> tuple[tuple[BehaviorTransition, ...], tuple[OutcomeQuarantine, ...]]:
        transitions: list[BehaviorTransition] = []
        quarantines: list[OutcomeQuarantine] = []
        pipeline = sorted(
            (row for row in current if isinstance(row.body, CanonicalCRMPipelineEvent)),
            key=_pipeline_order,
        )
        for row in pipeline:
            body = row.body
            assert isinstance(body, CanonicalCRMPipelineEvent)
            behavior = self.mapping.pipeline_map.get(body.pipeline_class)
            if row.provenance.binding_id not in self.mapping.admitted_binding_ids:
                quarantines.append(self._quarantine(row, "unapproved_canonical_binding"))
                continue
            if behavior is None:
                quarantines.append(self._quarantine(row, "unrecognized_pipeline_state"))
                continue
            assignment = self.store.first_party_assignment(body.subject_node_id)
            if assignment is None:
                quarantines.append(self._quarantine(row, "unknown_product_assignment"))
                continue
            lead = next(
                (
                    item
                    for item in current
                    if item.event_id == body.lead_event_id
                    and isinstance(item.body, CanonicalCRMLead)
                ),
                None,
            )
            if lead is None:
                quarantines.append(self._quarantine(row, "unknown_lead_event"))
                continue
            safety = self.safety_reader(body.subject_node_id, lead)
            appearance_id, attribution, reason = self._attribution(row, assignment, safety)
            observed = row.observed_at or row.effective_at
            transition = BehaviorTransition(
                transition_id="behavior-transition-"
                + _hash([self.mapping.mapping_checksum, row.event_id, row.revision_id]),
                source_id=row.provenance.source_id,
                evidence_scope=row.provenance.evidence_scope,
                origin_class=row.provenance.origin_class,
                subject_node_id=body.subject_node_id,
                assignment_id=assignment.assignment_id,
                product_household_id=HouseholdId(assignment.product_household_id),
                product_person_id=assignment.product_person_id,
                canonical_event_id=row.event_id,
                canonical_revision_id=row.revision_id,
                lead_event_id=body.lead_event_id,
                lead_revision_id=lead.revision_id,
                source_pipeline_class=body.pipeline_class,
                behavior_class=behavior,
                source_event_at=body.occurred_at,
                observed_at=observed,
                canonical_revision_effective_at=row.effective_at,
                canonical_revision_observed_at=observed,
                canonical_revision_applied_at=row.applied_at,
                mapping_version=self.mapping.version,
                mapping_checksum=self.mapping.mapping_checksum,
                provenance_checksum=_hash(row.provenance.model_dump(mode="json")),
                appearance_id=appearance_id,
                attribution_state=attribution,
                unattributed_reason=reason,
                interpreted_at=row.applied_at,
                content_checksum="0" * 64,
            )
            transition = transition.model_copy(
                update={"content_checksum": _checksum_model(transition)}
            )
            transitions.append(transition)
        return tuple(transitions), tuple(quarantines)

    def _quarantine(self, row: CanonicalEventRevision, reason: str) -> OutcomeQuarantine:
        body = row.body
        assert isinstance(body, CanonicalCRMPipelineEvent)
        assignment = self.store.first_party_assignment(body.subject_node_id)
        quarantine = OutcomeQuarantine(
            quarantine_id="outcome-quarantine-"
            + _hash([self.mapping.mapping_checksum, row.event_id, row.revision_id, reason]),
            canonical_event_id=row.event_id,
            canonical_revision_id=row.revision_id,
            source_id=row.provenance.source_id,
            evidence_scope=row.provenance.evidence_scope,
            origin_class=row.provenance.origin_class,
            subject_node_id=body.subject_node_id,
            assignment_id=assignment.assignment_id if assignment else None,
            product_household_id=(
                HouseholdId(assignment.product_household_id) if assignment else None
            ),
            product_person_id=assignment.product_person_id if assignment else None,
            lead_event_id=body.lead_event_id,
            source_pipeline_class=body.pipeline_class,
            mapping_version=self.mapping.version,
            mapping_checksum=self.mapping.mapping_checksum,
            provenance_checksum=_hash(row.provenance.model_dump(mode="json")),
            source_event_at=body.occurred_at,
            canonical_revision_effective_at=row.effective_at,
            canonical_revision_observed_at=row.observed_at or row.effective_at,
            canonical_revision_applied_at=row.applied_at,
            reason=reason,
            recorded_at=row.applied_at,
            content_checksum="0" * 64,
        )
        quarantine = quarantine.model_copy(update={"content_checksum": _checksum_model(quarantine)})
        return quarantine

    def _attribution(
        self,
        row: CanonicalEventRevision,
        assignment: FirstPartySubjectAssignment,
        safety: CurrentSafetySnapshot,
    ) -> tuple[str | None, OutcomeAttributionState, str]:
        body = row.body
        assert isinstance(body, CanonicalCRMPipelineEvent)
        if body.appearance_id is None:
            return None, OutcomeAttributionState.unattributed, "source supplied no exact appearance"
        appearance = self.store.outcome_appearance(body.appearance_id)
        if appearance is None:
            return None, OutcomeAttributionState.unattributed, "appearance does not exist"
        if appearance.content_checksum != body.appearance_checksum:
            return None, OutcomeAttributionState.unattributed, "appearance checksum mismatch"
        if not appearance.attribution_eligible:
            return (
                None,
                OutcomeAttributionState.unattributed,
                "appearance is not production eligible",
            )
        if appearance.household_id != HouseholdId(assignment.product_household_id):
            return (
                None,
                OutcomeAttributionState.unattributed,
                "appearance belongs to another household",
            )
        if appearance.lead_event_id != body.lead_event_id:
            return None, OutcomeAttributionState.unattributed, "appearance belongs to another lead"
        if appearance.appeared_at > body.occurred_at:
            return (
                None,
                OutcomeAttributionState.unattributed,
                "appearance follows the source outcome",
            )
        if (
            not safety.identity_known
            or safety.assignment_id != assignment.assignment_id
            or safety.product_household_id != HouseholdId(assignment.product_household_id)
            or safety.product_person_id != assignment.product_person_id
            or not safety.source_effect_authorized
        ):
            return (
                None,
                OutcomeAttributionState.unattributed,
                "current identity or source-effect state forbids attribution",
            )
        return appearance.appearance_id, OutcomeAttributionState.attributed, ""

    def _accrete_folios(
        self,
        current: tuple[CanonicalEventRevision, ...],
        pending: tuple[BehaviorTransition, ...],
    ) -> tuple[tuple[FolioEntry, ...], tuple[PreTourRequest, ...]]:
        selected: dict[tuple[str, str], BehaviorTransition] = {}
        for row in (
            *self.store.behavior_transitions(
                source_id=self.source.source_id,
                evidence_scope=self.source.evidence_scope,
                mapping_version=self.mapping.version,
            ),
            *pending,
        ):
            key = (row.mapping_version, row.canonical_event_id)
            old = selected.get(key)
            order = (
                row.canonical_revision_effective_at,
                row.canonical_revision_observed_at,
                row.canonical_revision_applied_at,
                row.canonical_revision_id,
            )
            if old is None or order > (
                old.canonical_revision_effective_at,
                old.canonical_revision_observed_at,
                old.canonical_revision_applied_at,
                old.canonical_revision_id,
            ):
                selected[key] = row
        by_household: dict[HouseholdId, list[BehaviorTransition]] = {}
        for row in selected.values():
            by_household.setdefault(row.product_household_id, []).append(row)
        entries: list[FolioEntry] = []
        requests: list[PreTourRequest] = []
        for household, rows in by_household.items():
            rows.sort(
                key=lambda row: (
                    row.source_event_at,
                    row.canonical_event_id,
                    row.canonical_revision_id,
                )
            )
            handoff = next(
                (row for row in rows if row.behavior_class is BehaviorClass.contacted), None
            )
            if handoff is None:
                continue
            for row in rows[rows.index(handoff) :]:
                entry = FolioEntry(
                    entry_id="folio-entry-" + _hash([household, row.transition_id]),
                    household_id=household,
                    source_id=row.source_id,
                    evidence_scope=row.evidence_scope,
                    origin_class=row.origin_class,
                    subject_node_id=row.subject_node_id,
                    assignment_id=row.assignment_id,
                    product_person_id=row.product_person_id,
                    transition_id=row.transition_id,
                    canonical_event_id=row.canonical_event_id,
                    canonical_revision_id=row.canonical_revision_id,
                    behavior_class=row.behavior_class,
                    mapping_version=row.mapping_version,
                    mapping_checksum=row.mapping_checksum,
                    provenance_checksum=row.provenance_checksum,
                    source_event_at=row.source_event_at,
                    recorded_at=row.interpreted_at,
                    content_checksum="0" * 64,
                )
                entry = entry.model_copy(update={"content_checksum": _checksum_model(entry)})
                entries.append(entry)
            for tour in (row for row in rows if row.behavior_class is BehaviorClass.tour_scheduled):
                lead = next(
                    (
                        item
                        for item in current
                        if item.event_id == tour.lead_event_id
                        and isinstance(item.body, CanonicalCRMLead)
                    ),
                    None,
                )
                if lead is None:
                    continue
                safety = self.safety_reader(tour.subject_node_id, lead)
                delivery_authorized, delivery_fingerprint = (
                    self.delivery_authorizer()
                    if self.delivery_authorizer is not None
                    else (False, "")
                )
                requests.append(
                    automatic_pretour_request(
                        tour,
                        safety=safety,
                        requested_at=safety.evaluated_at,
                        delivery_authorized=delivery_authorized,
                        delivery_capability_fingerprint=(
                            delivery_fingerprint if delivery_authorized else None
                        ),
                    )
                )
        return tuple(entries), tuple(requests)

    def _baseline(self, current: tuple[CanonicalEventRevision, ...]) -> RateOutcomeBaseline:
        source_id = self.source.source_id
        scope = self.source.evidence_scope
        origin = self.source.origin_class
        leads = tuple(row for row in current if isinstance(row.body, CanonicalCRMLead))
        roster = tuple(row for row in current if isinstance(row.body, CanonicalRosterEvent))
        pipeline = tuple(row for row in current if isinstance(row.body, CanonicalCRMPipelineEvent))
        decisions = self.store.rate_decisions(
            source_id=source_id, evidence_scope=scope, mapping_version=self.mapping.version
        )
        transitions = self.store.behavior_transitions(
            source_id=source_id, evidence_scope=scope, mapping_version=self.mapping.version
        )
        quarantines = self.store.outcome_quarantines(
            source_id=source_id, evidence_scope=scope, mapping_version=self.mapping.version
        )
        rate_counts = Counter(row.state for row in decisions)
        mapped = len(transitions)
        pipeline_count = len(pipeline)
        attributed = sum(
            row.attribution_state is OutcomeAttributionState.attributed for row in transitions
        )
        return RateOutcomeBaseline(
            source_id=source_id,
            evidence_scope=scope,
            origin_class=origin,
            mapping_version=self.mapping.version,
            lead_count=len(leads),
            rate_counts={state: rate_counts[state] for state in RateDecisionState},
            roster_event_count=len(roster),
            latest_roster_source_at=max((row.effective_at for row in roster), default=None),
            pipeline_event_count=pipeline_count,
            mapped_transition_count=mapped,
            unrecognized_state_count=sum(
                row.reason == "unrecognized_pipeline_state" for row in quarantines
            ),
            attributed_outcome_count=attributed,
            unattributed_outcome_count=mapped - attributed,
            folio_count=sum(
                any(
                    transition.product_household_id == folio.household_id
                    and transition.source_id == source_id
                    and transition.evidence_scope is scope
                    and transition.origin_class is origin
                    for transition in transitions
                )
                for folio in self.store.folios()
            ),
            pretour_request_count=sum(
                request.source_id == source_id
                and request.evidence_scope is scope
                and request.origin_class is origin
                for request in self.store.pretour_requests()
            ),
            state_coverage=_coverage(mapped, pipeline_count),
            attribution_coverage=_coverage(attributed, mapped),
            history_complete=all(row.provenance.history_complete for row in current),
        )


def automatic_pretour_request(
    transition: BehaviorTransition,
    *,
    safety: CurrentSafetySnapshot,
    requested_at: datetime,
    delivery_authorized: bool = False,
    delivery_capability_fingerprint: str | None = None,
) -> PreTourRequest:
    internal_only = not (
        transition.evidence_scope is EvidenceScope.production
        and transition.origin_class is OriginClass.live
    )
    held = (
        not safety.identity_known
        or safety.product_household_id != transition.product_household_id
        or safety.product_person_id != transition.product_person_id
        or safety.assignment_id != transition.assignment_id
        or not safety.source_effect_authorized
        or not delivery_authorized
        or delivery_capability_fingerprint is None
    )
    state = (
        PreTourRequestState.internal_only
        if internal_only
        else PreTourRequestState.held
        if held
        else PreTourRequestState.requested
    )
    request = PreTourRequest(
        request_id="pretour-request-"
        + _hash([transition.transition_id, "automatic", safety.content_checksum]),
        household_id=transition.product_household_id,
        subject_node_id=transition.subject_node_id,
        assignment_id=transition.assignment_id,
        product_person_id=transition.product_person_id,
        trigger_kind="automatic",
        triggering_transition_id=transition.transition_id,
        triggering_canonical_event_id=transition.canonical_event_id,
        triggering_canonical_revision_id=transition.canonical_revision_id,
        source_id=transition.source_id,
        evidence_scope=transition.evidence_scope,
        origin_class=transition.origin_class,
        safety_checksum=safety.content_checksum,
        gate_checksum=safety.gate_checksum,
        delivery_capability_fingerprint=(
            delivery_capability_fingerprint if state is PreTourRequestState.requested else None
        ),
        mapping_version=transition.mapping_version,
        mapping_checksum=transition.mapping_checksum,
        provenance_checksum=transition.provenance_checksum,
        source_event_at=transition.source_event_at,
        canonical_revision_observed_at=transition.canonical_revision_observed_at,
        canonical_revision_applied_at=transition.canonical_revision_applied_at,
        state=state,
        actor="outcomes",
        reason="canonical CRM pipeline mapped to tour_scheduled",
        requested_at=requested_at,
        evidence_cutoff=transition.source_event_at,
        delivery_allowed=state is PreTourRequestState.requested,
        content_checksum="0" * 64,
    )
    return request.model_copy(
        update={
            "content_checksum": _hash(
                request.model_dump(mode="json", exclude={"content_checksum", "requested_at"})
            )
        }
    )


def manual_pretour_request(
    transition: BehaviorTransition,
    *,
    safety: CurrentSafetySnapshot,
    actor: str,
    reason: str,
    idempotency_key: str,
    requested_at: datetime,
    delivery_authorized: bool = False,
    delivery_capability_fingerprint: str | None = None,
) -> PreTourRequest:
    if not actor.strip() or not reason.strip() or not idempotency_key.strip():
        raise ValueError("manual pre-tour actor, reason, and idempotency key are required")
    request = automatic_pretour_request(
        transition,
        safety=safety,
        requested_at=requested_at,
        delivery_authorized=delivery_authorized,
        delivery_capability_fingerprint=delivery_capability_fingerprint,
    ).model_copy(
        update={
            "request_id": "pretour-request-"
            + _hash(
                [
                    transition.transition_id,
                    "manual",
                    idempotency_key,
                    safety.content_checksum,
                ]
            ),
            "trigger_kind": "manual",
            "actor": actor.strip(),
            "reason": reason.strip(),
            "content_checksum": "0" * 64,
        }
    )
    return request.model_copy(
        update={
            "content_checksum": _hash(
                request.model_dump(mode="json", exclude={"content_checksum", "requested_at"})
            )
        }
    )


def link_pretour_render(
    request: PreTourRequest,
    *,
    safety: CurrentSafetySnapshot,
    render_id: RenderId,
    delivery_authorizer: DeliveryAuthorizer | None = None,
) -> PreTourRequest:
    """Recheck current safety immediately before entering the existing render lifecycle."""

    delivery_authorized, delivery_fingerprint = (
        delivery_authorizer() if delivery_authorizer is not None else (False, "")
    )
    safe = (
        request.state is PreTourRequestState.requested
        and request.delivery_allowed
        and request.evidence_scope is EvidenceScope.production
        and request.origin_class is OriginClass.live
        and safety.product_household_id == request.household_id
        and safety.product_person_id == request.product_person_id
        and safety.assignment_id == request.assignment_id
        and safety.source_effect_authorized
        and safety.content_checksum == request.safety_checksum
        and safety.gate_checksum == request.gate_checksum
        and delivery_authorized
        and request.delivery_capability_fingerprint is not None
        and delivery_fingerprint == request.delivery_capability_fingerprint
    )
    if not safe:
        raise ValueError("current safety or gate state forbids pre-tour rendering")
    linked = request.model_copy(
        update={
            "request_id": "pretour-render-link-"
            + _hash([request.request_id, render_id, safety.content_checksum]),
            "state": PreTourRequestState.rendered,
            "render_id": render_id,
            "requested_at": safety.evaluated_at,
            "content_checksum": "0" * 64,
        }
    )
    return linked.model_copy(
        update={
            "content_checksum": _hash(
                linked.model_dump(mode="json", exclude={"content_checksum", "requested_at"})
            )
        }
    )


def _coverage(numerator: int, denominator: int) -> CoverageMetric:
    if denominator == 0:
        return CoverageMetric(
            numerator=0,
            denominator=0,
            state=CoverageState.unestablished,
            fraction=None,
        )
    return CoverageMetric(
        numerator=numerator,
        denominator=denominator,
        state=CoverageState.established,
        fraction=numerator / denominator,
    )


__all__ = [
    "RateOutcomeEngine",
    "automatic_pretour_request",
    "build_safety_reader",
    "link_pretour_render",
    "manual_pretour_request",
]
