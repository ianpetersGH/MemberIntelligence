"""Standing nightly and weekly batches (Phase 4.7).

This module owns sequence, restart boundaries, and reports only. Every operation owned by
another component is resolved from :class:`RuntimeConfig` by entry-point string; the
orchestrator therefore keeps its one-package dependency rule while composing the system.
"""

from __future__ import annotations

import math
import os
from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from mip_contracts.activation import CapabilityKey
from mip_contracts.domain import CandidateQueueRow
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import CallSite, CapabilityKind, StageStatus
from mip_contracts.feed_parsing import FeedInputError, FeedUnavailable
from mip_contracts.ids import HouseholdId, Money, RunId
from mip_contracts.ingest import DateRange
from mip_contracts.render import RenderPeriod

from .activation import (
    ActivationRefused,
    AuthorizedPoller,
    CapabilityScopedStore,
)
from .assessment_version import (
    ensure_assessment_candidate,
    recompute_assessments_for_active_version,
)
from .composition import Composition, build
from .entrypoints import load_entrypoint
from .retention import run_retention
from .run_state import completion_row

_GLOBAL_RECORD = HouseholdId("cadence-global")


@dataclass(frozen=True)
class PhaseReport:
    name: str
    detail: str
    skipped: bool = False
    failed: bool = False


@dataclass(frozen=True)
class CadenceReport:
    kind: str
    period: DateRange | date
    phases: tuple[PhaseReport, ...]
    completed: bool = True


Reporter = Callable[[PhaseReport], None]


