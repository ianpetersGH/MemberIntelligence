from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from pydantic import ValidationError

from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import (
    PHASE88_WHITESPACE,
    FeedCertificationPack,
    FeedTimingSample,
    IncidentLocation,
    RecordedFeedObservation,
    SmtpDrillAttempt,
    recorded_observation_checksum,
    recorded_observation_id,
    smtp_drill_request_fingerprint,
)
from mip_watch.certification import (
    RecordedCertificationTransport,
    RecordedReplayFrame,
    build_certification_status,
    build_latency_report,
    replay_recorded_feed,
)

NOW = datetime(2026, 8, 8, 12, tzinfo=UTC)


def _observation(
    event: str,
    revision: str,
    *,
    operation: Literal["upsert", "correction", "deletion"] = "upsert",
    parent: str | None = None,
    published: datetime = NOW,
    available: datetime | None = None,
    title: str = "Synthetic Labs incident",
    body: str = "Synthetic fixture only",
    location: IncidentLocation | None = None,
    dnt: bool = False,
    replay_id: str = "phase88-golden",
    captured: datetime | None = None,
) -> RecordedFeedObservation:
    if operation == "deletion":
        title, body, location = "", "", None
    raw: dict[str, object] = {
        "replay_id": replay_id,
        "feed_id": "recorded-incident-fixture",
        "upstream_event_id": event,
        "upstream_revision_id": revision,
        "operation": operation,
        "supersedes_revision_id": parent,
        "published_at": published,
        "available_at": available or published,
        "captured_at": captured or (available or published) + timedelta(seconds=1),
        "source_url": f"https://fixture.example.test/{event}",
        "title": title,
        "body_snippet": body,
        "incident_location": location,
        "dnt_class": dnt,
    }
    raw["observation_id"] = recorded_observation_id(raw)
    raw["content_sha256"] = recorded_observation_checksum(raw)
    return RecordedFeedObservation.model_validate(raw)


def test_recorded_feed_replay_covers_duplicate_correction_delay_reorder_and_outage_windows() -> (
    None
):
    root = _observation(
        "event-a", "revision-root", location=IncidentLocation(latitude=42, longitude=-74)
    )
    correction = _observation(
        "event-a", "revision-corrected", operation="correction", parent="revision-root"
    )
    deletion = _observation(
        "event-a", "revision-deleted", operation="deletion", parent="revision-corrected"
    )
    delayed = _observation(
        "event-delay",
        "revision-root",
        available=NOW + timedelta(minutes=9),
        location=IncidentLocation(latitude=-20, longitude=130),  # known false geography
    )
    dnt = _observation("event-dnt", "revision-root", title="custody filing", dnt=True)
    frames = (
        RecordedReplayFrame(observed_at=NOW, observations=(correction,)),  # child first
        RecordedReplayFrame(observed_at=NOW + timedelta(seconds=1), observations=(root, root)),
        RecordedReplayFrame(observed_at=NOW + timedelta(seconds=2), outage_reason="fixture_503"),
        RecordedReplayFrame(
            observed_at=NOW + timedelta(minutes=10), observations=(dnt, delayed, deletion)
        ),
    )
    store = InMemoryStore()

    report = replay_recorded_feed(
        replay_id="phase88-golden",
        transport=RecordedCertificationTransport(
            feed_id="recorded-incident-fixture", frames=frames
        ),
        store=store,
        polls=len(frames),
    )

    assert report.inserted == 5
    assert report.duplicates == 1
    assert report.corrections == report.deletions == report.dnt_rows == report.outages == 1
    assert ("event-a", "revision-deleted", "deletion") in report.final_revisions
    source_lag = store.feed_timing_samples("recorded-incident-fixture")
    assert (
        next(row for row in source_lag if row.upstream_event_id == "event-delay").duration_seconds
        == 9 * 60
    )
    assert store.health_events[-1]["error_type"] == "FeedUnavailable"


