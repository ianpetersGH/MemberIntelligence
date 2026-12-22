"""Deterministic, read-only reports for completed retrieval batches.

This module deliberately accepts a narrow reader protocol.  It does not import a
provider, retrieval service, or writer, and never opens a transaction for writing.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Mapping, Protocol

from mip_contracts.ids import RetrievalBatchId, RetrievalCallId
from mip_contracts.retrieval import RetrievalCallStatus


class ReplayReportReader(Protocol):
    def batch(self, batch_id: RetrievalBatchId) -> Any | None: ...
    def batch_calls(self, batch_id: RetrievalBatchId) -> tuple[Any, ...]: ...
    def call_result(self, call_id: RetrievalCallId) -> Any | None: ...
    def call_events(self, call_id: RetrievalCallId) -> tuple[Any, ...]: ...


@dataclass(frozen=True)
class ReplayReport:
    batch_id: str
    calls: dict[str, int]
    recovered: dict[str, int]
    cost: dict[str, str | None]
    irrecoverable: tuple[dict[str, str], ...]
    standard_version: str
    policy_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _event_outcome(call: Any, reader: ReplayReportReader) -> str | None:
    for event in reversed(tuple(reader.call_events(RetrievalCallId(str(call.call_id))))):
        outcome = getattr(event, "outcome", None)
        if outcome is not None:
            return getattr(outcome, "value", str(outcome))
    return None


def _reason(call: Any, result: Any | None, reader: ReplayReportReader) -> str:
    """Classify a missing/failed profile without treating it as zero evidence."""
    if result is None:
        return "no_final_capture"
    outcome = _event_outcome(call, reader)
    if outcome == "refused":
        return "protocol_invalid"
    if not getattr(result, "admitted_artifacts", ()):
        audits = getattr(reader, "admission_audit_records", None)
        if callable(audits) and tuple(audits(RetrievalCallId(str(call.call_id)))):
            return "admission_rejected"
        return "protocol_invalid"
    return "protocol_invalid"


def build_replay_report(
    reader: ReplayReportReader,
    batch_id: str,
    *,
    promotion_report: Mapping[str, Any] | None = None,
) -> ReplayReport:
    """Build the PII-free replay projection for one sealed retrieval batch.

    ``promotion_report`` is optional so this remains usable against an isolated
    retrieval database.  When supplied, its already-recorded counts are copied,
    never recomputed by reaching into the primary store.
    """
    batch = reader.batch(RetrievalBatchId(batch_id))
    if batch is None:
        raise ValueError("retrieval replay batch is unknown")
    calls = tuple(reader.batch_calls(RetrievalBatchId(batch_id)))
    if len(calls) != int(batch.total_calls):
        raise ValueError("retrieval batch call count does not match its sealed ledger")
    counts = {"completed": 0, "failed": 0, "outcome_unknown": 0, "never_dispatched": 0}
    gaps: list[dict[str, str]] = []
    recovered = {"facts": 0, "identities": 0, "anchors": 0, "evidence_records": 0}
    for call in sorted(
        calls, key=lambda row: (str(row.subject_ref), int(row.repeat_ordinal), str(row.call_id))
    ):
        status = getattr(call.status, "value", str(call.status))
        if status == RetrievalCallStatus.completed.value:
            counts["completed"] += 1
        elif status == RetrievalCallStatus.failed.value:
            counts["failed"] += 1
            result = reader.call_result(RetrievalCallId(str(call.call_id)))
            gaps.append(
                {"profile_id": str(call.subject_ref), "reason": _reason(call, result, reader)}
            )
        elif status in {
            RetrievalCallStatus.outcome_unknown.value,
            RetrievalCallStatus.reconciled.value,
        }:
            counts["outcome_unknown"] += 1
            gaps.append({"profile_id": str(call.subject_ref), "reason": "no_final_capture"})
        else:
            counts["never_dispatched"] += 1
            gaps.append({"profile_id": str(call.subject_ref), "reason": "no_final_capture"})
    if promotion_report:
        recovered["anchors"] = sum(
            int(v) for v in promotion_report.get("anchors_by_class", {}).values()
        )
        recovered["evidence_records"] = int(promotion_report.get("evidence_records", 0))
        dispositions = promotion_report.get("dispositions", {})
        recovered["identities"] = sum(
            int(v)
            for key, v in dispositions.items()
            if key in {"anchored", "independently_confirmed", "already_confirmed"}
        )
        recovered["facts"] = int(
            promotion_report.get("facts", promotion_report.get("accepted_facts", 0))
        )
    return ReplayReport(
        batch_id=str(batch.batch_id),
        calls=counts,
        recovered=recovered,
        cost={
            "computed": str(batch.computed_cost),
            "provider_reported": str(batch.provider_reported_cost)
            if batch.provider_reported_cost is not None
            else None,
        },
        irrecoverable=tuple(gaps),
        standard_version=str(getattr(batch, "standard_version", batch.schema_version)),
        policy_id=(str(batch.policy_id) if getattr(batch, "policy_id", None) is not None else None),
    )


__all__ = ["ReplayReport", "ReplayReportReader", "build_replay_report"]
