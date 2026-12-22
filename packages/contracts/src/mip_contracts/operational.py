"""Phase 8.9 operational control-plane contracts.

The control plane is deliberately made from durable observations.  None of the models in
this module contains a connector, credential, network address, or opaque log line: status
and alerts must remain safe to render from an operator shell.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .activation import CapabilityKey
from .enums import CapabilityKind
from .source_chassis import EvidenceScope
from .timeutil import require_aware

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ProductFlow(StrEnum):
    rate = "rate"
    find_detectors = "find_detectors"
    folios = "folios"
    backtest_labels = "backtest_labels"
    graph_inputs = "graph_inputs"


CAPABILITY_PRODUCT_FLOWS: dict[CapabilityKind, tuple[ProductFlow, ...]] = {
    CapabilityKind.patron_crm: (
        ProductFlow.rate,
        ProductFlow.find_detectors,
        ProductFlow.folios,
        ProductFlow.backtest_labels,
        ProductFlow.graph_inputs,
    ),
    CapabilityKind.retail_ticketing: (
        ProductFlow.find_detectors,
        ProductFlow.folios,
        ProductFlow.backtest_labels,
        ProductFlow.graph_inputs,
    ),
    CapabilityKind.pms: (
        ProductFlow.find_detectors,
        ProductFlow.folios,
        ProductFlow.backtest_labels,
        ProductFlow.graph_inputs,
    ),
    CapabilityKind.paid_vendor: (ProductFlow.find_detectors, ProductFlow.folios),
    CapabilityKind.access_rfid: (ProductFlow.find_detectors, ProductFlow.graph_inputs),
    CapabilityKind.watch_feed: (ProductFlow.find_detectors, ProductFlow.folios),
    CapabilityKind.incident_feed: (ProductFlow.folios,),
    CapabilityKind.new_flow_delivery: (ProductFlow.folios,),
}


class OperationalStage(StrEnum):
    capture = "capture"
    profile = "profile"
    mapping_approval = "mapping_approval"
    replay = "replay"
    canonicalize = "canonicalize"
    detect = "detect"


class SupervisedUnit(StrEnum):
    capture = "capture"
    detect = "detect"
    nightly = "nightly"
    weekly = "weekly"
    fastlane = "fastlane"


class AlertId(StrEnum):
    stale_roster = "stale_roster"
    missing_batch = "missing_batch"
    schema_drift = "schema_drift"
    quarantine_spike = "quarantine_spike"
    unknown_state_rate = "unknown_state_rate"
    completeness_regression = "completeness_regression"
    backlog = "backlog"
    smtp_acceptance_failure = "smtp_acceptance_failure"
    silent_fastlane = "silent_fastlane"


class AlertSeverity(StrEnum):
    blocking = "blocking"
    degraded = "degraded"
    info = "info"


class AlertState(StrEnum):
    firing = "firing"
    clear = "clear"
    unconfigured = "unconfigured"


ALERT_SEVERITIES: dict[AlertId, AlertSeverity] = {
    AlertId.stale_roster: AlertSeverity.blocking,
    AlertId.missing_batch: AlertSeverity.blocking,
    AlertId.schema_drift: AlertSeverity.blocking,
    AlertId.quarantine_spike: AlertSeverity.blocking,
    AlertId.unknown_state_rate: AlertSeverity.degraded,
    AlertId.completeness_regression: AlertSeverity.blocking,
    AlertId.backlog: AlertSeverity.degraded,
    AlertId.smtp_acceptance_failure: AlertSeverity.blocking,
    AlertId.silent_fastlane: AlertSeverity.blocking,
}

ALERT_RUNBOOK_ANCHORS: dict[AlertId, str] = {
    alert: f"phase-89-alert-{alert.value.replace('_', '-')}" for alert in AlertId
}


class StageSuccess(BaseModel):
    """One append-only, safe success observation emitted by a supervised operation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    success_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    stage: OperationalStage
    evidence_ref: NonBlank
    succeeded_at: AwareDatetime
    received_count: int | None = Field(default=None, ge=0)
    parsed_count: int | None = Field(default=None, ge=0)
    unknown_state_count: int | None = Field(default=None, ge=0)
    schema_fingerprint: Sha256 | None = None
    completeness: str | None = Field(default=None, pattern=r"^(complete|partial|unestablished)$")

    @field_validator("succeeded_at")
    @classmethod
    def _aware_success(cls, value: datetime) -> datetime:
        return require_aware(value)


class SupervisionHeartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    heartbeat_id: NonBlank
    unit: SupervisedUnit
    source_id: NonBlank | None = None
    evidence_ref: NonBlank
    observed_at: AwareDatetime

    @field_validator("observed_at")
    @classmethod
    def _aware_heartbeat(cls, value: datetime) -> datetime:
        return require_aware(value)


