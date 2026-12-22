"""Watch events and the anchor-index contract (Architecture C.15).

``watch`` owns the nightly anchor build and anchor semantics; ``fastlane`` is a dumb
read-only consumer that refuses a stale index (>48h) and healthchecks. Freezing the table
in v1 is what lets both build against it (Architecture E.14).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from email.message import EmailMessage
from math import asin, cos, radians, sin, sqrt
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import (
    AnchorKind,
    EventKind,
    FastlaneProcessingState,
    MatchState,
    MonitorRoute,
    Sensitivity,
    TimeBasis,
)
from .ids import (
    EventId,
    HitId,
    HouseholdId,
    MatchId,
    Money,
    PersonId,
    ProfileId,
    RetrievalCallId,
    RunId,
)
from .research import ResearchSeed

#: fastlane refuses an index older than this and raises an operator alert. Staleness is
#: never a rebuild trigger — watch owns rebuilds (Architecture C.15).
ANCHOR_INDEX_MAX_AGE_HOURS = 48

SMTP_DRILL_SUBJECT = "[MIP MEMBER FOLLOWER SIGNAL SMTP DRILL — TEST ONLY]"
SMTP_DRILL_HEADER = "X-MIP-Member-Follower-Signal-Drill"
SMTP_DRILL_HEADER_VALUE = "TEST-ONLY"
#: The exact Phase 8.8 blank-character policy, shared conceptually with the baseline.
#: It is intentionally explicit rather than inheriting a Python/PostgreSQL runtime default.
PHASE88_WHITESPACE = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)

#: Closed URL scheme for the current-provider monitor's own watch-feed instance.
MONITOR_URL_SCHEME = "monitor"

#: The only evidence keys the monitor may attach to an unchanged ``WatchEvent``.  The
#: monitor normalizer owns values; digest consumers may rely on these names remaining fixed.
MONITOR_EVIDENCE_KEYS = frozenset(
    {
        "published_at",
        "first_seen_at",
        "time_basis",
        "age_label",
        "development_class",
        "route",
        "run_id",
        "source_title",
        "source_url",
        "source_date",
    }
)


class FeedRevisionError(ValueError):
    """Typed recorded-revision graph refusal."""


class FeedRevisionConflict(FeedRevisionError):
    """An immutable revision identity was reused with different source content."""


class FeedRevisionMissingParent(FeedRevisionError):
    """A child arrived before its exact parent revision."""


class FeedRevisionFork(FeedRevisionError):
    """A second root or child would make current truth ambiguous."""


class IncompleteRecordedReplay(FeedRevisionError):
    """The bounded replay could not form complete single-head chains."""


class SmtpDefinitiveRejection(RuntimeError):
    """The SMTP peer definitively refused the message before accepting it."""


def phase88_nonblank(value: str) -> bool:
    """Return whether ``value`` contains a character outside the frozen whitespace set."""
    return bool(value.strip(PHASE88_WHITESPACE))


def _require_nonblank(**values: str | None) -> None:
    for name, value in values.items():
        if value is not None and not phase88_nonblank(value):
            raise ValueError(f"{name.replace('_', ' ')} must be non-empty")


class AnchorIndexRow(BaseModel):
    """Anchors carry ``as_of`` and re-confirmation dates because anchor drift is R4/
    fastlane's characteristic failure (F6.3)."""

    model_config = ConfigDict(extra="forbid")

    person_id: PersonId
    #: The folio is a household, not a person (F6.3).  It remains optional only so
    #: pre-Phase-5 persisted index rows can be read while the next rebuild repopulates it.
    household_id: HouseholdId | None = None
    anchor_kind: AnchorKind
    value_normalized: str
    geo: tuple[float, float] | None = None
    as_of: date | None = None
    confirmed_at: date | None = None
    # Stale anchors remain visible but are excluded from R4 hints (F6.3).
    stale: bool = False


class IndexStamp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    built_at: datetime
    folio_count: int = 0
    anchor_count: int = 0


