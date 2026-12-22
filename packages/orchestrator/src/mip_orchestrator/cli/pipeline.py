"""CLI pipeline and operator-health commands: run, status, dossier, and digest."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.config import AppConfig
from mip_contracts.enums import DialName, SlotState, StageStatus
from mip_contracts.ids import HouseholdId, Money
from mip_contracts.ingest import DateRange
from mip_contracts.learning import ModelVersionStore
from mip_contracts.research import standing_refresh_window
from mip_contracts.stages import StageConfig, StageContext

from ..bridges import bridge_entrypoint, make_result_sink, render_digest, render_dossier
from ..composition import Composition, build, build_foundation
from ..entrypoints import load_entrypoint
from ..run_state import run_id_for
from .operational import cmd_source_status
from .operator import _print_identity_holds, _print_uncertain_sends

# --------------------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------------------


def cmd_run(args: argparse.Namespace, out: TextIO) -> int:

    composition = build(
        config_path=args.config,
        log=(lambda message: print(f"  · {message}", file=out)) if args.verbose else None,
    )
    _report_unresolvable(composition, out)

    if args.all_queued:
        executions = composition.queued_executions()
        if not executions:
            print("nothing queued", file=out)
            return 0
    elif args.household:
        executions = [(HouseholdId(args.household), None)]
    else:
        print("mip run needs a household id or --all-queued", file=out)
        return 2

    for household, effect_id in executions:
        _run_one(
            composition,
            household,
            out,
            restart=args.restart,
            candidate_effect_id=effect_id,
        )
    return 0


def _run_one(
    composition: Composition,
    household: str,
    out: TextIO,
    *,
    restart: bool,
    candidate_effect_id: str | None = None,
) -> None:
    report = composition.runner.run_record(
        household,
        attempt=1 if restart else 0,
        candidate_effect_id=candidate_effect_id,
    )
    print(f"run {report.run_id}  household {household}", file=out)
    for outcome in report.stages:
        if outcome.skipped:
            print(f"  {outcome.stage:<14} skipped — already complete in run_state", file=out)
            continue
        print(f"  {outcome.stage:<14} {outcome.status.value}{_why(outcome.detail)}", file=out)
    print("", file=out)
    print(report.cost_report(), file=out)


def _why(detail: dict[str, Any]) -> str:
    """The one line of a stage's audit payload the operator most needs.

    Gate rejection reasons print by name, because they are the tuning backlog (F8.6): a
    dossier that deferred without saying which assertion stopped it is a dead end.
    """
    for key in ("reason", "message"):
        value = detail.get(key)
        if value:
            return f" — {value}"
    reasons = detail.get("reasons")
    if reasons:
        return f" — rejected: {', '.join(str(reason) for reason in reasons)}"
    path = detail.get("path")
    return f" — {path}" if path else ""


def _report_unresolvable(composition: Composition, out: TextIO) -> None:
    if not composition.registry.unresolved:
        return
    for stage in composition.ladder:
        if stage.name in composition.registry.unresolved:
            print(
                f"note: stage {stage.name!r} ({stage.stage_fn_entrypoint}) is not loadable "
                "in this build; it will defer rather than claim work",
                file=out,
            )


# --------------------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace, out: TextIO) -> int:
    if args.sources:
        return cmd_source_status(args, out)
    if args.entity_report:
        # The report path starts at Foundation rather than full composition so it cannot
        # construct an R3/model service merely to inspect already-landed route records.
        foundation = build_foundation(config_path=args.config)
        rows = load_entrypoint(foundation.runtime.entity_report)(
            store=foundation.store,
            config=foundation.config,
            vault_reader=foundation.vault().read,
        )
        print("entity resolution report", file=out)
        print(load_entrypoint(foundation.runtime.entity_report_renderer)(rows), file=out)
        return 0
    # The health and folio-status paths deliberately share Foundation: unlike a ladder
    # build, it has no LLM, gate, connector, or transport construction to call by mistake.
    foundation = build_foundation(config_path=args.config)
    if args.watch:
        rows = foundation.store.possible_matches()
        if not rows:
            print("watch operator bucket empty", file=out)
            return 0
        print("watch operator bucket", file=out)
        for row in rows:
            anchors = ",".join(kind.value for kind in row.anchors_hit)
            print(
                f"  {row.match_id}  {row.person_id}  anchors={anchors}  hit={row.hit_id}", file=out
            )
        return 0
    if args.household is None:
        _print_operator_health(foundation, out)
        return 0
    household = HouseholdId(args.household)
    snapshot = foundation.store.snapshot(household)

    print(f"household {household}  {snapshot.label}", file=out)
    if snapshot.entry:
        print(f"surfaced by  {snapshot.entry.surfaced_by}", file=out)
    print(f"people       {len(snapshot.people)}", file=out)
    print(f"facts        {len(snapshot.facts)}", file=out)

    applicable = [slot for slot in snapshot.slots if slot.applicable]
    resolved = [slot for slot in applicable if slot.state is not SlotState.UNKNOWN]
    print("", file=out)
    print(f"slots        {len(resolved)}/{len(applicable)} resolved", file=out)
    for slot in sorted(applicable, key=lambda s: (s.family.value, s.slot_name)):
        by = f" by {slot.resolved_by.value}" if slot.resolved_by else ""
        research = " [research_contributed]" if slot.research_contributed else ""
        print(
            f"  {slot.family.value:<11} {slot.slot_name:<28} {slot.state.value}{by}{research}",
            file=out,
        )

    flags = snapshot.research
    print("", file=out)
    print(
        "research     "
        f"blocked_ambiguous={flags.research_blocked_ambiguous} "
        f"exhausted={flags.research_exhausted} last_run={flags.last_run_id}",
        file=out,
    )

    runs = foundation.run_state().rows(run_id_for(household))
    print("", file=out)
    if runs:
        print("run_state", file=out)
        for row in runs:
            done = row.completed_at.isoformat() if row.completed_at else "-"
            print(f"  {row.stage:<14} {row.status.value:<12} {row.cost:>8}  {done}", file=out)
        total = sum((row.cost for row in runs), Money(0))
        print(f"  {'TOTAL':<14} {'':<12} {total:>8}", file=out)
    else:
        print("run_state    no runs recorded", file=out)

    _print_verdicts(foundation.store, household, out)
    print("", file=out)
    _print_operator_health(foundation, out)
    return 0


def _print_active_model_version(store: Any, out: TextIO) -> None:
    """Which model version production resolves to, and what promoted it.

    Read from the promotion ledger rather than from configuration, because that is where
    the answer actually lives (Phase 8.7 §5).
    """
    if not isinstance(store, ModelVersionStore):
        return
    live = store.active_model_version()
    promoted = live.promoted_by_event_id or "never promoted; the shipped heuristic"
    print("model", file=out)
    print(f"  active version     {live.payload.label}", file=out)
    print(f"  version checksum   {live.version_checksum}", file=out)
    print(f"  promoted by        {promoted}", file=out)


def _print_operator_health(
    foundation: Any,
    out: TextIO,
    *,
    clock=lambda: datetime.now(tz=UTC),
) -> None:
    """Render the additive, no-model operator health surface (Phase 5.4)."""
    now = clock()
    state_rows = foundation.run_state().rows()
    nightly = _latest_cadence_completion(state_rows, "run-nightly-cycle-", "nightly")
    if nightly is None:
        nightly = _latest_cadence_completion(state_rows, "run-nightly-", "ingest")
    weekly = _latest_cadence_completion(state_rows, "run-weekly-", "weekly")
    if weekly is None:
        weekly = _latest_cadence_completion(state_rows, "run-weekly-", None)
    print("cadence", file=out)
    print(f"  last nightly       {_timestamp(nightly)}", file=out)
    print(f"  last weekly        {_timestamp(weekly)}", file=out)
    print(f"  next deed window   {_next_deed_window(state_rows)}", file=out)
    # ADR-0017 asks for the standing re-sweep window to be *observable*, not merely
    # configured: a cadence nobody can read is a cadence nobody can audit.
    refresh_days = foundation.config.research.refresh_days
    print(
        f"  research refresh   {refresh_days}d "
        f"(cache window {standing_refresh_window(refresh_days)})",
        file=out,
    )
    _print_active_model_version(foundation.store, out)

    _print_identity_holds(foundation.store, out)
    _print_uncertain_sends(foundation.store, out)

    dials = foundation.store.list_dials()
    print("dials", file=out)
    if not dials:
        print("  — no dial rows", file=out)
    for dial in dials:
        print(
            f"  {dial.dial}  value={dial.value} floor={_dial_floor(dial.dial, foundation.config)} "
            f"reason={dial.reason}",
            file=out,
        )
    since = now - timedelta(weeks=4)
    rejection_report = load_entrypoint(foundation.runtime.rejection_report)
    rejections = rejection_report(store=foundation.store, since=since)
    print("rejections", file=out)
    if not rejections:
        print("  — none in the last 4 weeks", file=out)
    for group in rejections:
        print(f"  {group.reason}  {group.count}", file=out)

    bucket = foundation.store.operator_bucket()
    seen = [item.seen_at for item in bucket if item.seen_at is not None]
    anchor_reader = load_entrypoint(foundation.runtime.watch_anchor_reader)
    _rows, stamp, stale = anchor_reader(
        store=foundation.store,
        config=foundation.config,
        clock=clock,
    )
    print("watch", file=out)
    print(f"  operator bucket    {len(bucket)}", file=out)
    print(
        f"  oldest item age    {_age(now, min(seen)) if seen else '—'}",
        file=out,
    )
    if stamp is None:
        print("  anchor index       — never built (stale)", file=out)
    else:
        state = "stale" if stale else "fresh"
        print(
            f"  anchor index       {stamp.built_at.isoformat()} ({state}; "
            f"folios={stamp.folio_count}, anchors={stamp.anchor_count})",
            file=out,
        )

    iso = now.isocalendar()
    week_key = f"panel_week:{iso.year}-W{iso.week:02d}"
    panel_row = foundation.store.get(week_key)
    panel_used = int(panel_row.value) if panel_row is not None else 0
    print("panel", file=out)
    print(
        f"  {iso.year}-W{iso.week:02d}  {panel_used}/{foundation.config.panel.max_per_week}",
        file=out,
    )

    healthcheck = load_entrypoint(foundation.runtime.fastlane_healthcheck)
    health = healthcheck(foundation.store, clock=clock)
    health_record = foundation.store.fastlane_health()
    print("fastlane", file=out)
    print(
        f"  health             {'healthy' if health.healthy else 'unhealthy'} — {health.detail}",
        file=out,
    )
    print(f"  last heartbeat     {_timestamp(health.last_poll_at)}", file=out)
    print(
        f"  last push latency  {f'{health_record.last_push_latency_seconds}s' if health_record.last_push_latency_seconds is not None else '—'}",
        file=out,
    )

    reports = sorted(foundation.paths.out_dir.glob("bench-*.md"))
    newest = reports[-1].stem.removeprefix("bench-") if reports else "never run"
    print("bench", file=out)
    print(f"  newest report      {newest}", file=out)


def _latest_cadence_completion(
    rows: Sequence[Any], prefix: str, stage: str | None
) -> datetime | None:
    candidates = [
        row.completed_at
        for row in rows
        if row.status is StageStatus.advanced
        and row.completed_at is not None
        and str(row.run_id).startswith(prefix)
        and (stage is None or row.stage == stage)
    ]
    return max(candidates) if candidates else None


def _next_deed_window(rows: Sequence[Any]) -> str:
    completed = [
        str(row.run_id).removeprefix("run-nightly-")
        for row in rows
        if row.status is StageStatus.advanced
        and row.stage == "ingest"
        and str(row.run_id).startswith("run-nightly-")
        and len(str(row.run_id).removeprefix("run-nightly-")) == 7
    ]
    if not completed:
        return "— no completed deed window recorded"
    latest = max(completed)
    year, month = (int(part) for part in latest.split("-"))
    # ASSUMPTION(Phase 5.4): cadence stores completed monthly windows but no separate
    # schedule table. The month after the latest completed ingest is therefore the next
    # operator-visible deed window; an absent history remains visibly unknown above.
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{next_year:04d}-{next_month:02d}"


def _dial_floor(name: str, config: AppConfig) -> str:
    # ASSUMPTION(Phase 5.4): only surfacing_bar has a policy floor; boolean daemon and
    # CRM dials have False as their safe floor, counters/latency have zero, and unknown
    # future dials must show an honest dash rather than invent a constraint.
    if name == DialName.surfacing_bar.value:
        return str(config.outcomes.surfacing_bar_min)
    if name in {DialName.crm_completeness_established.value, "fastlane:heartbeat"}:
        return "False"
    if name.startswith("panel_week:") or name == "fastlane:last_push_latency_seconds":
        return "0"
    return "—"


def _timestamp(value: datetime | None) -> str:
    return value.isoformat() if value is not None else "—"


def _age(now: datetime, then: datetime) -> str:
    seconds = max(0, int((now - then).total_seconds()))
    days, remainder = divmod(seconds, 86_400)
    hours = remainder // 3_600
    return f"{days}d {hours}h"


# --------------------------------------------------------------------------------------
# watch precision (Phase 5.3)
# --------------------------------------------------------------------------------------


def cmd_watch_precision(args: argparse.Namespace, out: TextIO) -> int:
    """Measure the watch component through its config-named, zero-network seams."""
    foundation = build_foundation(config_path=args.config)
    corpus_path = Path(foundation.config.watch.precision_corpus_path)
    if corpus_path.is_dir():
        corpus_path = corpus_path / "corpus.json"
    corpus = load_entrypoint(foundation.runtime.watch_precision_loader)(corpus_path)
    report = load_entrypoint(foundation.runtime.watch_precision_measure)(corpus)
    rendered = load_entrypoint(foundation.runtime.watch_precision_renderer)(report)
    today = datetime.now(tz=UTC).date()
    foundation.paths.out_dir.mkdir(parents=True, exist_ok=True)
    report_path = foundation.paths.out_dir / f"watch-precision-{today.isoformat()}.md"
    report_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="", file=out)
    print(f"watch precision report  {report_path}", file=out)
    return 0


def cmd_feed_certification_status(args: argparse.Namespace, out: TextIO) -> int:
    """Project persisted Phase 8.8 readiness without probing a feed or SMTP."""
    foundation = build_foundation(config_path=args.config)
    try:
        return _render_feed_certification_status(args, out, foundation)
    finally:
        foundation.store.close()


def _render_feed_certification_status(
    args: argparse.Namespace, out: TextIO, foundation: Any
) -> int:
    projector = bridge_entrypoint(
        "build_feed_certification_status",
        foundation.runtime.stage_settings.get("dossier", {}),
    )
    status = projector(foundation.store, feed_id=args.feed_id, replay_id=args.replay_id)
    print(f"feed certification  {status.feed_id}  {status.disposition}", file=out)
    print(
        f"  certification  scope={status.latest_scope or 'none'} "
        f"revision={status.latest_revision or 'none'}",
        file=out,
    )
    print(f"  last capture   {status.last_recorded_capture_at or 'none'}", file=out)
    print(f"  heartbeat      {status.latest_heartbeat_at or 'none'}", file=out)
    print(f"  outage state   {status.outage_state}", file=out)
    print(
        "  timing counts  "
        + (", ".join(f"{stage}={count}" for stage, count in status.timing_sample_counts) or "none"),
        file=out,
    )
    print(f"  quality        {status.latest_quality_report_id or 'none'}", file=out)
    print("  live poller    NOT AUTHORIZED by certification status", file=out)
    for blocker in status.blockers:
        print(f"  blocker        {blocker}", file=out)
    print(f"  mailbox owner  {status.mailbox_owner}", file=out)
    print(f"  backup         {status.backup_coverage}", file=out)
    print(f"  escalation     {status.rejection_delay_escalation}", file=out)
    print(f"  SLA             {status.contractual_sla}", file=out)
    return 1


def _print_verdicts(store: Any, household: HouseholdId, out: TextIO) -> None:
    """Scores and render verdicts, where the store exposes them.

    Reads are open by design (Architecture E.2) but ``contracts`` froze no read protocol
    for scores or renders, so this is duck-typed and says so. It is the debug view; a
    store that cannot answer simply does not.
    """
    scores = [row for row in getattr(store, "scores", []) if row.household_id == household]
    if scores:
        print("", file=out)
        print("scores", file=out)
        for row in scores:
            print(
                f"  E {row.evidence_strength:<6} C {row.completeness:<6} "
                f"{row.quadrant.value:<18} tier {row.tier.value}  {row.model_version}",
                file=out,
            )

    renders = getattr(store, "renders", None)
    if not isinstance(renders, dict):
        return
    rows = [
        (rid, doc, status)
        for rid, (doc, status) in renders.items()
        if getattr(doc, "household", None) == household
    ]
    if rows:
        print("", file=out)
        print("renders", file=out)
        for rid, doc, status in rows:
            print(f"  {rid:<20} {doc.kind.value:<16} {status.value}", file=out)


# --------------------------------------------------------------------------------------
# dossier — re-render from current slots, without re-researching (MVP §5.2)
# --------------------------------------------------------------------------------------


def cmd_dossier(args: argparse.Namespace, out: TextIO) -> int:
    """Re-render from current slots without re-researching.

    Not a shortcut around the ladder's last rung — *the* last rung, called directly. The
    document is assembled, the render row is opened in ``draft``, walked to
    ``review_pending``, judged by the gate, and only a passed row reaches ``delivered``.
    An operator command that could surface a dossier the gate had not passed would make the
    render state machine advisory, and a state machine you can go around is documentation.
    """
    composition = build(config_path=args.config)
    household = HouseholdId(args.household)
    snapshot = composition.store.snapshot(household)

    if not snapshot.people and not snapshot.slots:
        print(
            f"mip dossier {household}: nothing to render.\n"
            "  no household by that id has been seeded in this store — a dossier is a view "
            "of resolved slots, and there are none\n"
            "  try: mip seed <file>",
            file=out,
        )
        return 2

    if getattr(args, "rescore", False):
        score_fn = load_entrypoint("mip_scoring.stages:score")
        stage_settings = (
            composition.runner.stage_settings.get("score_final")
            or composition.runner.stage_settings.get("score")
            or {}
        )
        ctx = StageContext(
            record=snapshot,
            stage="score_final",
            config=StageConfig(
                name="score_final",
                semantics="route",
                settings=stage_settings,
            ),
        )
        result = score_fn(ctx, config=composition.config)
        sink = make_result_sink(composition.store)
        sink(household, "score_final", result)

    send = getattr(args, "send", False)
    outcome = _render(composition, household, snapshot, send=send)
    print(f"render {outcome.render_id}  household {household}", file=out)
    print(f"  states       {' -> '.join(outcome.states)}", file=out)
    if not outcome.passed:
        if outcome.depth is not None and outcome.depth.value == "held":
            print(f"  review: held — {outcome.held_reason or 'no qualified evidence'}", file=out)
            print("  nothing was written", file=out)
            return 1
        print(
            f"  review       REJECTED — {', '.join(outcome.reasons) or 'no reason given'}",
            file=out,
        )
        print(
            "  nothing was written: the render row is back in draft and the gate's reasons "
            "are the tuning backlog (F8.6)",
            file=out,
        )
        return 1
    if outcome.depth is not None and outcome.depth.value == "factual_fallback":
        print("  review: factual_fallback", file=out)
    else:
        print("  review       passed", file=out)
    path_msg = outcome.path if outcome.path is not None else "delivered via email"
    print(f"  dossier      {path_msg}", file=out)
    return 0


def _render(
    composition: Composition,
    household: HouseholdId,
    snapshot: Any,
    *,
    send: bool = False,
) -> Any:
    return render_dossier(
        household,
        snapshot,
        store=composition.store,
        config=composition.config,
        llm=composition.llm,
        out_dir=composition.paths.out_dir,
        settings=composition.runtime.stage_settings.get("dossier", {}),
        send=send,
    )


def cmd_digest(args: argparse.Namespace, out: TextIO) -> int:
    """Render a weekly intelligence digest across live households (Functional §7).

    Assembles scored record views across all live households, runs through render review,
    and delivers either to a local markdown file or via email.
    """
    composition = build(config_path=args.config)
    today = datetime.now(tz=UTC).date()
    period = DateRange(start=today - timedelta(days=7), end=today)
    send = getattr(args, "send", False)

    outcome = render_digest(
        period,
        store=composition.store,
        config=composition.config,
        llm=composition.llm,
        out_dir=composition.paths.out_dir,
        settings=composition.runtime.stage_settings.get("dossier", {}),
        send=send,
    )
    print(f"render {outcome.render_id}  digest", file=out)
    print(f"  states       {' -> '.join(outcome.states)}", file=out)
    if not outcome.passed:
        if outcome.depth is not None and outcome.depth.value == "held":
            print(f"  review: held — {outcome.held_reason or 'no qualified evidence'}", file=out)
            print("  nothing was written", file=out)
            return 1
        print(
            f"  review       REJECTED — {', '.join(outcome.reasons) or 'no reason given'}",
            file=out,
        )
        print(
            "  nothing was written: the render row is back in draft and the gate's reasons "
            "are the tuning backlog (F8.6)",
            file=out,
        )
        return 1
    print("  review       passed", file=out)
    path_msg = outcome.path if outcome.path is not None else "delivered via email"
    print(f"  digest       {path_msg}", file=out)
    return 0


# --------------------------------------------------------------------------------------
