"""CLI standing cadence commands: nightly, weekly, fastlane, worker, and retention."""

from __future__ import annotations

import argparse
import os
import signal
import socket
import threading
from pathlib import Path
from typing import Any, TextIO

from ..cadence import PhaseReport, run_nightly, run_weekly
from ..composition import build, build_foundation, build_from_evaluation_snapshot
from ..entrypoints import load_entrypoint
from ..evaluation import EvaluationWorker
from ..modes import ProductionEvaluationModeExecutor
from ..retention import preview_retention

# standing cadence
# --------------------------------------------------------------------------------------


def _cadence_printer(out: TextIO):
    def report(phase: PhaseReport) -> None:
        state = "failed" if phase.failed else "skipped" if phase.skipped else "complete"
        print(f"  {phase.name:<12} {state} — {phase.detail}", file=out, flush=True)

    return report


def cmd_nightly(args: argparse.Namespace, out: TextIO) -> int:
    composition = build(config_path=args.config)
    print("nightly", file=out, flush=True)
    run_nightly(
        composition,
        dry_run=args.dry_run,
        reporter=_cadence_printer(out),
    )
    return 0


def cmd_retention(args: argparse.Namespace, out: TextIO) -> int:
    """Print current classifications and measured storage boundaries without writing."""

    foundation = build_foundation(config_path=args.config)
    preview = preview_retention(foundation)
    print(f"retention  {preview.summary()}", file=out)
    for artifact_class in preview.retained_by_class:
        current_bytes = (
            str(preview.current_bytes_by_class[artifact_class])
            if preview.current_bytes_by_class is not None
            else "unavailable"
        )
        print(
            f"  class={artifact_class.value} retained={preview.retained_by_class[artifact_class]} "
            f"current_bytes={current_bytes}",
            file=out,
        )
    for decision in preview.decisions:
        key = f"{decision.subject_kind}:{decision.subject_id}"
        current_references = preview.current_live_reference_counts.get(
            key, decision.live_reference_count
        )
        if decision.disposal_reason is not None and current_references:
            print(
                f"  protected subject={key} class={decision.artifact_class.value} "
                f"current_live_references={current_references}",
                file=out,
            )
        elif key in preview.ineligible_disposal_reasons:
            print(
                f"  retained subject={key} class={decision.artifact_class.value} "
                "current_eligibility=unsupported "
                f"detail={preview.ineligible_disposal_reasons[key]}",
                file=out,
            )
        elif decision.disposal_reason is not None:
            basis = decision.disposal_basis_ref or decision.source_requirement_ref
            print(
                f"  disposal_eligible subject={key} class={decision.artifact_class.value} "
                f"reason={decision.disposal_reason.value} basis={basis}",
                file=out,
            )
    for key in preview.unclassified_subjects:
        current_references = preview.current_live_reference_counts.get(key, 0)
        print(
            f"  retained subject={key} class=useful_history classification=unrecorded-default "
            f"current_live_references={current_references}",
            file=out,
        )
    measured_scope_bytes = (
        preview.captured_source_bytes + preview.canonical_relation_bytes
        if preview.captured_source_bytes is not None
        and preview.canonical_relation_bytes is not None
        else None
    )
    print(
        "  measured_storage "
        f"captured_source_bytes={preview.captured_source_bytes if preview.captured_source_bytes is not None else 'unavailable'} "
        f"canonical_relation_bytes={preview.canonical_relation_bytes if preview.canonical_relation_bytes is not None else 'unavailable'} "
        f"unallocated_relation_bytes={preview.unallocated_relation_bytes if preview.unallocated_relation_bytes is not None else 'unavailable'} "
        f"measured_scope_bytes={measured_scope_bytes if measured_scope_bytes is not None else 'unavailable'}",
        file=out,
    )
    print(f"  storage_basis={preview.storage_measurement_detail}", file=out)
    for unavailable in preview.unavailable:
        subject = unavailable.subject_id or "aggregate-only"
        reference = unavailable.tombstone_ref or unavailable.removal_run_ref or "none"
        print(
            f"  unavailable subject={unavailable.subject_kind}:{subject} "
            f"reason={unavailable.reason.value} count={unavailable.unavailable_count} "
            f"reference={reference}",
            file=out,
        )
    return 0


def cmd_weekly(args: argparse.Namespace, out: TextIO) -> int:
    composition = build(config_path=args.config)
    print("weekly", file=out, flush=True)
    report = run_weekly(
        composition,
        send=args.send,
        dry_run=args.dry_run,
        reporter=_cadence_printer(out),
    )
    return 0 if report.completed else 1


