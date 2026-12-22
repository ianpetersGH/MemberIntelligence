"""Pure normalization and routing for the current-provider monitor.

This module deliberately does not use the RSS classifier: monitor observations retain
their source time (or explicitly say that it is unknown) rather than borrowing a clock.
Persistence and probe execution belong to the orchestrator.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

from mip_contracts.config import WatchMonitorConfig
from mip_contracts.enums import (
    AgeLabel,
    DateStatus,
    DevelopmentClass,
    EventKind,
    IdentityStatus,
    MatchState,
    MonitorRoute,
    ResearchClaimState,
    RunOutcome,
    Sensitivity,
    TimeBasis,
)
from mip_contracts.ids import HitId, HouseholdId, MatchId, PersonId
from mip_contracts.research import ResearchRunRecord
from mip_contracts.retrieval import AdmittedRetrievalResult, DateBasis, normalize_http_url
from mip_contracts.watch import AnchorIndexRow, Match, MonitorObservation, RawHit, WatchEvent

from .service import (
    AWARENESS_VOCABULARY,
    DEATH_VOCABULARY,
    INCIDENT_VOCABULARY,
    MILESTONE_VOCABULARY,
)

_MONITOR_AWARENESS_VOCABULARY = (*AWARENESS_VOCABULARY, "divorce", "custody", "separation")


@dataclass(frozen=True)
class MonitorRouteDecision:
    """One non-persistent disposition from the monitor's pure router."""

    disposition: str
    event: WatchEvent | None = None


