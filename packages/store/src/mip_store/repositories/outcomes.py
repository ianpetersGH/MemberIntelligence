# ruff: noqa: F401, F403, F405, F811
"""Outcome and outreach repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.timeutil import require_aware

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


class OutcomesRepo(_PostgresBase):
    """Mechanical OutcomesRepo mixin; state and transaction ownership remain on the facade."""

    @staticmethod
    def _phase85_document(value: Any) -> Jsonb:
        return Jsonb(value.model_dump(mode="json"))

    def persist_behavior_mapping(self, mapping: BehaviorMappingVersion) -> BehaviorMappingVersion:
        with self._write("outcomes"):
            row = self._conn.execute(
                "SELECT phase85_persist_mapping(current_schema(),%s) AS mapping_json",
                (self._phase85_document(mapping),),
            ).fetchone()
        assert row is not None
        stored = BehaviorMappingVersion.model_validate(row["mapping_json"])
        if stored != mapping:
            raise ValueError(f"immutable Phase 8.5 ID collision: {mapping.version}")
        return stored

    def rate_decision(self, decision_id: str) -> RateDecision | None:
        row = self._fetchone(
            "SELECT decision_json FROM phase85_rate_decision WHERE decision_id=%s",
            (decision_id,),
        )
        return RateDecision.model_validate(row["decision_json"]) if row else None

    def rate_decisions(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[RateDecision, ...]:
        return tuple(
            RateDecision.model_validate(row["decision_json"])
            for row in self._fetchall(
                """
                SELECT decision_json FROM phase85_rate_decision
                 WHERE (%s::text IS NULL OR source_id=%s)
                   AND (%s::text IS NULL OR evidence_scope=%s::evidence_scope)
                   AND (%s::text IS NULL OR policy_version=%s)
                 ORDER BY decided_at,decision_id
                """,
                (
                    source_id,
                    source_id,
                    evidence_scope.value if evidence_scope else None,
                    evidence_scope.value if evidence_scope else None,
                    mapping_version,
                    mapping_version,
                ),
            )
        )

    def record_outcome_appearance(self, appearance: OutcomeAppearance) -> OutcomeAppearance:
        with self._write("outcomes"):
            row = self._conn.execute(
                "SELECT phase85_record_appearance(current_schema(),%s) AS appearance_json",
                (self._phase85_document(appearance),),
            ).fetchone()
        assert row is not None
        stored = OutcomeAppearance.model_validate(row["appearance_json"])
        if stored != appearance:
            raise ValueError(f"immutable Phase 8.5 ID collision: {appearance.appearance_id}")
        return appearance

    def outcome_appearance(self, appearance_id: str) -> OutcomeAppearance | None:
        row = self._fetchone(
            "SELECT appearance_json FROM phase85_outcome_appearance WHERE appearance_id=%s",
            (appearance_id,),
        )
        return OutcomeAppearance.model_validate(row["appearance_json"]) if row else None

    def behavior_transitions(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[BehaviorTransition, ...]:
        return tuple(
            BehaviorTransition.model_validate(row["transition_json"])
            for row in self._fetchall(
                """
                SELECT transition_json FROM phase85_current_behavior_transition
                 WHERE (%s::text IS NULL OR source_id=%s)
                   AND (%s::text IS NULL OR evidence_scope=%s::evidence_scope)
                   AND (%s::text IS NULL OR mapping_version=%s)
                 ORDER BY source_event_at,canonical_event_id,canonical_revision_id
                """,
                (
                    source_id,
                    source_id,
                    evidence_scope.value if evidence_scope else None,
                    evidence_scope.value if evidence_scope else None,
                    mapping_version,
                    mapping_version,
                ),
            )
        )

    def outcome_quarantines(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[OutcomeQuarantine, ...]:
        transitions = {
            (row.mapping_version, row.canonical_event_id, row.canonical_revision_id)
            for row in self.behavior_transitions(
                source_id=source_id,
                evidence_scope=evidence_scope,
                mapping_version=mapping_version,
            )
        }
        rows = (
            OutcomeQuarantine.model_validate(row["quarantine_json"])
            for row in self._fetchall(
                """
                SELECT quarantine_json FROM phase85_outcome_quarantine
                 WHERE (%s::text IS NULL OR source_id=%s)
                   AND (%s::text IS NULL OR evidence_scope=%s::evidence_scope)
                   AND (%s::text IS NULL OR mapping_version=%s)
                 ORDER BY recorded_at,quarantine_id
                """,
                (
                    source_id,
                    source_id,
                    evidence_scope.value if evidence_scope else None,
                    evidence_scope.value if evidence_scope else None,
                    mapping_version,
                    mapping_version,
                ),
            )
        )
        latest: dict[tuple[str, str], OutcomeQuarantine] = {}
        for row in rows:
            if (
                row.mapping_version,
                row.canonical_event_id,
                row.canonical_revision_id,
            ) in transitions:
                continue
            key = (row.mapping_version, row.canonical_event_id)
            old = latest.get(key)
            if old is None or (row.recorded_at, row.canonical_revision_id) > (
                old.recorded_at,
                old.canonical_revision_id,
            ):
                latest[key] = row
        return tuple(sorted(latest.values(), key=lambda row: (row.recorded_at, row.quarantine_id)))

    def folios(self) -> tuple[FolioProjection, ...]:
        current = self.behavior_transitions()
        entries = {
            row["transition_id"]: FolioEntry.model_validate(row["entry_json"])
            for row in self._fetchall("SELECT transition_id,entry_json FROM phase85_folio_entry")
        }
        grouped: dict[
            tuple[HouseholdId, str, EvidenceScope, OriginClass, str], list[BehaviorTransition]
        ] = {}
        for transition in current:
            if transition.transition_id not in entries:
                continue
            key = (
                transition.product_household_id,
                transition.source_id,
                transition.evidence_scope,
                transition.origin_class,
                transition.mapping_version,
            )
            grouped.setdefault(key, []).append(transition)
        result: list[FolioProjection] = []
        for (household, source, scope, origin, mapping), rows in grouped.items():
            rows.sort(
                key=lambda row: (
                    row.source_event_at,
                    row.canonical_event_id,
                    row.canonical_revision_id,
                )
            )
            start = next(
                (
                    index
                    for index, row in enumerate(rows)
                    if row.behavior_class is BehaviorClass.contacted
                ),
                None,
            )
            if start is None:
                continue
            rows = rows[start:]
            latest = rows[-1]
            status = (
                FolioStatus.converted
                if latest.behavior_class is BehaviorClass.converted
                else FolioStatus.declined
                if latest.behavior_class is BehaviorClass.declined
                else FolioStatus.active
            )
            result.append(
                FolioProjection(
                    household_id=household,
                    source_id=source,
                    evidence_scope=scope,
                    origin_class=origin,
                    mapping_version=mapping,
                    opened_by_transition_id=rows[0].transition_id,
                    opened_at=rows[0].source_event_at,
                    status=status,
                    current_behavior=latest.behavior_class,
                    entry_ids=tuple(entries[row.transition_id].entry_id for row in rows),
                )
            )
        return tuple(sorted(result, key=lambda row: (row.source_id, row.household_id)))

    def pretour_requests(self, *, current_only: bool = True) -> tuple[PreTourRequest, ...]:
        relation = "phase85_current_pretour_request" if current_only else "phase85_pretour_request"
        return tuple(
            PreTourRequest.model_validate(row["request_json"])
            for row in self._fetchall(
                f"SELECT request_json FROM {relation} ORDER BY requested_at,request_id"  # nosec B608
            )
        )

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
        def payload(rows: tuple[Any, ...]) -> Jsonb:
            return Jsonb([row.model_dump(mode="json") for row in rows])

        with self._write("outcomes"):
            self._conn.execute(
                "SELECT phase85_complete_sync(current_schema(),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    source_id,
                    evidence_scope.value,
                    origin_class.value,
                    mapping_version,
                    cutoff,
                    payload(decisions),
                    payload(transitions),
                    payload(quarantines),
                    payload(folio_entries),
                    payload(pretour_requests),
                ),
            )

    def record_appearance(self, household: HouseholdId, render_id: RenderId, at: datetime) -> None:
        """Append-only (FR5). The system's job is timestamps, not advocacy."""
        require_aware(at)
        existing = self._fetchone(
            "SELECT 1 FROM outcome_appearance WHERE household_id = %s AND render_id = %s",
            (household, render_id),
        )
        if existing is not None:
            raise AppearanceImmutable(
                "digest_appearance_ts is an immutable append (FR5); the system's job is "
                "timestamps, not advocacy"
            )
        with self._write("outcomes"):
            self._conn.execute(
                "INSERT INTO outcome_appearance (household_id, render_id, appeared_at) "
                "VALUES (%s,%s,%s)",
                (household, render_id, at),
            )

    def appearances(self, household: HouseholdId) -> list[tuple[RenderId, datetime]]:
        return [
            (RenderId(row["render_id"]), row["appeared_at"])
            for row in self._fetchall(
                "SELECT render_id, appeared_at FROM outcome_appearance "
                "WHERE household_id = %s ORDER BY appeared_at",
                (household,),
            )
        ]

    def record_outcome(self, event: OutcomeEvent) -> None:
        """Read from the CRM, never written to it (F8.4)."""
        require_aware(event.observed_at)
        with self._write("outcomes"):
            self._conn.execute(
                "INSERT INTO outcome_event (household_id, kind, observed_at, crm_ref) "
                "VALUES (%s,%s::outcome_kind,%s,%s)",
                (event.household, event.kind.value, event.observed_at, event.crm_ref),
            )
            self._conn.execute(
                """
                INSERT INTO outcome (household_id) VALUES (%s)
                ON CONFLICT (household_id) DO NOTHING
                """,
                (event.household,),
            )
            column = {
                "contacted": "contacted",
                "toured": "toured",
                "converted": "converted",
            }.get(event.kind.value)
            if column:
                self._conn.execute(
                    f"UPDATE outcome SET {column} = TRUE, updated_at = now() "  # nosec B608
                    "WHERE household_id = %s",
                    (event.household,),
                )

    def outcome_events(self, household: HouseholdId) -> list[OutcomeEvent]:
        return [
            OutcomeEvent(
                household=HouseholdId(row["household_id"]),
                kind=row["kind"],
                observed_at=row["observed_at"],
                crm_ref=row["crm_ref"],
            )
            for row in self._fetchall(
                "SELECT * FROM outcome_event WHERE household_id = %s ORDER BY event_seq",
                (household,),
            )
        ]

    def subscribed_households(self) -> list[HouseholdId]:
        return [
            HouseholdId(row["household_id"])
            for row in self._fetchall(
                "SELECT household_id FROM ("
                " SELECT household_id FROM outcome_appearance"
                " UNION SELECT household_id FROM phase85_outcome_appearance"
                " WHERE appearance_json->>'rate_decision_id' IS NOT NULL"
                ") subscribed ORDER BY household_id"
            )
        ]

    def record_outreach(self, correction: Correction) -> str:
        log_id = f"outreach-{uuid4()}"
        with self._write("outcomes"):
            self._conn.execute(
                """
                INSERT INTO outreach_log
                    (log_id, render_id, disposition, response_note, claim_ref)
                VALUES (%s,%s,%s::disposition,%s,%s)
                """,
                (
                    log_id,
                    correction.render_id,
                    correction.disposition.value,
                    correction.note,
                    correction.claim_ref,
                ),
            )
        return log_id

    def outreach_for(self, render_id: RenderId) -> list[OutreachLogEntry]:
        return [
            OutreachLogEntry(
                log_id=row["log_id"],
                render_id=RenderId(row["render_id"]),
                disposition=row["disposition"],
                claim_ref=row["claim_ref"],
                note=row["response_note"] or "",
                noted_at=row["noted_at"],
            )
            for row in self._fetchall(
                "SELECT * FROM outreach_log WHERE render_id = %s ORDER BY noted_at, log_id",
                (render_id,),
            )
        ]

    def recent_digest_ranked_row_counts(self, limit: int) -> list[int]:
        docs = self._fetchall(
            """
            SELECT doc FROM render
             WHERE kind = 'digest'
               AND status IN ('delivered', 'actioned', 'dismissed')
             ORDER BY delivered_at DESC NULLS LAST, created_at DESC
             LIMIT %s
            """,
            (limit,),
        )
        return [
            sum(
                len(section.rows)
                for section in RenderDoc.model_validate(row["doc"]).sections
                if section.name in {"rated_inbound", "rated_leads", "net_new"}
            )
            for row in docs
        ]

    def rejection_records(self, since: datetime | None = None) -> list[RejectionRecord]:
        research_where = "WHERE review_state = 'rejected'"
        render_where = "WHERE jsonb_array_length(review_reasons) > 0"
        params: tuple[Any, ...] = ()
        if since is not None:
            research_where += " AND completed_at >= %s"
            render_where += " AND created_at >= %s"
            params = (since,)
        records = [
            RejectionRecord(
                depth="research",
                reason=PersistedRejectReason.from_value(reason).code,
                ref=row["run_id"],
                rejected_at=row["completed_at"],
            )
            for row in self._fetchall(
                f"SELECT run_id, review_reasons, completed_at FROM research_run {research_where}",  # nosec B608
                params,
            )
            for reason in row["review_reasons"]
        ]
        records.extend(
            RejectionRecord(
                depth="render",
                reason=str(reason).split(":", 1)[0],
                ref=row["render_id"],
                rejected_at=row["created_at"],
            )
            for row in self._fetchall(
                f"SELECT render_id, review_reasons, created_at FROM render {render_where}",  # nosec B608
                params,
            )
            for reason in row["review_reasons"]
        )
        return records
