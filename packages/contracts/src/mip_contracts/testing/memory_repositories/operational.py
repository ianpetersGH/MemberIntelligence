"""In-memory Phase 8.9 operational ledger and durable-source projection."""

from __future__ import annotations

from threading import RLock
from typing import TYPE_CHECKING

from mip_contracts.operational import (
    AlertEvaluation,
    DrillReceipt,
    OperationalSourceSnapshot,
    OperationalStage,
    StageStatus,
    StageSuccess,
    SupervisedUnit,
    SupervisionHeartbeat,
)
from mip_contracts.source_chassis import EvidenceScope, ReplayState

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


class OperationalRepo(_InMemoryBase):
    def _operational_state(self) -> None:
        if hasattr(self, "_operational_lock"):
            return
        self._operational_lock = RLock()
        self._operational_stage_successes: dict[str, StageSuccess] = {}
        self._operational_heartbeats: dict[str, SupervisionHeartbeat] = {}
        self._operational_alerts: dict[str, AlertEvaluation] = {}
        self._operational_drills: dict[str, DrillReceipt] = {}

    @staticmethod
    def _append_once[T](rows: dict[str, T], key: str, row: T, *, kind: str) -> T:
        existing = rows.get(key)
        if existing is not None and existing != row:
            raise ValueError(f"{kind} identity is immutable")
        rows[key] = row
        return existing or row

    def append_stage_success(self, row: StageSuccess) -> StageSuccess:
        self._operational_state()
        with self._operational_lock:
            return self._append_once(
                self._operational_stage_successes, row.success_id, row, kind="stage success"
            )

    def append_supervision_heartbeat(self, row: SupervisionHeartbeat) -> SupervisionHeartbeat:
        self._operational_state()
        with self._operational_lock:
            return self._append_once(
                self._operational_heartbeats, row.heartbeat_id, row, kind="supervision heartbeat"
            )

    def append_alert_evaluations(
        self, rows: tuple[AlertEvaluation, ...]
    ) -> tuple[AlertEvaluation, ...]:
        self._operational_state()
        with self._operational_lock:
            return tuple(
                self._append_once(
                    self._operational_alerts,
                    row.evaluation_id,
                    row,
                    kind="alert evaluation",
                )
                for row in rows
            )

    def append_drill_receipt(self, row: DrillReceipt) -> DrillReceipt:
        self._operational_state()
        with self._operational_lock:
            return self._append_once(
                self._operational_drills, row.receipt_id, row, kind="drill receipt"
            )

    def drill_receipts(self, *, kind_prefix: str | None = None) -> list[DrillReceipt]:
        """Every recorded drill receipt, oldest first, with no outcome filter (#597 S4)."""
        self._operational_state()
        with self._operational_lock:
            rows = [
                row
                for row in self._operational_drills.values()
                if kind_prefix is None or row.drill_kind.startswith(kind_prefix)
            ]
        return sorted(rows, key=lambda row: (row.started_at, row.receipt_id))

    def latest_alert_evaluations(
        self, source_id: str, scope: EvidenceScope
    ) -> tuple[AlertEvaluation, ...]:
        self._operational_state()
        rows: dict[object, AlertEvaluation] = {}
        for row in sorted(
            self._operational_alerts.values(),
            key=lambda item: (item.evaluated_at, item.evaluation_id),
        ):
            if row.source_id == source_id and row.evidence_scope is scope:
                rows[row.alert_id] = row
        return tuple(rows[key] for key in sorted(rows, key=lambda item: item.value))

    def operational_source_snapshot(
        self, source_id: str, scope: EvidenceScope
    ) -> OperationalSourceSnapshot:
        self._operational_state()
        self._source_state()
        stage_rows = [
            row
            for row in self._operational_stage_successes.values()
            if row.source_id == source_id and row.evidence_scope is scope
        ]

        artifacts = [
            row
            for row in self._captured_artifacts.values()
            if row.source_id == source_id and row.evidence_scope is scope
        ]
        latest_artifact = max(artifacts, key=lambda row: row.received_at, default=None)
        if latest_artifact is not None:
            stage_rows.append(
                StageSuccess(
                    success_id=f"derived-capture-{latest_artifact.receipt_id}",
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.capture,
                    evidence_ref=latest_artifact.receipt_id,
                    succeeded_at=latest_artifact.received_at,
                    completeness=latest_artifact.completeness,
                )
            )

        profiles = [
            (artifact, profile)
            for artifact in artifacts
            for profile in self._source_profiles.values()
            if profile.artifact_checksum == artifact.artifact_checksum
        ]
        latest_profile_pair = max(profiles, key=lambda pair: pair[0].received_at, default=None)
        if latest_profile_pair is not None:
            artifact, profile = latest_profile_pair
            stage_rows.append(
                StageSuccess(
                    success_id=f"derived-profile-{artifact.receipt_id}-{profile.parser_version}",
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.profile,
                    evidence_ref=f"{artifact.receipt_id}:{profile.parser_version}",
                    succeeded_at=artifact.received_at,
                    schema_fingerprint=profile.schema_fingerprint,
                )
            )

        approved = []
        for mapping_id, approval in self._mapping_approvals.items():
            proposal = self._mapping_proposals.get(mapping_id)
            if proposal and proposal.source_id == source_id and proposal.evidence_scope is scope:
                approved.append((approval, proposal))
        latest_approval_pair = max(approved, key=lambda pair: pair[0].approved_at, default=None)
        if latest_approval_pair is not None:
            approval, proposal = latest_approval_pair
            stage_rows.append(
                StageSuccess(
                    success_id=f"derived-approval-{approval.approval_id}",
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.mapping_approval,
                    evidence_ref=approval.approval_id,
                    succeeded_at=approval.approved_at,
                    schema_fingerprint=proposal.schema_fingerprint,
                )
            )

        complete_replays = [
            row
            for row in self._replay_receipts.values()
            if row.source_id == source_id
            and row.key.evidence_scope is scope
            and row.state is ReplayState.complete
            and row.completed_at is not None
        ]
        latest_replay = max(complete_replays, key=lambda row: row.completed_at, default=None)
        if latest_replay is not None:
            assert latest_replay.completed_at is not None
            stage_rows.append(
                StageSuccess(
                    success_id=f"derived-replay-{latest_replay.replay_id}",
                    source_id=source_id,
                    evidence_scope=scope,
                    stage=OperationalStage.replay,
                    evidence_ref=latest_replay.replay_id,
                    succeeded_at=latest_replay.completed_at,
                    received_count=latest_replay.received_count,
                    parsed_count=latest_replay.parsed_count,
                    schema_fingerprint=latest_replay.schema_fingerprint,
                )
            )

        latest_by_stage = {
            stage: max(
                (row for row in stage_rows if row.stage is stage),
                key=lambda row: (row.succeeded_at, row.success_id),
                default=None,
            )
            for stage in OperationalStage
        }
        statuses = tuple(
            StageStatus(
                stage=stage,
                state="succeeded" if latest_by_stage[stage] is not None else "never_succeeded",
                at=latest_by_stage[stage].succeeded_at if latest_by_stage[stage] else None,
                reference=latest_by_stage[stage].evidence_ref if latest_by_stage[stage] else None,
            )
            for stage in OperationalStage
        )
        source_health = self.source_health(source_id, scope)
        checkpoint = source_health.last_good_checkpoint
        completed_artifact_checksums = {row.key.artifact_checksum for row in complete_replays}
        completeness_history = [
            row.completeness
            for row in sorted(artifacts, key=lambda item: item.received_at)
            if row.completeness
        ]
        heartbeat = max(
            (
                row
                for row in self._operational_heartbeats.values()
                if row.unit is SupervisedUnit.fastlane
                and (row.source_id is None or row.source_id == source_id)
            ),
            key=lambda row: row.observed_at,
            default=None,
        )
        unknown = sum(row.unknown_state_count or 0 for row in stage_rows)
        hold_counts = getattr(self, "identity_link_hold_bucket_counts", lambda: {})()
        hold_document = {
            getattr(key, "value", str(key)): value for key, value in hold_counts.items() if value
        }
        legacy_holds = len(getattr(self, "open_identity_holds", lambda: [])())
        if legacy_holds:
            hold_document["legacy"] = legacy_holds
        return OperationalSourceSnapshot(
            source_id=source_id,
            evidence_scope=scope,
            stages=statuses,
            checkpoint_ref=checkpoint.replay_id if checkpoint else None,
            checkpoint_watermark=checkpoint.watermark if checkpoint else None,
            lag_seconds=source_health.lag_seconds,
            current_schema_fingerprint=source_health.schema_fingerprint,
            approved_schema_fingerprint=(
                latest_approval_pair[1].schema_fingerprint if latest_approval_pair else None
            ),
            received_count=source_health.received_count,
            parsed_count=source_health.parsed_count,
            quarantined_count=source_health.quarantined_count,
            canonicalized_count=source_health.canonicalized_count,
            unknown_state_count=unknown,
            backlog_count=sum(
                artifact.artifact_checksum not in completed_artifact_checksums
                for artifact in artifacts
            ),
            fill_rates=source_health.fill_rates,
            completeness=source_health.completeness,
            prior_completeness=(
                completeness_history[-2] if len(completeness_history) > 1 else None
            ),
            fastlane_heartbeat_at=heartbeat.observed_at if heartbeat else None,
            identity_hold_counts=hold_document,
        )


__all__ = ["OperationalRepo"]