def _normalise_text(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _source_day(value: datetime | None) -> str:
    return value.date().isoformat() if value is not None else ""


def _dedupe_url(value: str) -> str:
    """Use the shared HTTP normalizer, then collapse only a non-root trailing slash."""
    normalized = normalize_http_url(value)
    parts = urlsplit(normalized)
    path = parts.path[:-1] if parts.path.endswith("/") and parts.path != "/" else parts.path
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def normalise_research_run(
    run: ResearchRunRecord, *, feed_id: str, first_seen_at: datetime
) -> tuple[MonitorObservation, ...]:
    """Turn only confirmed, sourced R4 claims into source-backed observations."""
    if run.identity_status is not IdentityStatus.CONFIRMED or run.household_id is None:
        return ()
    observations: list[MonitorObservation] = []
    for claim in run.claims:
        if claim.state is not ResearchClaimState.CONFIRMED or not claim.source_url.strip():
            continue
        published_at = (
            datetime.combine(claim.source_date, time.min, tzinfo=UTC)
            if claim.date_status is DateStatus.dated and claim.source_date is not None
            else None
        )
        observations.append(
            MonitorObservation(
                feed_id=feed_id,
                route=MonitorRoute.R4,
                household_id=run.household_id,
                url=claim.source_url,
                source_title=claim.source_title or claim.source_url,
                text=claim.claim,
                published_at=published_at,
                time_basis=(
                    TimeBasis.source_dated_day
                    if published_at is not None
                    else TimeBasis.first_seen_only
                ),
                first_seen_at=first_seen_at,
                run_id=run.run_id,
            )
        )
    return tuple(observations)


def normalise_retrieval_result(
    result: AdmittedRetrievalResult,
    *,
    household_id: HouseholdId,
    feed_id: str,
    first_seen_at: datetime,
) -> tuple[MonitorObservation, ...]:
    """Turn each admitted retrieval source into one observation."""
    observations: list[MonitorObservation] = []
    for source in result.sources:
        published_at = (
            datetime.combine(source.published_at, time.min, tzinfo=UTC)
            if source.date_basis is DateBasis.stated and source.published_at is not None
            else None
        )
        text = "\n".join(source.excerpts) or source.title or source.url
        observations.append(
            MonitorObservation(
                feed_id=feed_id,
                route=MonitorRoute.RETRIEVAL,
                household_id=household_id,
                url=source.url,
                source_title=source.title or source.url,
                text=text,
                published_at=published_at,
                time_basis=(
                    TimeBasis.published_stated
                    if published_at is not None
                    else TimeBasis.first_seen_only
                ),
                first_seen_at=first_seen_at,
            )
        )
    return tuple(observations)


def monitor_dedupe_hash(observation: MonitorObservation) -> str:
    """Stable cross-route page identity; route intentionally is not an input."""
    url = _dedupe_url(observation.url)
    content = _normalise_text(
        f"{observation.source_title}\n{observation.text}\n{observation.published_at.isoformat() if observation.published_at else ''}"
    )
    content_hash = hashlib.sha256(content.encode()).hexdigest()
    return hashlib.sha256(f"{observation.feed_id}\0{url}\0{content_hash}".encode()).hexdigest()


def to_raw_hit(observation: MonitorObservation) -> RawHit:
    """Project an observation to the existing raw-hit ingress contract."""
    dedupe_hash = monitor_dedupe_hash(observation)
    return RawHit(
        hit_id=HitId(f"monitor-{dedupe_hash[:32]}"),
        feed_id=observation.feed_id,
        url=normalize_http_url(observation.url),
        title=observation.source_title,
        body_snippet=observation.text,
        published_at=observation.published_at,
        fetched_at=observation.first_seen_at,
        dedupe_hash=dedupe_hash,
    )


def time_labels(
    observation: MonitorObservation, *, late_after_days: int
) -> tuple[datetime, AgeLabel]:
    """Return the honest event time and its display-age label without consulting a clock."""
    if late_after_days < 0:
        raise ValueError("late_after_days must be non-negative")
    if observation.time_basis is TimeBasis.first_seen_only:
        return observation.first_seen_at, AgeLabel.time_unknown
    assert observation.published_at is not None  # enforced by MonitorObservation
    age = observation.first_seen_at - observation.published_at
    if age > timedelta(days=late_after_days):
        label = AgeLabel.late
    elif age.days >= 1:
        label = AgeLabel.within_week
    else:
        label = AgeLabel.same_day
    return observation.published_at, label


def _story_tokens(value: MonitorObservation | RawHit | WatchEvent) -> set[str]:
    if isinstance(value, MonitorObservation):
        text = f"{value.source_title} {value.text}"
    elif isinstance(value, RawHit):
        text = f"{value.title} {value.body_snippet}"
    else:
        text = f"{value.evidence.get('source_title', '')} {value.summary}"
    return set(_normalise_text(text).split())


def repeat_story(
    candidate: WatchEvent,
    prior: WatchEvent,
    *,
    window_days: int,
    similarity: float,
) -> bool:
    """Whether two events are the same person's near-term syndicated story."""
    if window_days < 0 or not 0.0 <= similarity <= 1.0:
        raise ValueError("repeat-story bounds must be non-negative and similarity in [0, 1]")
    if candidate.person_id != prior.person_id or candidate.kind is not prior.kind:
        return False
    if abs(candidate.occurred_at - prior.occurred_at) > timedelta(days=window_days):
        return False
    left, right = _story_tokens(candidate), _story_tokens(prior)
    return bool(left or right) and len(left & right) / len(left | right) >= similarity


def _development(text: str) -> tuple[EventKind, DevelopmentClass, Sensitivity] | None:
    normalized = _normalise_text(text)
    if any(term in normalized for term in MILESTONE_VOCABULARY):
        return EventKind.milestone, DevelopmentClass.ordinary, Sensitivity.none
    if any(term in normalized for term in (*_MONITOR_AWARENESS_VOCABULARY, *INCIDENT_VOCABULARY)):
        urgent = any(term in normalized for term in (*DEATH_VOCABULARY, *INCIDENT_VOCABULARY))
        return (
            EventKind.awareness,
            DevelopmentClass.urgent if urgent else DevelopmentClass.ordinary,
            Sensitivity.death
            if any(term in normalized for term in DEATH_VOCABULARY)
            else Sensitivity.none,
        )
    return None


def route_development(
    observation: MonitorObservation,
    hit: RawHit,
    match: Match,
    *,
    prior_events: Iterable[WatchEvent],
    config: WatchMonitorConfig,
) -> MonitorRouteDecision:
    """Apply monitor-only subject binding, repeat protection, and vocabulary routing."""
    if (
        match.state is not MatchState.confirmed
        or match.household_id != observation.household_id
        or len(set(match.anchors_hit)) < 2
    ):
        return MonitorRouteDecision("refused_subject_binding")
    development = _development(f"{hit.title} {hit.body_snippet}")
    if development is None:
        return MonitorRouteDecision("unmatched")
    kind, development_class, sensitivity = development
    occurred_at, age_label = time_labels(observation, late_after_days=int(config.late_after_days))
    event = WatchEvent(
        person_id=match.person_id,
        match_id=match.match_id,
        kind=kind,
        sensitivity=sensitivity,
        occurred_at=occurred_at,
        summary=hit.title or hit.body_snippet,
        evidence={
            "published_at": observation.published_at.isoformat()
            if observation.published_at
            else "",
            "first_seen_at": observation.first_seen_at.isoformat(),
            "time_basis": observation.time_basis.value,
            "age_label": age_label.value,
            "development_class": development_class.value,
            "route": observation.route.value,
            "run_id": str(observation.run_id or observation.retrieval_call_id or ""),
            "source_title": observation.source_title,
            "source_url": hit.url,
            "source_date": _source_day(observation.published_at),
        },
    )
    if any(
        repeat_story(
            event,
            prior,
            window_days=int(config.repeat_window_days),
            similarity=float(config.repeat_similarity),
        )
        for prior in prior_events
    ):
        return MonitorRouteDecision("repeats")
    return MonitorRouteDecision("event", event)


__all__ = [
    "MonitorRouteDecision",
    "monitor_dedupe_hash",
    "normalise_research_run",
    "normalise_retrieval_result",
    "repeat_story",
    "route_development",
    "time_labels",
    "to_raw_hit",
]


# Recorded fixture replay (M6) deliberately composes the production normalizer and
# router above.  It is a test-only probe, not a second implementation of monitor
# semantics.
DEFAULT_PINNED_CLOCK = datetime(2026, 8, 1, 12, tzinfo=UTC)
VALID_DISPOSITIONS = frozenset(
    {
        "observation",
        "refused_subject_binding",
        "raw_hits_duplicate",
        "repeats",
        "probe_failure",
        "outage",
        "never_an_observation",
    }
)


class ExpectedRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    disposition: str
    routing_class: str | None = None
    urgency: str | None = None
    timing: str | None = None
    date_status: str | None = None
    source_url: str | None = None
    household_id: str | None = None
    first_seen_only: bool = False
    description: str = ""


class ProducedRow(ExpectedRow):
    occurred_at: datetime | None = None


class MonitorCorpusManifest(BaseModel):
    """Fixture provenance that applies the recorded label to every corpus input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: Literal["recorded_fixture"]
    files: tuple[str, ...]


@dataclass(frozen=True)
class MonitorCorpus:
    anchors: tuple[AnchorIndexRow, ...]
    runs: tuple[ResearchRunRecord, ...]
    retrieval: tuple[AdmittedRetrievalResult | dict[str, Any], ...]
    expected: tuple[ExpectedRow, ...]
    corpus_dir: Path

    @property
    def expected_by_id(self) -> dict[str, ExpectedRow]:
        return {row.id: row for row in self.expected}


def _default_corpus_path() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "tests" / "fixtures" / "monitor_corpus"


def load_monitor_corpus(path: str | Path | None = None) -> MonitorCorpus:
    """Load recorded, fixture-only monitor inputs and their labelled dispositions."""
    corpus_dir = Path(path) if path is not None else _default_corpus_path()
    manifest = MonitorCorpusManifest.model_validate_json(
        (corpus_dir / "manifest.json").read_text(encoding="utf-8")
    )
    actual_files = {
        file.relative_to(corpus_dir).as_posix()
        for file in corpus_dir.rglob("*.json")
        if file.name != "manifest.json"
    }
    if set(manifest.files) != actual_files or len(manifest.files) != len(actual_files):
        raise ValueError("monitor corpus manifest must label every fixture exactly once")
    anchors = tuple(
        AnchorIndexRow.model_validate(item)
        for item in json.loads((corpus_dir / "anchors.json").read_text(encoding="utf-8"))
    )
    raw_expected = json.loads((corpus_dir / "expected.json").read_text(encoding="utf-8"))
    seen: set[str] = set()
    expected: list[ExpectedRow] = []
    for item in raw_expected:
        row = ExpectedRow.model_validate(item)
        if row.id in seen:
            raise ValueError(f"duplicate monitor corpus id {row.id!r}")
        if row.disposition not in VALID_DISPOSITIONS:
            raise ValueError(f"unknown disposition {row.disposition!r}")
        seen.add(row.id)
        expected.append(row)
    runs = tuple(
        ResearchRunRecord.model_validate_json(file.read_text(encoding="utf-8"))
        for file in sorted((corpus_dir / "runs").glob("*.json"))
    )
    retrieval: list[AdmittedRetrievalResult | dict[str, Any]] = []
    for file in sorted((corpus_dir / "retrieval").glob("*.json")):
        raw = json.loads(file.read_text(encoding="utf-8"))
        retrieval.append(
            raw
            if raw.get("error") == "RetrievalOutcomeUnknown"
            else AdmittedRetrievalResult.model_validate(raw)
        )
    return MonitorCorpus(anchors, runs, tuple(retrieval), tuple(expected), corpus_dir)


class RecordedMonitorProbe:
    """Replay fixture-only probes through the M2 normalizer, dedup and router."""

    def __init__(
        self,
        corpus: MonitorCorpus | None = None,
        *,
        pinned_clock: datetime | None = None,
        primary_household_id: HouseholdId | str = "hh-monitor-1",
    ) -> None:
        self.corpus = corpus or load_monitor_corpus()
        self.pinned_clock = pinned_clock or DEFAULT_PINNED_CLOCK
        self.primary_household_id = HouseholdId(primary_household_id)

    def _match(
        self, hit: RawHit, observation: MonitorObservation, *, force_primary: bool = False
    ) -> Match:
        household_id = self.primary_household_id if force_primary else observation.household_id
        anchors = [
            row for row in self.corpus.anchors if row.household_id == household_id and not row.stale
        ]
        kinds = list(dict.fromkeys(row.anchor_kind for row in anchors))
        person_id = anchors[0].person_id if anchors else PersonId("unmatched-recorded-subject")
        return Match(
            match_id=MatchId(f"recorded-{hit.hit_id}"),
            hit_id=hit.hit_id,
            person_id=person_id,
            household_id=household_id,
            score=1.0,
            anchors_hit=kinds,
            state=MatchState.confirmed,
            confirmed_by="recorded-fixture",
            confirmed_at=self.pinned_clock,
        )

    @staticmethod
    def _row_from_event(
        row_id: str,
        disposition: str,
        observation: MonitorObservation,
        event: WatchEvent | None = None,
    ) -> ProducedRow:
        evidence = event.evidence if event is not None else {}
        return ProducedRow(
            id=row_id,
            disposition=disposition,
            routing_class=event.kind.value if event is not None else None,
            urgency=evidence.get("development_class"),
            timing=evidence.get("age_label"),
            date_status="dated" if observation.published_at is not None else "undated",
            source_url=observation.url,
            household_id=str(observation.household_id),
            first_seen_only=observation.time_basis is TimeBasis.first_seen_only,
            occurred_at=event.occurred_at if event is not None else None,
        )

    def replay(self) -> tuple[ProducedRow, ...]:
        produced: list[ProducedRow] = []
        seen_hashes: set[str] = set()
        prior_events: list[WatchEvent] = []
        config = WatchMonitorConfig()
        for run in self.corpus.runs:
            if run.outcome is RunOutcome.refused:
                produced.append(
                    ProducedRow(
                        id=str(run.run_id),
                        disposition="probe_failure",
                        household_id=str(run.household_id),
                    )
                )
                continue
            observations = normalise_research_run(
                run, feed_id="recorded-monitor", first_seen_at=self.pinned_clock
            )
            by_claim = {str(claim.claim_id): claim for claim in run.claims}
            for claim_id, claim in by_claim.items():
                observation = next(
                    (
                        item
                        for item in observations
                        if str(item.run_id) == str(run.run_id) and item.url == claim.source_url
                    ),
                    None,
                )
                if observation is None:
                    # The M2 normalizer is the authority for the two non-observation guards.
                    if (
                        claim.state is ResearchClaimState.CONTRADICTED
                        or not claim.source_url.strip()
                    ):
                        produced.append(
                            ProducedRow(
                                id=claim_id,
                                disposition="never_an_observation",
                                source_url=claim.source_url,
                                household_id=str(run.household_id) if run.household_id else None,
                                date_status=claim.date_status.value,
                            )
                        )
                    continue
                hit = to_raw_hit(observation)
                dedupe_hash = monitor_dedupe_hash(observation)
                if dedupe_hash in seen_hashes:
                    produced.append(
                        self._row_from_event(claim_id, "raw_hits_duplicate", observation)
                    )
                    continue
                seen_hashes.add(dedupe_hash)
                decision = route_development(
                    observation,
                    hit,
                    self._match(
                        hit,
                        observation,
                        force_primary=observation.household_id != self.primary_household_id,
                    ),
                    prior_events=prior_events,
                    config=config,
                )
                produced.append(
                    self._row_from_event(
                        claim_id,
                        "observation" if decision.event else decision.disposition,
                        observation,
                        decision.event,
                    )
                )
                if decision.event is not None:
                    prior_events.append(decision.event)
        for item in self.corpus.retrieval:
            if isinstance(item, dict):
                produced.append(
                    ProducedRow(
                        id=str(item["id"]),
                        disposition="outage",
                        household_id=str(self.primary_household_id),
                    )
                )
                continue
            for observation in normalise_retrieval_result(
                item,
                household_id=self.primary_household_id,
                feed_id="recorded-monitor",
                first_seen_at=self.pinned_clock,
            ):
                row_id = str((item.structured_output or {}).get("id", "retrieval"))
                disposition = (
                    "raw_hits_duplicate"
                    if monitor_dedupe_hash(observation) in seen_hashes
                    else "observation"
                )
                produced.append(self._row_from_event(row_id, disposition, observation))
        return tuple(produced)

    def run(self) -> tuple[ProducedRow, ...]:
        return self.replay()


__all__ += [
    "DEFAULT_PINNED_CLOCK",
    "ExpectedRow",
    "MonitorCorpus",
    "MonitorCorpusManifest",
    "ProducedRow",
    "RecordedMonitorProbe",
    "VALID_DISPOSITIONS",
    "load_monitor_corpus",
]
