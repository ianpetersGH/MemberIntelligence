"""PostgreSQL Phase 8.9 operational ledgers and source snapshot projection."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from psycopg.types.json import Jsonb

from mip_contracts.operational import (
    AlertEvaluation,
    DrillReceipt,
    OperationalSourceSnapshot,
    OperationalStage,
    StageStatus,
    StageSuccess,
    SupervisionHeartbeat,
)
from mip_contracts.source_chassis import EvidenceScope

if TYPE_CHECKING:
    from ..postgres import PostgresStore
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


class OperationalRepo(_PostgresBase):
    def append_stage_success(self, row: StageSuccess) -> StageSuccess:
        stored = self._fetchone(
            "SELECT operational_append_stage(%s) AS document",
            (Jsonb(row.model_dump(mode="json")),),
        )
        assert stored is not None
        return _model(StageSuccess, stored["document"])

    def append_supervision_heartbeat(self, row: SupervisionHeartbeat) -> SupervisionHeartbeat:
        stored = self._fetchone(
            "SELECT operational_append_heartbeat(%s) AS document",
            (Jsonb(row.model_dump(mode="json")),),
        )
        assert stored is not None
        return _model(SupervisionHeartbeat, stored["document"])

    def append_alert_evaluations(
        self, rows: tuple[AlertEvaluation, ...]
    ) -> tuple[AlertEvaluation, ...]:
        documents = [row.model_dump(mode="json") for row in rows]
        stored = self._fetchone(
            "SELECT operational_append_alerts(%s) AS documents", (Jsonb(documents),)
        )
        assert stored is not None
        return tuple(_model(AlertEvaluation, row) for row in stored["documents"])

    def append_drill_receipt(self, row: DrillReceipt) -> DrillReceipt:
        stored = self._fetchone(
            "SELECT operational_append_drill(%s) AS document",
            (Jsonb(row.model_dump(mode="json")),),
        )
        assert stored is not None
        return _model(DrillReceipt, stored["document"])

    def drill_receipts(self, *, kind_prefix: str | None = None) -> list[DrillReceipt]:
        """Every recorded drill receipt, oldest first, with no outcome filter (#597 S4).

        ``starts_with`` rather than ``LIKE``: a prefix is a literal, and ``%``/``_`` inside
        a drill kind must not silently widen the read.
        """
        rows = self._fetchall(
            """SELECT document FROM public.operational_drill_receipt
                WHERE %s::text IS NULL OR starts_with(drill_kind,%s::text)
                ORDER BY started_at,receipt_id""",
            (kind_prefix, kind_prefix),
        )
        return [_model(DrillReceipt, row["document"]) for row in rows]

    def latest_alert_evaluations(
        self, source_id: str, scope: EvidenceScope
    ) -> tuple[AlertEvaluation, ...]:
        rows = self._fetchall(
            """SELECT DISTINCT ON (alert_id) document
                 FROM public.operational_alert_evaluation
                WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope
                ORDER BY alert_id,evaluated_at DESC,event_seq DESC""",
            (source_id, scope.value),
        )
        return tuple(
            sorted(
                (_model(AlertEvaluation, row["document"]) for row in rows),
                key=lambda item: item.alert_id.value,
            )
        )

    def operational_source_snapshot(
        self, source_id: str, scope: EvidenceScope
    ) -> OperationalSourceSnapshot:
        store = cast("PostgresStore", self)
        durable = [
            _model(StageSuccess, row["document"])
            for row in self._fetchall(
                """SELECT document FROM public.operational_stage_success
                    WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope""",
                (source_id, scope.value),
            )
        ]
        latest_artifact = self._fetchone(
            """SELECT receipt_id,received_at,completeness,artifact_checksum
                 FROM public.captured_artifact
                WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope
                ORDER BY received_at DESC,receipt_id DESC LIMIT 1""",
            (source_id, scope.value),
        )
        if latest_artifact:
            durable.append(
                StageSuccess(
                    success_id=f"derived-capture-{latest_artifact['receipt_id']}",
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.capture,
                    evidence_ref=latest_artifact["receipt_id"],
                    succeeded_at=latest_artifact["received_at"],
                    completeness=latest_artifact["completeness"],
                )
            )
        latest_profile = self._fetchone(
            """SELECT artifact.receipt_id,artifact.received_at,profile.parser_version,
                      profile.schema_fingerprint
                 FROM public.source_profile profile
                 JOIN public.captured_artifact artifact
                   ON artifact.artifact_checksum=profile.artifact_checksum
                WHERE artifact.source_id=%s
                  AND artifact.evidence_scope=%s::public.evidence_scope
                ORDER BY artifact.received_at DESC,artifact.receipt_id DESC LIMIT 1""",
            (source_id, scope.value),
        )
        if latest_profile:
            durable.append(
                StageSuccess(
                    success_id=(
                        f"derived-profile-{latest_profile['receipt_id']}-"
                        f"{latest_profile['parser_version']}"
                    ),
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.profile,
                    evidence_ref=(
                        f"{latest_profile['receipt_id']}:{latest_profile['parser_version']}"
                    ),
                    succeeded_at=latest_profile["received_at"],
                    schema_fingerprint=latest_profile["schema_fingerprint"],
                )
            )
        latest_approval = self._fetchone(
            """SELECT approval.approval_id,approval.approved_at,proposal.schema_fingerprint
                 FROM public.source_mapping_approval approval
                 JOIN public.source_mapping_proposal proposal USING (mapping_id)
                WHERE proposal.source_id=%s
                  AND proposal.evidence_scope=%s::public.evidence_scope
                ORDER BY approval.approved_at DESC,approval.approval_id DESC LIMIT 1""",
            (source_id, scope.value),
        )
        if latest_approval:
            durable.append(
                StageSuccess(
                    success_id=f"derived-approval-{latest_approval['approval_id']}",
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.mapping_approval,
                    evidence_ref=latest_approval["approval_id"],
                    succeeded_at=latest_approval["approved_at"],
                    schema_fingerprint=latest_approval["schema_fingerprint"],
                )
            )
        latest_replay = self._fetchone(
            """SELECT replay_id,completed_at,received_count,parsed_count,schema_fingerprint
                 FROM public.source_replay
                WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope
                  AND state='complete'
                ORDER BY completed_at DESC,replay_id DESC LIMIT 1""",
            (source_id, scope.value),
        )
        if latest_replay:
            durable.append(
                StageSuccess(
                    success_id=f"derived-replay-{latest_replay['replay_id']}",
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.replay,
                    evidence_ref=latest_replay["replay_id"],
                    succeeded_at=latest_replay["completed_at"],
                    received_count=latest_replay["received_count"],
                    parsed_count=latest_replay["parsed_count"],
                    schema_fingerprint=latest_replay["schema_fingerprint"],
                )
            )

        latest_by_stage = {
            stage: max(
                (row for row in durable if row.stage is stage),
                key=lambda row: (row.succeeded_at, row.success_id),
                default=None,
            )
            for stage in OperationalStage
        }
        health = store.source_health(source_id, scope)
        backlog = self._fetchone(
            """SELECT count(*)::BIGINT AS total FROM public.captured_artifact artifact
                WHERE artifact.source_id=%s
                  AND artifact.evidence_scope=%s::public.evidence_scope
                  AND NOT EXISTS (
                    SELECT 1 FROM public.source_replay replay
                     WHERE replay.source_id=artifact.source_id
                       AND replay.evidence_scope=artifact.evidence_scope
                       AND replay.artifact_checksum=artifact.artifact_checksum
                       AND replay.state='complete')""",
            (source_id, scope.value),
        )
        completeness_rows = self._fetchall(
            """SELECT completeness FROM public.captured_artifact
                WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope
                ORDER BY received_at DESC,receipt_id DESC LIMIT 2""",
            (source_id, scope.value),
        )
        heartbeat = self._fetchone(
            """SELECT observed_at FROM public.operational_supervision_heartbeat
                WHERE unit='fastlane' AND (source_id IS NULL OR source_id=%s)
                ORDER BY observed_at DESC,event_seq DESC LIMIT 1""",
            (source_id,),
        )
        smtp = self._fetchone(
            """SELECT result.status,result.completed_at,attempt.attempted_at
                 FROM public.smtp_drill_result result
                 JOIN public.smtp_drill_attempt attempt USING (drill_id)
                ORDER BY result.completed_at DESC,result.result_id DESC LIMIT 1"""
        )
        hold_counts = store.identity_link_hold_bucket_counts()
        hold_document = {key.value: value for key, value in hold_counts.items()}
        legacy_holds = len(store.open_identity_holds())
        if legacy_holds:
            hold_document["legacy"] = legacy_holds

        def stage_status(stage: OperationalStage) -> StageStatus:
            row = latest_by_stage[stage]
            return StageStatus(
                stage=stage,
                state="succeeded" if row is not None else "never_succeeded",
                at=row.succeeded_at if row is not None else None,
                reference=row.evidence_ref if row is not None else None,
            )

        return OperationalSourceSnapshot(
            source_id=source_id,
            evidence_scope=scope,
            stages=tuple(stage_status(stage) for stage in OperationalStage),
            checkpoint_ref=health.last_good_checkpoint.replay_id
            if health.last_good_checkpoint
            else None,
            checkpoint_watermark=health.last_good_checkpoint.watermark
            if health.last_good_checkpoint
            else None,
            lag_seconds=health.lag_seconds,
            current_schema_fingerprint=health.schema_fingerprint,
            approved_schema_fingerprint=latest_approval["schema_fingerprint"]
            if latest_approval
            else None,
            received_count=health.received_count,
            parsed_count=health.parsed_count,
            quarantined_count=health.quarantined_count,
            canonicalized_count=health.canonicalized_count,
            unknown_state_count=sum(row.unknown_state_count or 0 for row in durable),
            backlog_count=int(backlog["total"]) if backlog else 0,
            fill_rates=health.fill_rates,
            completeness=health.completeness,
            prior_completeness=completeness_rows[1]["completeness"]
            if len(completeness_rows) > 1
            else None,
            last_smtp_status=smtp["status"] if smtp else None,
            smtp_delay_seconds=(smtp["completed_at"] - smtp["attempted_at"]).total_seconds()
            if smtp
            else None,
            fastlane_heartbeat_at=heartbeat["observed_at"] if heartbeat else None,
            identity_hold_counts=hold_document,
        )


__all__ = ["OperationalRepo"]