class AlertEvaluation(BaseModel):
    """Auditable result plus the exact safe scalar inputs used by the predicate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evaluation_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    alert_id: AlertId
    severity: AlertSeverity
    state: AlertState
    evaluated_at: AwareDatetime
    predicate_inputs: dict[str, bool | float | int | str | None]
    runbook_anchor: NonBlank

    @field_validator("evaluated_at")
    @classmethod
    def _aware_evaluation(cls, value: datetime) -> datetime:
        return require_aware(value)


class DrillReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: NonBlank
    drill_kind: NonBlank
    evidence_scope: EvidenceScope
    evidence_ref: NonBlank
    operator: NonBlank
    started_at: AwareDatetime
    completed_at: AwareDatetime
    duration_seconds: float = Field(ge=0)
    outcome: str = Field(pattern=r"^(passed|failed|indeterminate)$")
    corpus_rows: int = Field(ge=0)
    corpus_sha256: Sha256

    @field_validator("started_at", "completed_at")
    @classmethod
    def _aware_drill_time(cls, value: datetime) -> datetime:
        return require_aware(value)


class StageStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: OperationalStage
    state: str = Field(pattern=r"^(succeeded|never_succeeded|unknown)$")
    at: AwareDatetime | None = None
    reference: NonBlank | None = None


class OperationalSourceSnapshot(BaseModel):
    """Safe durable facts consumed by the pure Phase 8.9 projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: NonBlank
    evidence_scope: EvidenceScope
    stages: tuple[StageStatus, ...]
    checkpoint_ref: NonBlank | None = None
    checkpoint_watermark: NonBlank | None = None
    lag_seconds: float | None = Field(default=None, ge=0)
    current_schema_fingerprint: Sha256 | None = None
    approved_schema_fingerprint: Sha256 | None = None
    received_count: int = Field(ge=0)
    parsed_count: int = Field(ge=0)
    quarantined_count: int = Field(ge=0)
    canonicalized_count: int = Field(ge=0)
    unknown_state_count: int = Field(ge=0)
    backlog_count: int = Field(ge=0)
    fill_rates: dict[str, float]
    completeness: str = Field(pattern=r"^(complete|partial|unestablished)$")
    prior_completeness: str | None = Field(
        default=None, pattern=r"^(complete|partial|unestablished)$"
    )
    last_smtp_status: str | None = Field(
        default=None, pattern=r"^(accepted|rejected|indeterminate)$"
    )
    smtp_delay_seconds: float | None = Field(default=None, ge=0)
    fastlane_heartbeat_at: AwareDatetime | None = None
    identity_hold_counts: dict[str, int]


class SourceOperationalStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: NonBlank
    capability: CapabilityKey
    evidence_scope: EvidenceScope
    activation_desired: str
    activation_applied: str
    activation_ready: bool
    gate_summary: str
    stages: tuple[StageStatus, ...]
    checkpoint_ref: NonBlank | None = None
    checkpoint_watermark: NonBlank | None = None
    lag_seconds: float | None = None
    current_schema_fingerprint: Sha256 | None = None
    approved_schema_fingerprint: Sha256 | None = None
    received_count: int = 0
    parsed_count: int = 0
    quarantined_count: int = 0
    canonicalized_count: int = 0
    fill_rates: dict[str, float]
    identity_hold_counts: dict[str, int]
    affected_flows: tuple[ProductFlow, ...]
    alerts: tuple[AlertEvaluation, ...]
    ready: bool


class OperationalStatusReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at: AwareDatetime
    sources: tuple[SourceOperationalStatus, ...]


def operational_event_id(prefix: str, payload: BaseModel | dict[str, object]) -> str:
    document = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return f"{prefix}-{hashlib.sha256(encoded).hexdigest()}"


@runtime_checkable
class OperationalStore(Protocol):
    def append_stage_success(self, row: StageSuccess) -> StageSuccess: ...
    def append_supervision_heartbeat(self, row: SupervisionHeartbeat) -> SupervisionHeartbeat: ...
    def append_alert_evaluations(
        self, rows: tuple[AlertEvaluation, ...]
    ) -> tuple[AlertEvaluation, ...]: ...
    def append_drill_receipt(self, row: DrillReceipt) -> DrillReceipt: ...
    def operational_source_snapshot(
        self, source_id: str, scope: EvidenceScope
    ) -> OperationalSourceSnapshot: ...
    def latest_alert_evaluations(
        self, source_id: str, scope: EvidenceScope
    ) -> tuple[AlertEvaluation, ...]: ...


__all__ = [name for name in globals() if not name.startswith("_")]