class IncidentLocation(BaseModel):
    """A coordinate-bearing incident location supplied by a trusted feed adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    label: str = ""


class RawHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hit_id: HitId
    feed_id: str
    url: str
    title: str = ""
    body_snippet: str = ""
    published_at: datetime | None = None
    fetched_at: datetime | None = None
    #: Structured feed/adaptor location. Municipality text alone is deliberately not enough
    #: for a priority signal push; it must be a deterministic geographic association (F6.4).
    incident_location: IncidentLocation | None = None
    #: Retired classifier field; column and checksum input retained for historical reads.
    dnt_class: bool = False
    dedupe_hash: str
    #: Source-stable identities. Legacy adapters may omit these; certified replays may not.
    upstream_event_id: str | None = None
    upstream_revision_id: str | None = None
    operation: Literal["upsert", "correction", "deletion"] = "upsert"


class FeedCertificationPack(BaseModel):
    """Immutable source-backed facts for one exact feed revision.

    A recorded fixture pack is useful engineering evidence, but deliberately cannot claim live
    approval. Live packs require all contract fields and affirmative automated-access permission.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    certification_id: str = Field(min_length=1)
    feed_id: str = Field(min_length=1)
    capability_kind: Literal["watch_feed", "incident_feed"]
    scope: Literal["recorded_fixture", "live"]
    revision: int = Field(ge=1)
    capture_provenance_ref: str = Field(min_length=1)
    capture_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    automated_access: Literal["fixture_only", "unknown", "permitted", "prohibited"]
    permitted_use_ref: str = Field(min_length=1)
    transport: str = Field(min_length=1)
    cadence_seconds: int | None = Field(default=None, ge=1)
    latency_semantics: str = Field(min_length=1)
    event_identity_fields: tuple[str, ...] = Field(min_length=1)
    revision_identity_fields: tuple[str, ...] = Field(min_length=1)
    correction_semantics: str = Field(min_length=1)
    deletion_semantics: str = Field(min_length=1)
    geography_fields: tuple[str, ...] = ()
    entity_fields: tuple[str, ...] = ()
    retention_days: int | None = Field(default=None, ge=1)
    outage_semantics: str = Field(min_length=1)
    reviewed_by: str = Field(min_length=1)
    review_evidence_ref: str = Field(min_length=1)
    reviewed_at: datetime

    @model_validator(mode="after")
    def _live_pack_is_complete(self) -> FeedCertificationPack:
        _require_nonblank(
            certification_id=self.certification_id,
            feed_id=self.feed_id,
            capture_provenance_ref=self.capture_provenance_ref,
            permitted_use_ref=self.permitted_use_ref,
            transport=self.transport,
            latency_semantics=self.latency_semantics,
            correction_semantics=self.correction_semantics,
            deletion_semantics=self.deletion_semantics,
            outage_semantics=self.outage_semantics,
            reviewed_by=self.reviewed_by,
            review_evidence_ref=self.review_evidence_ref,
        )
        if self.reviewed_at.tzinfo is None:
            raise ValueError("certification review time must be timezone-aware")
        if len(set(self.event_identity_fields)) != len(self.event_identity_fields) or any(
            not phase88_nonblank(value) for value in self.event_identity_fields
        ):
            raise ValueError("event identity fields must be unique and non-empty")
        if len(set(self.revision_identity_fields)) != len(self.revision_identity_fields) or any(
            not phase88_nonblank(value) for value in self.revision_identity_fields
        ):
            raise ValueError("revision identity fields must be unique and non-empty")
        for field_name, values in (
            ("geographic", self.geography_fields),
            ("entity", self.entity_fields),
        ):
            if any(not phase88_nonblank(value) for value in values) or len(set(values)) != len(
                values
            ):
                raise ValueError(f"{field_name} fields must be unique and non-empty")
        if self.scope == "recorded_fixture" and self.automated_access != "fixture_only":
            raise ValueError("recorded fixture certification must remain fixture_only")
        if self.scope == "live":
            if self.automated_access != "permitted":
                raise ValueError("live certification requires affirmative automated access")
            if self.cadence_seconds is None or self.retention_days is None:
                raise ValueError("live certification requires source-backed cadence and retention")
            if not self.geography_fields or not self.entity_fields:
                raise ValueError(
                    "live certification requires geographic and entity field contracts"
                )
        return self

    def content_checksum(self) -> str:
        payload = _postgres_json_array(
            [
                self.certification_id,
                self.feed_id,
                self.capability_kind,
                self.scope,
                self.revision,
                self.capture_provenance_ref,
                self.capture_sha256,
                self.automated_access,
                self.permitted_use_ref,
                self.transport,
                self.cadence_seconds,
                self.latency_semantics,
                list(self.event_identity_fields),
                list(self.revision_identity_fields),
                self.correction_semantics,
                self.deletion_semantics,
                list(self.geography_fields),
                list(self.entity_fields),
                self.retention_days,
                self.outage_semantics,
                self.reviewed_by,
                self.review_evidence_ref,
                _postgres_timestamp(self.reviewed_at),
            ]
        )
        return hashlib.sha256(payload.encode()).hexdigest()


