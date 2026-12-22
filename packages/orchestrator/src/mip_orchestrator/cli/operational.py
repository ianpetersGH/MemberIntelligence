"""Phase 8.9 operational status, heartbeat, alert, corpus, and drill commands."""

from __future__ import annotations

import argparse
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.operational import (
    DrillReceipt,
    OperationalStage,
    StageSuccess,
    SupervisedUnit,
    SupervisionHeartbeat,
    operational_event_id,
)
from mip_contracts.source_chassis import EvidenceScope

from ..activation import inspect_credential_presence
from ..composition import build_foundation, runtime_capability_dependencies
from ..operational import iter_synthetic_volume, source_status_report, stream_jsonl

_SENSITIVE = re.compile(
    r"(?:postgres(?:ql)?://|(?:api[_-]?key|token|password|secret)\s*[=:]|[?&](?:key|token)=)",
    re.IGNORECASE,
)


def _safe(value: object | None) -> str:
    if value is None:
        return "unknown"
    rendered = str(value)
    return "[redacted]" if _SENSITIVE.search(rendered) else rendered


def render_source_status(report: Any, out: TextIO) -> int:
    print(f"source status  generated={report.generated_at.isoformat()}", file=out)
    if not report.sources:
        print("  no checked operational sources", file=out)
        return 0
    for row in report.sources:
        print(
            f"source {row.source_id}  scope={row.evidence_scope.value} "
            f"capability={row.capability.kind.value} ready={'yes' if row.ready else 'no'}",
            file=out,
        )
        print(
            f"  activation     desired={row.activation_desired} applied={row.activation_applied} "
            f"gates={row.gate_summary}",
            file=out,
        )
        for stage in row.stages:
            print(
                f"  {stage.stage.value:<14} {stage.state:<16} "
                f"at={_safe(stage.at.isoformat() if stage.at else None)} "
                f"ref={_safe(stage.reference)}",
                file=out,
            )
        print(
            f"  checkpoint     ref={_safe(row.checkpoint_ref)} "
            f"watermark={_safe(row.checkpoint_watermark)} lag_seconds={_safe(row.lag_seconds)}",
            file=out,
        )
        print(
            f"  schema         current={_safe(row.current_schema_fingerprint)} "
            f"approved={_safe(row.approved_schema_fingerprint)}",
            file=out,
        )
        print(
            f"  counts         received={row.received_count} parsed={row.parsed_count} "
            f"quarantined={row.quarantined_count} canonicalized={row.canonicalized_count}",
            file=out,
        )
        fill_rates = ",".join(f"{_safe(key)}={value:.3f}" for key, value in row.fill_rates.items())
        holds = ",".join(f"{_safe(key)}={value}" for key, value in row.identity_hold_counts.items())
        print(f"  fill rates     {fill_rates or 'unknown'}", file=out)
        print(f"  identity holds {holds or '0'}", file=out)
        print(
            "  affected flows " + ",".join(flow.value for flow in row.affected_flows),
            file=out,
        )
        for alert in row.alerts:
            print(
                f"  alert          {alert.alert_id.value} {alert.severity.value} "
                f"{alert.state.value} runbook=#{alert.runbook_anchor}",
                file=out,
            )
    return 0 if all(row.ready for row in report.sources) else 1


def _runtime_source_status(foundation: Any, *, generated_at: datetime | None = None) -> Any:
    dependencies = {
        source.capability: runtime_capability_dependencies(foundation, source.capability)
        for source in foundation.config.operational.sources
    }
    references = tuple(
        sorted(
            {
                reference
                for dependency in dependencies.values()
                for reference in (dependency.credential_references or ())
            }
        )
    )
    return source_status_report(
        foundation.config,
        foundation.store,
        generated_at=generated_at,
        credentials=inspect_credential_presence(references, os.getenv),
        versions={key: dependency.versions for key, dependency in dependencies.items()},
    )


def cmd_source_status(args: argparse.Namespace, out: TextIO) -> int:
    foundation = build_foundation(config_path=args.config)
    try:
        return render_source_status(_runtime_source_status(foundation), out)
    finally:
        foundation.store.close()


