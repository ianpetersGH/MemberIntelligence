"""``watch`` — the folio watch loop (Architecture B.15).

**Phase 4.5 depth: REAL skeleton**: anchor index, recorded feeds, matching/classification,
and R4 are live. Incident alerting remains Fastlane/Phase 5.

Its *contracts* nonetheless freeze in v1 (Architecture E.14) because ``fastlane`` and
``assembler`` both consume them: the anchor index table shape, the index stamp, and the
event routing classes. Anchors carry ``as_of`` and re-confirmation dates because anchor
drift — a stale employer anchor matching the wrong story — is this component's
characteristic failure (F6.3).
"""

from __future__ import annotations

from mip_contracts.enums import AnchorKind, EventKind
from mip_contracts.watch import ANCHOR_INDEX_MAX_AGE_HOURS

from .feeds import (
    RecordedFeedTransport,
    RSSAtomPoller,
    UnrecordedFeedRequest,
    poll_configured_feeds,
)
from .monitor import (
    RecordedMonitorProbe,
    load_monitor_corpus,
)
from .precision import (
    CorpusItem,
    PrecisionMetric,
    PrecisionReport,
    load_precision_corpus,
    measure_precision,
    render_precision_report,
    vocabulary_content_hash,
)
from .service import (
    CLASSIFIER_VOCABULARY,
    StaleAnchorIndex,
    classify_and_route,
    ingest_hit,
    match_hit,
    read_anchor_index,
    rebuild_anchor_index,
    route_quiet_prospects,
    run_sweep,
    seed_for_r4,
)

#: F6.3's routing classes. A priority signal is ``fastlane``'s, not this component's.
ROUTING_CLASSES: tuple[EventKind, ...] = (
    EventKind.milestone,
    EventKind.quiet_prospect,
    EventKind.awareness,
)

#: The anchor classes extracted from folios (Architecture C.15).
ANCHOR_KINDS: tuple[AnchorKind, ...] = tuple(AnchorKind)


__all__ = [
    "ANCHOR_INDEX_MAX_AGE_HOURS",
    "ANCHOR_KINDS",
    "CLASSIFIER_VOCABULARY",
    "CorpusItem",
    "ROUTING_CLASSES",
    "PrecisionMetric",
    "PrecisionReport",
    "RSSAtomPoller",
    "RecordedFeedTransport",
    "RecordedMonitorProbe",
    "StaleAnchorIndex",
    "UnrecordedFeedRequest",
    "classify_and_route",
    "ingest_hit",
    "match_hit",
    "load_monitor_corpus",
    "load_precision_corpus",
    "measure_precision",
    "poll_configured_feeds",
    "read_anchor_index",
    "rebuild_anchor_index",
    "run_sweep",
    "route_quiet_prospects",
    "render_precision_report",
    "seed_for_r4",
    "vocabulary_content_hash",
]
