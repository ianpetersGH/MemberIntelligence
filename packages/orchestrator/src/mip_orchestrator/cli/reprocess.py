"""CLI wiring for bounded historical evidence recovery."""

from __future__ import annotations

import argparse
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.ids import HouseholdId
from mip_contracts.note_recovery import LegacyNoteRecoveryManifest

from ..bridges import bridge_entrypoint
from ..composition import build_foundation
from ..entrypoints import load_entrypoint
from ..reprocess import (
    HandoffScan,
    HeldEvidenceOwnerUnavailable,
    HeldEvidenceReprocessor,
    ReprocessReport,
    scan_manual_seed_notes,
    scan_retrieval_quarantine,
)


def add_reprocess_parser(sub: argparse._SubParsersAction[Any]) -> None:
    parser = sub.add_parser("reprocess", help="recover retained evidence held by retired rules")
    actions = parser.add_subparsers(dest="reprocess_action", required=True)
    held = actions.add_parser(
        "held-evidence", help="run the bounded #616 held-evidence recovery ($0)"
    )
    held.add_argument("--dry-run", action="store_true", help="compute without any writes")
    held.add_argument("--checkpoint", type=Path, default=None, help="durable resume checkpoint")
    held.add_argument("--household", default=None, help="limit claim recovery to one household")
    held.add_argument("--json", action="store_true", help="emit stable machine-readable JSON")
    held.set_defaults(func=cmd_reprocess_held_evidence)
    notes = actions.add_parser(
        "legacy-notes", help="recover an explicitly inventoried manual-seed note manifest"
    )
    notes.add_argument("--manifest", type=Path, required=True)
    notes.add_argument("--vault-root", type=Path, default=Path("vault"))
    notes.add_argument("--dry-run", action="store_true", help="execute then roll back all writes")
    notes.add_argument("--receipt", type=Path, default=None)
    notes.add_argument("--json", action="store_true", help="emit the sanitized aggregate as JSON")
    notes.set_defaults(func=cmd_reprocess_legacy_notes)
    retention = actions.add_parser(
        "retention-classification",
        help="idempotently classify retained history and record unavailable evidence",
    )
    retention.add_argument(
        "--operation-key",
        default="retention-classification-v1",
        help="stable resume key for this classification rule version",
    )
    retention.add_argument("--json", action="store_true", help="emit stable machine-readable JSON")
    retention.set_defaults(func=cmd_reprocess_retention_classification)


def cmd_reprocess_held_evidence(args: argparse.Namespace, out: TextIO) -> int:
    foundation = build_foundation(config_path=args.config)
    household = HouseholdId(args.household) if args.household else None
    note_scan = _note_scan(foundation, household)
    retrieval_scan = scan_retrieval_quarantine(_retrieval_opener())
    pass_cls = bridge_entrypoint(
        "research_pass", foundation.runtime.stage_settings.get("research_deep", {})
    )

    def research_pass_factory(run: Any) -> Any:
        profile = None
        if run.profile_id is not None:
            if run.person_id is None:
                raise HeldEvidenceOwnerUnavailable(
                    f"run {run.run_id} has incomplete profile ownership"
                )
            profile = foundation.store.profile_for_person(run.household_id, run.person_id)
            if profile is None or profile.profile_id != run.profile_id:
                raise HeldEvidenceOwnerUnavailable(
                    f"run {run.run_id} no longer has its owning profile"
                )
        return pass_cls(
            household=run.household_id,
            store=foundation.store,
            llm=None,
            gates=None,
            config=foundation.config,
            profile=profile,
        )

    runner = HeldEvidenceReprocessor(
        store=foundation.store,
        research_pass_factory=research_pass_factory,
        match_hit=load_entrypoint("mip_watch.service:match_hit"),
        classify_and_route=load_entrypoint("mip_watch.service:classify_and_route"),
        note_scan=note_scan,
        retrieval_scan=retrieval_scan,
    )
    report = runner.run(
        household=household,
        dry_run=args.dry_run,
        checkpoint_path=args.checkpoint,
    )
    _print_report(report, out, as_json=args.json)
    return 0


