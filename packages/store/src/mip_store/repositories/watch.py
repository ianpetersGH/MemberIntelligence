# ruff: noqa: F401, F403, F405, F811
"""Watch, fastlane, graph, score, and anchor repository."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, cast

from mip_contracts.ids import HitId, HouseholdId, MatchId, PersonId
from mip_contracts.timeutil import require_aware

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ..postgres import PostgresStore
    from ._base import _PostgresBase
else:
    _PostgresBase = object


class WatchRepo(_PostgresBase):
    """Mechanical WatchRepo mixin; state and transaction ownership remain on the facade."""

    def get(self, dial: str) -> DialValue | None:
        row = self._fetchone("SELECT * FROM dial WHERE dial = %s", (dial,))
        if row is None:
            return None
        return DialValue(
            dial=row["dial"],
            value=row["value"] if row["value"] is not None else row["flag"],
            reason=row["reason"],
            set_at=row["set_at"],
        )

    def list_dials(self) -> list[DialValue]:
        return [
            DialValue(
                dial=row["dial"],
                value=row["value"] if row["value"] is not None else row["flag"],
                reason=row["reason"],
                set_at=row["set_at"],
            )
            for row in self._fetchall("SELECT * FROM dial ORDER BY dial")
        ]

    def set(self, dial: str, value: float | bool, reason: str) -> None:
        if not reason.strip():
            raise ValueError("dial writes require a non-empty reason (F8.7)")
        numeric = None if isinstance(value, bool) else value
        flag = value if isinstance(value, bool) else None
        with self._write("outcomes"):
            self._conn.execute(
                """
                INSERT INTO dial (dial, value, flag, reason)
                VALUES (%s,%s,%s,%s)
                ON CONFLICT (dial) DO UPDATE
                    SET value = EXCLUDED.value,
                        flag = EXCLUDED.flag,
                        reason = EXCLUDED.reason,
                        set_at = now()
                """,
                (dial, numeric, flag, reason),
            )

    def replace_edges(self, edges: list[GraphEdge]) -> None:
        """Atomic swap of the flat snapshot projection (Phase 8.6).

        The MVP-era ``NotInMVP`` refusal is gone: this table is now derived, and the
        ordinary path writes it inside ``graph_commit_rebuild`` along with the durable
        edge set. The method stays because it is the ``GraphStore`` protocol and both
        stores answer it identically, and because a fixture needs a way to seed a
        projection without a rebuild.
        """

        self._conn.execute("DELETE FROM graph_edge")
        for edge in edges:
            self._conn.execute(
                """INSERT INTO graph_edge(household_id,member_id,kind,normalized_weight,
                       evidence,built_at,evidence_phrase,edge_id)
                   VALUES(%s,%s,%s::tie_kind,%s,%s,%s,%s,%s)""",
                (
                    str(edge.household_id),
                    str(edge.member_id),
                    edge.kind.value,
                    edge.normalized_weight,
                    Jsonb(edge.evidence.model_dump(mode="json", exclude_none=True)),
                    edge.built_at,
                    edge.evidence_phrase,
                    edge.edge_id,
                ),
            )

    def record(self, event: WatchEvent, *, actor: str = "watch") -> EventId:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record events")
        if cast("PostgresStore", self).effective_household_for_person(event.person_id) is None:
            raise PermissionError("unresolved person cannot record an event")
        event_id = event.event_id or EventId(f"event-{uuid4()}")
        with self._write(actor):
            self._conn.execute(
                """
                INSERT INTO event
                    (event_id, person_id, match_id, kind, sensitivity, occurred_at, summary, evidence)
                VALUES (%s,%s,%s,%s::event_kind,%s::sensitivity,%s,%s,%s)
                """,
                (
                    event_id,
                    event.person_id,
                    event.match_id,
                    event.kind.value,
                    event.sensitivity.value,
                    event.occurred_at,
                    event.summary,
                    Jsonb(event.evidence),
                ),
            )
        return event_id

    def events_for_digest(self) -> list[WatchEvent]:
        events: list[WatchEvent] = []
        for row in self._fetchall("SELECT * FROM event ORDER BY occurred_at, event_id"):
            event = WatchEvent(
                event_id=EventId(row["event_id"]),
                person_id=PersonId(row["person_id"]),
                match_id=row["match_id"],
                kind=row["kind"],
                sensitivity=row["sensitivity"],
                occurred_at=row["occurred_at"],
                summary=row["summary"],
                evidence=row["evidence"],
            )
            if (
                cast("PostgresStore", self).effective_household_for_person(event.person_id)
                is not None
            ):
                events.append(event)
        return events

    def record_raw_hit(self, hit: RawHit, *, actor: str = "watch") -> bool:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record raw hits")
        with self._write(actor):
            result = self._conn.execute(
                """
                INSERT INTO raw_hit
                    (hit_id, feed_id, url, title, body_snippet, published_at, fetched_at,
                     incident_location, dnt_class, dedupe_hash, upstream_event_id,
                     upstream_revision_id, operation)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (dedupe_hash) DO NOTHING
                """,
                (
                    hit.hit_id,
                    hit.feed_id,
                    hit.url,
                    hit.title,
                    hit.body_snippet,
                    hit.published_at,
                    hit.fetched_at or _now(),
                    Jsonb(hit.incident_location.model_dump(mode="json"))
                    if hit.incident_location is not None
                    else None,
                    hit.dnt_class,
                    hit.dedupe_hash,
                    hit.upstream_event_id,
                    hit.upstream_revision_id,
                    hit.operation,
                ),
            )
        return result.rowcount == 1

    def held_raw_hits(self) -> tuple[RawHit, ...]:
        """Read only the historical rows selected by the retired classifier stamp."""
        return tuple(
            RawHit(
                hit_id=HitId(row["hit_id"]),
                feed_id=row["feed_id"],
                url=row["url"],
                title=row["title"],
                body_snippet=row["body_snippet"],
                published_at=row["published_at"],
                fetched_at=row["fetched_at"],
                incident_location=row["incident_location"],
                dnt_class=row["dnt_class"],
                dedupe_hash=row["dedupe_hash"],
                upstream_event_id=row["upstream_event_id"],
                upstream_revision_id=row["upstream_revision_id"],
                operation=row["operation"],
            )
            for row in self._fetchall("SELECT * FROM raw_hit WHERE dnt_class ORDER BY hit_id")
        )

    def matches_for_hit(self, hit_id: HitId) -> tuple[Match, ...]:
        return tuple(
            Match(
                match_id=MatchId(row["match_id"]),
                hit_id=HitId(row["hit_id"]),
                person_id=PersonId(row["person_id"]),
                household_id=HouseholdId(row["household_id"])
                if row["household_id"] is not None
                else None,
                score=row["score"],
                anchors_hit=row["anchors_hit"],
                state=row["state"],
                confirmed_by=row["confirmed_by"],
                confirmed_at=row["confirmed_at"],
            )
            for row in self._fetchall(
                "SELECT * FROM match WHERE hit_id = %s ORDER BY match_id", (hit_id,)
            )
        )

    def record_match(self, match: Match, *, actor: str = "watch") -> None:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record matches")
        if cast("PostgresStore", self).effective_household_for_person(match.person_id) is None:
            raise PermissionError("unresolved person cannot record a match")
        with self._write(actor):
            self._conn.execute(
                """
                INSERT INTO match
                    (match_id, hit_id, person_id, household_id, score, anchors_hit, state,
                     confirmed_by, confirmed_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s::match_state,%s,%s)
                ON CONFLICT (match_id) DO UPDATE SET
                    household_id = EXCLUDED.household_id,
                    score = EXCLUDED.score,
                    anchors_hit = EXCLUDED.anchors_hit,
                    state = EXCLUDED.state,
                    confirmed_by = EXCLUDED.confirmed_by,
                    confirmed_at = EXCLUDED.confirmed_at
                """,
                (
                    match.match_id,
                    match.hit_id,
                    match.person_id,
                    match.household_id,
                    match.score,
                    Jsonb([kind.value for kind in match.anchors_hit]),
                    match.state.value,
                    match.confirmed_by,
                    match.confirmed_at,
                ),
            )

    def ensure_fastlane_pending(self, dedupe_hash: str, *, now: datetime) -> None:
        with self._write("fastlane"):
            self._conn.execute(
                """
                INSERT INTO fastlane_processing (dedupe_hash, state, updated_at)
                VALUES (%s, 'pending', %s)
                ON CONFLICT (dedupe_hash) DO NOTHING
                """,
                (dedupe_hash, now),
            )

    def claim_fastlane_hit(
        self, dedupe_hash: str, *, now: datetime, lease_seconds: int
    ) -> FastlaneProcessingClaim | None:
        token = str(uuid4())
        lease_until = now + timedelta(seconds=lease_seconds)
        with self._write("fastlane"):
            row = self._fetchone(
                """
                UPDATE fastlane_processing
                   SET state = 'processing', claim_token = %s, lease_until = %s,
                       updated_at = %s, reason = ''
                 WHERE dedupe_hash = %s
                   AND (
                     state = 'pending'
                     OR (state = 'processing' AND lease_until < %s)
                   )
                RETURNING *
                """,
                (token, lease_until, now, dedupe_hash, now),
            )
        return None if row is None else self._fastlane_claim_from_row(row)

    def finish_fastlane_hit(
        self,
        dedupe_hash: str,
        claim_token: str,
        state: str,
        *,
        reason: str = "",
        now: datetime,
    ) -> None:
        final = FastlaneProcessingState(state)
        if final in {FastlaneProcessingState.pending, FastlaneProcessingState.processing}:
            raise ValueError("fastlane completion requires a terminal state")
        with self._write("fastlane"):
            result = self._conn.execute(
                """
                UPDATE fastlane_processing
                   SET state = %s, claim_token = NULL, lease_until = NULL,
                       reason = %s, updated_at = %s
                 WHERE dedupe_hash = %s AND state = 'processing' AND claim_token = %s
                """,
                (final.value, reason, now, dedupe_hash, claim_token),
            )
        if result.rowcount != 1:
            raise ValueError("fastlane completion requires the active claim token")

    def fastlane_processing(self, dedupe_hash: str) -> FastlaneProcessingClaim | None:
        row = self._fetchone(
            "SELECT * FROM fastlane_processing WHERE dedupe_hash = %s", (dedupe_hash,)
        )
        return None if row is None else self._fastlane_claim_from_row(row)

    def record_fastlane_heartbeat(self, *, at: datetime, actor: str = "fastlane") -> None:
        require_aware(at)
        _require_fastlane_actor(actor)
        self._update_fastlane_health(last_heartbeat_at=at)

    def record_fastlane_sla_breach(
        self, *, reason: str, at: datetime, actor: str = "fastlane"
    ) -> None:
        _require_fastlane_actor(actor)
        self._update_fastlane_health(last_sla_breach_at=at, last_sla_breach_reason=reason)

    def record_fastlane_latency(
        self, *, latency_seconds: float, at: datetime, actor: str = "fastlane"
    ) -> None:
        _require_fastlane_actor(actor)
        self._update_fastlane_health(last_push_latency_seconds=latency_seconds, updated_at=at)

    def fastlane_health(self) -> FastlaneHealthRecord:
        row = self._fetchone("SELECT * FROM fastlane_health WHERE only_row")
        return (
            FastlaneHealthRecord()
            if row is None
            else FastlaneHealthRecord(
                last_heartbeat_at=row["last_heartbeat_at"],
                last_sla_breach_at=row["last_sla_breach_at"],
                last_sla_breach_reason=row["last_sla_breach_reason"],
                last_push_latency_seconds=(
                    float(row["last_push_latency_seconds"])
                    if row["last_push_latency_seconds"] is not None
                    else None
                ),
            )
        )

    def possible_matches(self) -> list[Match]:
        return [
            match
            for row in self._fetchall(
                "SELECT * FROM match WHERE state = 'possible' ORDER BY match_id"
            )
            if cast("PostgresStore", self).effective_household_for_person(
                (match := self._match_from_row(row)).person_id
            )
            is not None
        ]

    def operator_bucket(self) -> list[WatchOperatorItem]:
        items: list[WatchOperatorItem] = []
        for row in self._fetchall(
            """
            SELECT match.*, raw_hit.fetched_at AS seen_at
              FROM match
              JOIN raw_hit ON raw_hit.hit_id = match.hit_id
             WHERE match.state = 'possible'
             ORDER BY raw_hit.fetched_at, match.match_id
            """
        ):
            match = self._match_from_row(row)
            if (
                cast("PostgresStore", self).effective_household_for_person(match.person_id)
                is not None
            ):
                items.append(WatchOperatorItem(match=match, seen_at=row["seen_at"]))
        return items

    def replace_anchor_index(self, rows: list[AnchorIndexRow]) -> IndexStamp:
        stamp = IndexStamp(
            built_at=_now(),
            folio_count=len(
                {row.household_id or HouseholdId(f"person:{row.person_id}") for row in rows}
            ),
            anchor_count=len(rows),
        )
        with self._write("watch"):
            self._conn.execute("DELETE FROM anchor_index")
            for row in rows:
                self._conn.execute(
                    """
                    INSERT INTO anchor_index
                        (person_id, household_id, anchor_kind, value_normalized, geo_lat, geo_lon,
                         as_of, confirmed_at)
                    VALUES (%s,%s,%s::anchor_kind,%s,%s,%s,%s,%s)
                    """,
                    (
                        row.person_id,
                        row.household_id,
                        row.anchor_kind.value,
                        row.value_normalized,
                        row.geo[0] if row.geo else None,
                        row.geo[1] if row.geo else None,
                        row.as_of,
                        row.confirmed_at,
                    ),
                )
            self._conn.execute(
                """
                INSERT INTO anchor_index_stamp (only_row, built_at, folio_count, anchor_count)
                VALUES (TRUE,%s,%s,%s)
                ON CONFLICT (only_row) DO UPDATE SET
                    built_at = EXCLUDED.built_at,
                    folio_count = EXCLUDED.folio_count,
                    anchor_count = EXCLUDED.anchor_count
                """,
                (stamp.built_at, stamp.folio_count, stamp.anchor_count),
            )
        return stamp

    def append_feed_certification(self, pack: FeedCertificationPack) -> None:
        self._require_phase88_writer("phase88_watch_writer")
        existing = self._fetchone(
            "SELECT * FROM feed_certification WHERE certification_id = %s",
            (pack.certification_id,),
        )
        if existing is not None:
            if self._feed_certification_from_row(existing) == pack:
                return
            raise ValueError("certification id already has different immutable content")
        with self._write("watch"):
            self._conn.execute(
                """
                INSERT INTO feed_certification (
                    certification_id, feed_id, capability_kind, scope, revision,
                    capture_provenance_ref, capture_sha256, automated_access, permitted_use_ref,
                    transport, cadence_seconds, latency_semantics, event_identity_fields,
                    revision_identity_fields, correction_semantics, deletion_semantics,
                    geography_fields, entity_fields, retention_days, outage_semantics,
                    reviewed_by, review_evidence_ref, reviewed_at, content_checksum
                ) VALUES (
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                )
                """,
                (
                    pack.certification_id,
                    pack.feed_id,
                    pack.capability_kind,
                    pack.scope,
                    pack.revision,
                    pack.capture_provenance_ref,
                    pack.capture_sha256,
                    pack.automated_access,
                    pack.permitted_use_ref,
                    pack.transport,
                    pack.cadence_seconds,
                    pack.latency_semantics,
                    Jsonb(list(pack.event_identity_fields)),
                    Jsonb(list(pack.revision_identity_fields)),
                    pack.correction_semantics,
                    pack.deletion_semantics,
                    Jsonb(list(pack.geography_fields)),
                    Jsonb(list(pack.entity_fields)),
                    pack.retention_days,
                    pack.outage_semantics,
                    pack.reviewed_by,
                    pack.review_evidence_ref,
                    pack.reviewed_at,
                    pack.content_checksum(),
                ),
            )

    def feed_certifications(self, feed_id: str) -> list[FeedCertificationPack]:
        return [
            self._feed_certification_from_row(row)
            for row in self._fetchall(
                "SELECT * FROM feed_certification WHERE feed_id = %s ORDER BY scope, revision, certification_id",
                (feed_id,),
            )
        ]

    @staticmethod
    def _feed_certification_from_row(row: dict[str, Any]) -> FeedCertificationPack:
        return FeedCertificationPack(
            certification_id=row["certification_id"],
            feed_id=row["feed_id"],
            capability_kind=row["capability_kind"],
            scope=row["scope"],
            revision=row["revision"],
            capture_provenance_ref=row["capture_provenance_ref"],
            capture_sha256=row["capture_sha256"],
            automated_access=row["automated_access"],
            permitted_use_ref=row["permitted_use_ref"],
            transport=row["transport"],
            cadence_seconds=row["cadence_seconds"],
            latency_semantics=row["latency_semantics"],
            event_identity_fields=tuple(row["event_identity_fields"]),
            revision_identity_fields=tuple(row["revision_identity_fields"]),
            correction_semantics=row["correction_semantics"],
            deletion_semantics=row["deletion_semantics"],
            geography_fields=tuple(row["geography_fields"]),
            entity_fields=tuple(row["entity_fields"]),
            retention_days=row["retention_days"],
            outage_semantics=row["outage_semantics"],
            reviewed_by=row["reviewed_by"],
            review_evidence_ref=row["review_evidence_ref"],
            reviewed_at=row["reviewed_at"],
        )

    def append_recorded_feed_observation(self, row: RecordedFeedObservation) -> bool:
        self._require_phase88_writer("phase88_watch_writer")
        revision = self._fetchone(
            """SELECT * FROM recorded_feed_revision
                 WHERE feed_id=%s AND upstream_event_id=%s AND upstream_revision_id=%s""",
            row.identity_key(),
        )
        if revision is not None and revision["content_sha256"] != row.content_sha256:
            raise FeedRevisionConflict(
                "event/revision identity already has different immutable source content"
            )
        prior_occurrence = self._fetchone(
            """SELECT occurrence.*, revision.* FROM recorded_feed_observation AS occurrence
                 JOIN recorded_feed_revision AS revision
                USING (feed_id, upstream_event_id, upstream_revision_id)
                WHERE occurrence.observation_id=%s""",
            (row.observation_id,),
        )
        if prior_occurrence is not None:
            if self._recorded_observation_from_row(prior_occurrence) == row:
                return False
            raise FeedRevisionConflict("observation id already has different occurrence content")
        same_event = self._fetchall(
            """SELECT upstream_revision_id, operation, supersedes_revision_id
                 FROM recorded_feed_revision
                WHERE feed_id=%s AND upstream_event_id=%s""",
            (row.feed_id, row.upstream_event_id),
        )
        if (
            revision is None
            and row.operation == "upsert"
            and any(
                item["operation"] == "upsert"
                and item["upstream_revision_id"] != row.upstream_revision_id
                for item in same_event
            )
        ):
            raise FeedRevisionFork("an event revision graph may have only one root")
        if (
            revision is None
            and row.supersedes_revision_id is not None
            and any(
                item["supersedes_revision_id"] == row.supersedes_revision_id
                and item["upstream_revision_id"] != row.upstream_revision_id
                for item in same_event
            )
        ):
            raise FeedRevisionFork("an event revision graph may not fork")
        if (
            revision is None
            and row.operation != "upsert"
            and not any(
                item["upstream_revision_id"] == row.supersedes_revision_id for item in same_event
            )
        ):
            raise FeedRevisionMissingParent(
                "child revision must reference an existing parent of the same event"
            )
        added = revision is None
        with self._write("watch"):
            if added:
                inserted_revision = self._conn.execute(
                    """INSERT INTO recorded_feed_revision (
                        feed_id,upstream_event_id,upstream_revision_id,operation,
                        supersedes_revision_id,published_at,available_at,source_url,title,
                        body_snippet,incident_location,dnt_class,content_sha256
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING""",
                    (
                        row.feed_id,
                        row.upstream_event_id,
                        row.upstream_revision_id,
                        row.operation,
                        row.supersedes_revision_id,
                        row.published_at,
                        row.available_at,
                        row.source_url,
                        row.title,
                        row.body_snippet,
                        Jsonb(row.incident_location.model_dump(mode="json"))
                        if row.incident_location is not None
                        else None,
                        row.dnt_class,
                        row.content_sha256,
                    ),
                )
                added = inserted_revision.rowcount == 1
                if not added:
                    concurrent = self._fetchone(
                        """SELECT * FROM recorded_feed_revision
                             WHERE feed_id=%s AND upstream_event_id=%s
                               AND upstream_revision_id=%s""",
                        row.identity_key(),
                    )
                    if concurrent is None:
                        raise FeedRevisionFork(
                            "a concurrent revision created a second root or child"
                        )
                    if concurrent["content_sha256"] != row.content_sha256:
                        raise FeedRevisionConflict(
                            "event/revision identity already has different immutable source content"
                        )
            inserted_occurrence = self._conn.execute(
                """INSERT INTO recorded_feed_observation (
                    observation_id,replay_id,feed_id,upstream_event_id,upstream_revision_id,captured_at
                ) VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (
                    row.observation_id,
                    row.replay_id,
                    row.feed_id,
                    row.upstream_event_id,
                    row.upstream_revision_id,
                    row.captured_at,
                ),
            )
            if inserted_occurrence.rowcount == 0:
                concurrent_occurrence = self._fetchone(
                    """SELECT occurrence.*, revision.*
                         FROM recorded_feed_observation AS occurrence
                         JOIN recorded_feed_revision AS revision
                        USING (feed_id, upstream_event_id, upstream_revision_id)
                        WHERE occurrence.observation_id=%s""",
                    (row.observation_id,),
                )
                if (
                    concurrent_occurrence is None
                    or self._recorded_observation_from_row(concurrent_occurrence) != row
                ):
                    raise FeedRevisionConflict(
                        "observation identity conflicts with a concurrent occurrence"
                    )
                return False
        return added

    def recorded_feed_observations(self, replay_id: str) -> list[RecordedFeedObservation]:
        return [
            self._recorded_observation_from_row(row)
            for row in self._fetchall(
                """SELECT occurrence.*, revision.* FROM recorded_feed_observation AS occurrence
                    JOIN recorded_feed_revision AS revision
                    USING (feed_id,upstream_event_id,upstream_revision_id)
                    WHERE replay_id=%s
                    ORDER BY revision.feed_id,revision.upstream_event_id,
                             revision.available_at,revision.upstream_revision_id""",
                (replay_id,),
            )
        ]

    def recorded_feed_revisions(self, feed_id: str) -> list[RecordedFeedObservation]:
        return [
            self._recorded_observation_from_row(row)
            for row in self._fetchall(
                """SELECT DISTINCT ON (
                           revision.feed_id, revision.upstream_event_id,
                           revision.upstream_revision_id
                       ) occurrence.*, revision.*
                     FROM recorded_feed_revision AS revision
                     JOIN recorded_feed_observation AS occurrence
                    USING (feed_id,upstream_event_id,upstream_revision_id)
                    WHERE revision.feed_id=%s
                    ORDER BY revision.feed_id,revision.upstream_event_id,
                             revision.upstream_revision_id,occurrence.captured_at,
                             occurrence.observation_id""",
                (feed_id,),
            )
        ]

    @staticmethod
    def _recorded_observation_from_row(row: dict[str, Any]) -> RecordedFeedObservation:
        return RecordedFeedObservation(
            observation_id=row["observation_id"],
            replay_id=row["replay_id"],
            feed_id=row["feed_id"],
            upstream_event_id=row["upstream_event_id"],
            upstream_revision_id=row["upstream_revision_id"],
            operation=row["operation"],
            supersedes_revision_id=row["supersedes_revision_id"],
            published_at=row["published_at"],
            available_at=row["available_at"],
            captured_at=row["captured_at"],
            source_url=row["source_url"],
            title=row["title"],
            body_snippet=row["body_snippet"],
            incident_location=row["incident_location"],
            dnt_class=row["dnt_class"],
            content_sha256=row["content_sha256"],
        )

    def append_feed_timing_sample(self, sample: FeedTimingSample) -> bool:
        self._require_phase88_writer("phase88_timing_writer")
        prior = self._fetchone(
            "SELECT * FROM feed_timing_sample WHERE sample_id=%s", (sample.sample_id,)
        )
        if prior is not None:
            if self._timing_from_row(prior) == sample:
                return False
            raise ValueError("timing sample id already has different immutable content")
        with self._write("fastlane"):
            inserted = self._conn.execute(
                """INSERT INTO feed_timing_sample (
                    sample_id,feed_id,upstream_event_id,upstream_revision_id,scope,stage,
                    started_at,completed_at,duration_seconds,evidence_ref,delivery_identity
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (
                    sample.sample_id,
                    sample.feed_id,
                    sample.upstream_event_id,
                    sample.upstream_revision_id,
                    sample.scope,
                    sample.stage,
                    sample.started_at,
                    sample.completed_at,
                    sample.duration_seconds,
                    sample.evidence_ref,
                    sample.delivery_identity,
                ),
            )
            if inserted.rowcount == 0:
                concurrent = self._fetchone(
                    """SELECT * FROM feed_timing_sample
                         WHERE sample_id=%s OR (
                            feed_id=%s AND upstream_event_id=%s AND upstream_revision_id=%s
                            AND scope=%s AND stage=%s
                            AND delivery_identity IS NOT DISTINCT FROM %s
                         )""",
                    (
                        sample.sample_id,
                        sample.feed_id,
                        sample.upstream_event_id,
                        sample.upstream_revision_id,
                        sample.scope,
                        sample.stage,
                        sample.delivery_identity,
                    ),
                )
                if concurrent is not None and self._timing_from_row(concurrent) == sample:
                    return False
                raise ValueError("timing identity conflicts with concurrent immutable content")
        return True

    def feed_timing_samples(self, feed_id: str) -> list[FeedTimingSample]:
        return [
            self._timing_from_row(row)
            for row in self._fetchall(
                "SELECT * FROM feed_timing_sample WHERE feed_id=%s ORDER BY completed_at,sample_id",
                (feed_id,),
            )
        ]

    @staticmethod
    def _timing_from_row(row: dict[str, Any]) -> FeedTimingSample:
        return FeedTimingSample(
            sample_id=row["sample_id"],
            feed_id=row["feed_id"],
            upstream_event_id=row["upstream_event_id"],
            upstream_revision_id=row["upstream_revision_id"],
            scope=row["scope"],
            stage=row["stage"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            duration_seconds=row["duration_seconds"],
            evidence_ref=row["evidence_ref"],
            delivery_identity=row["delivery_identity"],
        )

    def append_feed_quality_report(self, report: FeedQualityReport) -> None:
        self._require_phase88_writer("phase88_watch_writer")
        prior = self._fetchone(
            "SELECT * FROM feed_quality_report WHERE report_id=%s", (report.report_id,)
        )
        if prior is not None:
            if self._quality_from_row(prior) == report:
                return
            raise ValueError("quality report id already has different immutable content")
        with self._write("watch"):
            self._conn.execute(
                """INSERT INTO feed_quality_report (
                    report_id,feed_id,scope,corpus_sha256,corpus_size,true_positive,
                    false_positive,abstained,false_positive_item_ids,recorded_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    report.report_id,
                    report.feed_id,
                    report.scope,
                    report.corpus_sha256,
                    report.corpus_size,
                    report.true_positive,
                    report.false_positive,
                    report.abstained,
                    Jsonb(list(report.false_positive_item_ids)),
                    report.recorded_at,
                ),
            )

    def feed_quality_reports(self, feed_id: str) -> list[FeedQualityReport]:
        return [
            self._quality_from_row(row)
            for row in self._fetchall(
                "SELECT * FROM feed_quality_report WHERE feed_id=%s ORDER BY recorded_at,report_id",
                (feed_id,),
            )
        ]

    @staticmethod
    def _quality_from_row(row: dict[str, Any]) -> FeedQualityReport:
        return FeedQualityReport(
            report_id=row["report_id"],
            feed_id=row["feed_id"],
            scope=row["scope"],
            corpus_sha256=row["corpus_sha256"],
            corpus_size=row["corpus_size"],
            true_positive=row["true_positive"],
            false_positive=row["false_positive"],
            abstained=row["abstained"],
            false_positive_item_ids=tuple(row["false_positive_item_ids"]),
            recorded_at=row["recorded_at"],
        )

    def begin_smtp_drill(self, attempt: SmtpDrillAttempt) -> SmtpDrillAttempt:
        self._require_phase88_writer("phase88_smtp_writer")
        prior = self._fetchone(
            "SELECT * FROM smtp_drill_attempt WHERE request_key_sha256=%s",
            (attempt.request_key_sha256,),
        )
        if prior is not None:
            existing = self._smtp_attempt_from_row(prior)
            if existing == attempt:
                return existing
            if existing.operator == attempt.operator and existing.recipient == attempt.recipient:
                return existing
            raise ValueError("SMTP drill request key already has different content")
        with self._write(attempt.operator):
            inserted = self._conn.execute(
                """INSERT INTO smtp_drill_attempt (
                    drill_id,request_key_sha256,request_fingerprint,operator,recipient,
                    payload_sha256,attempted_at,send_claim_sha256,send_lease_expires_at,is_test
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,TRUE)
                ON CONFLICT DO NOTHING""",
                (
                    attempt.drill_id,
                    attempt.request_key_sha256,
                    attempt.request_fingerprint,
                    attempt.operator,
                    attempt.recipient,
                    attempt.payload_sha256,
                    attempt.attempted_at,
                    attempt.send_claim_sha256,
                    attempt.send_lease_expires_at,
                ),
            )
            if inserted.rowcount == 0:
                concurrent = self._fetchone(
                    """SELECT * FROM smtp_drill_attempt
                         WHERE request_key_sha256=%s OR drill_id=%s""",
                    (attempt.request_key_sha256, attempt.drill_id),
                )
                if concurrent is None:
                    raise ValueError("SMTP drill attempt conflicted without durable evidence")
                existing = self._smtp_attempt_from_row(concurrent)
                if (
                    existing.operator == attempt.operator
                    and existing.recipient == attempt.recipient
                ):
                    return existing
                raise ValueError("SMTP drill request key already has different content")
        return attempt

    @contextmanager
    def smtp_drill_send_operation(self, drill_id: str, claim_token: str):
        """Fence reconciliation behind the live sender's attempt-row lock."""
        self._require_phase88_writer("phase88_smtp_writer")
        with self._write("operator"):
            attempt_row = self._fetchone(
                "SELECT * FROM smtp_drill_attempt WHERE drill_id=%s FOR UPDATE", (drill_id,)
            )
            if attempt_row is None:
                raise ValueError("SMTP send claim requires its durable attempt")
            attempt = self._smtp_attempt_from_row(attempt_row)
            if hashlib.sha256(claim_token.encode()).hexdigest() != attempt.send_claim_sha256:
                raise PermissionError("SMTP send claim token does not own this attempt")
            if (
                self._fetchone(
                    "SELECT result_id FROM smtp_drill_result WHERE drill_id=%s", (drill_id,)
                )
                is not None
            ):
                raise ValueError("SMTP drill is already terminal; refusing transport")
            if drill_id in self._smtp_drill_active_claims:
                raise RuntimeError("SMTP send operation is already active for this drill")
            self._conn.execute("SELECT set_config('mip.smtp_send_claim', %s, true)", (claim_token,))
            self._conn.execute("SELECT set_config('mip.smtp_send_drill', %s, true)", (drill_id,))
            self._smtp_drill_active_claims[drill_id] = claim_token
            try:
                yield cast("PostgresStore", self)
            finally:
                self._smtp_drill_active_claims.pop(drill_id, None)

    def finish_smtp_drill(
        self, result: SmtpDrillResult, *, send_claim_token: str | None = None
    ) -> SmtpDrillResult:
        self._require_phase88_writer("phase88_smtp_writer")
        with self._write(result.completed_by):
            attempt_row = self._fetchone(
                "SELECT * FROM smtp_drill_attempt WHERE drill_id=%s FOR UPDATE",
                (result.drill_id,),
            )
            if attempt_row is None:
                raise ValueError("SMTP drill result requires its durable attempt")
            attempt = self._smtp_attempt_from_row(attempt_row)
            prior = self._fetchone(
                "SELECT * FROM smtp_drill_result WHERE drill_id=%s", (result.drill_id,)
            )
            if prior is not None:
                existing = self._smtp_result_from_row(prior)
                if existing == result:
                    return existing
                raise ValueError("SMTP drill already has a different terminal result")
            if result.completed_at < attempt.attempted_at:
                raise ValueError("SMTP drill result cannot precede its durable attempt")
            if result.completed_by != attempt.operator:
                raise PermissionError("SMTP drill result must be completed by the attempt operator")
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
                if not result.attended_takeover:
                    database_clock = self._fetchone("SELECT statement_timestamp() AS database_now")
                    if database_clock is None:  # pragma: no cover - SELECT without FROM is total
                        raise RuntimeError("database clock query returned no row")
                    database_now = database_clock["database_now"]
                    if database_now < attempt.send_lease_expires_at:
                        raise PermissionError(
                            "SMTP send lease is still live; reconciliation refused"
                        )
            inserted = self._conn.execute(
                """INSERT INTO smtp_drill_result (
                    result_id,drill_id,status,completed_at,transport_message_id,failure_type,
                    completed_by,evidence_ref,evidence_checksum,completion_kind,attended_takeover
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (
                    result.result_id,
                    result.drill_id,
                    result.status,
                    result.completed_at,
                    result.transport_message_id,
                    result.failure_type,
                    result.completed_by,
                    result.evidence_ref,
                    result.evidence_checksum,
                    result.completion_kind,
                    result.attended_takeover,
                ),
            )
            if inserted.rowcount == 0:
                concurrent = self._fetchone(
                    "SELECT * FROM smtp_drill_result WHERE drill_id=%s", (result.drill_id,)
                )
                if concurrent is not None and self._smtp_result_from_row(concurrent) == result:
                    return result
                raise ValueError("SMTP drill already has a different terminal result")
        return result

    def smtp_drill_results(self) -> list[tuple[SmtpDrillAttempt, SmtpDrillResult | None]]:
        return [
            (
                self._smtp_attempt_from_row(row),
                self._smtp_result_from_row(row, prefix="result_")
                if row["result_result_id"]
                else None,
            )
            for row in self._fetchall(
                """SELECT attempt.*,
                          result.result_id AS result_result_id,
                          result.drill_id AS result_drill_id,
                          result.status AS result_status,
                          result.completed_at AS result_completed_at,
                          result.transport_message_id AS result_transport_message_id,
                          result.failure_type AS result_failure_type,
                          result.completed_by AS result_completed_by,
                          result.evidence_ref AS result_evidence_ref,
                          result.evidence_checksum AS result_evidence_checksum,
                          result.completion_kind AS result_completion_kind,
                          result.attended_takeover AS result_attended_takeover
                     FROM smtp_drill_attempt AS attempt
                     LEFT JOIN smtp_drill_result AS result
                       ON result.drill_id=attempt.drill_id
                     ORDER BY attempt.attempted_at, attempt.drill_id"""
            )
        ]

    @staticmethod
    def _smtp_attempt_from_row(row: dict[str, Any]) -> SmtpDrillAttempt:
        return SmtpDrillAttempt(
            drill_id=row["drill_id"],
            request_key_sha256=row["request_key_sha256"],
            request_fingerprint=row["request_fingerprint"],
            operator=row["operator"],
            recipient=row["recipient"],
            payload_sha256=row["payload_sha256"],
            attempted_at=row["attempted_at"],
            send_claim_sha256=row["send_claim_sha256"],
            send_lease_expires_at=row["send_lease_expires_at"],
            is_test=row["is_test"],
        )

    @staticmethod
    def _smtp_result_from_row(row: dict[str, Any], *, prefix: str = "") -> SmtpDrillResult:
        return SmtpDrillResult(
            result_id=row[f"{prefix}result_id"],
            drill_id=row[f"{prefix}drill_id"],
            status=row[f"{prefix}status"],
            completed_at=row[f"{prefix}completed_at"],
            transport_message_id=row[f"{prefix}transport_message_id"],
            failure_type=row[f"{prefix}failure_type"],
            completed_by=row[f"{prefix}completed_by"],
            evidence_ref=row[f"{prefix}evidence_ref"],
            evidence_checksum=row[f"{prefix}evidence_checksum"],
            completion_kind=row[f"{prefix}completion_kind"],
            attended_takeover=row[f"{prefix}attended_takeover"],
        )

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], IndexStamp | None]:
        rows = [
            AnchorIndexRow(
                person_id=PersonId(row["person_id"]),
                household_id=row["household_id"],
                anchor_kind=row["anchor_kind"],
                value_normalized=row["value_normalized"],
                geo=(row["geo_lat"], row["geo_lon"])
                if row["geo_lat"] is not None and row["geo_lon"] is not None
                else None,
                as_of=row["as_of"],
                confirmed_at=row["confirmed_at"],
            )
            for row in self._fetchall("SELECT * FROM anchor_index ORDER BY person_id")
        ]
        stamp_row = self._fetchone("SELECT * FROM anchor_index_stamp WHERE only_row")
        stamp = (
            None
            if stamp_row is None
            else IndexStamp(
                built_at=stamp_row["built_at"],
                folio_count=stamp_row["folio_count"],
                anchor_count=stamp_row["anchor_count"],
            )
        )
        return rows, stamp
