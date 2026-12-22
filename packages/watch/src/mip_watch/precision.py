"""Measured watch precision over a synthetic, zero-network fixture corpus.

Classifier vocabulary may grow only with a fresh report showing that precision did not
drop. This is a review rule, rather than CI policy, because fixture labels intentionally
measure known failure modes rather than claiming global recall.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from mip_contracts.enums import AnchorKind, MatchState
from mip_contracts.ids import EventId, HitId, HouseholdId, PersonId
from mip_contracts.watch import AnchorIndexRow, FeedQualityReport, RawHit, WatchEvent

from . import service

# By-import, never a local copy. The identity acceptance test makes this structural.
MATCHER = service.match_hit
CLASSIFIER = service.classify_and_route

_PERSON = PersonId("precision-person")
_HOUSEHOLD = HouseholdId("precision-household")
_NOW = datetime(2026, 7, 31, 12, tzinfo=UTC)


class CorpusItem(BaseModel):
    """Strictly typed fixture input; malformed labels must fail the instrument, not coerce."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_id: str
    #: This is precision *conditioned on the declared secondary control anchor*, not an
    #: isolated per-anchor statistic. Keeping the qualification in the report avoids a
    #: misleading claim about individual-anchor precision (Phase 5 follow-up F9).
    anchor_kind: AnchorKind
    anchor_value: str = Field(min_length=1)
    secondary_anchor_kind: AnchorKind
    secondary_anchor_value: str = Field(min_length=1)
    title: str = ""
    body_snippet: str = ""
    should_match: StrictBool
    expected_routing_class: Literal["milestone", "awareness", "none"]
    primary_stale: StrictBool = False


@dataclass(frozen=True)
class PrecisionMetric:
    true_positive: int
    false_positive: int
    false_negative: int
    precision: float
    recall: float


@dataclass(frozen=True)
class PrecisionReport:
    per_anchor_kind: dict[AnchorKind, PrecisionMetric]
    routing_confusion: dict[str, int]
    vocabulary_hash: str
    corpus_size: int
    corpus_hash: str
    abstained: int
    false_positive_item_ids: tuple[str, ...]
    metric_definition: str = "precision conditioned on the declared secondary control anchor"


class _PrecisionStore:
    """The smallest local persistence seam required by the production functions."""

    def __init__(self, rows: list[AnchorIndexRow]) -> None:
        self.rows = rows
        self.matches: list[Any] = []
        self.events: list[WatchEvent] = []

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], None]:
        return list(self.rows), None

    def record_match(self, match: Any) -> None:
        self.matches.append(match)

    def record(self, event: WatchEvent) -> EventId:
        event_id = EventId(f"precision-event-{len(self.events) + 1}")
        self.events.append(event.model_copy(update={"event_id": event_id}))
        return event_id

    def person_by_id(self, person: PersonId) -> Any:
        if person != _PERSON:
            return None
        return type("PrecisionPerson", (), {"household_id": _HOUSEHOLD})()

    def effective_household_for_person(self, person: PersonId) -> HouseholdId | None:
        return _HOUSEHOLD if person == _PERSON else None