def test_revision_projection_refuses_forks_cycles_and_missing_parent() -> None:
    store = InMemoryStore()
    root = _observation("event", "root")
    first = _observation("event", "first", operation="correction", parent="root")
    fork = _observation("event", "fork", operation="correction", parent="root")
    assert store.append_recorded_feed_observation(root)
    assert store.append_recorded_feed_observation(first)
    with pytest.raises(ValueError, match="may not fork"):
        store.append_recorded_feed_observation(fork)
    missing = _observation("missing", "child", operation="deletion", parent="absent")
    with pytest.raises(ValueError, match="existing parent"):
        store.append_recorded_feed_observation(missing)
    with pytest.raises(ValueError, match="cannot supersede itself"):
        _observation("cycle", "same", operation="correction", parent="same")


def test_local_replay_provenance_does_not_change_immutable_source_revision_identity() -> None:
    store = InMemoryStore()
    first = _observation("event", "root")
    raw = first.model_dump()
    raw["replay_id"] = "phase88-second-replay"
    raw["captured_at"] = first.captured_at + timedelta(hours=1)
    raw["observation_id"] = recorded_observation_id(raw)
    raw["content_sha256"] = recorded_observation_checksum(raw)
    second = RecordedFeedObservation.model_validate(raw)
    assert store.append_recorded_feed_observation(first)
    assert not store.append_recorded_feed_observation(second)
    assert store.recorded_feed_observations(first.replay_id) == [first]
    assert store.recorded_feed_observations(second.replay_id) == [second]


def test_distinct_captures_of_one_revision_converge_to_one_projection_head() -> None:
    first = _observation("event", "root")
    second = _observation(
        "event",
        "root",
        captured=first.captured_at + timedelta(minutes=1),
    )
    store = InMemoryStore()
    report = replay_recorded_feed(
        replay_id=first.replay_id,
        transport=RecordedCertificationTransport(
            feed_id=first.feed_id,
            frames=(RecordedReplayFrame(observed_at=NOW, observations=(first, second)),),
        ),
        store=store,
        polls=1,
    )
    assert report.inserted == 1
    assert report.final_revisions == (("event", "root", "upsert"),)
    assert len(store.recorded_feed_observations(first.replay_id)) == 2


def test_cross_replay_durable_conflict_quarantines_without_partial_persistence() -> None:
    store = InMemoryStore()
    durable = _observation("event-z", "root", replay_id="prior")
    store.append_recorded_feed_observation(durable)
    earlier_new = _observation("event-a", "root", replay_id="current")
    conflicting = _observation(
        "event-z",
        "root",
        replay_id="current",
        title="conflicting immutable bytes",
    )
    with pytest.raises(ValueError, match="conflicting content"):
        replay_recorded_feed(
            replay_id="current",
            transport=RecordedCertificationTransport(
                feed_id=durable.feed_id,
                frames=(
                    RecordedReplayFrame(observed_at=NOW, observations=(earlier_new, conflicting)),
                ),
            ),
            store=store,
            polls=1,
        )
    assert store.recorded_feed_observations("current") == []


def test_replay_retry_backfills_source_lag_after_observation_only_crash_window() -> None:
    store = InMemoryStore()
    row = _observation("event", "root")
    assert store.append_recorded_feed_observation(row)
    assert store.feed_timing_samples(row.feed_id) == []
    report = replay_recorded_feed(
        replay_id=row.replay_id,
        transport=RecordedCertificationTransport(
            feed_id=row.feed_id,
            frames=(RecordedReplayFrame(observed_at=NOW, observations=(row,)),),
        ),
        store=store,
        polls=1,
    )
    assert report.inserted == 0
    [sample] = store.feed_timing_samples(row.feed_id)
    assert sample.evidence_ref == f"source-revision:{row.feed_id}:event:root"


def test_unresolved_child_quarantines_before_any_partial_revision_persistence() -> None:
    store = InMemoryStore()
    child = _observation("event", "child", operation="deletion", parent="missing")
    transport = RecordedCertificationTransport(
        feed_id=child.feed_id,
        frames=(RecordedReplayFrame(observed_at=NOW, observations=(child,)),),
    )
    with pytest.raises(ValueError, match="no captured parent"):
        replay_recorded_feed(replay_id=child.replay_id, transport=transport, store=store, polls=1)
    assert store.recorded_feed_observations(child.replay_id) == []
    assert store.health_events[-1]["event_type"] == "replay_quarantined"


