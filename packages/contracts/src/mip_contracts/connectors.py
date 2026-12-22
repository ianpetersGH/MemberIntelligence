"""The ``Connector`` protocol (Architecture C.4, frozen verbatim from Tech §3).

Note the tier literal has no ``research`` member: the research pass does not implement
this protocol. MISS is a *value*, not an exception — only transport failures raise, and
``enrichment`` converts those to UNKNOWN plus a completeness impact (F3.7).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .domain import CanonicalRecord
from .enums import FieldOutcome, TTLClass
from .errors import CacheUnavailable, ConnectorError
from .ids import Money

ConnectorTierLiteral = Literal["internal", "public", "paid_append", "person_research", "wealth"]

# Deliberately excludes programming errors such as TypeError, ValueError, and RuntimeError.
# Connector adapters normalize expected transport failures to ConnectorError; cache adapters
# use CacheUnavailable. OS/socket and timeout failures remain safe to degrade at this seam.
DEGRADABLE_ERRORS: tuple[type[BaseException], ...] = (
    ConnectorError,
    CacheUnavailable,
    OSError,
    TimeoutError,
)


class Found(BaseModel):
    """A positive connector answer and its source-level provenance.

    ``source_url`` is optional because some deterministic sources are represented by their
    source kind alone. When a source has a citable public URL, the enrichment service carries
    it through to the stored fact and sanitizes it before persistence.
    """

    model_config = ConfigDict(extra="forbid")

    value: Any
    source: str
    as_of: datetime | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    source_url: str | None = None
    #: Stable identity of the source event represented by this answer. Several slot answers
    #: may name the same event (one parcel lookup can establish a regional tie, a second-home
    #: indicator and a capacity band); renderers may group them only when this value agrees.
    source_event_id: str | None = None


class Miss(BaseModel):
    """MISS is a value, not an exception (Tech §3).

    A MISS from a source declared ``complete`` is the only door to an ABSENT resolution
    (Functional §4, H6), and an ABSENT resolution is a *claim about the household* — so it
    carries provenance like every other claim. The two additive fields below are what a
    connector hands the service so that it can:

    ``checked_url``
        **The query that was run.** An absence has no publication date and no document, so
        its source is the question that was asked. ``enrichment`` stamps the check date
        alongside it and sanitizes the URL before it is persisted — a stored query URL
        never carries a credential (``mip_enrichment.provenance.sanitize_query_url``).
        Leave it ``None`` and the MISS cannot resolve ABSENT: an absence nobody can cite is
        not evidence of absence, it is UNKNOWN.

    ``presence_likely``
        Was this household one the source would have been expected to cover? Functional §4
        allows an ABSENT to read *neutral-to-slightly-negative* **only where presence was
        likely**; everywhere else it resolves the slot and says nothing about the person.
        The default is ``False`` — the reading that never editorialises — and a connector
        raises it only from a declared record attribute, never from a name or a score.
    """

    model_config = ConfigDict(extra="forbid")

    reason: str = "not_found"
    #: The URL of the query whose emptiness this MISS reports. Additive, Phase 2.
    checked_url: str | None = None
    #: Whether the source would have been expected to carry this household. Additive, Phase 2.
    presence_likely: bool = False


FieldResult = Found | Miss

#: The single MISS instance callers may return when they have nothing to add.
MISS = Miss()


class PlannedCall(BaseModel):
    """Exposed for audit/backtest by ``enrichment.plan`` — the waterfall's intent, before spend."""

    model_config = ConfigDict(extra="forbid")

    connector: str
    fields: list[str]
    expected_cost: Money = Money(0)
    expected_completeness_gain: float = 0.0


class FieldLogEntry(BaseModel):
    """Per-field provider logging (F3.1). Additive at Phase 2 step 2.0.

    One row per (field, connector) *attempt*, including the attempts that were skipped
    because a cheaper connector already answered — the log is the audit of the waterfall's
    behaviour, not just of its successes.
    """

    model_config = ConfigDict(extra="forbid")

    field_name: str
    #: Registry key of the connector that was asked (or would have been).
    connector: str
    #: The connector's stable ``source_id`` — the join key to ``config.feed_completeness``.
    source_id: str
    outcome: FieldOutcome
    #: True when the value came from ``enrich_cache`` and no provider call was made (F3.2).
    cached: bool = False
    confidence: float | None = None
    as_of: datetime | None = None
    cost: Money = Money(0)
    note: str = ""


class EnrichmentReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household_id: str
    calls: list[PlannedCall] = Field(default_factory=list)
    fields_resolved: dict[str, str] = Field(default_factory=dict)
    cost: Money = Money(0)
    degraded: list[str] = Field(default_factory=list)
    #: Additive at 2.0: the per-field provider log (F3.1).
    field_log: list[FieldLogEntry] = Field(default_factory=list)
    #: Fields answered from ``enrich_cache`` inside their TTL — never paid for twice.
    cache_hits: list[str] = Field(default_factory=list)
    #: Value-weighted completeness gain this pass produced, for the cost report.
    completeness_gain: float = 0.0


@runtime_checkable
class Connector(Protocol):
    tier: ConnectorTierLiteral
    cost_per_call: float
    #: F9.3: paid connectors refuse to run in production until True.
    license_confirmed: bool
    #: Decides ABSENT vs UNKNOWN downstream (Functional §4).
    completeness: Literal["complete", "unestablished"]

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]: ...


@runtime_checkable
class EnrichmentConnector(Connector, Protocol):
    """What a *waterfall* connector declares on top of :class:`Connector`.

    :class:`Connector` is frozen verbatim from Tech §3 and stays that way. The planner
    needs three more declarations to route work without a conversation with the connector's
    author, so they live in this strict extension (additive, Phase 2 step 2.0):

    ``source_id``
        A stable identifier — ``"nys_parcel"``, ``"sec_edgar"``, ``"fec_individual"``. It is
        the join key to ``AppConfig.feed_completeness``, it lands in every fact's
        ``source_ref``, and it is the ``source`` column of ``enrich_cache``. Never a
        display string, never versioned.

    ``provides``
        The **slot names** this connector can resolve, from the frozen inventory
        (``mip_contracts.slots.DEFAULT_SLOT_INVENTORY``). A connector's own field→slot
        mapping table belongs in its module docstring; what crosses this seam is slot names
        and nothing else, which is why six connectors can land in parallel against a
        fifteen-slot inventory that nobody is allowed to grow.

    ``ttl_class``
        Which TTL class its answers cache under (F3.2 — property ~monthly, identity ~12mo).
        The days are config (``AppConfig.ttls``); the class is a property of the source.

    **Rules a connector implementation must obey** (all asserted by
    ``mip_contracts.testing.conformance.connector_conformance``):

    1. ``fetch`` returns a :class:`Found` or :class:`Miss` **per requested field**. MISS is
       a value: "this source has nothing on them" is an answer (Tech §3).
    2. Only a *transport* failure raises, and it raises
       :class:`~mip_contracts.errors.ConnectorUnavailable`. The planner converts that to
       UNKNOWN plus a completeness impact — never a halt, never a silent zero (F3.7).
    3. ``fetch`` never asks for, and never returns, a field outside ``provides``.
    4. Every :class:`Found` carries the full provenance quartet — ``{value, source, as_of,
       confidence}`` — and the fact the planner writes from it carries
       ``source_kind=enrichment``. A connector never writes: every fact goes through
       ``store.FactWriter`` and every slot through ``store.SlotResolver`` (Architecture C.2).
    5. ``completeness`` is a **constant** of the source, not a per-call judgement. It is the
       only route to an ABSENT resolution (Functional §4, H6), and config may downgrade it
       but never upgrade it.
    6. ``fetch`` is handed the canonical record builder's bounded people list. It must not
       re-derive people from anywhere else.
    """

    #: Stable source identifier; joins to ``AppConfig.feed_completeness`` and ``enrich_cache``.
    source_id: str
    #: Slot names from the frozen inventory this connector can resolve.
    provides: tuple[str, ...]
    #: Client-facing positive sentence per provided slot. Registry composition validates
    #: exact key equality so a new connector/slot cannot reach an identifier fallback.
    client_claims: Mapping[str, str]
    #: F3.2 cache class for this source's answers.
    ttl_class: TTLClass


__all__ = [
    "MISS",
    "Connector",
    "DEGRADABLE_ERRORS",
    "ConnectorTierLiteral",
    "EnrichmentConnector",
    "EnrichmentReport",
    "FieldLogEntry",
    "FieldResult",
    "Found",
    "Miss",
    "PlannedCall",
]