class RecordedFeedObservation(BaseModel):
    """One bounded, stable recorded-feed event revision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    observation_id: str = Field(min_length=1)
    replay_id: str = Field(min_length=1)
    feed_id: str = Field(min_length=1)
    upstream_event_id: str = Field(min_length=1)
    upstream_revision_id: str = Field(min_length=1)
    operation: Literal["upsert", "correction", "deletion"]
    supersedes_revision_id: str | None = None
    published_at: datetime
    available_at: datetime
    captured_at: datetime
    source_url: str = Field(min_length=1)
    title: str = Field(default="", max_length=2048)
    body_snippet: str = Field(default="", max_length=8192)
    incident_location: IncidentLocation | None = None
    dnt_class: bool = False
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def _shape(self) -> RecordedFeedObservation:
        _require_nonblank(
            observation_id=self.observation_id,
            replay_id=self.replay_id,
            feed_id=self.feed_id,
            upstream_event_id=self.upstream_event_id,
            upstream_revision_id=self.upstream_revision_id,
            source_url=self.source_url,
        )
        for value in (self.published_at, self.available_at, self.captured_at):
            if value.tzinfo is None:
                raise ValueError("recorded feed timestamps must be timezone-aware")
        if self.available_at < self.published_at or self.captured_at < self.available_at:
            raise ValueError(
                "recorded feed time order must be publication <= availability <= capture"
            )
        if self.operation in {"correction", "deletion"} and not self.supersedes_revision_id:
            raise ValueError("a correction or deletion must name its parent revision")
        if self.operation == "upsert" and self.supersedes_revision_id is not None:
            raise ValueError("only a root upsert has no parent revision")
        if self.supersedes_revision_id == self.upstream_revision_id:
            raise ValueError("a revision cannot supersede itself")
        if self.operation == "deletion" and (
            self.title or self.body_snippet or self.incident_location
        ):
            raise ValueError("a deletion is a content-free tombstone")
        if self.content_sha256 != recorded_observation_checksum(self):
            raise ValueError(
                "recorded observation content checksum does not match its exact payload"
            )
        if self.observation_id != recorded_observation_id(self):
            raise ValueError("recorded observation id must bind replay, revision, and capture time")
        return self

    def identity_key(self) -> tuple[str, str, str]:
        return self.feed_id, self.upstream_event_id, self.upstream_revision_id


def recorded_observation_checksum(row: RecordedFeedObservation | dict[str, object]) -> str:
    values = row.model_dump(mode="python") if isinstance(row, BaseModel) else row
    location = values.get("incident_location")
    if isinstance(location, BaseModel):
        location = location.model_dump(mode="python")
    location_values = (
        None
        if location is None
        else [location["latitude"], location["longitude"], location.get("label", "")]  # type: ignore[index,union-attr]
    )
    published_at = values["published_at"]
    available_at = values["available_at"]
    if not isinstance(published_at, datetime) or not isinstance(available_at, datetime):
        raise ValueError("recorded observation checksum requires datetime source timestamps")
    payload = _postgres_json_array(
        [
            values["feed_id"],
            values["upstream_event_id"],
            values["upstream_revision_id"],
            values["operation"],
            values.get("supersedes_revision_id"),
            _postgres_timestamp(published_at),
            _postgres_timestamp(available_at),
            values["source_url"],
            values.get("title", ""),
            values.get("body_snippet", ""),
            location_values,
            values.get("dnt_class", False),
        ]
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _postgres_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("checksum timestamp must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _postgres_json_array(values: list[object]) -> str:
    """Match PostgreSQL ``jsonb_build_array(... )::text`` for the bounded scalar payload."""
    return json.dumps(values, ensure_ascii=False, separators=(", ", ": "))


def recorded_observation_id(row: RecordedFeedObservation | dict[str, object]) -> str:
    values = row.model_dump(mode="python") if isinstance(row, BaseModel) else row
    captured = values["captured_at"]
    if not isinstance(captured, datetime) or captured.tzinfo is None:
        raise ValueError("recorded observation id requires an aware capture time")
    stamp = captured.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    identity = (
        "\x1f".join(
            str(values[key])
            for key in ("replay_id", "feed_id", "upstream_event_id", "upstream_revision_id")
        )
        + f"\x1f{stamp}"
    )
    return (
        f"feed-observation-{hashlib.md5(identity.encode(), usedforsecurity=False).hexdigest()[:24]}"
    )


class FeedTimingSample(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sample_id: str = Field(min_length=1)
    feed_id: str = Field(min_length=1)
    upstream_event_id: str = Field(min_length=1)
    upstream_revision_id: str = Field(min_length=1)
    scope: Literal["recorded_fixture", "live"]
    stage: Literal["source_lag", "matching", "smtp_acceptance", "heartbeat"]
    started_at: datetime | None = None
    completed_at: datetime
    duration_seconds: float | None = Field(default=None, ge=0)
    evidence_ref: str = Field(min_length=1)
    delivery_identity: str | None = None

    @model_validator(mode="after")
    def _interval(self) -> FeedTimingSample:
        _require_nonblank(
            sample_id=self.sample_id,
            feed_id=self.feed_id,
            upstream_event_id=self.upstream_event_id,
            upstream_revision_id=self.upstream_revision_id,
            evidence_ref=self.evidence_ref,
            delivery_identity=self.delivery_identity,
        )
        if self.completed_at.tzinfo is None or (
            self.started_at is not None and self.started_at.tzinfo is None
        ):
            raise ValueError("timing sample timestamps must be timezone-aware")
        if self.stage == "heartbeat":
            if (
                self.started_at is not None
                or self.duration_seconds is not None
                or self.delivery_identity is not None
            ):
                raise ValueError("a heartbeat is an observation, not a duration")
            return self
        if self.stage == "smtp_acceptance" and self.delivery_identity is None:
            raise ValueError("SMTP acceptance timing requires an exact delivery identity")
        if self.stage != "smtp_acceptance" and self.delivery_identity is not None:
            raise ValueError("only SMTP acceptance timing has a delivery identity")
        if self.started_at is None or self.completed_at < self.started_at:
            raise ValueError("timed stages require a non-negative exact interval")
        exact = (self.completed_at - self.started_at).total_seconds()
        if self.duration_seconds is None or abs(self.duration_seconds - exact) > 1e-6:
            raise ValueError("duration_seconds must equal the exact timestamp interval")
        return self


class FeedQualityReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    report_id: str = Field(min_length=1)
    feed_id: str = Field(min_length=1)
    scope: Literal["recorded_fixture", "live"]
    corpus_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    corpus_size: int = Field(ge=1)
    true_positive: int = Field(ge=0)
    false_positive: int = Field(ge=0)
    abstained: int = Field(ge=0)
    false_positive_item_ids: tuple[str, ...] = ()
    recorded_at: datetime

    @model_validator(mode="after")
    def _counts(self) -> FeedQualityReport:
        _require_nonblank(report_id=self.report_id, feed_id=self.feed_id)
        if self.recorded_at.tzinfo is None:
            raise ValueError("quality report timestamp must be timezone-aware")
        if self.true_positive + self.false_positive + self.abstained != self.corpus_size:
            raise ValueError("quality counts must partition the exact corpus")
        if len(self.false_positive_item_ids) != self.false_positive:
            raise ValueError("every false positive needs an explicit review-corpus id")
        if len(set(self.false_positive_item_ids)) != len(self.false_positive_item_ids) or any(
            not phase88_nonblank(value) for value in self.false_positive_item_ids
        ):
            raise ValueError("false-positive review ids must be unique and non-empty")
        return self

    @property
    def precision(self) -> float:
        denominator = self.true_positive + self.false_positive
        return self.true_positive / denominator if denominator else 0.0

    @property
    def abstention_rate(self) -> float:
        return self.abstained / self.corpus_size


class SmtpDrillAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    drill_id: str = Field(min_length=1)
    request_key_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    operator: str = Field(min_length=1)
    recipient: str = Field(min_length=1)
    payload_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    attempted_at: datetime
    send_claim_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    send_lease_expires_at: datetime
    is_test: Literal[True] = True

    @model_validator(mode="after")
    def _binding(self) -> SmtpDrillAttempt:
        _require_nonblank(
            drill_id=self.drill_id,
            operator=self.operator,
            recipient=self.recipient,
        )
        if self.attempted_at.tzinfo is None or self.send_lease_expires_at.tzinfo is None:
            raise ValueError("SMTP drill attempt and lease times must be timezone-aware")
        if self.send_lease_expires_at <= self.attempted_at:
            raise ValueError("SMTP drill send lease must expire after its attempt")
        expected = smtp_drill_request_fingerprint(
            request_key_sha256=self.request_key_sha256,
            operator=self.operator,
            recipient=self.recipient,
            payload_sha256=self.payload_sha256,
        )
        if self.request_fingerprint != expected:
            raise ValueError(
                "SMTP drill fingerprint must bind request key, actor, recipient, and payload"
            )
        return self


def smtp_drill_request_fingerprint(
    *, request_key_sha256: str, operator: str, recipient: str, payload_sha256: str
) -> str:
    value = f"{request_key_sha256}\x1f{operator}\x1f{recipient}\x1f{payload_sha256}"
    first = hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()
    second = hashlib.md5(f"phase8.8{value}".encode(), usedforsecurity=False).hexdigest()
    return first + second


class SmtpDrillResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    result_id: str = Field(min_length=1)
    drill_id: str = Field(min_length=1)
    status: Literal["accepted", "rejected"]
    completed_at: datetime
    transport_message_id: str | None = None
    failure_type: str = ""
    completed_by: str = Field(min_length=1)
    evidence_ref: str = Field(min_length=1)
    evidence_checksum: str = Field(pattern=r"^[a-f0-9]{64}$")
    completion_kind: Literal["sender", "reconciliation"]
    attended_takeover: bool = False

    @model_validator(mode="after")
    def _terminal_shape(self) -> SmtpDrillResult:
        _require_nonblank(
            result_id=self.result_id,
            drill_id=self.drill_id,
            completed_by=self.completed_by,
            evidence_ref=self.evidence_ref,
        )
        if self.completed_at.tzinfo is None:
            raise ValueError("SMTP drill result timestamp must be timezone-aware")
        if self.status == "accepted" and (not self.transport_message_id or self.failure_type):
            raise ValueError("accepted drill requires only a transport message id")
        if self.status == "rejected" and (not self.failure_type or self.transport_message_id):
            raise ValueError("rejected drill requires only a stable failure type")
        if self.transport_message_id is not None and not phase88_nonblank(
            self.transport_message_id
        ):
            raise ValueError("transport message id must be non-empty")
        if self.failure_type and not phase88_nonblank(self.failure_type):
            raise ValueError("failure type must be non-empty")
        if self.completion_kind == "sender" and self.attended_takeover:
            raise ValueError("sender completion cannot be an attended takeover")
        return self


def smtp_drill_body(*, drill_id: str, attempted_at: datetime) -> str:
    if not phase88_nonblank(drill_id) or attempted_at.tzinfo is None:
        raise ValueError("SMTP drill requires a non-empty id and timezone-aware attempt time")
    return "\n".join(
        (
            "TEST ONLY — MEMBERSHIP INTELLIGENCE MEMBER FOLLOWER SIGNAL SMTP DRILL",
            "",
            "This fixed operator test contains no member, prospect, household, claim,",
            "event, match, source, dossier, digest, or outreach data.",
            "It tests SMTP acceptance only. It does not activate a feed or delivery flow.",
            "SMTP acceptance does not prove inbox arrival, reading, or an operational SLA.",
            "",
            f"drill_id: {drill_id}",
            f"attempted_at: {attempted_at.isoformat(timespec='seconds')}",
        )
    )


def validate_smtp_drill_message(
    message: EmailMessage,
    *,
    from_address: str,
    recipient: str,
    drill_id: str,
    attempted_at: datetime,
) -> str:
    """Refuse any drift from the one canonical, subject-free drill message."""
    expected_headers = {
        "From": from_address,
        "To": recipient,
        "Subject": SMTP_DRILL_SUBJECT,
        SMTP_DRILL_HEADER: SMTP_DRILL_HEADER_VALUE,
        "X-MIP-Drill-ID": drill_id,
    }
    for name, expected in expected_headers.items():
        if message.get(name) != expected or len(message.get_all(name, [])) != 1:
            raise ValueError(f"SMTP drill message has invalid {name} header")
    if message.get("Cc") is not None or message.get("Bcc") is not None:
        raise ValueError("SMTP drill message cannot contain Cc or Bcc recipients")
    allowed = {
        "from",
        "to",
        "subject",
        SMTP_DRILL_HEADER.casefold(),
        "x-mip-drill-id",
        "message-id",
        "content-type",
        "content-transfer-encoding",
        "mime-version",
    }
    if any(name.casefold() not in allowed for name in message):
        raise ValueError("SMTP drill message contains an unexpected header")
    message_id = message.get("Message-ID")
    if (
        message_id is None
        or not phase88_nonblank(message_id)
        or len(message.get_all("Message-ID", [])) != 1
    ):
        raise ValueError("SMTP drill message requires one transport message id")
    if message.get_content_type() != "text/plain" or message.is_multipart():
        raise ValueError("SMTP drill message must be one plain-text part")
    expected_body = smtp_drill_body(drill_id=drill_id, attempted_at=attempted_at) + "\n"
    if message.get_content() != expected_body:
        raise ValueError("SMTP drill message body does not match the canonical TEST ONLY payload")
    canonical = json.dumps(
        [*expected_headers.items(), ["Message-ID", message_id], ["body", expected_body]],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class FastlaneProcessingClaim(BaseModel):
    """An atomic, leased claim to process one already-recorded incident."""

    model_config = ConfigDict(extra="forbid")

    dedupe_hash: str
    state: FastlaneProcessingState
    claim_token: str | None = None
    lease_until: datetime | None = None
    reason: str = ""
    updated_at: datetime


class Match(BaseModel):
    model_config = ConfigDict(extra="forbid")

    match_id: MatchId
    hit_id: HitId
    person_id: PersonId
    household_id: HouseholdId | None = None
    score: float
    anchors_hit: list[AnchorKind] = Field(default_factory=list)
    state: MatchState = MatchState.possible
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None


class WatchOperatorItem(BaseModel):
    """A possible match with only the timestamp needed for operator-triage ageing."""

    model_config = ConfigDict(extra="forbid")

    match: Match
    seen_at: datetime | None = None


class WatchEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: EventId | None = None
    person_id: PersonId
    match_id: MatchId | None = None
    kind: EventKind
    sensitivity: Sensitivity = Sensitivity.none
    occurred_at: datetime
    summary: str
    evidence: dict[str, str] = Field(default_factory=dict)


class DaemonHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    healthy: bool
    last_poll_at: datetime | None = None
    index_stamp: IndexStamp | None = None
    detail: str = ""


class FastlaneHealthRecord(BaseModel):
    """Fastlane-owned operational state; it is not an outcomes tuning dial."""

    model_config = ConfigDict(extra="forbid")

    last_heartbeat_at: datetime | None = None
    last_sla_breach_at: datetime | None = None
    last_sla_breach_reason: str = ""
    last_push_latency_seconds: float | None = Field(default=None, ge=0)


class MonitorSubject(BaseModel):
    """The confirmed subject and narrow seed available to one monitor probe."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    seed: ResearchSeed
    anchor_kinds: tuple[AnchorKind, ...]

    @model_validator(mode="after")
    def _anchors_are_distinct(self) -> MonitorSubject:
        if len(set(self.anchor_kinds)) != len(self.anchor_kinds):
            raise ValueError("monitor subject anchor kinds must be distinct")
        return self


