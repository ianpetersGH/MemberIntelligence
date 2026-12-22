"""``entry`` — entry detection and the candidate queue (Architecture B.5).

**Depth: REAL** (MVP §2). The seed CLI fires one
``CandidateEvent(kind=manual_seed, surfaced_by="Manually seeded by operator")`` through the
real ``QueueWriter``, and the configured ``TerritorialDeedDetector`` turns landed deed rows
into the same queue events during cadence. See :mod:`mip_entry.queue` for the write and read
paths that ``mip seed`` and ``mip run --all-queued`` actually use.

Functional §2's eight detectors are registry entries in this component and nothing else —
a new entry type touches one small component (Architecture G.4).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from mip_contracts.entry import MANUAL_SEED_SURFACED_BY, CandidateEvent, EntryDetector
from mip_contracts.enums import EntryKind

#: Functional §2's eight v1 detectors, each awaiting its implementation. Named as data so
#: the registry's shape is visible before any of them exists.
PLANNED_DETECTORS: tuple[EntryKind, ...] = (
    EntryKind.inbound_lead,
    EntryKind.copresence_tie,
    EntryKind.tied_passholder,
    EntryKind.premium_ticket,
    EntryKind.season_pass,
    EntryKind.territorial,
    EntryKind.lodging,
    EntryKind.lapsed_reactivated,
)

#: Empty by design at step 0.
DETECTOR_REGISTRY: dict[EntryKind, EntryDetector] = {}


class ManualSeedDetector:
    """A detector that never fires.

    The manual seed is *pushed* by the CLI rather than detected: there is nothing in the
    store to notice, because the operator's intent is the event. Returning an empty
    iterable — rather than raising — is the honest shape here.
    """

    kind = EntryKind.manual_seed

    def detect(self, since: datetime) -> Iterable[CandidateEvent]:
        return ()


def manual_seed_event(
    household: str, *, fired_at: datetime, strength: float = 0.5, person: str | None = None
) -> CandidateEvent:
    """Build the one entry event the MVP fires (MVP step 3).

    A pure constructor: it writes nothing. ``store.QueueWriter.fire`` is the only writer.
    """
    return CandidateEvent(
        household=household,  # type: ignore[arg-type]
        person=person,  # type: ignore[arg-type]
        kind=EntryKind.manual_seed,
        strength=strength,
        fired_at=fired_at,
        surfaced_by=MANUAL_SEED_SURFACED_BY,
    )


def run_detectors(
    since: datetime, detectors: Iterable[EntryDetector] | None = None
) -> list[CandidateEvent]:
    """Run the config-built registry and return its pure read results."""
    events: list[CandidateEvent] = []
    configured = DETECTOR_REGISTRY.values() if detectors is None else detectors
    for detector in configured:
        events.extend(detector.detect(since))
    return events


from .detectors import TerritorialDeedDetector  # noqa: E402
from .queue import (  # noqa: E402  (re-exported after manual_seed_event exists)
    fire_manual_seed,
    queued_households,
    read_queue,
)

__all__ = [
    "DETECTOR_REGISTRY",
    "PLANNED_DETECTORS",
    "ManualSeedDetector",
    "TerritorialDeedDetector",
    "fire_manual_seed",
    "manual_seed_event",
    "queued_households",
    "read_queue",
    "run_detectors",
]