def cmd_operational(args: argparse.Namespace, out: TextIO) -> int:
    if args.operational_action == "corpus":
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        count, checksum = stream_jsonl(
            iter_synthetic_volume(seed=args.seed, rows=args.rows), output
        )
        print(f"synthetic corpus  rows={count} sha256={checksum} path={output}", file=out)
        return 0

    foundation = build_foundation(config_path=args.config)
    try:
        now = datetime.now(tz=UTC)
        if args.operational_action == "heartbeat":
            identity = {
                "unit": args.unit,
                "source_id": args.source,
                "evidence_ref": args.evidence_ref,
                "observed_at": now.isoformat(),
            }
            heartbeat_row = SupervisionHeartbeat(
                heartbeat_id=operational_event_id("heartbeat", identity),
                unit=SupervisedUnit(args.unit),
                source_id=args.source,
                evidence_ref=args.evidence_ref,
                observed_at=now,
            )
            foundation.store.append_supervision_heartbeat(heartbeat_row)
            print(
                f"heartbeat recorded  {heartbeat_row.unit.value} {heartbeat_row.heartbeat_id}",
                file=out,
            )
            return 0
        if args.operational_action == "stage-success":
            identity = {
                "source_id": args.source,
                "scope": args.scope,
                "stage": args.stage,
                "evidence_ref": args.evidence_ref,
                "succeeded_at": now.isoformat(),
            }
            stage_row = StageSuccess(
                success_id=operational_event_id("stage", identity),
                source_id=args.source,
                evidence_scope=EvidenceScope(args.scope),
                stage=OperationalStage(args.stage),
                evidence_ref=args.evidence_ref,
                succeeded_at=now,
                received_count=args.received_count,
                parsed_count=args.parsed_count,
                unknown_state_count=args.unknown_state_count,
                schema_fingerprint=args.schema_fingerprint,
                completeness=args.completeness,
            )
            foundation.store.append_stage_success(stage_row)
            print(
                f"stage success recorded  {stage_row.stage.value} {stage_row.success_id}",
                file=out,
            )
            return 0
        if args.operational_action == "evaluate-alerts":
            report = _runtime_source_status(foundation, generated_at=now)
            alerts = tuple(alert for source in report.sources for alert in source.alerts)
            foundation.store.append_alert_evaluations(alerts)
            firing = sum(row.state.value == "firing" for row in alerts)
            print(f"alert evaluations recorded  total={len(alerts)} firing={firing}", file=out)
            return (
                1
                if any(
                    row.state.value == "firing" and row.severity.value == "blocking"
                    for row in alerts
                )
                else 0
            )
        if args.operational_action == "drill-receipt":
            started = datetime.fromisoformat(args.started_at.replace("Z", "+00:00"))
            completed = datetime.fromisoformat(args.completed_at.replace("Z", "+00:00"))
            identity = {
                "kind": args.kind,
                "scope": args.scope,
                "evidence_ref": args.evidence_ref,
                "operator": args.operator,
                "started_at": started.isoformat(),
                "completed_at": completed.isoformat(),
                "corpus_sha256": args.corpus_sha256,
            }
            drill_row = DrillReceipt(
                receipt_id=operational_event_id("drill", identity),
                drill_kind=args.kind,
                evidence_scope=EvidenceScope(args.scope),
                evidence_ref=args.evidence_ref,
                operator=args.operator,
                started_at=started,
                completed_at=completed,
                duration_seconds=(completed - started).total_seconds(),
                outcome=args.outcome,
                corpus_rows=args.corpus_rows,
                corpus_sha256=args.corpus_sha256,
            )
            foundation.store.append_drill_receipt(drill_row)
            print(
                f"drill receipt recorded  {drill_row.drill_kind} {drill_row.receipt_id}",
                file=out,
            )
            return 0 if drill_row.outcome == "passed" else 1
        raise ValueError(f"unknown operational action {args.operational_action!r}")
    finally:
        foundation.store.close()


def add_operational_parsers(sub: argparse._SubParsersAction[Any]) -> None:
    operational = sub.add_parser("operational", help="Phase 8.9 observations and drills")
    actions = operational.add_subparsers(dest="operational_action", required=True)

    heartbeat = actions.add_parser("heartbeat", help="append a supervised-unit heartbeat")
    heartbeat.add_argument("--unit", required=True, choices=[row.value for row in SupervisedUnit])
    heartbeat.add_argument("--source")
    heartbeat.add_argument("--evidence-ref", required=True)
    heartbeat.set_defaults(func=cmd_operational)

    stage = actions.add_parser("stage-success", help="append a safe source-stage success")
    stage.add_argument("--source", required=True)
    stage.add_argument("--scope", required=True, choices=[row.value for row in EvidenceScope])
    stage.add_argument("--stage", required=True, choices=[row.value for row in OperationalStage])
    stage.add_argument("--evidence-ref", required=True)
    stage.add_argument("--received-count", type=int)
    stage.add_argument("--parsed-count", type=int)
    stage.add_argument("--unknown-state-count", type=int)
    stage.add_argument("--schema-fingerprint")
    stage.add_argument("--completeness", choices=("complete", "partial", "unestablished"))
    stage.set_defaults(func=cmd_operational)

    alerts = actions.add_parser(
        "evaluate-alerts", help="evaluate and append the closed alert catalog"
    )
    alerts.set_defaults(func=cmd_operational)

    corpus = actions.add_parser("corpus", help="stream a deterministic synthetic volume corpus")
    corpus.add_argument("--output", required=True)
    corpus.add_argument("--rows", type=int, default=10_000)
    corpus.add_argument("--seed", type=int, required=True)
    corpus.set_defaults(func=cmd_operational)

    drill = actions.add_parser("drill-receipt", help="append one dated drill outcome")
    drill.add_argument("--kind", required=True)
    drill.add_argument("--scope", required=True, choices=[row.value for row in EvidenceScope])
    drill.add_argument("--evidence-ref", required=True)
    drill.add_argument("--operator", required=True)
    drill.add_argument("--started-at", required=True)
    drill.add_argument("--completed-at", required=True)
    drill.add_argument("--outcome", required=True, choices=("passed", "failed", "indeterminate"))
    drill.add_argument("--corpus-rows", required=True, type=int)
    drill.add_argument("--corpus-sha256", required=True)
    drill.set_defaults(func=cmd_operational)


__all__ = [
    "add_operational_parsers",
    "cmd_operational",
    "cmd_source_status",
    "render_source_status",
]
