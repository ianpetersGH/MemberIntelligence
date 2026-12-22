"""Read-only status and bounded rehearsal commands for the current-provider monitor."""

from __future__ import annotations

import argparse
import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO

from mip_contracts.activation import CapabilityKey
from mip_contracts.domain import Person
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    CapabilityKind,
    IdentityStatus,
    MonitorRoute,
    PersonKind,
    RenderKind,
    RunOutcome,
)
from mip_contracts.ids import HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.ingest import DateRange
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import MonitorProbeResult

from ..activation import CapabilityContext, inspect_credential_presence
from ..bridges import render_digest
from ..composition import build, build_foundation, runtime_capability_dependencies
from ..entrypoints import load_entrypoint
from ..monitor import eligible_subjects, run_monitor_cycle

_FEED_ID = "current-provider-monitor"
_REHEARSAL_CLOCK = datetime(2026, 8, 1, 12, tzinfo=UTC)


def _runtime_now() -> datetime:
    """Return the execution clock for a live rehearsal.

    Recorded fixtures deliberately retain ``_REHEARSAL_CLOCK`` so their committed receipt is
    reproducible.  A live rehearsal instead has to use the time it is actually run: activation,
    cadence, receipt naming, and any digest period all depend on it.
    """

    return datetime.now(tz=UTC)


def add_monitor_parser(sub: argparse._SubParsersAction[Any]) -> None:
    parser = sub.add_parser("monitor", help="inspect or rehearse the current-provider monitor")
    actions = parser.add_subparsers(dest="monitor_action", required=True)
    status = actions.add_parser("status", help="read persisted monitor state without probing")
    status.add_argument("--limit", type=int, default=5, help="number of recent cycles to show")
    status.set_defaults(func=cmd_monitor_status)
    rehearse = actions.add_parser("rehearse", help="exercise the monitor with recorded fixtures")
    rehearse.add_argument("--live", action="store_true", help="run the configured active route")
    rehearse.add_argument(
        "--send", action="store_true", help="send the ordinary digest in live mode"
    )
    rehearse.add_argument("--memory", action="store_true", help="use an isolated in-memory store")
    rehearse.set_defaults(func=cmd_monitor_rehearse)


def _feed(config: Any) -> Any:
    feed = next((row for row in config.watch.feeds if row.feed_id == _FEED_ID), None)
    if feed is None:
        raise ValueError("current-provider monitor feed is not configured")
    return feed


def _capability_status(owner: Any, now: datetime) -> tuple[Any, tuple[str, ...], dict[str, bool]]:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance=_FEED_ID)
    dependencies = runtime_capability_dependencies(owner, capability)
    references = dependencies.credential_references or ()
    credentials = inspect_credential_presence(references, os.getenv)
    status = (
        CapabilityContext.build(
            owner.config,
            owner.store,
            capability,
            credentials=credentials,
            versions={capability: dependencies.versions},
            credential_references=references,
            now=now,
            auto_reconcile=False,
        )
        ._current()
        .status
    )
    return status, references, credentials


def cmd_monitor_status(args: argparse.Namespace, out: TextIO) -> int:
    if args.limit < 0:
        raise ValueError("--limit must be non-negative")
    foundation = build_foundation(config_path=args.config)
    try:
        now = datetime.now(tz=UTC)
        status, _references, _credentials = _capability_status(foundation, now)
        feed = _feed(foundation.config)
        cycles = foundation.store.monitor_cycles(args.limit)
        schedule = foundation.store.monitor_schedule(feed.feed_id)
        # ``monitor_due`` deliberately applies the dispatch cap.  Status is an operator
        # projection, so it must show the whole backlog rather than pretending the first
        # bounded batch is the only work due.
        due = tuple(
            row
            for row in schedule
            if row.next_due_at <= now and (row.backoff_until is None or row.backoff_until <= now)
        )
        last_render = _last_digest_render_status(foundation.store)
        policy = foundation.config.watch.monitor.route_policy
        print(f"monitor status  generated={now.isoformat()}", file=out)
        print(
            f"  capability    {status.state.value} ready={'yes' if status.ready else 'no'}",
            file=out,
        )
        print(
            f"  route policy  {policy.route.value if policy else 'unavailable'} {policy.policy_version if policy else 'unavailable'}",
            file=out,
        )
        print(
            f"  schedule      due={len(due)} backoff={sum(1 for row in schedule if row.backoff_until and row.backoff_until > now)} total={len(schedule)}",
            file=out,
        )
        print(f"  digest render {last_render}", file=out)
        if not cycles:
            print("  cycles        none recorded", file=out)
        for row in cycles:
            print(
                f"  cycle {row.cycle_id} completed={row.completed_at.isoformat() if row.completed_at else 'incomplete'} due={row.subjects_due} probed={row.subjects_probed} new={row.raw_hits_new} duplicate={row.raw_hits_duplicate} repeats={row.repeats} refused={row.refused_subject_binding} outage={'yes' if row.outage else 'no'}",
                file=out,
            )
        return 0
    finally:
        foundation.store.close()


