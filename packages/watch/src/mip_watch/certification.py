"""Phase 8.8 recorded-feed certification replay and truthful timing reports."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Protocol

from mip_contracts.feed_parsing import FeedUnavailable
from mip_contracts.watch import (
    FeedCertificationPack,
    FeedQualityReport,
    FeedRevisionConflict,
    FeedRevisionFork,
    FeedTimingSample,
    IncompleteRecordedReplay,
    RecordedFeedObservation,
    phase88_nonblank,
)


@dataclass(frozen=True)
class RecordedReplayFrame:
    observed_at: datetime
    observations: tuple[RecordedFeedObservation, ...] = ()
    outage_reason: str | None = None

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None:
            raise ValueError("recorded frame timestamp must be timezone-aware")
        if self.outage_reason is not None and self.observations:
            raise ValueError("an outage frame cannot also contain observations")
        if self.outage_reason is not None and not phase88_nonblank(self.outage_reason):
            raise ValueError("outage reason must be a stable non-empty code")


class RecordedCertificationTransport:
    """Finite cassette transport; exhaustion and outages never fall through to a network."""

    def __init__(self, *, feed_id: str, frames: Iterable[RecordedReplayFrame]) -> None:
        if not phase88_nonblank(feed_id):
            raise ValueError("recorded certification transport requires an exact feed id")
        self.feed_id = feed_id
        self._frames = iter(tuple(frames))
        self.poll_count = 0
        self.last_observed_at: datetime | None = None

    def poll(self) -> tuple[RecordedFeedObservation, ...]:
        self.poll_count += 1
        try:
            frame = next(self._frames)
        except StopIteration:
            return ()
        self.last_observed_at = frame.observed_at
        if frame.outage_reason is not None:
            raise FeedUnavailable(self.feed_id, frame.outage_reason)
        if any(row.feed_id != self.feed_id for row in frame.observations):
            raise ValueError("recorded frame contains an observation for another feed")
        return frame.observations


class CertificationReplayStore(Protocol):
    def transaction(self) -> AbstractContextManager[object]: ...
    def append_recorded_feed_observation(self, row: RecordedFeedObservation) -> bool: ...
    def append_feed_timing_sample(self, sample: FeedTimingSample) -> bool: ...
    def recorded_feed_observations(self, replay_id: str) -> list[RecordedFeedObservation]: ...
    def recorded_feed_revisions(self, feed_id: str) -> list[RecordedFeedObservation]: ...
    def record_health_event(
        self, *, component: str, event_type: str, source: str, error_type: str, at: datetime
    ) -> None: ...


class CertificationStatusStore(Protocol):
    def feed_certifications(self, feed_id: str) -> list[FeedCertificationPack]: ...
    def recorded_feed_observations(self, replay_id: str) -> list[RecordedFeedObservation]: ...
    def feed_timing_samples(self, feed_id: str) -> list[FeedTimingSample]: ...
    def feed_quality_reports(self, feed_id: str) -> list[FeedQualityReport]: ...


@dataclass(frozen=True)
class RecordedReplayReport:
    replay_id: str
    feed_id: str
    inserted: int
    duplicates: int
    corrections: int
    deletions: int
    dnt_rows: int
    outages: int
    final_revisions: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True)
class FeedCertificationStatus:
    feed_id: str
    disposition: str
    latest_scope: str | None
    latest_revision: int | None
    last_recorded_capture_at: datetime | None
    latest_heartbeat_at: datetime | None
    outage_state: str
    timing_sample_counts: tuple[tuple[str, int], ...]
    latest_quality_report_id: str | None
    live_poller_authorized: bool
    blockers: tuple[str, ...]
    mailbox_owner: str = "unknown — Phase 9.3 Track 4"
    backup_coverage: str = "unknown — Phase 9.3 Track 4"
    rejection_delay_escalation: str = "unknown — Phase 9.3 Track 4"
    contractual_sla: str = "unknown — no source/mailbox contract supplied"


def build_certification_status(
    store: CertificationStatusStore, *, feed_id: str, replay_id: str
) -> FeedCertificationStatus:
    packs = store.feed_certifications(feed_id)
    latest = max(packs, key=lambda row: (row.revision, row.reviewed_at)) if packs else None
    observations = [
        row for row in store.recorded_feed_observations(replay_id) if row.feed_id == feed_id
    ]
    samples = store.feed_timing_samples(feed_id)
    counts: dict[str, int] = defaultdict(int)
    for sample in samples:
        counts[sample.stage] += 1
    reports = store.feed_quality_reports(feed_id)
    live_pack = next((pack for pack in reversed(packs) if pack.scope == "live"), None)
    blockers = (
        ("live feed certification absent",)
        if live_pack is None
        else (
            "activation registry approval and applied active state remain independently required",
        )
    )
    disposition = (
        "uncertified"
        if latest is None
        else "fixture-certified-not-live"
        if latest.scope == "recorded_fixture"
        else "live-contract-certified"
    )
    return FeedCertificationStatus(
        feed_id=feed_id,
        disposition=disposition,
        latest_scope=latest.scope if latest else None,
        latest_revision=latest.revision if latest else None,
        last_recorded_capture_at=max((row.captured_at for row in observations), default=None),
        latest_heartbeat_at=max(
            (row.completed_at for row in samples if row.stage == "heartbeat"), default=None
        ),
        outage_state="unknown — no source-backed live health observation",
        timing_sample_counts=tuple(sorted(counts.items())),
        latest_quality_report_id=reports[-1].report_id if reports else None,
        live_poller_authorized=False,
        blockers=blockers,
    )


def replay_recorded_feed(
    *,
    replay_id: str,
    transport: RecordedCertificationTransport,
    store: CertificationReplayStore,
    polls: int,
) -> RecordedReplayReport:
    """Replay a finite cassette, buffering reordered children until their parent lands."""
    if polls < 1:
        raise ValueError("recorded replay requires at least one poll")
    outages = 0
    observed: list[RecordedFeedObservation] = []
    for _ in range(polls):
        try:
            observed.extend(transport.poll())
        except FeedUnavailable as exc:
            outages += 1
            store.record_health_event(
                component="watch",
                event_type="feed_outage",
                source=transport.feed_id,
                error_type=type(exc).__name__,
                at=transport.last_observed_at
                or _latest_capture(store.recorded_feed_observations(replay_id)),
            )
            continue
    try:
        if any(row.replay_id != replay_id for row in observed):
            raise FeedRevisionConflict(
                "recorded observation replay id does not match the requested replay"
            )
        existing = store.recorded_feed_revisions(transport.feed_id)
        combined_ordered, duplicates = _validate_and_order([*existing, *observed])
    except (IncompleteRecordedReplay, FeedRevisionConflict, FeedRevisionFork) as exc:
        store.record_health_event(
            component="watch",
            event_type="replay_quarantined",
            source=transport.feed_id,
            error_type=type(exc).__name__,
            at=transport.last_observed_at or _latest_capture(observed),
        )
        raise
    observed_ids = {row.observation_id for row in observed}
    ordered = [row for row in combined_ordered if row.observation_id in observed_ids]
    inserted = corrections = deletions = dnt_rows = 0
    with store.transaction():
        for row in ordered:
            added = store.append_recorded_feed_observation(row)
            inserted += int(added)
            corrections += int(added and row.operation == "correction")
            deletions += int(added and row.operation == "deletion")
            dnt_rows += int(added and row.dnt_class)
            store.append_feed_timing_sample(
                FeedTimingSample(
                    sample_id=_sample_id(row, "source_lag"),
                    feed_id=row.feed_id,
                    upstream_event_id=row.upstream_event_id,
                    upstream_revision_id=row.upstream_revision_id,
                    scope="recorded_fixture",
                    stage="source_lag",
                    started_at=row.published_at,
                    completed_at=row.available_at,
                    duration_seconds=(row.available_at - row.published_at).total_seconds(),
                    evidence_ref=(
                        f"source-revision:{row.feed_id}:{row.upstream_event_id}:"
                        f"{row.upstream_revision_id}"
                    ),
                )
            )
    rows = [
        row
        for row in store.recorded_feed_observations(replay_id)
        if row.feed_id == transport.feed_id
    ]
    projection = _final_projection(rows)
    return RecordedReplayReport(
        replay_id=replay_id,
        feed_id=transport.feed_id,
        inserted=inserted,
        duplicates=duplicates,
        corrections=corrections,
        deletions=deletions,
        dnt_rows=dnt_rows,
        outages=outages,
        final_revisions=tuple(
            (event_id, row.upstream_revision_id, row.operation)
            for event_id, row in sorted(projection.items())
        ),
    )


def _validate_and_order(
    observed: list[RecordedFeedObservation],
) -> tuple[list[RecordedFeedObservation], int]:
    occurrences: dict[str, RecordedFeedObservation] = {}
    revisions: dict[tuple[str, str, str], RecordedFeedObservation] = {}
    duplicates = 0
    for row in observed:
        prior_occurrence = occurrences.get(row.observation_id)
        if prior_occurrence is not None:
            if prior_occurrence != row:
                raise FeedRevisionConflict("one occurrence id has conflicting local provenance")
            duplicates += 1
            continue
        occurrences[row.observation_id] = row
        prior_revision = revisions.get(row.identity_key())
        if prior_revision is not None and prior_revision.content_sha256 != row.content_sha256:
            raise FeedRevisionConflict("one upstream revision identity has conflicting content")
        revisions.setdefault(row.identity_key(), row)
    by_event: dict[tuple[str, str], list[RecordedFeedObservation]] = defaultdict(list)
    for row in revisions.values():
        by_event[(row.feed_id, row.upstream_event_id)].append(row)
    ordered: list[RecordedFeedObservation] = []
    for (feed_id, event_id), rows in sorted(by_event.items()):
        by_revision = {row.upstream_revision_id: row for row in rows}
        roots = [row for row in rows if row.supersedes_revision_id is None]
        children: dict[str, RecordedFeedObservation] = {}
        for row in rows:
            parent = row.supersedes_revision_id
            if parent is None:
                continue
            if parent not in by_revision:
                raise IncompleteRecordedReplay(
                    f"{feed_id}:{event_id}:{row.upstream_revision_id} has no captured parent"
                )
            if parent in children:
                raise FeedRevisionFork(f"{feed_id}:{event_id}:{parent} has multiple children")
            children[parent] = row
        if len(roots) != 1:
            raise IncompleteRecordedReplay(
                f"{feed_id}:{event_id} requires exactly one root revision"
            )
        current = roots[0]
        event_order: list[RecordedFeedObservation] = []
        seen: set[str] = set()
        while True:
            if current.upstream_revision_id in seen:
                raise IncompleteRecordedReplay(f"{feed_id}:{event_id} contains a cycle")
            seen.add(current.upstream_revision_id)
            event_order.append(current)
            child = children.get(current.upstream_revision_id)
            if child is None:
                break
            current = child
        if len(seen) != len(rows):
            raise IncompleteRecordedReplay(f"{feed_id}:{event_id} is disconnected or cyclic")
        ordered.extend(event_order)
    # Persist every distinct occurrence, but parent-first. Multiple occurrences of the same
    # source revision follow their canonical revision's topological position.
    rank = {row.identity_key(): index for index, row in enumerate(ordered)}
    all_occurrences = sorted(
        occurrences.values(), key=lambda row: (rank[row.identity_key()], row.observation_id)
    )
    return all_occurrences, duplicates


def _final_projection(
    rows: Iterable[RecordedFeedObservation],
) -> dict[str, RecordedFeedObservation]:
    by_event: dict[str, list[RecordedFeedObservation]] = defaultdict(list)
    for row in rows:
        existing = next(
            (
                candidate
                for candidate in by_event[row.upstream_event_id]
                if candidate.upstream_revision_id == row.upstream_revision_id
            ),
            None,
        )
        if existing is not None:
            if existing.content_sha256 != row.content_sha256:
                raise FeedRevisionConflict(
                    "one upstream revision identity has conflicting durable content"
                )
            continue
        by_event[row.upstream_event_id].append(row)
    projection: dict[str, RecordedFeedObservation] = {}
    for event_id, values in by_event.items():
        roots = [row for row in values if row.supersedes_revision_id is None]
        parents = {row.supersedes_revision_id for row in values if row.supersedes_revision_id}
        heads = [row for row in values if row.upstream_revision_id not in parents]
        if len(roots) != 1 or len(heads) != 1:
            raise ValueError(f"event {event_id!r} does not form one rooted revision chain")
        visited: set[str] = set()
        current = heads[0]
        by_revision = {row.upstream_revision_id: row for row in values}
        while current.supersedes_revision_id is not None:
            if current.upstream_revision_id in visited:
                raise ValueError(f"event {event_id!r} revision chain contains a cycle")
            visited.add(current.upstream_revision_id)
            current = by_revision[current.supersedes_revision_id]
        if current != roots[0] or len(visited) + 1 != len(values):
            raise ValueError(f"event {event_id!r} revisions are disconnected")
        projection[event_id] = heads[0]
    return projection


def _latest_capture(rows: Iterable[RecordedFeedObservation]) -> datetime:
    values = [row.captured_at for row in rows]
    if not values:
        # Outage cassettes with no prior rows still need deterministic, non-current evidence.
        return datetime.fromisoformat("1970-01-01T00:00:00+00:00")
    return max(values)


def _sample_id(row: RecordedFeedObservation, stage: str) -> str:
    value = f"{row.feed_id}\0{row.upstream_event_id}\0{row.upstream_revision_id}\0{stage}"
    return f"feed-timing-{hashlib.sha256(value.encode()).hexdigest()[:24]}"


@dataclass(frozen=True)
class EventLatency:
    feed_id: str
    upstream_event_id: str
    upstream_revision_id: str
    scope: str
    delivery_identity: str | None
    source_lag_seconds: float | None
    matching_seconds: float | None
    smtp_acceptance_seconds: float | None
    publication_to_match_seconds: float | None
    publication_to_acceptance_seconds: float | None
    continuous: bool
    discontinuity: str = ""


def build_latency_report(samples: Iterable[FeedTimingSample]) -> tuple[EventLatency, ...]:
    """Group exact stages without substituting or blending fixture/live measurements."""
    grouped: dict[tuple[str, str, str, str], dict[str, FeedTimingSample]] = defaultdict(dict)
    delivery_groups: dict[tuple[str, str, str, str], list[FeedTimingSample]] = defaultdict(list)
    for sample in samples:
        if sample.stage == "heartbeat":
            continue
        group_key = (
            sample.feed_id,
            sample.upstream_event_id,
            sample.upstream_revision_id,
            sample.scope,
        )
        if sample.stage == "smtp_acceptance":
            if any(
                row.delivery_identity == sample.delivery_identity
                for row in delivery_groups[group_key]
            ):
                raise ValueError("latency report received a duplicate delivery identity")
            delivery_groups[group_key].append(sample)
        else:
            if sample.stage in grouped[group_key]:
                raise ValueError("latency report received duplicate stages for one event revision")
            grouped[group_key][sample.stage] = sample
    report: list[EventLatency] = []
    for key in sorted(grouped.keys() | delivery_groups.keys()):
        stages = grouped[key]
        smtp_deliveries = sorted(delivery_groups[key], key=lambda row: row.delivery_identity or "")
        event_deliveries: list[FeedTimingSample | None] = list(smtp_deliveries)
        if not event_deliveries:
            event_deliveries.append(None)
        durations = {name: sample.duration_seconds for name, sample in stages.items()}
        source = stages.get("source_lag")
        matching = stages.get("matching")
        match_complete = bool(
            source is not None
            and source.started_at is not None
            and matching is not None
            and matching.started_at is not None
        )
        match_continuous = bool(
            match_complete
            and source is not None
            and matching is not None
            and source.completed_at == matching.started_at
        )
        publication_to_match = (
            (matching.completed_at - source.started_at).total_seconds()
            if match_continuous
            and source is not None
            and source.started_at is not None
            and matching is not None
            else None
        )
        for delivery in event_deliveries:
            complete = match_complete and delivery is not None and delivery.started_at is not None
            continuous = bool(
                complete
                and match_continuous
                and matching is not None
                and delivery is not None
                and matching.completed_at == delivery.started_at
            )
            total = (
                (delivery.completed_at - source.started_at).total_seconds()
                if continuous
                and delivery is not None
                and source is not None
                and source.started_at is not None
                else None
            )
            discontinuity = ""
            if not complete:
                discontinuity = "missing one or more required stages"
            elif not continuous:
                discontinuity = "stage endpoints are not contiguous"
            report.append(
                EventLatency(
                    feed_id=key[0],
                    upstream_event_id=key[1],
                    upstream_revision_id=key[2],
                    scope=key[3],
                    delivery_identity=delivery.delivery_identity if delivery else None,
                    source_lag_seconds=durations.get("source_lag"),
                    matching_seconds=durations.get("matching"),
                    smtp_acceptance_seconds=(
                        delivery.duration_seconds if delivery is not None else None
                    ),
                    publication_to_match_seconds=publication_to_match,
                    publication_to_acceptance_seconds=total,
                    continuous=continuous,
                    discontinuity=discontinuity,
                )
            )
    return tuple(report)


__all__ = [
    "EventLatency",
    "FeedCertificationStatus",
    "RecordedCertificationTransport",
    "RecordedReplayFrame",
    "RecordedReplayReport",
    "build_latency_report",
    "build_certification_status",
    "replay_recorded_feed",
]