class MonitorObservation(BaseModel):
    """One source-backed candidate observation returned by a monitor probe."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    feed_id: str = Field(min_length=1)
    route: MonitorRoute
    household_id: HouseholdId
    url: str = Field(min_length=1)
    source_title: str = Field(min_length=1)
    text: str = Field(min_length=1)
    published_at: datetime | None = None
    time_basis: TimeBasis
    first_seen_at: datetime
    run_id: RunId | None = None
    retrieval_call_id: RetrievalCallId | None = None

    @model_validator(mode="after")
    def _time_is_honest(self) -> MonitorObservation:
        if self.first_seen_at.tzinfo is None:
            raise ValueError("monitor first_seen_at must be timezone-aware")
        if self.published_at is None:
            if self.time_basis is not TimeBasis.first_seen_only:
                raise ValueError("a dated monitor observation requires published_at")
            return self
        if self.published_at.tzinfo is None:
            raise ValueError("monitor published_at must be timezone-aware")
        if self.published_at > datetime.now(UTC):
            raise ValueError("monitor published_at cannot be in the future")
        if self.published_at > self.first_seen_at:
            raise ValueError("monitor published_at cannot be after first_seen_at")
        if self.time_basis is TimeBasis.first_seen_only:
            raise ValueError("first_seen_only observations cannot carry published_at")
        return self


class MonitorProbeResult(BaseModel):
    """A successful monitor probe and its attributable receipts and cost."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject: MonitorSubject
    observations: tuple[MonitorObservation, ...] = ()
    receipt_refs: tuple[str, ...] = ()
    cost: Money = Decimal(0)

    @model_validator(mode="after")
    def _result_is_accountable(self) -> MonitorProbeResult:
        if not self.cost.is_finite() or self.cost < 0:
            raise ValueError("monitor probe cost must be finite and non-negative")
        if any(not phase88_nonblank(ref) for ref in self.receipt_refs):
            raise ValueError("monitor probe receipt refs must be non-empty")
        return self