def run_nightly(
    composition: Composition | None = None,
    *,
    dry_run: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    reporter: Reporter | None = None,
) -> CadenceReport:
    """Run the standing data-in phases, including a non-destructive retention report."""
    composition = composition or build()
    now = clock()
    names = (
        "ingest",
        "canonical-sources",
        "detectors",
        "anchors",
        "graph",
        "affiliation",
        "activation",
        "polls",
        "queue",
        "profile-refresh",
        "retention",
    )
    if dry_run:
        planned_phases = tuple(PhaseReport(name, "planned", skipped=True) for name in names)
        for phase in planned_phases:
            _emit(reporter, phase)
        return CadenceReport("nightly", now.date(), planned_phases)

    phases: list[PhaseReport] = []

    window = _previous_month(now.date())
    ingest_run = RunId(f"run-nightly-{window.start:%Y-%m}")
    # ASSUMPTION(Phase 4.7): run_state deliberately has no household FK, so one synthetic
    # global record is the smallest existing durable boundary for a zero-row monthly pull.
    # The marker is written after success: a killed pull retries and source writes dedupe.
    if "ingest" in composition.run_state.completed(ingest_run, _GLOBAL_RECORD):
        _append(phases, reporter, "ingest", f"{window.start:%Y-%m} already pulled", True)
    else:
        report = _run_territorial_ingest(composition, window)
        composition.run_state.record(
            completion_row(
                ingest_run,
                _GLOBAL_RECORD,
                "ingest",
                StageStatus.advanced,
                Money("0"),
                at=now,
            )
        )
        _append(phases, reporter, "ingest", f"{window.start:%Y-%m}: {report.rows} rows")

    canonical_receipts = tuple(
        composition.first_party_sources().apply(request)
        for request in composition.config.first_party.cadence_applies
    )
    _append(
        phases,
        reporter,
        "canonical-sources",
        f"{len(canonical_receipts)} exact applies complete",
        not canonical_receipts,
    )

    since = now - timedelta(days=1)
    events: Any = composition.detect_entries(since)
    before = _queue_rows(composition)
    for event in events:
        composition.store.fire(event)
    after = _queue_rows(composition)
    _append(
        phases, reporter, "detectors", f"{len(events)} events, {len(after) - len(before)} queued"
    )

    rebuild = load_entrypoint(composition.runtime.anchor_rebuild)
    stamp = rebuild(store=composition.store, config=composition.config, clock=clock)
    anchors = getattr(stamp, "anchor_count", 0)
    _append(phases, reporter, "anchors", f"{anchors} anchors indexed")

    # Phase 8.6: the graph rebuilds after anchors, because neighbour proximity reads the
    # index the previous phase just wrote. A rebuild that finds nothing writes an empty
    # edge set and says so — "no ties" is an answer, and the receipt records it.
    rebuild_graph = load_entrypoint(composition.runtime.graph_rebuild)
    receipt = rebuild_graph(store=composition.store, config=composition.config, clock=clock)
    _append(
        phases,
        reporter,
        "graph",
        f"{receipt.edge_count} edges, {receipt.expired_count} expired"
        + ("" if receipt.copresence_gated else ", co-presence active"),
    )

    # Issue #257: temporal paths annotate any coincident shared-employer graph edge, so
    # this rebuild runs after (and never before) the graph set for the same nightly cycle.
    rebuild_affiliations = load_entrypoint(composition.runtime.affiliation_rebuild)
    affiliation_receipt = rebuild_affiliations(
        store=composition.store,
        config=composition.config,
        clock=clock,
    )
    _append(
        phases,
        reporter,
        "affiliation",
        (
            f"{affiliation_receipt.path_count} paths from "
            f"{affiliation_receipt.edge_count} sourced edges"
        ),
    )

    if not os.getenv("MIP_ACTIVATION_PG_DSN", "").strip():
        _append(phases, reporter, "activation", "not configured", True)
    else:
        statuses = tuple(
            composition.capability_context(declaration.capability)._current().status
            for declaration in composition.config.activation.capabilities
        )
        _append(
            phases,
            reporter,
            "activation",
            f"{len(statuses)} capabilities reconciled, "
            f"{sum(status.ready for status in statuses)} active",
        )

    hits, events = _poll_feeds(composition)
    _append(phases, reporter, "polls", f"{hits} hits polled, {events} events routed")

    maintenance = maintain_queue(composition=composition, now=now)
    _append(
        phases,
        reporter,
        "queue",
        f"{maintenance['expired']} cooldowns expired, {maintenance['requeued']} requeued",
    )
    profile_refresh_entrypoint = getattr(composition.runtime, "profile_refresh", None)
    if profile_refresh_entrypoint is None:
        _append(
            phases,
            reporter,
            "profile-refresh",
            "not configured",
            True,
        )
    else:
        profile_refresh = load_entrypoint(profile_refresh_entrypoint)
        profile_report = profile_refresh(
            store=composition.store,
            config=composition.config,
            llm=composition.llm,
            gates=composition.gates,
            budgets=composition.budgets,
            now=now,
        )
        _append(
            phases,
            reporter,
            "profile-refresh",
            (
                f"{profile_report.profile_count} due profiles across "
                f"{profile_report.household_count} households"
                + (f", {profile_report.held_count} held" if profile_report.held_count else "")
            ),
            not profile_report.attempts,
        )
    retention = run_retention(composition, apply=False, clock=clock)
    _append(phases, reporter, "retention", retention.summary())
    if isinstance(composition, Composition):
        adoption_service = composition.adoption_service(clock=clock)
        ensure_assessment_candidate(adoption_service, composition.store, as_of=now)
        adoption = adoption_service.run_cadence(as_of=now)
        recomputed = recompute_assessments_for_active_version(composition)
        if (
            adoption.reevaluations_retried
            or adoption.canaries_assessed
            or adoption.rollbacks
            or adoption.evidence_unavailable
            or recomputed
        ):
            _append(
                phases,
                reporter,
                "adoption",
                f"{adoption.reevaluations_retried} retried, "
                f"{adoption.canaries_assessed} canaries assessed, "
                f"{adoption.rollbacks} rolled back, "
                f"{adoption.evidence_unavailable} awaiting evidence, "
                f"{recomputed} assessments recomputed",
            )
    # ASSUMPTION(Phase 5.4): the Phase-4 ingest marker is monthly, but status must report
    # each successful nightly cycle. A zero-cost terminal run-state row is the existing
    # durable cadence seam and updates idempotently when an operator reruns the same day.
    _mark(composition, RunId(f"run-nightly-cycle-{now:%Y-%m-%d}"), "nightly", now)
    return CadenceReport("nightly", now.date(), tuple(phases))


def run_weekly(
    composition: Composition | None = None,
    *,
    send: bool = False,
    dry_run: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    reporter: Reporter | None = None,
) -> CadenceReport:
    """Run ladder → digest → threshold loop → R4, once per delivered period."""
    composition = composition or build()
    now = clock()
    period = DateRange(start=now.date() - timedelta(days=7), end=now.date())
    names = ("ladder", "digest", "thresholds", "r4")
    if dry_run:
        planned_phases = tuple(PhaseReport(name, "planned", skipped=True) for name in names)
        for phase in planned_phases:
            _emit(reporter, phase)
        return CadenceReport("weekly", period, planned_phases)

    with _first_party_execution_scope(composition):
        return _run_weekly_effects(
            composition,
            period=period,
            now=now,
            send=send,
            clock=clock,
            reporter=reporter,
        )