def load_precision_corpus(path: str | Path) -> tuple[CorpusItem, ...]:
    """Load the labeled JSON corpus; a malformed label is a test-data error, not a guess."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("watch precision corpus must be a JSON list")
    items: list[CorpusItem] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("watch precision corpus items must be objects")
        value = CorpusItem.model_validate(
            {
                "item_id": item.get("id"),
                **{key: value for key, value in item.items() if key != "id"},
            }
        )
        if not value.item_id.strip():
            raise ValueError("watch precision corpus item id must be non-empty")
        if value.item_id in seen:
            raise ValueError(f"duplicate watch precision corpus id {value.item_id!r}")
        seen.add(value.item_id)
        items.append(value)
    return tuple(items)


def vocabulary_content_hash() -> str:
    payload = json.dumps(service.CLASSIFIER_VOCABULARY, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def measure_precision(corpus: tuple[CorpusItem, ...] | list[CorpusItem]) -> PrecisionReport:
    """Run the production matcher/classifier and calculate per-anchor match precision."""
    counts: dict[AnchorKind, Counter[str]] = {kind: Counter() for kind in AnchorKind}
    confusion: Counter[str] = Counter()
    false_positive_ids: list[str] = []
    abstained = 0
    for item in corpus:
        store = _PrecisionStore(_rows(item))
        hit = RawHit(
            hit_id=HitId(f"precision-hit-{item.item_id}"),
            feed_id="precision-corpus",
            url=f"https://fixture.example.test/watch/{item.item_id}",
            title=item.title,
            body_snippet=item.body_snippet,
            published_at=_NOW,
            fetched_at=_NOW,
            dedupe_hash=f"precision-{item.item_id}",
        )
        matches = MATCHER(hit, store=store, rows=store.rows)
        confirmed = [match for match in matches if match.state is MatchState.confirmed]
        events = [
            event
            for match in confirmed
            if (event := CLASSIFIER(hit, match, store=store)) is not None
        ]
        observed = events[0].kind.value if events else "none"
        confusion[f"{item.expected_routing_class}->{observed}"] += 1
        bucket = counts[item.anchor_kind]
        if confirmed and item.should_match:
            bucket["tp"] += 1
        elif confirmed:
            # A confirmed match with a negative corpus label remains false-positive evidence.
            bucket["fp"] += 1
            false_positive_ids.append(item.item_id)
        elif item.should_match:
            bucket["fn"] += 1
        if not confirmed:
            abstained += 1

    metrics: dict[AnchorKind, PrecisionMetric] = {}
    for kind, bucket in counts.items():
        tp, fp, fn = bucket["tp"], bucket["fp"], bucket["fn"]
        metrics[kind] = PrecisionMetric(
            true_positive=tp,
            false_positive=fp,
            false_negative=fn,
            precision=tp / (tp + fp) if tp + fp else 0.0,
            recall=tp / (tp + fn) if tp + fn else 0.0,
        )
    return PrecisionReport(
        per_anchor_kind=metrics,
        routing_confusion=dict(sorted(confusion.items())),
        vocabulary_hash=vocabulary_content_hash(),
        corpus_size=len(corpus),
        corpus_hash=_corpus_hash(corpus),
        abstained=abstained,
        false_positive_item_ids=tuple(sorted(false_positive_ids)),
    )


def render_precision_report(report: PrecisionReport) -> str:
    lines = [
        "# Watch precision report",
        "",
        f"corpus_size: {report.corpus_size}",
        f"vocabulary_hash: {report.vocabulary_hash}",
        f"corpus_hash: {report.corpus_hash}",
        f"abstained: {report.abstained}",
        f"false_positive_item_ids: {','.join(report.false_positive_item_ids) or 'none'}",
        f"metric_definition: {report.metric_definition}",
        "",
        "anchor_kind true_positive false_positive false_negative precision recall",
    ]
    lines.extend(
        f"{kind.value} {metric.true_positive} {metric.false_positive} "
        f"{metric.false_negative} {metric.precision:.1%} {metric.recall:.1%}"
        for kind, metric in sorted(report.per_anchor_kind.items(), key=lambda item: item[0].value)
    )
    lines.extend(["", "routing_confusion expected->observed count"])
    lines.extend(f"{key} {count}" for key, count in report.routing_confusion.items())
    return "\n".join(lines) + "\n"


def _corpus_hash(corpus: tuple[CorpusItem, ...] | list[CorpusItem]) -> str:
    payload = json.dumps(
        [item.model_dump(mode="json") for item in corpus],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def to_feed_quality_report(
    report: PrecisionReport, *, report_id: str, feed_id: str, recorded_at: datetime
) -> FeedQualityReport:
    true_positive = sum(metric.true_positive for metric in report.per_anchor_kind.values())
    false_positive = sum(metric.false_positive for metric in report.per_anchor_kind.values())
    return FeedQualityReport(
        report_id=report_id,
        feed_id=feed_id,
        scope="recorded_fixture",
        corpus_sha256=report.corpus_hash,
        corpus_size=report.corpus_size,
        true_positive=true_positive,
        false_positive=false_positive,
        abstained=report.abstained,
        false_positive_item_ids=report.false_positive_item_ids,
        recorded_at=recorded_at,
    )


def _rows(item: CorpusItem) -> list[AnchorIndexRow]:
    return [
        AnchorIndexRow(
            person_id=_PERSON,
            anchor_kind=item.anchor_kind,
            value_normalized=service.normalize(item.anchor_value),
            confirmed_at=_NOW.date(),
            stale=item.primary_stale,
        ),
        AnchorIndexRow(
            person_id=_PERSON,
            anchor_kind=item.secondary_anchor_kind,
            value_normalized=service.normalize(item.secondary_anchor_value),
            confirmed_at=_NOW.date(),
        ),
    ]


__all__ = [
    "CLASSIFIER",
    "MATCHER",
    "CorpusItem",
    "PrecisionMetric",
    "PrecisionReport",
    "load_precision_corpus",
    "measure_precision",
    "render_precision_report",
    "vocabulary_content_hash",
    "to_feed_quality_report",
]