def test_feed_certification_is_exact_immutable_and_fixture_never_claims_live_approval() -> None:
    pack = FeedCertificationPack(
        certification_id="cert-recorded-1",
        feed_id="recorded-incident-fixture",
        capability_kind="incident_feed",
        scope="recorded_fixture",
        revision=1,
        capture_provenance_ref="fixture:phase88-feed-v1",
        capture_sha256="a" * 64,
        automated_access="fixture_only",
        permitted_use_ref="fixture-license:test-only",
        transport="recorded_cassette",
        cadence_seconds=None,
        latency_semantics="fixture publication and availability timestamps",
        event_identity_fields=("fixture_event_id",),
        revision_identity_fields=("fixture_revision_id",),
        correction_semantics="single parent revision",
        deletion_semantics="content-free tombstone",
        geography_fields=("fixture_point",),
        entity_fields=("fixture_entity",),
        retention_days=None,
        outage_semantics="recorded outage frame",
        reviewed_by="phase88-engineering",
        review_evidence_ref="specs/Phase-8.8-Feed-Certification-and-SMTP-Spec.md",
        reviewed_at=NOW,
    )
    store = InMemoryStore()
    store.append_feed_certification(pack)
    store.append_feed_certification(pack)
    assert store.feed_certifications(pack.feed_id) == [pack]
    with pytest.raises(ValueError, match="affirmative automated access"):
        FeedCertificationPack(
            **{**pack.model_dump(), "scope": "live", "automated_access": "unknown"}
        )
    status = build_certification_status(store, feed_id=pack.feed_id, replay_id="phase88-golden")
    assert status.disposition == "fixture-certified-not-live"
    assert not status.live_poller_authorized
    assert status.mailbox_owner.startswith("unknown")
    assert status.contractual_sla.startswith("unknown")


def test_certification_status_uses_revision_order_not_review_timestamp() -> None:
    base = FeedCertificationPack(
        certification_id="cert-revision-1",
        feed_id="revision-order-feed",
        capability_kind="incident_feed",
        scope="recorded_fixture",
        revision=1,
        capture_provenance_ref="fixture:revision-1",
        capture_sha256="a" * 64,
        automated_access="fixture_only",
        permitted_use_ref="fixture:test-only",
        transport="recorded",
        latency_semantics="fixture timestamps",
        event_identity_fields=("event",),
        revision_identity_fields=("revision",),
        correction_semantics="single parent",
        deletion_semantics="tombstone",
        outage_semantics="recorded outage",
        reviewed_by="reviewer",
        review_evidence_ref="review:revision-1",
        reviewed_at=NOW + timedelta(days=1),
    )
    later_revision = base.model_copy(
        update={
            "certification_id": "cert-revision-2",
            "revision": 2,
            "capture_provenance_ref": "fixture:revision-2",
            "review_evidence_ref": "review:revision-2",
            "reviewed_at": NOW,
        }
    )
    store = InMemoryStore()
    store.append_feed_certification(base)
    store.append_feed_certification(later_revision)

    status = build_certification_status(store, feed_id=base.feed_id, replay_id="none")
    assert status.latest_revision == 2


def test_feed_to_smtp_latency_report_separates_source_lag_matching_and_delivery() -> None:
    samples = []
    start = NOW
    for index, (stage, seconds) in enumerate(
        (("source_lag", 10.0), ("matching", 2.0), ("smtp_acceptance", 3.0))
    ):
        samples.append(
            FeedTimingSample(
                sample_id=f"sample-{index}",
                feed_id="feed",
                upstream_event_id="event",
                upstream_revision_id="revision",
                scope="recorded_fixture",
                stage=stage,
                started_at=start,
                completed_at=start + timedelta(seconds=seconds),
                duration_seconds=seconds,
                evidence_ref=f"fixture:{stage}",
                delivery_identity="household:one" if stage == "smtp_acceptance" else None,
            )
        )
        start += timedelta(seconds=seconds)
    [row] = build_latency_report(samples)
    assert row.source_lag_seconds == 10
    assert row.matching_seconds == 2
    assert row.smtp_acceptance_seconds == 3
    assert row.publication_to_match_seconds == 12
    assert row.publication_to_acceptance_seconds == 15
    [incomplete] = build_latency_report(samples[:2])
    assert incomplete.publication_to_match_seconds == 12
    assert incomplete.publication_to_acceptance_seconds is None
    assert not incomplete.continuous
    discontinuous = samples.copy()
    discontinuous[1] = discontinuous[1].model_copy(
        update={
            "started_at": discontinuous[1].started_at + timedelta(seconds=1),
            "duration_seconds": 1.0,
        }
    )
    [broken] = build_latency_report(discontinuous)
    assert broken.publication_to_acceptance_seconds is None
    assert broken.discontinuity == "stage endpoints are not contiguous"