# --------------------------------------------------------------------------------------
# fastlane
# --------------------------------------------------------------------------------------


def cmd_fastlane(args: argparse.Namespace, out: TextIO) -> int:
    """Run the priority Member Follower Signal rail without constructing a model service."""
    foundation = build_foundation(config_path=args.config)
    service = foundation.fastlane()
    try:
        if args.loop:
            service.run_loop()
            return 0
        report = service.run_once()
        print(
            "fastlane "
            f"polled={report.polled} new={report.new_raw_hits} possible={report.possible_matches} "
            f"pushed={report.pushed} skipped={report.skipped_duplicates} "
            f"health={'healthy' if report.health.healthy else 'degraded'}",
            file=out,
        )
        return 0
    finally:
        close_service = getattr(service, "close", None)
        if callable(close_service):
            close_service()
        foundation.store.close()


# --------------------------------------------------------------------------------------
# evaluation worker — durable execution is a separate process from HTTP submission
# --------------------------------------------------------------------------------------


def cmd_evaluation_worker(args: argparse.Namespace, out: TextIO) -> int:
    config_path = args.config or "config.yaml"
    foundation = build_foundation(
        config_path=config_path,
        # Store/runtime discovery is explicit and must not consult a conflicting process
        # profile. Each job's actual profile is hydrated from its immutable snapshot.
        llm_cost_profile="low",
    )
    if type(foundation.store).__name__ == "InMemoryStore":
        raise RuntimeError("evaluation worker requires Postgres; configure MIP_PG_DSN")
    materializer_cls = load_entrypoint("mip_ingest:EvaluationSeedMaterializer")
    open_store = load_entrypoint("mip_store:open_store")

    def workbench_artifact_root(composition: Any) -> Path:
        """Keep worker output inside the same configured root the UI is allowed to serve."""
        return Path(composition.config.workbench.artifact_root).expanduser()

    def runner_factory(snapshot: Any, call_context: Any, cancellation_check: Any) -> Any:
        composition = build_from_evaluation_snapshot(
            snapshot,
            store=foundation.store,
            call_context=call_context,
            cancellation_check=cancellation_check,
        )
        artifact_root = workbench_artifact_root(composition)
        for settings in composition.runner.stage_settings.values():
            settings["out_dir"] = artifact_root
        return composition.runner

    def mode_executor_factory(snapshot: Any, call_context: Any, cancellation_check: Any) -> Any:
        composition = build_from_evaluation_snapshot(
            snapshot,
            store=foundation.store,
            call_context=call_context,
            cancellation_check=cancellation_check,
        )
        reuser_cls = load_entrypoint("mip_research:EvaluationResearchReuser")
        scoring_engine = load_entrypoint("mip_scoring:ScoringEngine")
        return ProductionEvaluationModeExecutor(
            store=foundation.store,
            config=composition.config,
            llm=composition.llm,
            out_dir=workbench_artifact_root(composition),
            research_reuser=reuser_cls(foundation.store),
            scoring_engine_factory=scoring_engine,
        )

    worker_id = args.worker_id or f"{socket.gethostname()}:{os.getpid()}"
    worker = EvaluationWorker(
        store=foundation.store,
        materializer=materializer_cls(store=foundation.store),
        runner_factory=runner_factory,
        mode_executor_factory=mode_executor_factory,
        worker_id=worker_id,
        lease_seconds=foundation.config.workbench.lease_seconds,
        heartbeat_seconds=foundation.config.workbench.heartbeat_seconds,
        heartbeat_store_factory=lambda: open_store(migrate=False, actor="orchestrator"),
    )
    if args.once:
        run_id = worker.run_once()
        print(f"evaluation worker {worker_id}: {run_id or 'no queued job'}", file=out)
        return 0

    stop = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    previous = {
        signum: signal.signal(signum, request_stop) for signum in (signal.SIGINT, signal.SIGTERM)
    }
    print(f"evaluation worker {worker_id}: polling", file=out, flush=True)
    try:
        while not stop.is_set():
            run_id = worker.run_once()
            if run_id is not None:
                print(f"evaluation worker completed boundary for {run_id}", file=out, flush=True)
                continue
            stop.wait(args.poll_seconds)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return 0


# --------------------------------------------------------------------------------------
# watch precision (Phase 5.3)
# --------------------------------------------------------------------------------------
