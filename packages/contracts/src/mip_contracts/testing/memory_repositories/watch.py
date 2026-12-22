# ruff: noqa: F401, F403, F405, F811
"""Watch, fastlane, graph, score, and anchor repository."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from mip_contracts.timeutil import require_aware

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class WatchRepo(_InMemoryBase):
    """Mechanical WatchRepo mixin; state and transaction ownership remain on the facade."""

    def get(self, dial: str) -> DialValue | None:
        return self.dials.get(dial)

    def list_dials(self) -> list[DialValue]:
        return [self.dials[name] for name in sorted(self.dials)]

    def set(self, dial: str, value: float | bool, reason: str) -> None:
        if not reason.strip():
            raise ValueError("dial writes require a non-empty reason (F8.7)")
        self.dials[dial] = DialValue(dial=dial, value=value, reason=reason, set_at=_now())

    def replace_edges(self, edges: list[GraphEdge]) -> None:
        self.edges = list(edges)

    def record(self, event: WatchEvent, *, actor: str = "watch") -> EventId:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record events")
        if self.effective_household_for_person(event.person_id) is None:
            raise PermissionError("unresolved person cannot record an event")
        event_id = EventId(self._next("event"))
        self.events.append(event.model_copy(update={"event_id": event_id}))
        self._record_audit(actor, "record", "event", event_id)
        return event_id

    def events_for_digest(self) -> list[WatchEvent]:
        return [
            event
            for event in self.events
            if self.effective_household_for_person(event.person_id) is not None
        ]

    def record_raw_hit(self, hit: RawHit, *, actor: str = "watch") -> bool:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record raw hits")
        if any(existing.dedupe_hash == hit.dedupe_hash for existing in self.raw_hits.values()):
            return False
        self.raw_hits[str(hit.hit_id)] = hit
        self._record_audit(actor, "record", "raw_hit", hit.hit_id)
        return True

    def held_raw_hits(self) -> tuple[RawHit, ...]:
        return tuple(
            hit.model_copy(deep=True)
            for _hit_id, hit in sorted(self.raw_hits.items())
            if hit.dnt_class
        )

    def matches_for_hit(self, hit_id: HitId) -> tuple[Match, ...]:
        return tuple(
            match.model_copy(deep=True)
            for _match_id, match in sorted(self.matches.items())
            if match.hit_id == hit_id
        )

    def record_match(self, match: Match, *, actor: str = "watch") -> None:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record matches")
        if self.effective_household_for_person(match.person_id) is None:
            raise PermissionError("unresolved person cannot record a match")
        self.matches[str(match.match_id)] = match
        self._record_audit(actor, "record", "match", match.match_id)

    def ensure_fastlane_pending(self, dedupe_hash: str, *, now: datetime) -> None:
        if dedupe_hash not in self.fastlane_claims:
            self.fastlane_claims[dedupe_hash] = FastlaneProcessingClaim(
                dedupe_hash=dedupe_hash,
                state=FastlaneProcessingState.pending,
                updated_at=now,
            )
            self._record_audit("fastlane", "pending", "fastlane_processing", dedupe_hash)

    def claim_fastlane_hit(
        self, dedupe_hash: str, *, now: datetime, lease_seconds: int
    ) -> FastlaneProcessingClaim | None:
        current = self.fastlane_claims.get(dedupe_hash)
        if current is not None and current.state in {
            FastlaneProcessingState.delivered,
            FastlaneProcessingState.operator_bucketed,
            FastlaneProcessingState.gate_rejected,
            FastlaneProcessingState.source_defect,
            FastlaneProcessingState.unmatched,
        }:
            return None
        if (
            current is not None
            and current.state is FastlaneProcessingState.processing
            and current.lease_until is not None
            and current.lease_until >= now
        ):
            return None
        claim = FastlaneProcessingClaim(
            dedupe_hash=dedupe_hash,
            state=FastlaneProcessingState.processing,
            claim_token=self._next("fastlane-claim"),
            lease_until=now + timedelta(seconds=lease_seconds),
            updated_at=now,
        )
        self.fastlane_claims[dedupe_hash] = claim
        self._record_audit("fastlane", "claim", "fastlane_processing", dedupe_hash)
        return claim

    def finish_fastlane_hit(
        self,
        dedupe_hash: str,
        claim_token: str,
        state: str,
        *,
        reason: str = "",
        now: datetime,
    ) -> None:
        current = self.fastlane_claims.get(dedupe_hash)
        if current is None or current.claim_token != claim_token:
            raise ValueError("fastlane completion requires the active claim token")
        final = FastlaneProcessingState(state)
        if final in {FastlaneProcessingState.pending, FastlaneProcessingState.processing}:
            raise ValueError("fastlane completion requires a terminal state")
        self.fastlane_claims[dedupe_hash] = current.model_copy(
            update={
                "state": final,
                "lease_until": None,
                "reason": reason,
                "updated_at": now,
            }
        )
        self._record_audit("fastlane", f"finish:{final}", "fastlane_processing", dedupe_hash)

    def fastlane_processing(self, dedupe_hash: str) -> FastlaneProcessingClaim | None:
        return self.fastlane_claims.get(dedupe_hash)

    def record_fastlane_heartbeat(self, *, at: datetime, actor: str = "fastlane") -> None:
        require_aware(at)
        _require_fastlane_actor(actor)
        self._fastlane_health = self._fastlane_health.model_copy(update={"last_heartbeat_at": at})
        self._record_audit("fastlane", "heartbeat", "fastlane_health", "fastlane")

    def record_fastlane_sla_breach(
        self, *, reason: str, at: datetime, actor: str = "fastlane"
    ) -> None:
        _require_fastlane_actor(actor)
        self._fastlane_health = self._fastlane_health.model_copy(
            update={"last_sla_breach_at": at, "last_sla_breach_reason": reason}
        )
        self._record_audit("fastlane", "sla_breach", "fastlane_health", "fastlane")

    def record_fastlane_latency(
        self, *, latency_seconds: float, at: datetime, actor: str = "fastlane"
    ) -> None:
        _require_fastlane_actor(actor)
        self._fastlane_health = self._fastlane_health.model_copy(
            update={"last_push_latency_seconds": latency_seconds}
        )
        self._record_audit("fastlane", "latency", "fastlane_health", "fastlane")

    def fastlane_health(self) -> FastlaneHealthRecord:
        return self._fastlane_health

    def possible_matches(self) -> list[Match]:
        return [
            match
            for match in self.matches.values()
            if match.state.value == "possible"
            and self.effective_household_for_person(match.person_id) is not None
        ]

    def operator_bucket(self) -> list[WatchOperatorItem]:
        items: list[WatchOperatorItem] = []
        for match in self.possible_matches():
            hit = self.raw_hits.get(str(match.hit_id))
            items.append(
                WatchOperatorItem(
                    match=match,
                    seen_at=(hit.fetched_at or hit.published_at) if hit is not None else None,
                )
            )
        return items

    def replace_anchor_index(self, rows: list[AnchorIndexRow]) -> IndexStamp:
        self.anchor_index = list(rows)
        self.index_stamp = IndexStamp(
            built_at=_now(),
            folio_count=len(
                {row.household_id or HouseholdId(f"person:{row.person_id}") for row in rows}
            ),
            anchor_count=len(rows),
        )
        return self.index_stamp

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], IndexStamp | None]:
        return list(self.anchor_index), self.index_stamp

    def append_feed_certification(self, pack: FeedCertificationPack) -> None:
        for existing in self.feed_certification_rows:
            if existing.certification_id == pack.certification_id:
                if existing == pack:
                    return
                raise ValueError("certification id already has different immutable content")
            if (existing.feed_id, existing.scope, existing.revision) == (
                pack.feed_id,
                pack.scope,
                pack.revision,
            ):
                raise ValueError("feed certification revision already exists")
        self.feed_certification_rows.append(pack)
        self._record_audit("watch", "append", "feed_certification", pack.certification_id)

    def feed_certifications(self, feed_id: str) -> list[FeedCertificationPack]:
        return sorted(
            (row for row in self.feed_certification_rows if row.feed_id == feed_id),
            key=lambda row: (row.scope, row.revision, row.certification_id),
        )

    def append_recorded_feed_observation(self, row: RecordedFeedObservation) -> bool:
        revision = self.recorded_feed_revision_rows.get(row.identity_key())
        if revision is not None and revision.content_sha256 != row.content_sha256:
            raise FeedRevisionConflict(
                "event/revision identity already has different immutable source content"
            )
        for existing in self.recorded_feed_observation_rows:
            if existing.observation_id == row.observation_id:
                if existing == row:
                    return False
                raise FeedRevisionConflict(
                    "observation id already has different occurrence content"
                )
        same_event = [
            existing
            for existing in self.recorded_feed_revision_rows.values()
            if existing.feed_id == row.feed_id
            and existing.upstream_event_id == row.upstream_event_id
        ]
        if (
            revision is None
            and row.operation == "upsert"
            and any(existing.operation == "upsert" for existing in same_event)
        ):
            raise FeedRevisionFork("an event revision graph may have only one root")
        if (
            revision is None
            and row.supersedes_revision_id is not None
            and any(
                existing.supersedes_revision_id == row.supersedes_revision_id
                for existing in same_event
            )
        ):
            raise FeedRevisionFork("an event revision graph may not fork")
        if (
            revision is None
            and row.operation != "upsert"
            and not any(
                existing.feed_id == row.feed_id
                and existing.upstream_event_id == row.upstream_event_id
                and existing.upstream_revision_id == row.supersedes_revision_id
                for existing in self.recorded_feed_revision_rows.values()
            )
        ):
            raise FeedRevisionMissingParent(
                "child revision must reference an existing parent of the same event"
            )
        added = revision is None
        if added:
            self.recorded_feed_revision_rows[row.identity_key()] = row
        self.recorded_feed_observation_rows.append(row)
        self._record_audit("watch", "append", "recorded_feed_observation", row.observation_id)
        return added

    def recorded_feed_observations(self, replay_id: str) -> list[RecordedFeedObservation]:
        return sorted(
            (row for row in self.recorded_feed_observation_rows if row.replay_id == replay_id),
            key=lambda row: (
                row.feed_id,
                row.upstream_event_id,
                row.available_at,
                row.upstream_revision_id,
            ),
        )

    def recorded_feed_revisions(self, feed_id: str) -> list[RecordedFeedObservation]:
        return sorted(
            (row for row in self.recorded_feed_revision_rows.values() if row.feed_id == feed_id),
            key=lambda row: (row.upstream_event_id, row.upstream_revision_id),
        )

    def append_feed_timing_sample(self, sample: FeedTimingSample) -> bool:
        for existing in self.feed_timing_sample_rows:
            if existing.sample_id == sample.sample_id:
                if existing == sample:
                    return False
                raise ValueError("timing sample id already has different immutable content")
            if (
                existing.feed_id,
                existing.upstream_event_id,
                existing.upstream_revision_id,
                existing.scope,
                existing.stage,
                existing.delivery_identity,
            ) == (
                sample.feed_id,
                sample.upstream_event_id,
                sample.upstream_revision_id,
                sample.scope,
                sample.stage,
                sample.delivery_identity,
            ):
                raise ValueError("timing stage already exists for this event revision")
        self.feed_timing_sample_rows.append(sample)
        self._record_audit("fastlane", "append", "feed_timing_sample", sample.sample_id)
        return True

    def feed_timing_samples(self, feed_id: str) -> list[FeedTimingSample]:
        return sorted(
            (row for row in self.feed_timing_sample_rows if row.feed_id == feed_id),
            key=lambda row: (row.completed_at, row.sample_id),
        )

    def append_feed_quality_report(self, report: FeedQualityReport) -> None:
        for existing in self.feed_quality_report_rows:
            if existing.report_id == report.report_id:
                if existing == report:
                    return
                raise ValueError("quality report id already has different immutable content")
        self.feed_quality_report_rows.append(report)
        self._record_audit("watch", "append", "feed_quality_report", report.report_id)

    def feed_quality_reports(self, feed_id: str) -> list[FeedQualityReport]:
        return sorted(
            (row for row in self.feed_quality_report_rows if row.feed_id == feed_id),
            key=lambda row: (row.recorded_at, row.report_id),
        )

    def begin_smtp_drill(self, attempt: SmtpDrillAttempt) -> SmtpDrillAttempt:
        with self._smtp_drill_locks_guard:
            prior_id = self.smtp_drill_attempt_by_request_key.get(attempt.request_key_sha256)
            if prior_id is not None:
                prior = self.smtp_drill_attempt_rows[prior_id]
                if prior == attempt:
                    return prior
                if prior.operator == attempt.operator and prior.recipient == attempt.recipient:
                    return prior
                raise ValueError("SMTP drill request key already has different content")
            if attempt.drill_id in self.smtp_drill_attempt_rows:
                raise ValueError("SMTP drill id already exists")
            self.smtp_drill_attempt_rows[attempt.drill_id] = attempt
            self.smtp_drill_attempt_by_request_key[attempt.request_key_sha256] = attempt.drill_id
            self._smtp_drill_locks.setdefault(attempt.drill_id, RLock())
            self._record_audit(attempt.operator, "begin", "smtp_drill", attempt.drill_id)
            return attempt

    def _smtp_drill_lock(self, drill_id: str) -> RLock:
        with self._smtp_drill_locks_guard:
            return self._smtp_drill_locks.setdefault(drill_id, RLock())

    @contextmanager
    def smtp_drill_send_operation(self, drill_id: str, claim_token: str):
        lock = self._smtp_drill_lock(drill_id)
        with lock:
            attempt = self.smtp_drill_attempt_rows.get(drill_id)
            if attempt is None:
                raise ValueError("SMTP send claim requires its durable attempt")
            if hashlib.sha256(claim_token.encode()).hexdigest() != attempt.send_claim_sha256:
                raise PermissionError("SMTP send claim token does not own this attempt")
            if drill_id in self.smtp_drill_result_rows:
                raise ValueError("SMTP drill is already terminal; refusing transport")
            if drill_id in self._smtp_drill_active_claims:
                raise RuntimeError("SMTP send operation is already active for this drill")
            self._smtp_drill_active_claims[drill_id] = claim_token
            try:
                yield self
            finally:
                self._smtp_drill_active_claims.pop(drill_id, None)

    def finish_smtp_drill(
        self, result: SmtpDrillResult, *, send_claim_token: str | None = None
    ) -> SmtpDrillResult:
        with self._smtp_drill_lock(result.drill_id):
            if result.drill_id not in self.smtp_drill_attempt_rows:
                raise ValueError("SMTP drill result requires its durable attempt")
            attempt = self.smtp_drill_attempt_rows[result.drill_id]
            if result.completed_at < attempt.attempted_at:
                raise ValueError("SMTP drill result cannot precede its durable attempt")
            if result.completed_by != attempt.operator:
                raise PermissionError("SMTP drill result must be completed by the attempt operator")
            prior = self.smtp_drill_result_rows.get(result.drill_id)
            if prior is not None:
                if prior == result:
                    return prior
                raise ValueError("SMTP drill already has a different terminal result")
            if result.completion_kind == "sender":
                active_claim = self._smtp_drill_active_claims.get(result.drill_id)
                if (
                    send_claim_token is None
                    or active_claim != send_claim_token
                    or hashlib.sha256(send_claim_token.encode()).hexdigest()
                    != attempt.send_claim_sha256
                ):
                    raise PermissionError(
                        "SMTP sender completion requires its active plaintext send claim"
                    )
            else:
                if send_claim_token is not None:
                    raise PermissionError("SMTP reconciliation cannot present a sender claim")
                if not result.attended_takeover and _now() < attempt.send_lease_expires_at:
                    raise PermissionError("SMTP send lease is still live; reconciliation refused")
            self.smtp_drill_result_rows[result.drill_id] = result
            self._record_audit(
                result.completed_by, f"finish:{result.status}", "smtp_drill", result.drill_id
            )
            return result

    def smtp_drill_results(self) -> list[tuple[SmtpDrillAttempt, SmtpDrillResult | None]]:
        return [
            (attempt, self.smtp_drill_result_rows.get(drill_id))
            for drill_id, attempt in sorted(self.smtp_drill_attempt_rows.items())
        ]
