"""The Priority Member Follower Signal fast lane (Architecture B.16 / Functional F6.4).

This package intentionally has no LLM, research, scoring, or watch dependency. It consumes
the persisted anchor index read-only, runs a small deterministic multi-anchor matcher, and
hands an already-gated alert to an injected delivery protocol.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    EventKind,
    FastlaneProcessingState,
    MatchState,
    RenderKind,
    RenderStatus,
)
from mip_contracts.feed_parsing import FeedInputError, FeedUnavailable
from mip_contracts.ids import MatchId
from mip_contracts.render import (
    ALERT_BANNER,
    AlertEvidenceRef,
    AlertPayload,
    DeliveryReceipt,
    RenderDoc,
    RenderLine,
    RenderSection,
)
from mip_contracts.store import ALERT_CODE_GATE_ACTOR, Store
from mip_contracts.watch import (
    ANCHOR_INDEX_MAX_AGE_HOURS,
    AnchorIndexRow,
    DaemonHealth,
    FeedTimingSample,
    Match,
    RawHit,
    WatchEvent,
    anchor_is_stale,
    location_associates,
    token_sequence_match,
)

from .feeds import IncidentPoller

logger = logging.getLogger(__name__)

AlertGate = Callable[[RenderDoc], Sequence[Any]]

#: Tech §8: feed publication -> push, measured end to end. Latency IS the quality metric.
SLA_MINUTES = 15

#: Poll interval for the cron-able daemon loop.
POLL_INTERVAL_SECONDS = 300

# ASSUMPTION(Phase 5 follow-up F2): SMTP and fixed code gates should complete in seconds;
# a five-minute lease avoids two active senders while keeping recovery inside the SLA.
FASTLANE_CLAIM_LEASE_SECONDS = 300

#: Durable ``dial`` names. A dial row gives a process-independent heartbeat without adding
#: a second daemon-only table; its ``set_at`` is the authoritative liveness timestamp.
FASTLANE_HEARTBEAT_DIAL = "fastlane:heartbeat"
FASTLANE_LAST_LATENCY_DIAL = "fastlane:last_push_latency_seconds"


@dataclass(frozen=True)
class FastlaneReport:
    polled: int = 0
    new_raw_hits: int = 0
    possible_matches: int = 0
    pushed: int = 0
    skipped_duplicates: int = 0
    gate_rejections: int = 0
    health: DaemonHealth = field(
        default_factory=lambda: DaemonHealth(healthy=False, detail="not run")
    )


class FastlaneService:
    """One synchronous poll → match → fixed-render → push cycle.

    ``delivery_factory`` is lazy by design. An empty configured feed list must be safe to
    run without SMTP credentials, and an SMTP transport is not constructed unless a
    confirmed incident actually needs the operator push.
    """

    def __init__(
        self,
        *,
        store: Store,
        pollers: Iterable[IncidentPoller] = (),
        delivery_factory: Callable[[], Any],
        delivery_factory_for_feed: Callable[[str], Any] | None = None,
        effect_store_for_feed: Callable[[str], Any] | None = None,
        recipient: str,
        alert_gate: AlertGate,
        config: AppConfig | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
        sleeper: Callable[[float], None] = time.sleep,
        llm: Any | None = None,
        timing_scope: Literal["recorded_fixture", "live"] = "live",
        timing_store: Any | None = None,
        owns_timing_store: bool = False,
    ) -> None:
        self.store = store
        self.pollers = tuple(pollers)
        self.delivery_factory = delivery_factory
        self.delivery_factory_for_feed = delivery_factory_for_feed
        self.effect_store_for_feed = effect_store_for_feed
        self.recipient = recipient
        self.alert_gate = alert_gate
        self.config = config or AppConfig()
        self.clock = clock
        self.sleeper = sleeper
        # The injected fake is deliberately retained only to prove this path ignores it.
        # ASSUMPTION(Phase 5.1): accepting it makes the no-LLM rail directly observable
        # without making the service depend on the LLM contract.
        self.llm = llm
        self.timing_scope = timing_scope
        self.timing_store = timing_store or store
        self.owns_timing_store = owns_timing_store

    def run_once(self) -> FastlaneReport:
        rows, stamp = self.store.read_anchor_index()
        now = self.clock()
        stale = stamp is None or now - stamp.built_at > timedelta(hours=ANCHOR_INDEX_MAX_AGE_HOURS)
        polled = new_raw_hits = possible = pushed = skipped = gate_rejections = 0
        for poller in self.pollers:
            try:
                operation = getattr(poller, "operation", None)
                with operation() if callable(operation) else nullcontext():
                    hits = poller.poll()
                    for hit in hits:
                        hit_store = (
                            self.effect_store_for_feed(hit.feed_id)
                            if self.effect_store_for_feed is not None
                            else self.store
                        )
                        polled += 1
                        inserted = hit_store.record_raw_hit(hit, actor="fastlane")
                        new_raw_hits += int(inserted)
                        hit_store.ensure_fastlane_pending(hit.dedupe_hash, now=now)
                        # C.15: fastlane must hold rather than rebuilding or trusting stale data.
                        if stale:
                            continue
                        claim = hit_store.claim_fastlane_hit(
                            hit.dedupe_hash,
                            now=now,
                            lease_seconds=FASTLANE_CLAIM_LEASE_SECONDS,
                        )
                        if claim is None:
                            skipped += 1
                            continue
                        if hit.operation == "deletion":
                            hit_store.finish_fastlane_hit(
                                hit.dedupe_hash,
                                claim.claim_token or "",
                                FastlaneProcessingState.unmatched.value,
                                reason="source deletion tombstone cannot match",
                                now=now,
                            )
                            continue
                        matches = _match_incident(hit, rows, now, config=self.config)
                        matched_at = self.clock()
                        _record_stage_timing(
                            self.timing_store,
                            hit,
                            scope=self.timing_scope,
                            stage="source_lag",
                            started_at=hit.published_at,
                            completed_at=hit.fetched_at,
                        )
                        _record_stage_timing(
                            self.timing_store,
                            hit,
                            scope=self.timing_scope,
                            stage="matching",
                            started_at=hit.fetched_at,
                            completed_at=matched_at,
                        )
                        sla_reason = _sla_hold_reason(hit, now)
                        if sla_reason is not None:
                            for match in matches:
                                hit_store.record_match(
                                    match.model_copy(update={"state": MatchState.possible}),
                                    actor="fastlane",
                                )
                            hit_store.finish_fastlane_hit(
                                hit.dedupe_hash,
                                claim.claim_token or "",
                                FastlaneProcessingState.operator_bucketed.value,
                                reason=sla_reason,
                                now=now,
                            )
                            hit_store.record_fastlane_sla_breach(reason=sla_reason, at=now)
                            possible += len(matches)
                            continue
                        if not matches:
                            hit_store.finish_fastlane_hit(
                                hit.dedupe_hash,
                                claim.claim_token or "",
                                FastlaneProcessingState.unmatched.value,
                                reason="no qualifying household match",
                                now=now,
                            )
                            continue
                        final_state = FastlaneProcessingState.operator_bucketed
                        final_reason = "possible match retained for operator review"
                        for match in matches:
                            hit_store.record_match(match, actor="fastlane")
                            if match.state is MatchState.possible:
                                possible += 1
                                continue
                            receipt = self._push_confirmed(
                                hit, match, store=hit_store, matched_at=matched_at
                            )
                            if receipt is None:
                                gate_rejections += 1
                                final_state = FastlaneProcessingState.gate_rejected
                                final_reason = "alert code gate rejected render"
                            else:
                                pushed += 1
                                final_state = FastlaneProcessingState.delivered
                                final_reason = "alert delivered"
                        hit_store.finish_fastlane_hit(
                            hit.dedupe_hash,
                            claim.claim_token or "",
                            final_state.value,
                            reason=final_reason,
                            now=now,
                        )
            except FeedInputError as exc:
                source = getattr(exc, "feed_id", None) or getattr(poller, "feed_id", None)
                if not isinstance(source, str) or not source.strip():
                    raise ValueError(
                        "a degraded incident poller must expose its exact feed_id"
                    ) from exc
                self.store.record_health_event(
                    component="fastlane",
                    event_type=(
                        "activation_refused"
                        if isinstance(exc, FeedUnavailable)
                        else "feed_degraded"
                    ),
                    source=source,
                    error_type=type(exc).__name__,
                    at=now,
                )
                continue
        self.store.record_fastlane_heartbeat(at=now)
        health = _health(self.store, clock=self.clock, index_stamp=stamp)
        if stale:
            health = health.model_copy(
                update={
                    "healthy": False,
                    "index_stamp": stamp,
                    "detail": "degraded: anchor index is stale; matching held and never rebuilt",
                }
            )
        return FastlaneReport(
            polled=polled,
            new_raw_hits=new_raw_hits,
            possible_matches=possible,
            pushed=pushed,
            skipped_duplicates=skipped,
            gate_rejections=gate_rejections,
            health=health,
        )

    def run_loop(self) -> None:
        """The Tech §8 daemon: ordinary blocking sleep, no scheduler or async runtime."""
        while True:
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001 - daemon survives one failed tick
                # Never persist the exception message: a store/provider failure may echo a
                # subject value. The durable health row needs the failure class, not PII.
                self.store.record_fastlane_sla_breach(
                    reason=f"run_loop_error: {type(exc).__name__}",
                    at=self.clock(),
                )
            self.sleeper(min(self.config.fastlane.poll_interval_seconds, POLL_INTERVAL_SECONDS))

    def _push_confirmed(
        self,
        hit: RawHit,
        match: Match,
        *,
        store: Any | None = None,
        matched_at: datetime | None = None,
    ) -> DeliveryReceipt | None:
        effect_store = store or self.store
        event = WatchEvent(
            person_id=match.person_id,
            match_id=match.match_id,
            kind=EventKind.incident,
            occurred_at=hit.published_at or hit.fetched_at or self.clock(),
            # The fixed summary avoids copying an untrusted incident title into a render.
            summary="A public incident item matched two independent folio anchors.",
            evidence={
                "source_url": hit.url,
                "source_date": (hit.published_at or hit.fetched_at or self.clock())
                .date()
                .isoformat(),
                "anchor_kinds": ",".join(kind.value for kind in match.anchors_hit),
            },
        )
        event_id = effect_store.record(event, actor="fastlane")
        doc = _alert_render(hit, match, event_id)
        # Architecture B.16 permits the gate assertion on this rail but fastlane keeps
        # its contracts-only package boundary by receiving it from composition.
        reasons = self.alert_gate(doc)
        render_id = effect_store.create_draft(doc, actor="fastlane")
        if reasons:
            effect_store.record_render_rejection(
                render_id, [f"{reason.code}: {reason.detail}" for reason in reasons]
            )
            return None
        effect_store.transition(
            render_id,
            to=RenderStatus.review_passed,
            by=ALERT_CODE_GATE_ACTOR,
            code_gate_passed=True,
        )
        delivery = (
            self.delivery_factory_for_feed(hit.feed_id)
            if self.delivery_factory_for_feed is not None
            else self.delivery_factory()
        )
        receipt = delivery.push_alert(
            AlertPayload(
                event_id=event_id,
                person=match.person_id,
                render_id=render_id,
                recipient=self.recipient,
                published_at=hit.published_at,
                evidence_chain=[
                    AlertEvidenceRef(
                        event_id=event_id,
                        source_url=hit.url,
                        source_date=(hit.published_at or hit.fetched_at or self.clock())
                        .date()
                        .isoformat(),
                    )
                ],
            )
        )
        if receipt.latency_seconds is not None:
            effect_store.record_fastlane_latency(
                latency_seconds=receipt.latency_seconds, at=self.clock()
            )
        if matched_at is not None:
            _record_post_send_timing(
                timing_store=self.timing_store,
                health_store=effect_store,
                hit=hit,
                scope=self.timing_scope,
                matched_at=matched_at,
                delivered_at=receipt.delivered_at,
                delivery_identity=(
                    f"match:{match.match_id}:household:{match.household_id}:"
                    f"render:{receipt.render_id}"
                ),
            )
        return receipt

    def close(self) -> None:
        if self.owns_timing_store:
            close = getattr(self.timing_store, "close", None)
            if callable(close):
                close()
            self.owns_timing_store = False


def _record_stage_timing(
    store: Store,
    hit: RawHit,
    *,
    scope: Literal["recorded_fixture", "live"],
    stage: Literal["source_lag", "matching", "smtp_acceptance"],
    started_at: datetime | None,
    completed_at: datetime | None,
    delivery_identity: str | None = None,
) -> None:
    """Record only exact certified identities and non-negative intervals."""
    if (
        hit.upstream_event_id is None
        or hit.upstream_revision_id is None
        or started_at is None
        or completed_at is None
        or completed_at < started_at
    ):
        return
    identity = (
        f"{hit.feed_id}\0{hit.upstream_event_id}\0{hit.upstream_revision_id}\0{scope}\0{stage}"
        f"\0{delivery_identity or ''}"
    )
    store.append_feed_timing_sample(
        FeedTimingSample(
            sample_id=f"feed-timing-{hashlib.sha256(identity.encode()).hexdigest()[:24]}",
            feed_id=hit.feed_id,
            upstream_event_id=hit.upstream_event_id,
            upstream_revision_id=hit.upstream_revision_id,
            scope=scope,
            stage=stage,
            started_at=started_at,
            completed_at=completed_at,
            duration_seconds=(completed_at - started_at).total_seconds(),
            evidence_ref=f"fastlane:{hit.hit_id}",
            delivery_identity=delivery_identity,
        )
    )


def _record_post_send_timing(
    *,
    timing_store: Any,
    health_store: Any,
    hit: RawHit,
    scope: Literal["recorded_fixture", "live"],
    matched_at: datetime,
    delivered_at: datetime,
    delivery_identity: str,
) -> None:
    """Keep timing persistence failure downstream of irreversible SMTP acceptance."""
    try:
        _record_stage_timing(
            timing_store,
            hit,
            scope=scope,
            stage="smtp_acceptance",
            started_at=matched_at,
            completed_at=delivered_at,
            delivery_identity=delivery_identity,
        )
    except Exception as exc:  # noqa: BLE001 - delivery is already externally accepted
        try:
            health_store.record_health_event(
                component="fastlane",
                event_type="timing_persistence_failed_after_delivery",
                source=hit.feed_id,
                error_type=type(exc).__name__,
                at=delivered_at,
            )
        except Exception:  # noqa: BLE001 - never reopen an externally accepted delivery claim
            logger.exception("failed to persist post-delivery timing health evidence")


def _match_incident(
    hit: RawHit, rows: Sequence[AnchorIndexRow], now: datetime, *, config: AppConfig | None = None
) -> list[Match]:
    """Match public text against the read-only anchor index, requiring two anchor kinds."""
    settings = config or AppConfig()
    by_household: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.stale or anchor_is_stale(
            row,
            on=now.date(),
            reconfirm_days=settings.watch.anchor_reconfirm_days,
        ):
            continue
        is_geo = row.anchor_kind.value.endswith("_geo")
        matched = (
            location_associates(
                row.geo,
                hit.incident_location,
                max_distance_meters=settings.fastlane.incident_location_distance_meters,
            )
            if is_geo
            else token_sequence_match(row.value_normalized, f"{hit.title} {hit.body_snippet}")
        )
        if not matched:
            continue
        # Legacy rows without a household remain isolated by person until watch rebuilds.
        scope = str(row.household_id) if row.household_id is not None else f"person:{row.person_id}"
        entry = by_household.setdefault(
            scope,
            {"kinds": [], "people": set(), "household": row.household_id, "has_location": False},
        )
        kinds = entry["kinds"]
        if row.anchor_kind not in kinds:
            kinds.append(row.anchor_kind)
        entry["people"].add(row.person_id)
        entry["has_location"] = entry["has_location"] or is_geo
    matches: list[Match] = []
    for scope, entry in sorted(by_household.items()):
        kinds = entry["kinds"]
        person = min(entry["people"], key=str)
        household = entry["household"]
        # F6.4: an automatic alert requires a structured location association plus an
        # independent identity/entity anchor. Text-only two-anchor hits stay reviewable.
        confirmed = entry["has_location"] and any(not kind.value.endswith("_geo") for kind in kinds)
        token = hashlib.sha256(f"{hit.dedupe_hash}:{scope}".encode()).hexdigest()[:16]
        matches.append(
            Match(
                match_id=MatchId(f"fastlane-match-{token}"),
                hit_id=hit.hit_id,
                person_id=person,
                household_id=household,
                score=min(1.0, len(kinds) / 2),
                anchors_hit=kinds,
                state=MatchState.confirmed if confirmed else MatchState.possible,
                confirmed_by="location_plus_identity" if confirmed else None,
                confirmed_at=now if confirmed else None,
            )
        )
    return matches


def _alert_render(hit: RawHit, match: Match, event_id: Any) -> RenderDoc:
    # Feed retrieval time is not a source publication date.  Leaving a missing publication
    # date blank makes the inline alert gate reject the render instead of inventing evidence.
    published = hit.published_at
    return RenderDoc(
        kind=RenderKind.alert,
        event_id=event_id,
        person_id=match.person_id,
        household=match.household_id,
        title=f"{ALERT_BANNER} — Priority Member Follower Signal",
        sections=[
            RenderSection(
                name="incident_evidence",
                rows=[
                    RenderLine(
                        slot="incident",
                        state_glyph="!",
                        text=(
                            "A public incident item matched two independent anchor classes: "
                            + ", ".join(kind.value for kind in match.anchors_hit)
                            + "."
                        ),
                        source_url=hit.url,
                        source_date=published.date().isoformat() if published is not None else None,
                        provenance="watch",
                    )
                ],
                sources=[hit.url],
            )
        ],
    )


def _sla_hold_reason(hit: RawHit, now: datetime) -> str | None:
    published = hit.published_at
    if published is None:
        return "sla_source_time_missing: incident has no publication timestamp"
    if published.tzinfo is None:
        return "sla_source_time_naive: incident publication timestamp has no timezone"
    # ASSUMPTION(Phase 5 follow-up F6): a positive feed clock skew is safer to hold than
    # to turn into a misleading zero/negative latency measurement on this alert rail.
    if published > now:
        return "sla_source_time_future: incident publication timestamp is in the future"
    if now - published > timedelta(minutes=SLA_MINUTES):
        return f"sla_breach: incident is older than {SLA_MINUTES} minutes before transport"
    return None


def _health(
    store: Store,
    *,
    clock: Callable[[], datetime],
    index_stamp: Any | None = None,
) -> DaemonHealth:
    stamp = index_stamp
    if stamp is None:
        _, stamp = store.read_anchor_index()
    health_record = store.fastlane_health()
    last_poll = health_record.last_heartbeat_at if health_record is not None else None
    if last_poll is None:
        return DaemonHealth(
            healthy=False,
            index_stamp=stamp,
            detail="no persisted fastlane heartbeat",
        )
    if clock() - last_poll > timedelta(minutes=SLA_MINUTES):
        return DaemonHealth(
            healthy=False,
            last_poll_at=last_poll,
            index_stamp=stamp,
            detail=f"silent for more than {SLA_MINUTES} minutes",
        )
    if health_record is not None and health_record.last_sla_breach_reason:
        return DaemonHealth(
            healthy=False,
            last_poll_at=last_poll,
            index_stamp=stamp,
            detail=f"degraded: {health_record.last_sla_breach_reason}",
        )
    return DaemonHealth(
        healthy=True,
        last_poll_at=last_poll,
        index_stamp=stamp,
        detail="heartbeat fresh",
    )


def healthcheck(
    store: Store | None = None,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
) -> DaemonHealth:
    """Read the durable heartbeat; never infer liveness from this process's memory."""
    if store is None:
        return DaemonHealth(healthy=False, detail="no store supplied for fastlane healthcheck")
    return _health(store, clock=clock)


def run_daemon(service: FastlaneService) -> None:
    service.run_loop()


__all__ = [
    "ALERT_BANNER",
    "ANCHOR_INDEX_MAX_AGE_HOURS",
    "FASTLANE_HEARTBEAT_DIAL",
    "FASTLANE_CLAIM_LEASE_SECONDS",
    "FASTLANE_LAST_LATENCY_DIAL",
    "FastlaneReport",
    "FastlaneService",
    "POLL_INTERVAL_SECONDS",
    "SLA_MINUTES",
    "healthcheck",
    "run_daemon",
]