class MonitorProbeFailure(Exception):
    """A probe's classified failure, deliberately without an upstream message."""

    def __init__(self, subject: MonitorSubject, error_class: str, retryable: bool) -> None:
        if not phase88_nonblank(error_class):
            raise ValueError("monitor probe failure error_class must be non-empty")
        self.subject = subject
        self.error_class = error_class
        self.retryable = retryable
        super().__init__(error_class)


@runtime_checkable
class MonitorProbe(Protocol):
    """A current-provider monitor factory's probe surface."""

    def probe(self, subject: MonitorSubject, *, now: datetime) -> MonitorProbeResult:
        """Return a classified result or raise :class:`MonitorProbeFailure`."""
        ...


class MonitorRoutePolicy(BaseModel):
    """The recorded route selection consumed by a monitor cycle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    route: MonitorRoute
    policy_version: str = Field(min_length=1)
    recorded_by: str = Field(min_length=1)
    evidence_ref: str = Field(min_length=1)

    @model_validator(mode="after")
    def _references_are_nonblank(self) -> MonitorRoutePolicy:
        _require_nonblank(
            policy_version=self.policy_version,
            recorded_by=self.recorded_by,
            evidence_ref=self.evidence_ref,
        )
        return self


class MonitorCycleReceipt(BaseModel):
    """Durable accounting for one monitor cycle, including non-event dispositions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cycle_id: str = Field(min_length=1)
    feed_id: str = Field(min_length=1)
    route: MonitorRoute
    policy_version: str = Field(min_length=1)
    started_at: datetime
    completed_at: datetime | None = None
    capability_state: str = Field(min_length=1)
    subjects_due: int = Field(ge=0)
    subjects_probed: int = Field(ge=0)
    probes_failed: int = Field(ge=0)
    observations: int = Field(ge=0)
    raw_hits_new: int = Field(ge=0)
    raw_hits_duplicate: int = Field(ge=0)
    repeats: int = Field(ge=0)
    refused_subject_binding: int = Field(ge=0)
    unmatched: int = Field(ge=0)
    events_ordinary: int = Field(ge=0)
    events_urgent: int = Field(ge=0)
    cost: Money = Decimal(0)
    failure_classes: dict[str, int] = Field(default_factory=dict)
    outage: bool = False
    run_ids: tuple[RunId, ...] = ()

    @model_validator(mode="after")
    def _receipt_is_consistent(self) -> MonitorCycleReceipt:
        _require_nonblank(
            cycle_id=self.cycle_id,
            feed_id=self.feed_id,
            policy_version=self.policy_version,
            capability_state=self.capability_state,
        )
        if self.started_at.tzinfo is None or (
            self.completed_at is not None and self.completed_at.tzinfo is None
        ):
            raise ValueError("monitor cycle timestamps must be timezone-aware")
        if self.completed_at is not None and self.completed_at < self.started_at:
            raise ValueError("monitor cycle completion cannot precede its start")
        if not self.cost.is_finite() or self.cost < 0:
            raise ValueError("monitor cycle cost must be finite and non-negative")
        if self.raw_hits_new + self.raw_hits_duplicate != self.observations:
            raise ValueError("monitor raw hit counts must equal observations")
        if any(
            not phase88_nonblank(name) or count < 0 for name, count in self.failure_classes.items()
        ):
            raise ValueError("monitor failure classes must be non-empty with non-negative counts")
        if len(set(self.run_ids)) != len(self.run_ids):
            raise ValueError("monitor cycle run ids must be distinct")
        return self