@contextmanager
def _first_party_execution_scope(composition: Composition) -> Iterator[None]:
    """Claim every production provisional household across aggregate weekly effects."""

    authorizations = composition.store.first_party_execution_authorizations
    claim = composition.store.candidate_execution
    with ExitStack() as stack:
        # Store returns deterministic household order.  Every weekly process therefore
        # takes multi-subject locks identically, while canonical apply takes activation
        # before its sorted subject set.
        for household, effect_id in authorizations():
            stack.enter_context(claim(str(household), effect_id))
        yield


def _run_weekly_effects(
    composition: Composition,
    *,
    period: DateRange,
    now: datetime,
    send: bool,
    clock: Callable[[], datetime],
    reporter: Reporter | None,
) -> CadenceReport:
    """Execute weekly spend/effects while the first-party claim set is held."""

    phases: list[PhaseReport] = []
    # Keyed on the ISO week (the same identity `delivered_digest` uses below), not the
    # calendar day: a run that crashes on Monday and is rerun on Tuesday must resume the
    # same week's progress markers instead of starting the week over (#818).
    weekly_run = RunId(f"run-weekly-{RenderPeriod.from_date(period.end)}")
    completed = composition.run_state.completed(weekly_run, _GLOBAL_RECORD)
    delivered = composition.store.delivered_digest(period)
    ladder_failed = False

    if delivered is not None or "digest" in completed:
        detail = f"period already delivered{f' as {delivered}' if delivered else ''}"
        _append(phases, reporter, "ladder", detail, True)
        _append(phases, reporter, "digest", detail, True)
    else:
        executions = (
            composition.queued_executions()
            if isinstance(composition, Composition)
            else [(household, None) for household in composition.queue_reader()(composition.store)]
        )
        reports = [
            composition.runner.run_record(household, candidate_effect_id=effect_id)
            for household, effect_id in executions
        ]
        outcomes = Counter(report.stages[-1].status for report in reports if report.stages)
        ladder_failed = outcomes[StageStatus.error] > 0
        detail = ", ".join(
            f"{outcomes[status]} {label}"
            for status, label in (
                (StageStatus.advanced, "done"),
                (StageStatus.held_budget, "held"),
                (StageStatus.deferred, "deferred"),
                (StageStatus.cut, "cut"),
                (StageStatus.error, "failed"),
            )
        )
        _append(phases, reporter, "ladder", detail, failed=ladder_failed)

        render = load_entrypoint(composition.runtime.digest_render)
        outcome = render(
            period,
            store=composition.store,
            config=composition.config,
            llm=composition.llm,
            out_dir=composition.paths.out_dir,
            settings=composition.runtime.stage_settings.get("dossier", {}),
            send=send,
        )
        if not outcome.passed:
            _append(phases, reporter, "digest", f"review rejected: {', '.join(outcome.reasons)}")
            return CadenceReport("weekly", period, tuple(phases), completed=False)
        _append(phases, reporter, "digest", f"delivered {outcome.render_id}")
        _mark(composition, weekly_run, "digest", now)

    if "thresholds" in completed:
        _append(phases, reporter, "thresholds", "already complete", True)
    else:
        check = load_entrypoint(composition.runtime.threshold_check)
        threshold = check(store=composition.store, config=composition.config)
        _append(phases, reporter, "thresholds", _count_detail(threshold, "checked"))
        _mark(composition, weekly_run, "thresholds", now)

    if "r4" in completed:
        _append(phases, reporter, "r4", "already complete", True)
    else:
        selected_prefix = "r4:selected:"
        complete_prefix = "r4:complete:"
        rotation = sorted(
            [
                HouseholdId(stage.removeprefix(selected_prefix))
                for stage in completed
                if stage.startswith(selected_prefix)
            ],
            key=str,
        )
        if not rotation:
            rotation = _rotation_slice(composition, now)
            # Persist the slice before its first potentially paid call. If the process is
            # killed mid-slice, the next process targets the same households; R4's own
            # research cache then prevents a repeated provider charge.
            for household in rotation:
                _mark(composition, weekly_run, f"{selected_prefix}{household}", now)
        sweep = load_entrypoint(composition.runtime.watch_sweep)
        swept = 0
        for household in rotation:
            if f"{complete_prefix}{household}" in completed:
                continue
            runs = sweep(
                [household],
                store=composition.store,
                llm=composition.llm,
                gates=composition.gates,
                config=composition.config,
                clock=clock,
            )
            swept += len(runs)
            _mark(composition, weekly_run, f"{complete_prefix}{household}", now)
        _append(phases, reporter, "r4", f"{swept} households swept")
        _mark(composition, weekly_run, "r4", now)
    # ASSUMPTION(Phase 5.4): weekly recency means the full ladder/digest/threshold/R4
    # cycle completed, so its terminal marker is written only after the R4 boundary.
    if not ladder_failed:
        _mark(composition, weekly_run, "weekly", now)
    return CadenceReport("weekly", period, tuple(phases), completed=not ladder_failed)


