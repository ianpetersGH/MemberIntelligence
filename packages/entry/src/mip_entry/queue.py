"""The candidate queue's write and read paths (Architecture B.5, C.11).

``candidate_queue`` has exactly one writer, and it is this component (Architecture C.2).
The MVP registers zero detectors, so the only thing that ever fires is the operator's seed
— but it fires through the *real* path: a real :class:`CandidateEvent` through the real
``store.QueueWriter``, producing a real queue row that ``mip run --all-queued`` really
reads. The detector registry is the part that waits; the plumbing is not.

Cooldowns (F2's same-entry interval and stronger-entry override) are queue-maintenance
rules that belong here, and they are deliberately *not* applied to a manual seed: the
operator asking for a household twice is an instruction, not a duplicate detection.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from mip_contracts.domain import CandidateQueueRow
from mip_contracts.entry import CandidateEvent
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.store import QueueReader, QueueWriter


@runtime_checkable
class QueueWriterLike(QueueWriter, Protocol):
    """The transitional queue writer protocol."""


@runtime_checkable
class QueueStore(QueueReader, Protocol):
    """The transitional queue projection protocol."""

    def validate_candidate_execution(self, household_id: str, effect_id: str | None) -> bool: ...


def fire_manual_seed(
    writer: QueueWriterLike,
    household: HouseholdId | str,
    *,
    person: PersonId | str | None = None,
    fired_at: datetime | None = None,
    strength: float = 0.5,
) -> CandidateEvent:
    """Fire the one entry the MVP has, through the one writer the queue has.

    Returns the event as well as firing it, so a caller can log exactly what landed
    without reading back through the store.
    """
    from . import manual_seed_event

    household_id = HouseholdId(str(household))
    event = manual_seed_event(
        str(household_id),
        fired_at=fired_at or datetime.now(tz=UTC),
        strength=strength,
        person=str(person) if person is not None else None,
    )
    writer.fire(event)
    return event


def read_queue(store: QueueStore, *, status: str | None = "queued") -> list[CandidateQueueRow]:
    """Read the durable candidate queue projection."""
    rows = list(store.queued_candidates())
    filtered = rows if status is None else [row for row in rows if row.status == status]
    return [
        row
        for row in filtered
        if (
            row.evidence_ref is None
            or not row.evidence_ref.startswith("candidate-admission-")
            or store.validate_candidate_execution(str(row.household_id), row.evidence_ref)
        )
    ]


def queued_households(store: QueueStore) -> list[HouseholdId]:
    """Distinct households awaiting a run, most recently fired first.

    Ordering is by ``fired_at`` rather than by strength because the MVP has one entry kind
    and therefore one strength: ranking would be arithmetic pretending to be a decision.
    """
    return [household for household, _effect in queued_executions(store)]


def queued_executions(store: QueueStore) -> list[tuple[HouseholdId, str | None]]:
    """Newest guarded row per household, retaining its exact Phase 8.3 effect.

    Legacy/manual rows carry ``None``.  A canonical effect is never collapsed to only a
    household identifier before the runner claims it.
    """

    seen: dict[HouseholdId, CandidateQueueRow] = {}
    for row in read_queue(store):
        current = seen.get(row.household_id)
        if current is None or row.fired_at > current.fired_at:
            seen[row.household_id] = row
    ordered = sorted(seen.values(), key=lambda row: row.fired_at, reverse=True)
    return [
        (
            row.household_id,
            row.evidence_ref
            if row.evidence_ref is not None and row.evidence_ref.startswith("candidate-admission-")
            else None,
        )
        for row in ordered
    ]


__all__ = [
    "QueueWriterLike",
    "fire_manual_seed",
    "queued_executions",
    "queued_households",
    "read_queue",
]