class MonitorSubjectResultCheckpoint(BaseModel):
    """Immutable accounting for one subject completed inside a monitor cycle.

    The cycle receipt is written only when the whole bounded cycle completes.  This row is
    therefore the recovery source for every subject whose cadence schedule already marks it
    complete when a process resumes after a crash.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    cycle_id: str = Field(min_length=1)
    feed_id: str = Field(min_length=1)
    household_id: HouseholdId
    completed_at: datetime
    probe_succeeded: bool
    observations: int = Field(ge=0)
    raw_hits_new: int = Field(ge=0)
    raw_hits_duplicate: int = Field(ge=0)
    repeats: int = Field(ge=0)
    refused_subject_binding: int = Field(ge=0)
    unmatched: int = Field(ge=0)
    events_ordinary: int = Field(ge=0)
    events_urgent: int = Field(ge=0)
    cost: Money = Decimal(0)
    failure_class: str | None = None
    run_ids: tuple[RunId, ...] = ()

    @model_validator(mode="after")
    def _checkpoint_is_consistent(self) -> MonitorSubjectResultCheckpoint:
        _require_nonblank(
            cycle_id=self.cycle_id,
            feed_id=self.feed_id,
            failure_class=self.failure_class,
        )
        if self.completed_at.tzinfo is None:
            raise ValueError("monitor subject checkpoint timestamp must be timezone-aware")
        if not self.cost.is_finite() or self.cost < 0:
            raise ValueError("monitor subject checkpoint cost must be finite and non-negative")
        if self.raw_hits_new + self.raw_hits_duplicate != self.observations:
            raise ValueError("monitor subject checkpoint raw-hit counts must equal observations")
        if self.probe_succeeded == (self.failure_class is not None):
            raise ValueError("monitor subject checkpoint success must be the inverse of failure")
        if len(set(self.run_ids)) != len(self.run_ids):
            raise ValueError("monitor subject checkpoint run ids must be distinct")
        return self


class MonitorSubjectSchedule(BaseModel):
    """Per-household monitor cadence and failure-backoff state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    feed_id: str = Field(min_length=1)
    household_id: HouseholdId
    last_probe_at: datetime | None = None
    next_due_at: datetime
    consecutive_failures: int = Field(ge=0)
    backoff_until: datetime | None = None
    last_cycle_id: str | None = None
    eligibility: str = Field(min_length=1)
    updated_at: datetime

    @model_validator(mode="after")
    def _schedule_times_are_aware(self) -> MonitorSubjectSchedule:
        _require_nonblank(
            feed_id=self.feed_id, last_cycle_id=self.last_cycle_id, eligibility=self.eligibility
        )
        for value in (self.last_probe_at, self.next_due_at, self.backoff_until, self.updated_at):
            if value is not None and value.tzinfo is None:
                raise ValueError("monitor schedule timestamps must be timezone-aware")
        return self