def maintain_queue(*, composition: Composition, now: datetime) -> dict[str, int]:
    """Report expired cooldowns and re-enter records whose standing score is stale."""
    rows = _queue_rows(composition)
    expired = sum(row.cooldown_until is not None and row.cooldown_until <= now for row in rows)
    latest: dict[HouseholdId, CandidateQueueRow] = {}
    for row in rows:
        if row.status != "queued":
            continue
        prior = latest.get(row.household_id)
        if prior is None or row.fired_at > prior.fired_at:
            latest[row.household_id] = row

    cutoff = now - timedelta(days=composition.config.cadence.resweep_days)
    requeued = 0
    for household, original in latest.items():
        scores = _scores_for(composition.store, household)
        scored_at = max(
            (score.computed_at for score in scores if score.computed_at is not None),
            default=None,
        )
        # ASSUMPTION(Phase 4.7): a never-scored household becomes stale only when its
        # latest entry itself crosses the re-sweep age. This prevents a brand-new queued
        # record from receiving a duplicate standing-cadence entry on its first night.
        activity_at = scored_at or original.fired_at
        if activity_at > cutoff:
            continue
        duration = (
            original.cooldown_until - original.fired_at
            if original.cooldown_until is not None
            else timedelta(days=composition.config.cooldowns.same_entry_days)
        )
        event = CandidateEvent(
            household=household,
            person=original.person_id,
            kind=original.entry,
            strength=original.entry_strength,
            surfaced_by=f"{original.surfaced_by} — standing cadence re-sweep",
            fired_at=now,
            cooldown_until=now + duration,
            # ASSUMPTION(Phase 4.7): a re-sweep has no new source evidence. Reusing the
            # old evidence_ref would make source-id dedupe suppress every future cadence.
            evidence_ref=None,
        )
        before = len(_queue_rows(composition))
        composition.store.fire(event)
        requeued += len(_queue_rows(composition)) > before
    return {"expired": int(expired), "requeued": requeued}


def digest_title(period: DateRange) -> str:
    """The existing assembler's canonical period identity."""
    # ASSUMPTION(Phase 4.7): RenderDoc has no typed period field. Until contracts grows
    # one, the already-frozen assembler title is the persisted period identity.
    return f"Member Intelligence Digest — {period.start.isoformat()} to {period.end.isoformat()}"


def _run_territorial_ingest(composition: Composition, window: DateRange) -> Any:
    vault = composition.vault()
    deed_cls = load_entrypoint(composition.runtime.deed_feed)
    parcel_cls = load_entrypoint(composition.runtime.parcel_feed)
    ingest_cls = load_entrypoint(composition.runtime.territorial_ingest)
    pipeline = ingest_cls(
        deeds=deed_cls(vault=vault, config=composition.config.territorial),
        parcel_factory=lambda refs: parcel_cls(vault=vault, parcel_refs=refs),
        config=composition.config.territorial,
    )
    return pipeline.run(composition.store, window)


def _previous_month(today: date) -> DateRange:
    # ASSUMPTION(Phase 4.7): monthly deeds use the last fully closed calendar month. This
    # avoids treating an early partial month as complete and matches `mip ingest --window`.
    end = today.replace(day=1) - timedelta(days=1)
    return DateRange(
        start=end.replace(day=1), end=end.replace(day=monthrange(end.year, end.month)[1])
    )


