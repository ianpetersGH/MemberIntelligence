# ruff: noqa: F401, F403, F405, F811
"""Outcome and outreach repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.timeutil import require_aware

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class OutcomesRepo(_InMemoryBase):
    """Mechanical OutcomesRepo mixin; state and transaction ownership remain on the facade."""

    def _phase85_state(self) -> None:
        if not hasattr(self, "_behavior_mappings"):
            self._behavior_mappings: dict[str, BehaviorMappingVersion] = {}
            self._rate_decisions: dict[str, RateDecision] = {}
            self._outcome_appearances: dict[str, OutcomeAppearance] = {}
            self._behavior_transition_rows: dict[str, BehaviorTransition] = {}
            self._outcome_quarantine_rows: dict[str, OutcomeQuarantine] = {}
            self._folio_entries: dict[str, FolioEntry] = {}
            self._folio_entry_people: dict[str, str] = {}
            self._pretour_request_rows: dict[str, PreTourRequest] = {}

    @staticmethod
    def _immutable_put(rows: dict[str, Any], key: str, value: Any) -> Any:
        old = rows.get(key)
        if old is not None and old != value:
            raise ValueError(f"immutable Phase 8.5 ID collision: {key}")
        rows[key] = old or value
        return rows[key]

    def persist_behavior_mapping(self, mapping: BehaviorMappingVersion) -> BehaviorMappingVersion:
        self._phase85_state()
        return self._immutable_put(self._behavior_mappings, mapping.version, mapping)

    def record_rate_decision(self, decision: RateDecision) -> RateDecision:
        self._phase85_state()
        return self._immutable_put(self._rate_decisions, decision.decision_id, decision)

    def rate_decision(self, decision_id: str) -> RateDecision | None:
        self._phase85_state()
        return self._rate_decisions.get(decision_id)

    def rate_decisions(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[RateDecision, ...]:
        self._phase85_state()
        rows = (
            row
            for row in self._rate_decisions.values()
            if (source_id is None or row.source_id == source_id)
            and (evidence_scope is None or row.evidence_scope is evidence_scope)
            and (mapping_version is None or row.policy_version == mapping_version)
        )
        return tuple(sorted(rows, key=lambda row: (row.decided_at, row.decision_id)))

    def record_outcome_appearance(self, appearance: OutcomeAppearance) -> OutcomeAppearance:
        self._phase85_state()
        return self._immutable_put(self._outcome_appearances, appearance.appearance_id, appearance)

    def outcome_appearance(self, appearance_id: str) -> OutcomeAppearance | None:
        self._phase85_state()
        return self._outcome_appearances.get(appearance_id)

    def record_behavior_transition(self, transition: BehaviorTransition) -> BehaviorTransition:
        self._phase85_state()
        return self._immutable_put(
            self._behavior_transition_rows, transition.transition_id, transition
        )

    def behavior_transitions(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[BehaviorTransition, ...]:
        self._phase85_state()
        latest: dict[tuple[str, str], BehaviorTransition] = {}
        for row in self._behavior_transition_rows.values():
            if (source_id is not None and row.source_id != source_id) or (
                evidence_scope is not None and row.evidence_scope is not evidence_scope
            ):
                continue
            if mapping_version is not None and row.mapping_version != mapping_version:
                continue
            key = (row.mapping_version, row.canonical_event_id)
            old = latest.get(key)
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
                latest[key] = row
        return tuple(
            sorted(
                latest.values(),
                key=lambda row: (
                    row.source_event_at,
                    row.canonical_event_id,
                    row.canonical_revision_id,
                ),
            )
        )

    def record_outcome_quarantine(self, quarantine: OutcomeQuarantine) -> OutcomeQuarantine:
        self._phase85_state()
        return self._immutable_put(
            self._outcome_quarantine_rows, quarantine.quarantine_id, quarantine
        )

    def outcome_quarantines(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[OutcomeQuarantine, ...]:
        self._phase85_state()
        transitioned = {
            (row.mapping_version, row.canonical_event_id, row.canonical_revision_id)
            for row in self.behavior_transitions(
                source_id=source_id,
                evidence_scope=evidence_scope,
                mapping_version=mapping_version,
            )
        }
        latest: dict[tuple[str, str], OutcomeQuarantine] = {}
        for row in self._outcome_quarantine_rows.values():
            if (source_id is not None and row.source_id != source_id) or (
                evidence_scope is not None and row.evidence_scope is not evidence_scope
            ):
                continue
            if mapping_version is not None and row.mapping_version != mapping_version:
                continue
            if (
                row.mapping_version,
                row.canonical_event_id,
                row.canonical_revision_id,
            ) in transitioned:
                continue
            key = (row.mapping_version, row.canonical_event_id)
            old = latest.get(key)
            if old is None or (row.recorded_at, row.canonical_revision_id) > (
                old.recorded_at,
                old.canonical_revision_id,
            ):
                latest[key] = row
        return tuple(sorted(latest.values(), key=lambda row: (row.recorded_at, row.quarantine_id)))

    def record_folio_entry(self, entry: FolioEntry, *, product_person_id: str) -> FolioEntry:
        self._phase85_state()
        if entry.product_person_id != product_person_id:
            raise ValueError("folio entry person must equal its immutable transition person")
        stored = self._immutable_put(self._folio_entries, entry.entry_id, entry)
        old_person = self._folio_entry_people.get(entry.entry_id)
        if old_person is not None and old_person != product_person_id:
            raise ValueError(f"immutable folio person collision: {entry.entry_id}")
        self._folio_entry_people[entry.entry_id] = product_person_id
        return stored

    def folios(self) -> tuple[FolioProjection, ...]:
        self._phase85_state()
        current = {row.transition_id: row for row in self.behavior_transitions()}
        by_household: dict[
            tuple[HouseholdId, str, EvidenceScope, OriginClass, str],
            list[tuple[FolioEntry, BehaviorTransition]],
        ] = {}
        for entry in self._folio_entries.values():
            transition = current.get(entry.transition_id)
            if transition is not None:
                key = (
                    entry.household_id,
                    transition.source_id,
                    transition.evidence_scope,
                    transition.origin_class,
                    transition.mapping_version,
                )
                by_household.setdefault(key, []).append((entry, transition))
        projections: list[FolioProjection] = []
        for (household, source_id, scope, origin, mapping_version), pairs in by_household.items():
            pairs.sort(
                key=lambda pair: (
                    pair[1].source_event_at,
                    pair[1].canonical_event_id,
                    pair[1].canonical_revision_id,
                )
            )
            contacted = next(
                (
                    index
                    for index, pair in enumerate(pairs)
                    if pair[1].behavior_class.value == "contacted"
                ),
                None,
            )
            if contacted is None:
                continue
            pairs = pairs[contacted:]
            latest = pairs[-1][1]
            status = (
                FolioStatus.converted
                if latest.behavior_class.value == "converted"
                else FolioStatus.declined
                if latest.behavior_class.value == "declined"
                else FolioStatus.active
            )
            projections.append(
                FolioProjection(
                    household_id=household,
                    source_id=source_id,
                    evidence_scope=scope,
                    origin_class=origin,
                    mapping_version=mapping_version,
                    opened_by_transition_id=pairs[0][1].transition_id,
                    opened_at=pairs[0][1].source_event_at,
                    status=status,
                    current_behavior=latest.behavior_class,
                    entry_ids=tuple(pair[0].entry_id for pair in pairs),
                )
            )
        return tuple(
            sorted(
                projections,
                key=lambda row: (
                    row.source_id,
                    row.evidence_scope.value,
                    row.origin_class.value,
                    row.mapping_version,
                    row.household_id,
                ),
            )
        )

    def record_pretour_request(self, request: PreTourRequest) -> PreTourRequest:
        self._phase85_state()
        old = self._pretour_request_rows.get(request.request_id)
        if old is not None:
            if old.content_checksum != request.content_checksum:
                raise ValueError(f"immutable Phase 8.5 ID collision: {request.request_id}")
            return old
        self._pretour_request_rows[request.request_id] = request
        return request

    def pretour_requests(self, *, current_only: bool = True) -> tuple[PreTourRequest, ...]:
        self._phase85_state()
        rows = tuple(self._pretour_request_rows.values())
        if current_only:
            current_tours = {
                row.transition_id
                for row in self.behavior_transitions()
                if row.behavior_class.value == "tour_scheduled"
            }
            rows = tuple(
                row
                for row in rows
                if row.triggering_transition_id is None
                or row.triggering_transition_id in current_tours
            )
            latest: dict[str, PreTourRequest] = {}
            for row in rows:
                key = row.triggering_transition_id or row.request_id
                old = latest.get(key)
                if old is None or (row.requested_at, row.request_id) > (
                    old.requested_at,
                    old.request_id,
                ):
                    latest[key] = row
            rows = tuple(latest.values())
        return tuple(sorted(rows, key=lambda row: (row.requested_at, row.request_id)))

    def complete_rate_outcome_sync(
        self,
        *,
        source_id: str,
        evidence_scope: EvidenceScope,
        origin_class: OriginClass,
        mapping_version: str,
        cutoff: datetime,
        decisions: tuple[RateDecision, ...],
        transitions: tuple[BehaviorTransition, ...],
        quarantines: tuple[OutcomeQuarantine, ...],
        folio_entries: tuple[FolioEntry, ...],
        pretour_requests: tuple[PreTourRequest, ...],
    ) -> None:
        # The caller owns the surrounding transaction; this is the sole semantic completion
        # boundary and deliberately has no CRM or candidate-admission side effect.
        del source_id, evidence_scope, origin_class, mapping_version, cutoff
        for row in decisions:
            self.record_rate_decision(row)
        for row in transitions:
            self.record_behavior_transition(row)
        for row in quarantines:
            self.record_outcome_quarantine(row)
        for row in folio_entries:
            self.record_folio_entry(row, product_person_id=row.product_person_id)
        for row in pretour_requests:
            self.record_pretour_request(row)

    def record_appearance(self, household: HouseholdId, render_id: RenderId, at: datetime) -> None:
        require_aware(at)
        if any(h == household and r == render_id for h, r, _ in self.appearances):
            raise AppearanceImmutable(
                "digest_appearance_ts is an immutable append (FR5); the system's job is "
                "timestamps, not advocacy"
            )
        self.appearances.append((household, render_id, at))

    def record_outcome(self, event: OutcomeEvent) -> None:
        require_aware(event.observed_at)
        self.outcome_events.append(event)

    def subscribed_households(self) -> list[HouseholdId]:
        self._phase85_state()
        return sorted(
            {household for household, _, _ in self.appearances}
            | {
                row.household_id
                for row in self._outcome_appearances.values()
                if row.rate_decision_id is not None
            }
        )

    def record_outreach(self, correction: Correction) -> str:
        log_id = self._next("outreach")
        self.outreach_log.append(
            OutreachLogEntry(
                log_id=log_id,
                render_id=correction.render_id,
                disposition=correction.disposition,
                claim_ref=correction.claim_ref,
                note=correction.note,
                noted_at=_now(),
            )
        )
        return log_id

    def outreach_for(self, render_id: RenderId) -> list[OutreachLogEntry]:
        return [row for row in self.outreach_log if row.render_id == render_id]

    def recent_digest_ranked_row_counts(self, limit: int) -> list[int]:
        rows: list[int] = []
        for doc, status in reversed(list(self.renders.values())):
            if doc.kind is not RenderKind.digest or status not in {
                RenderStatus.delivered,
                RenderStatus.actioned,
                RenderStatus.dismissed,
            }:
                continue
            # ASSUMPTION(Phase 4.6): "ranked rows" means the two sections selected with
            # completeness-aware ranking, not promising_thin's deliberately separate list.
            rows.append(
                sum(
                    len(section.rows)
                    for section in doc.sections
                    if section.name in {"rated_inbound", "rated_leads", "net_new"}
                )
            )
            if len(rows) == limit:
                break
        return rows

    def rejection_records(self, since: datetime | None = None) -> list[RejectionRecord]:
        records = [
            RejectionRecord(
                depth="research",
                reason=PersistedRejectReason.from_value(reason).code,
                ref=str(run.run_id),
                rejected_at=run.completed_at,
            )
            for run in self.research_runs.values()
            for reason in run.review_reasons
            if run.review_state is ReviewState.rejected
            and (since is None or run.completed_at is None or run.completed_at >= since)
        ]
        records.extend(
            RejectionRecord(
                depth="render",
                reason=reason.split(":", 1)[0],
                ref=str(render_id),
                rejected_at=at,
            )
            for render_id, (reasons, at) in self.render_rejections.items()
            for reason in reasons
            if since is None or at >= since
        )
        return records
