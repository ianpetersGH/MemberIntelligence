"""``enrich_cache`` and the TTL classes (F3.2, Core logic 2).

The rule this module exists to hold: **never pay twice per season.** A field answered by a
source inside that source's TTL is not asked again — and that is true of a MISS as well as
a hit, because "this source has nothing on them" is an answer with the same shelf life as
any other. A cache that stored only successes would re-buy every nothing, forever, which is
the expensive half of the waterfall by volume.

Two facts about the row shape, both load-bearing and both easy to get wrong:

* ``enrich_cache.as_of`` is the **cache stamp** — when the answer was observed. The TTL is
  measured from it. The *source's* publication date is a different thing entirely and rides
  inside ``value`` with the rest of the provenance quartet. A 2019 deed is a perfectly
  fresh cache entry; a TTL computed from the deed's date would re-buy it on every pass.
* The TTL **class** is a property of the source (a connector declares it); the TTL **days**
  are configuration (``AppConfig.ttls``). Property ~monthly, identity ~12mo (F3.2). So
  retuning a TTL is a config edit, and the store never expires a row on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from mip_contracts.config import TTLConfig
from mip_contracts.connectors import DEGRADABLE_ERRORS, MISS, FieldResult, Found, Miss
from mip_contracts.domain import EnrichCacheRow
from mip_contracts.enums import TTLClass
from mip_contracts.ids import HouseholdId


def _now() -> datetime:
    return datetime.now(tz=UTC)


def encode(result: FieldResult) -> dict[str, Any]:
    """Serialise a ``FieldResult`` for the ``value`` JSONB column.

    The discriminator is explicit: a cached MISS must come back as a MISS, not as a hit
    with a null value. Those two mean opposite things to the ABSENT rail.

    A MISS's **provenance travels with it**. An ABSENT resolution's source is the query the
    connector ran and its date is the day of the check (F4.10), and a MISS that came back
    from the cache without its ``checked_url`` would be an uncitable absence — which the
    service demotes to UNKNOWN. Dropping the field here would therefore have made a cached
    absence and a fresh one mean different things for up to a year, which is precisely the
    kind of silent disagreement a cache must never introduce.
    """
    if isinstance(result, Found):
        return {
            "kind": "found",
            "value": result.value,
            "source": result.source,
            "as_of": result.as_of.isoformat() if result.as_of else None,
            "confidence": result.confidence,
            "source_url": result.source_url,
            "source_event_id": result.source_event_id,
        }
    return {
        "kind": "miss",
        "reason": result.reason,
        "checked_url": result.checked_url,
        "presence_likely": result.presence_likely,
    }


def decode(payload: dict[str, Any] | None) -> FieldResult | None:
    """The inverse of :func:`encode`. Unreadable payloads decode to ``None`` — a cache the
    system cannot parse is a cache miss, never a guess."""
    if not payload:
        return None
    kind = payload.get("kind")
    if kind == "miss":
        checked_url = payload.get("checked_url")
        return Miss(
            reason=str(payload.get("reason", "not_found")),
            # A row written before the provenance fields existed decodes without them, and
            # a MISS with no citable query cannot resolve ABSENT — so an old cache row
            # degrades that field to UNKNOWN on this pass rather than writing an
            # unrenderable negative. The next fetch after its TTL restores the citation.
            checked_url=str(checked_url) if checked_url else None,
            presence_likely=bool(payload.get("presence_likely", False)),
        )
    if kind != "found":
        return None
    raw_as_of = payload.get("as_of")
    try:
        return Found(
            value=payload.get("value"),
            source=str(payload.get("source", "")),
            as_of=datetime.fromisoformat(raw_as_of) if raw_as_of else None,
            confidence=float(payload.get("confidence", 0.0)),
            source_url=(str(payload["source_url"]) if payload.get("source_url") else None),
            source_event_id=(
                str(payload["source_event_id"]) if payload.get("source_event_id") else None
            ),
        )
    except (TypeError, ValueError):
        return None


def ttl_days(ttls: TTLConfig, ttl_class: TTLClass) -> int:
    """Configured days for a class. An unconfigured class is a zero-day TTL — nothing is
    cached forever by accident."""
    return int(ttls.days.get(ttl_class, 0))


def is_fresh(row: EnrichCacheRow, ttls: TTLConfig, *, now: datetime | None = None) -> bool:
    """Is this row still inside its class's TTL (F3.2)?"""
    days = ttl_days(ttls, row.ttl_class)
    if days <= 0:
        return False
    stamp = row.as_of if row.as_of.tzinfo else row.as_of.replace(tzinfo=UTC)
    return (now or _now()) - stamp < timedelta(days=days)


@dataclass
class EnrichCache:
    """The waterfall's view of ``enrich_cache``.

    Bound to the store's :class:`~mip_contracts.store.EnrichCacheStore` surface. Every
    production and conformance store implements the cache capability, so cache availability
    is a typed composition guarantee rather than a runtime probe.
    """

    store: Any
    ttls: TTLConfig
    now: datetime | None = None

    def _stamp(self) -> datetime:
        return self.now or _now()

    def get(
        self, household: HouseholdId, field_name: str, source: str, ttl_class: TTLClass
    ) -> FieldResult | None:
        """A fresh cached answer, or ``None`` meaning "ask the connector".

        A stale row is left in place rather than deleted: the next write supersedes it on
        the primary key, and an operator debugging a source wants to see what it last said.
        """
        try:
            row = self.store.read_enrich_cache(household, field_name, source)
        except DEGRADABLE_ERRORS as exc:
            self.store.record_health_event(
                component="enrichment",
                event_type="cache_degraded",
                source=source,
                error_type=type(exc).__name__,
                at=self._stamp(),
            )
            return None
        if row is None or not is_fresh(row, self.ttls, now=self._stamp()):
            return None
        if row.ttl_class is not ttl_class:
            # The connector's declared class changed under a live cache. Treat the row as
            # stale rather than honouring a TTL nobody declares any more.
            return None
        return decode(row.value)

    def put(
        self,
        household: HouseholdId,
        field_name: str,
        source: str,
        ttl_class: TTLClass,
        result: FieldResult,
    ) -> None:
        """Cache any answer, including MISS (Core logic 2)."""
        row = EnrichCacheRow(
            household_id=household,
            field_name=field_name,
            source=source,
            value=encode(result),
            as_of=self._stamp(),
            ttl_class=ttl_class,
        )
        try:
            self.store.write_enrich_cache(row)
        except DEGRADABLE_ERRORS as exc:
            self.store.record_health_event(
                component="enrichment",
                event_type="cache_degraded",
                source=source,
                error_type=type(exc).__name__,
                at=self._stamp(),
            )


__all__ = [
    "MISS",
    "EnrichCache",
    "decode",
    "encode",
    "is_fresh",
    "ttl_days",
]