def test_latency_report_emits_one_row_per_delivery_for_one_source_revision() -> None:
    source = FeedTimingSample(
        sample_id="source",
        feed_id="feed",
        upstream_event_id="event",
        upstream_revision_id="revision",
        scope="live",
        stage="source_lag",
        started_at=NOW,
        completed_at=NOW + timedelta(seconds=10),
        duration_seconds=10,
        evidence_ref="source",
    )
    matching = FeedTimingSample(
        sample_id="matching",
        feed_id="feed",
        upstream_event_id="event",
        upstream_revision_id="revision",
        scope="live",
        stage="matching",
        started_at=source.completed_at,
        completed_at=source.completed_at + timedelta(seconds=2),
        duration_seconds=2,
        evidence_ref="matching",
    )
    deliveries = tuple(
        FeedTimingSample(
            sample_id=f"delivery-{index}",
            feed_id="feed",
            upstream_event_id="event",
            upstream_revision_id="revision",
            scope="live",
            stage="smtp_acceptance",
            started_at=matching.completed_at,
            completed_at=matching.completed_at + timedelta(seconds=index),
            duration_seconds=index,
            evidence_ref="smtp",
            delivery_identity=f"household:{index}",
        )
        for index in (1, 2)
    )

    report = build_latency_report((source, matching, *deliveries))

    assert [row.delivery_identity for row in report] == ["household:1", "household:2"]
    assert [row.publication_to_acceptance_seconds for row in report] == [13, 14]


@pytest.mark.parametrize("blank", tuple(PHASE88_WHITESPACE))
def test_phase88_python_blank_policy_covers_scalars_arrays_and_smtp(blank: str) -> None:
    with pytest.raises(ValidationError, match="sample id must be non-empty"):
        FeedTimingSample(
            sample_id=blank,
            feed_id="feed",
            upstream_event_id="event",
            upstream_revision_id="revision",
            scope="live",
            stage="matching",
            started_at=NOW,
            completed_at=NOW,
            duration_seconds=0,
            evidence_ref="test",
        )

    with pytest.raises(ValidationError, match="identity fields must be unique and non-empty"):
        FeedCertificationPack(
            certification_id="cert",
            feed_id="feed",
            capability_kind="incident_feed",
            scope="recorded_fixture",
            revision=1,
            capture_provenance_ref="fixture",
            capture_sha256="a" * 64,
            automated_access="fixture_only",
            permitted_use_ref="fixture",
            transport="recorded",
            latency_semantics="fixture",
            event_identity_fields=(blank,),
            revision_identity_fields=("revision",),
            correction_semantics="chain",
            deletion_semantics="tombstone",
            outage_semantics="recorded",
            reviewed_by="reviewer",
            review_evidence_ref="review",
            reviewed_at=NOW,
        )

    request_key = "b" * 64
    payload = "c" * 64
    with pytest.raises(ValidationError, match="operator must be non-empty"):
        SmtpDrillAttempt(
            drill_id="drill",
            request_key_sha256=request_key,
            request_fingerprint=smtp_drill_request_fingerprint(
                request_key_sha256=request_key,
                operator=blank,
                recipient="club@example.test",
                payload_sha256=payload,
            ),
            operator=blank,
            recipient="club@example.test",
            payload_sha256=payload,
            attempted_at=NOW,
            send_claim_sha256="d" * 64,
            send_lease_expires_at=NOW + timedelta(minutes=5),
        )
