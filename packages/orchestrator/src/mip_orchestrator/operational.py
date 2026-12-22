"""Pure Phase 8.9 source status, alert predicates, and streaming drill corpus."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mip_contracts.activation import CapabilityKey
from mip_contracts.config import AppConfig, OperationalSourceConfig
from mip_contracts.operational import (
    ALERT_RUNBOOK_ANCHORS,
    ALERT_SEVERITIES,
    CAPABILITY_PRODUCT_FLOWS,
    AlertEvaluation,
    AlertId,
    AlertSeverity,
    AlertState,
    OperationalSourceSnapshot,
    OperationalStage,
    OperationalStatusReport,
    SourceOperationalStatus,
    operational_event_id,
)

from .activation import CapabilityFingerprintVersions, readiness_report


def _stage_at(snapshot: OperationalSourceSnapshot, stage: OperationalStage) -> datetime | None:
    return next((row.at for row in snapshot.stages if row.stage is stage), None)


def _age(now: datetime, at: datetime | None) -> float | None:
    return max(0.0, (now - at).total_seconds()) if at is not None else None


def evaluate_alerts(
    policy: OperationalSourceConfig,
    snapshot: OperationalSourceSnapshot,
    *,
    evaluated_at: datetime,
) -> tuple[AlertEvaluation, ...]:
    """Evaluate the closed catalog. Missing checked thresholds are visible degradation."""

    capture_age = _age(evaluated_at, _stage_at(snapshot, OperationalStage.capture))
    roster_age = _age(evaluated_at, _stage_at(snapshot, OperationalStage.canonicalize))
    heartbeat_age = _age(evaluated_at, snapshot.fastlane_heartbeat_at)
    quarantine_rate = (
        snapshot.quarantined_count / snapshot.parsed_count if snapshot.parsed_count else 0.0
    )
    unknown_rate = (
        snapshot.unknown_state_count / snapshot.parsed_count if snapshot.parsed_count else 0.0
    )
    facts: dict[AlertId, tuple[bool, dict[str, bool | float | int | str | None]]] = {
        AlertId.stale_roster: (
            roster_age is None
            or roster_age > policy.thresholds.get(AlertId.stale_roster, float("inf")),
            {"age_seconds": roster_age, "threshold": policy.thresholds.get(AlertId.stale_roster)},
        ),
        AlertId.missing_batch: (
            capture_age is None
            or capture_age > policy.thresholds.get(AlertId.missing_batch, float("inf")),
            {"age_seconds": capture_age, "threshold": policy.thresholds.get(AlertId.missing_batch)},
        ),
        AlertId.schema_drift: (
            snapshot.current_schema_fingerprint is not None
            and snapshot.approved_schema_fingerprint is not None
            and snapshot.current_schema_fingerprint != snapshot.approved_schema_fingerprint,
            {
                "current": snapshot.current_schema_fingerprint,
                "approved": snapshot.approved_schema_fingerprint,
            },
        ),
        AlertId.quarantine_spike: (
            quarantine_rate > policy.thresholds.get(AlertId.quarantine_spike, float("inf")),
            {
                "rate": quarantine_rate,
                "threshold": policy.thresholds.get(AlertId.quarantine_spike),
                "parsed": snapshot.parsed_count,
                "quarantined": snapshot.quarantined_count,
            },
        ),
        AlertId.unknown_state_rate: (
            unknown_rate > policy.thresholds.get(AlertId.unknown_state_rate, float("inf")),
            {
                "rate": unknown_rate,
                "threshold": policy.thresholds.get(AlertId.unknown_state_rate),
                "parsed": snapshot.parsed_count,
                "unknown": snapshot.unknown_state_count,
            },
        ),
        AlertId.completeness_regression: (
            snapshot.prior_completeness == "complete" and snapshot.completeness != "complete",
            {"prior": snapshot.prior_completeness, "current": snapshot.completeness},
        ),
        AlertId.backlog: (
            snapshot.backlog_count > policy.thresholds.get(AlertId.backlog, float("inf")),
            {"count": snapshot.backlog_count, "threshold": policy.thresholds.get(AlertId.backlog)},
        ),
        AlertId.smtp_acceptance_failure: (
            snapshot.last_smtp_status in {"rejected", "indeterminate"}
            or (
                snapshot.smtp_delay_seconds is not None
                and snapshot.smtp_delay_seconds
                > policy.thresholds.get(AlertId.smtp_acceptance_failure, float("inf"))
            ),
            {
                "status": snapshot.last_smtp_status,
                "delay_seconds": snapshot.smtp_delay_seconds,
                "threshold": policy.thresholds.get(AlertId.smtp_acceptance_failure),
            },
        ),
        AlertId.silent_fastlane: (
            heartbeat_age is None
            or heartbeat_age > policy.thresholds.get(AlertId.silent_fastlane, float("inf")),
            {
                "age_seconds": heartbeat_age,
                "threshold": policy.thresholds.get(AlertId.silent_fastlane),
            },
        ),
    }
    rows: list[AlertEvaluation] = []
    for alert in AlertId:
        fired, inputs = facts[alert]
        configured = alert in policy.thresholds
        state = (
            AlertState.unconfigured
            if not configured
            else AlertState.firing
            if fired
            else AlertState.clear
        )
        severity = (
            AlertSeverity.degraded if state is AlertState.unconfigured else ALERT_SEVERITIES[alert]
        )
        identity: dict[str, object] = {
            "source_id": snapshot.source_id,
            "scope": snapshot.evidence_scope.value,
            "alert": alert.value,
            "state": state.value,
            "evaluated_at": evaluated_at.isoformat(),
            "inputs": inputs,
        }
        rows.append(
            AlertEvaluation(
                evaluation_id=operational_event_id("alert", identity),
                source_id=snapshot.source_id,
                evidence_scope=snapshot.evidence_scope,
                alert_id=alert,
                severity=severity,
                state=state,
                evaluated_at=evaluated_at,
                predicate_inputs=inputs,
                runbook_anchor=ALERT_RUNBOOK_ANCHORS[alert],
            )
        )
    return tuple(rows)


def source_status_report(
    config: AppConfig,
    store: Any,
    *,
    generated_at: datetime | None = None,
    credentials: Mapping[str, bool] | None = None,
    versions: Mapping[CapabilityKey, CapabilityFingerprintVersions] | None = None,
) -> OperationalStatusReport:
    """Join checked registrations to durable state without resolving any collaborator."""

    now = generated_at or datetime.now(tz=UTC)
    activation = {
        row.capability: row
        for row in readiness_report(
            config, store, generated_at=now, credentials=credentials, versions=versions
        ).capabilities
    }
    statuses: list[SourceOperationalStatus] = []
    for source in sorted(
        config.operational.sources,
        key=lambda row: (row.source_id, row.evidence_scope.value),
    ):
        snapshot = store.operational_source_snapshot(source.source_id, source.evidence_scope)
        alerts = evaluate_alerts(source, snapshot, evaluated_at=now)
        active = activation[source.capability]
        blocking = tuple(
            row.alert_id
            for row in alerts
            if row.state is AlertState.firing and row.severity is AlertSeverity.blocking
        )
        statuses.append(
            SourceOperationalStatus(
                source_id=source.source_id,
                capability=source.capability,
                evidence_scope=source.evidence_scope,
                activation_desired=active.desired_state.value,
                activation_applied=(
                    active.applied_state.value if active.applied_state else "unknown"
                ),
                activation_ready=active.ready,
                gate_summary=(
                    "satisfied"
                    if not active.missing_gates
                    else "missing:" + ",".join(gate.value for gate in active.missing_gates)
                ),
                stages=snapshot.stages,
                checkpoint_ref=snapshot.checkpoint_ref,
                checkpoint_watermark=snapshot.checkpoint_watermark,
                lag_seconds=snapshot.lag_seconds,
                current_schema_fingerprint=snapshot.current_schema_fingerprint,
                approved_schema_fingerprint=snapshot.approved_schema_fingerprint,
                received_count=snapshot.received_count,
                parsed_count=snapshot.parsed_count,
                quarantined_count=snapshot.quarantined_count,
                canonicalized_count=snapshot.canonicalized_count,
                fill_rates=snapshot.fill_rates,
                identity_hold_counts=snapshot.identity_hold_counts,
                affected_flows=CAPABILITY_PRODUCT_FLOWS[source.capability.kind],
                alerts=alerts,
                ready=active.ready and not blocking,
            )
        )
    return OperationalStatusReport(generated_at=now, sources=tuple(statuses))


def iter_synthetic_volume(*, seed: int, rows: int) -> Iterator[dict[str, object]]:
    """Yield a deterministic CRM/POS/PMS corpus one row at a time (bounded memory)."""

    randomizer = random.Random(seed)
    shapes = ("crm", "pos", "pms")
    for ordinal in range(rows):
        shape = shapes[ordinal % len(shapes)]
        subject = randomizer.randrange(max(1, rows // 5))
        base: dict[str, object] = {
            "source_record_id": f"{shape}-{ordinal:08d}",
            "subject_key": f"subject-{subject:08d}",
            "observed_at": f"2026-08-{1 + ordinal % 8:02d}T{ordinal % 24:02d}:00:00Z",
            "synthetic": True,
            "shape": shape,
        }
        if shape == "crm":
            base.update(pipeline_state=("new", "tour", "won", "unknown")[ordinal % 4])
        elif shape == "pos":
            base.update(
                amount_cents=1000 + randomizer.randrange(200_000),
                product_code=f"P{ordinal % 41:03d}",
            )
        else:
            base.update(arrival=f"2026-09-{1 + ordinal % 28:02d}", nights=1 + ordinal % 7)
        yield base


def stream_jsonl(rows: Iterable[dict[str, object]], output: Path) -> tuple[int, str]:
    """Write JSONL incrementally and return exact row count and SHA-256."""

    digest = hashlib.sha256()
    count = 0
    with output.open("wb") as handle:
        for row in rows:
            encoded = json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            handle.write(encoded)
            digest.update(encoded)
            count += 1
    return count, digest.hexdigest()


__all__ = [
    "evaluate_alerts",
    "iter_synthetic_volume",
    "source_status_report",
    "stream_jsonl",
]