def anchor_is_stale(row: AnchorIndexRow, *, on: date, reconfirm_days: int) -> bool:
    """Policy-bound freshness, recomputed by every matching consumer (F3)."""
    if row.confirmed_at is None:
        return True
    return (on - row.confirmed_at).days > reconfirm_days


def token_sequence_match(anchor_value: str, text: str) -> bool:
    """Match normalized anchor tokens as a contiguous sequence, never a substring."""
    anchor = tuple(token for token in anchor_value.casefold().split() if token)
    haystack = tuple(re.findall(r"[a-z0-9]+", text.casefold()))
    if not anchor or len(anchor) > len(haystack):
        return False
    return any(haystack[start : start + len(anchor)] == anchor for start in range(len(haystack)))


def location_associates(
    anchor_geo: tuple[float, float] | None,
    incident: IncidentLocation | None,
    *,
    max_distance_meters: float,
) -> bool:
    """Conservative great-circle association used only with a structured incident point."""
    if anchor_geo is None or incident is None:
        return False
    lat1, lon1 = map(radians, anchor_geo)
    lat2, lon2 = radians(incident.latitude), radians(incident.longitude)
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6_371_000 * 2 * asin(sqrt(a)) <= max_distance_meters


@runtime_checkable
class FeedPoller(Protocol):
    """A config-named poller with its network transport injected."""

    def poll(self) -> list[RawHit]: ...