def _last_digest_render_status(store: Any) -> str:
    status = store.latest_digest_render_status()
    return "none recorded" if status is None else status.value


class _RecordedContext:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance=_FEED_ID)

    @contextmanager
    def active_operation(self):
        yield


class _RecordedFixtureProbe:
    """Adapt M6's recorded corpus to M4's production MonitorProbe protocol."""

    def __init__(self) -> None:
        self.recorded = load_entrypoint("mip_watch.monitor:RecordedMonitorProbe")()
        self.corpus = self.recorded.corpus

    def probe(self, subject: Any, *, now: datetime) -> MonitorProbeResult:
        normalise = load_entrypoint("mip_watch.monitor:normalise_research_run")
        observations = tuple(
            item
            for run in self.corpus.runs
            for item in normalise(run, feed_id=_FEED_ID, first_seen_at=now)
        )
        # Calling the M6 replay is intentional: its produced rows are the committed fixture
        # dispositions printed in the receipt, while M4 owns persistence and routing.
        self.recorded.replay()
        return MonitorProbeResult(
            subject=subject,
            observations=observations,
            receipt_refs=tuple(str(row.run_id) for row in self.corpus.runs),
        )


def _seed_recorded_subject(store: Any, now: datetime) -> None:
    corpus = load_entrypoint("mip_watch.monitor:load_monitor_corpus")()
    household = HouseholdId("hh-monitor-1")
    person = PersonId("person-alex-river")
    profile = ProfileId("profile-alex-river")
    if household not in store.list_households():
        store.create_household(
            household,
            "Alex River Household",
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name="Alex River",
                    kind=PersonKind.member,
                )
            ],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=profile,
                household_id=household,
                person_id=person,
                display_name="Alex River",
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref="fixture:monitor-corpus",
                instantiated_at=now - timedelta(days=30),
            )
        )
        store.record_profile_research_posture(
            str(profile), ProfileResearchPosture.confirmed, attempted_at=now - timedelta(days=1)
        )
        store.persist(
            ResearchRunRecord(
                run_id=RunId("run-monitor-rehearsal-identity"),
                household_id=household,
                profile_id=profile,
                person_id=person,
                call_site=CallSite.R2,
                prompt_version="recorded-monitor-rehearsal",
                identity_status=IdentityStatus.CONFIRMED,
                outcome=RunOutcome.completed,
                cache_key="recorded-monitor-rehearsal",
                started_at=now - timedelta(days=1),
                completed_at=now - timedelta(days=1),
            )
        )
    existing, _stamp = store.read_anchor_index()
    additions = [
        row
        for row in corpus.anchors
        if row.household_id == household
        and row.anchor_kind in {AnchorKind.name_variant, AnchorKind.employer}
    ]
    by_key = {
        (row.person_id, row.household_id, row.anchor_kind, row.value_normalized): row
        for row in existing
    }
    for row in additions:
        by_key[(row.person_id, row.household_id, row.anchor_kind, row.value_normalized)] = row
    store.replace_anchor_index(list(by_key.values()))


def _receipt_path(now: datetime) -> Path:
    return Path("out") / f"monitor-rehearsal-{now.date().isoformat()}.md"


def _write_receipt(
    path: Path,
    *,
    mode: str,
    receipt: Any | None,
    produced: tuple[Any, ...],
    recipient: str,
    message_id: str | None,
    capability: Any,
    live_note: str | None = None,
    eligible: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Current-provider monitor rehearsal",
        "",
        f"mode: {mode}",
        "",
        "no network, no credential, no live event"
        if mode == "recorded"
        else "live route under normal activation and budgets",
        "",
        "## Cycle receipt",
        "",
        f"- cycle_id: {receipt.cycle_id if receipt else 'not run'}",
        f"- run_ids: {', '.join(map(str, receipt.run_ids)) if receipt else 'none'}",
        f"- cost: {receipt.cost if receipt else '0'}",
        f"- capability: {capability.state.value}",
        f"- recipient: {recipient}",
        f"- transport_message_id: {message_id or 'none'}",
    ]
    if live_note:
        lines.append(f"- {live_note}")
    if eligible:
        lines.append(f"- eligible: {eligible}")
    lines += ["", "## Fixture dispositions", "", "| id | disposition |", "| --- | --- |"]
    lines += [f"| {row.id} | {row.disposition} |" for row in produced]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _delivered_digest_message_id(store: Any, render_id: Any) -> str | None:
    """Read the ordinary email receipt without inventing a transport result.

    ``render_digest(..., send=True)`` deliberately returns a render outcome rather than the
    delivery object.  The persisted receipt is therefore the sole truthful place to obtain the
    accepted SMTP message id for a live rehearsal report.
    """

    document = store.render_doc(render_id)
    if document.kind is not RenderKind.digest or document.period is None:
        return None
    receipt = store.delivery_receipt(f"digest:{document.period}:email")
    return None if receipt is None else receipt.transport_message_id