def cmd_reprocess_legacy_notes(args: argparse.Namespace, out: TextIO) -> int:
    """Run the public manifest against encrypted manual-seed artifacts and the real store."""

    manifest = LegacyNoteRecoveryManifest.model_validate_json(args.manifest.read_text())
    foundation = build_foundation(config_path=args.config)
    vault_cls = load_entrypoint("mip_ingest:Vault")
    reader_cls = load_entrypoint("mip_ingest:ManualSeedLegacyRawNoteReader")
    service_cls = load_entrypoint("mip_ingest:LegacyNoteRecoveryService")
    receipt = service_cls(
        foundation.store,
        reader_cls(vault_cls(args.vault_root)),
    ).recover(manifest, dry_run=args.dry_run)
    encoded = receipt.model_dump_json(indent=2)
    if args.receipt is not None:
        args.receipt.write_text(f"{encoded}\n")
    if args.json:
        print(encoded, file=out)
    else:
        mode = "DRY RUN" if receipt.dry_run else "APPLY"
        print(f"legacy-note recovery  {mode}  manifest={receipt.manifest_ref}", file=out)
        print(
            f"  recovered={receipt.recovered} unchanged={receipt.unchanged} "
            f"unresolvable={receipt.unresolvable} unavailable={receipt.unavailable}",
            file=out,
        )
        print(
            f"  before={receipt.present_before} would_write={receipt.would_write} "
            f"writes={receipt.writes_this_run} "
            f"after={receipt.present_after}",
            file=out,
        )
    return 0


def cmd_reprocess_retention_classification(args: argparse.Namespace, out: TextIO) -> int:
    """Write only conservative classifications; disposal remains a separate attended path."""

    foundation = build_foundation(config_path=args.config)
    report = foundation.store.backfill_retention_classifications(
        operation_key=args.operation_key,
        decided_at=datetime.now(tz=UTC),
        decided_by="mip-reprocess-retention-classification",
    )
    if args.json:
        print(report.model_dump_json(), file=out)
    else:
        print(
            "retention classification receipt  "
            f"operation={report.operation_key} "
            f"completed_at={report.completed_at.isoformat()}",
            file=out,
        )
        print(
            "  recorded_seen="
            f"{report.raw_hits_seen + report.vault_references_seen + report.captured_artifacts_seen} "
            f"recorded_decisions_written={report.decisions_written} "
            f"recorded_already_present={report.decisions_already_present} "
            f"recorded_unavailable_written={report.unavailable_written}",
            file=out,
        )
        print(
            "  use a new --operation-key to classify subjects added after this receipt",
            file=out,
        )
    return 0


def _note_scan(foundation: Any, household: HouseholdId | None) -> HandoffScan:
    try:
        vault = foundation.vault()
    except Exception as exc:  # noqa: BLE001 - truthful coverage belongs in the report
        return HandoffScan(None, False, f"manual-seed inventory unavailable: {type(exc).__name__}")
    return scan_manual_seed_notes(vault=vault, store=foundation.store, household=household)


def _retrieval_opener() -> Any:
    dsn = os.getenv("MIP_RETRIEVAL_PG_DSN")
    if not dsn:
        return None
    open_store = load_entrypoint("mip_store:open_retrieval_store")
    return lambda: open_store(dsn)


def _print_report(report: ReprocessReport, out: TextIO, *, as_json: bool) -> None:
    if as_json:
        print(report.json(), file=out)
        return
    mode = "DRY RUN" if report.dry_run else "APPLY"
    print(f"held-evidence reprocess  {mode}  {report.rule_version}", file=out)
    print(f"  checkpoint    {report.checkpoint_id}", file=out)
    print(
        f"  recovered={report.recovered} unchanged={report.unchanged} "
        f"unsupported={report.unsupported} irrecoverable={report.irrecoverable}",
        file=out,
    )
    for source, counts in report.by_source.items():
        print(
            f"  {source:<22} " + " ".join(f"{name}={counts[name]}" for name in counts),
            file=out,
        )
    for issue in ("#598", "#617"):
        coverage = report.handoff_coverage[issue]
        count = report.handed_to[issue]
        shown = str(count) if coverage["available"] else "unavailable"
        print(f"  handed to {issue:<5} {shown}  {coverage['detail']}", file=out)
    history = report.population_coverage["raw_hit_history"]
    print(
        "  raw history   "
        + (str(history["count"]) if history["available"] else "unavailable")
        + f"  {history['detail']}",
        file=out,
    )


__all__ = [
    "add_reprocess_parser",
    "cmd_reprocess_held_evidence",
    "cmd_reprocess_legacy_notes",
    "cmd_reprocess_retention_classification",
]