__all__ = [
    "ANCHOR_INDEX_MAX_AGE_HOURS",
    "AnchorIndexRow",
    "FastlaneProcessingClaim",
    "FastlaneHealthRecord",
    "MonitorCycleReceipt",
    "MonitorObservation",
    "MonitorProbe",
    "MonitorProbeFailure",
    "MonitorProbeResult",
    "MonitorRoutePolicy",
    "MonitorSubject",
    "MonitorSubjectSchedule",
    "DaemonHealth",
    "FeedPoller",
    "IndexStamp",
    "IncidentLocation",
    "Match",
    "RawHit",
    "WatchOperatorItem",
    "WatchEvent",
    "FeedCertificationPack",
    "RecordedFeedObservation",
    "FeedTimingSample",
    "FeedQualityReport",
    "SmtpDrillAttempt",
    "SmtpDrillResult",
    "SmtpDefinitiveRejection",
    "SMTP_DRILL_HEADER",
    "SMTP_DRILL_HEADER_VALUE",
    "SMTP_DRILL_SUBJECT",
    "PHASE88_WHITESPACE",
    "MONITOR_URL_SCHEME",
    "MONITOR_EVIDENCE_KEYS",
    "FeedRevisionError",
    "FeedRevisionConflict",
    "FeedRevisionMissingParent",
    "FeedRevisionFork",
    "IncompleteRecordedReplay",
    "recorded_observation_checksum",
    "recorded_observation_id",
    "smtp_drill_request_fingerprint",
    "phase88_nonblank",
    "smtp_drill_body",
    "validate_smtp_drill_message",
    "anchor_is_stale",
    "location_associates",
    "token_sequence_match",
]