def cmd_monitor_rehearse(args: argparse.Namespace, out: TextIO) -> int:
    if args.send and not args.live:
        raise ValueError("mip monitor rehearse --send requires --live")
    store = InMemoryStore() if args.memory else None
    # The fixture clock is intentionally confined to the offline recorded branch.  In
    # particular, it must not make a live cycle appear to have run in the past.
    now = _runtime_now() if args.live else _REHEARSAL_CLOCK
    if args.live:
        foundation = build_foundation(config_path=args.config, store=store)
        try:
            capability, references, credential_presence = _capability_status(foundation, now)
            if not capability.ready:
                missing = next(
                    (name for name in references if not credential_presence[name]), "capability"
                )
                path = _receipt_path(now)
                _write_receipt(
                    path,
                    mode="live",
                    receipt=None,
                    produced=(),
                    recipient=foundation.config.delivery.email.recipient,
                    message_id=None,
                    capability=capability,
                    live_note=f"live step not run: {missing} unset",
                )
                print(
                    f"monitor rehearsal  live step not run: {missing} unset  receipt={path}",
                    file=out,
                )
                return 0
        finally:
            foundation.store.close()

        # Only an active source is allowed to construct the complete runtime and its probe.
        composition = build(config_path=args.config, store=store)
        try:
            feed = _feed(composition.config)
            eligible_total = len(eligible_subjects(composition.store, composition.config, now))
            receipt = run_monitor_cycle(
                composition,
                feed,
                composition.capability_context(
                    CapabilityKey(kind=CapabilityKind.watch_feed, instance=_FEED_ID)
                ),
                now,
            )
            if args.send:
                outcome = render_digest(
                    DateRange(start=now.date() - timedelta(days=7), end=now.date()),
                    store=composition.store,
                    config=composition.config,
                    llm=composition.llm,
                    out_dir=composition.paths.out_dir,
                    settings=composition.runtime.stage_settings.get("dossier", {}),
                    send=True,
                )
                if not outcome.passed:
                    print("monitor rehearsal  digest review rejected; nothing sent", file=out)
                    return 1
                message_id = _delivered_digest_message_id(composition.store, outcome.render_id)
            else:
                message_id = None
            _write_receipt(
                _receipt_path(now),
                mode="live",
                receipt=receipt,
                produced=(),
                recipient=composition.config.delivery.email.recipient,
                message_id=message_id,
                capability=capability,
                eligible=f"{receipt.subjects_probed} of {eligible_total}",
            )
            print(f"monitor rehearsal  live receipt={receipt.cycle_id}", file=out)
            return 0
        finally:
            composition.store.close()

    # Recorded mode has no reason to construct the full ladder.  Foundation cannot create
    # an LLM, provider probe, connector, or live transport.
    foundation = build_foundation(config_path=args.config, store=store)
    try:
        capability, _references, _credentials = _capability_status(foundation, now)
        _seed_recorded_subject(foundation.store, now)
        probe = _RecordedFixtureProbe()
        recorded = probe.recorded.replay()
        # A recorded fixture can render a section through the ordinary digest code, but
        # never needs the configured prose/review provider.  Turn both coupled features
        # off together for this offline fixture invocation only.
        recorded_config = foundation.config.model_copy(
            update={"dossier_prose_enabled": False, "adversarial_render_review_enabled": False}
        )
        recorded_composition: Any = SimpleNamespace(
            store=foundation.store,
            config=recorded_config,
            monitor_probe=lambda route: probe if route is MonitorRoute.R4 else None,
            monitor_route_policy=lambda: recorded_config.watch.monitor.route_policy,
        )
        recorded_context: Any = _RecordedContext()
        receipt = run_monitor_cycle(
            recorded_composition, _feed(recorded_composition.config), recorded_context, now
        )
        render_digest(
            DateRange(start=now.date(), end=now.date()),
            store=recorded_composition.store,
            config=recorded_composition.config,
            out_dir=Path("out"),
            send=False,
        )
        transport = load_entrypoint("mip_delivery:RecordingSmtpTransport")()
        message = load_entrypoint("mip_delivery:build_transport_check_message")(
            recorded_composition.config.delivery.email,
            recipient=recorded_composition.config.delivery.email.recipient,
            now=now,
        )
        transport.send_message(message)
        path = _receipt_path(now)
        _write_receipt(
            path,
            mode="recorded",
            receipt=receipt,
            produced=recorded,
            recipient=recorded_composition.config.delivery.email.recipient,
            message_id=message["Message-ID"],
            capability=capability,
        )
        print(
            f"monitor rehearsal  recorded receipt={path} message_id={message['Message-ID']}",
            file=out,
        )
        return 0
    finally:
        foundation.store.close()


__all__ = ["add_monitor_parser", "cmd_monitor_rehearse", "cmd_monitor_status"]