def _poll_feeds(composition: Composition, *, now: datetime | None = None) -> tuple[int, int]:
    if not composition.config.watch.feeds:
        return 0, 0
    feeds = tuple(composition.config.watch.feeds)
    settings = composition.runtime.stage_settings.get("cadence", {})
    hits = 0
    events = 0
    observed_at = now or datetime.now(tz=UTC)
    for feed in feeds:
        context = composition.capability_context(
            CapabilityKey(kind=CapabilityKind.watch_feed, instance=feed.feed_id)
        )
        try:
            if urlsplit(feed.url).scheme.casefold() == "monitor":
                # This is a scheduled provider probe, never an RSS request.  The cycle
                # factory itself is entered only beneath this exact instance's activation
                # lock, so a pending/refused instance constructs neither probe nor transport.
                with context.active_operation():
                    run_cycle = load_entrypoint("mip_orchestrator.monitor:run_monitor_cycle")
                    receipt = run_cycle(composition, feed, context, observed_at)
                hits += receipt.raw_hits_new
                events += receipt.events_ordinary + receipt.events_urgent
                continue
            # Each feed gets its own transport and construction guard. A refused sibling
            # therefore cannot cause transport or poller construction for this instance.
            with context.active_operation():
                transport_cls = load_entrypoint(composition.runtime.feed_transport)
                ingest = load_entrypoint(composition.runtime.feed_ingest)
                transport = transport_cls(settings.get("feed_responses", {}))
                poller_cls = load_entrypoint(feed.poller_entrypoint)
                poller = AuthorizedPoller(
                    context,
                    poller_cls(feed_id=feed.feed_id, url=feed.url, transport=transport),
                )
            # The outer operation guard spans poll plus ingestion. Revocation either wins
            # before this block or waits until every effect from this poll has completed.
            with poller.operation():
                for hit in poller.poll():
                    if hit.feed_id != feed.feed_id:
                        raise ValueError(
                            "watch poller returned a hit for a different activation instance"
                        )
                    hits += 1
                    events += len(
                        ingest(hit, store=CapabilityScopedStore(context, composition.store))
                    )
        except (ActivationRefused, FeedInputError) as exc:
            composition.store.record_health_event(
                component="watch",
                event_type=(
                    "activation_refused"
                    if isinstance(exc, (ActivationRefused, FeedUnavailable))
                    else "feed_degraded"
                ),
                source=feed.feed_id,
                error_type=type(exc).__name__,
                at=observed_at,
            )
            continue
    return hits, events


def _queue_rows(composition: Composition) -> list[CandidateQueueRow]:
    reader = load_entrypoint(composition.runtime.queue_rows)
    return list(reader(composition.store, status=None))


def _scores_for(store: Any, household: HouseholdId) -> list[Any]:
    return list(store.scores_for(household))


def _rotation_slice(composition: Composition, now: datetime) -> list[HouseholdId]:
    households = list(composition.store.list_households())
    if not households:
        return []

    def last_r4(household: HouseholdId) -> datetime:
        latest = composition.store.latest_run(household, CallSite.R4)
        return (
            latest.completed_at
            if latest is not None and latest.completed_at is not None
            else datetime.min.replace(tzinfo=UTC)
        )

    ordered = sorted(households, key=lambda household: (last_r4(household), str(household)))
    size = max(1, math.ceil(len(ordered) * composition.config.watch.rotation_fraction))
    del now  # retained in the seam for future season-aware rotation without hidden clocks
    return ordered[:size]


def _mark(composition: Composition, run_id: RunId, phase: str, at: datetime) -> None:
    composition.run_state.record(
        completion_row(
            run_id,
            _GLOBAL_RECORD,
            phase,
            StageStatus.advanced,
            Money("0"),
            at=at,
        )
    )


def _append(
    phases: list[PhaseReport],
    reporter: Reporter | None,
    name: str,
    detail: str,
    skipped: bool = False,
    *,
    failed: bool = False,
) -> None:
    phase = PhaseReport(name, detail, skipped, failed)
    phases.append(phase)
    _emit(reporter, phase)


def _emit(reporter: Reporter | None, phase: PhaseReport) -> None:
    if reporter is not None:
        reporter(phase)


def _count_detail(value: Any, suffix: str) -> str:
    try:
        return f"{len(value)} {suffix}"
    except TypeError:
        return suffix


__all__ = [
    "CadenceReport",
    "PhaseReport",
    "digest_title",
    "maintain_queue",
    "run_nightly",
    "run_weekly",
]
