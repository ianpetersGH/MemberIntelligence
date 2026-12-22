"""``enrichment`` — the connector waterfall (Architecture B.7).

**Depth: REAL, free tiers** (Phase 2 steps 2.0 + 2.7). The planner, the cache, the degradation
path and the ABSENT rail are all real; the connectors that ride on them arrive in steps
2.1–2.6, one per agent, in parallel. Paid tiers stay stubbed for the whole phase.

What this package is *for*, in one sentence: completeness should rise without spend (Phase 2
H4). Parcel rolls, deeds, EDGAR, FEC, 990s and the state registry resolve capacity, affinity
and intent slots deterministically, with real source dates, for $0 — and this is the machine
that asks them in the right order, remembers what they said, and refuses to turn their
silence into a judgement.

Writing a connector
-------------------

Implement :class:`~mip_contracts.connectors.EnrichmentConnector` and pass
``mip_contracts.testing.conformance.connector_conformance``. That is the entire seam::

    class ParcelConnector:
        tier = "public"
        cost_per_call = 0.0
        license_confirmed = True
        completeness = "unestablished"      # a CONSTANT — the only door to ABSENT
        source_id = "nys_parcel"            # joins config.feed_completeness + enrich_cache
        provides = ("second_home_owner", "regional_property_tie")
        ttl_class = TTLClass.property

        def fetch(self, record, fields) -> dict[str, FieldResult]:
            ...   # Found or Miss for every requested field; only transport failures raise

Four rules the waterfall enforces on your behalf, so you do not have to:

* a **MISS is a value** — the planner decides whether it means ABSENT or UNKNOWN, from the
  per-feed completeness declaration in config, never from the shape of your return;
* a **transport failure degrades one connector's fields to UNKNOWN** and lets every other
  field keep resolving. Raise :class:`~mip_contracts.errors.ConnectorUnavailable` and stop
  worrying about it (F3.7);
* **you are never asked twice inside your TTL** (F3.2) — including for a miss;
* **you never write.** Facts go through ``FactWriter``, slots through ``SlotResolver``,
  every fact stamped ``source_kind=enrichment`` with the full provenance quartet.

And one rule you must not break: you receive the canonical record builder's bounded people
list. Do not re-derive people from anywhere else.

The Stage-1 light score
-----------------------

:mod:`mip_enrichment.light_score` is the other thing this component owns: the
100%-of-pool LLM screen, run over *resolved factors only* through the existing
``LLMService`` on a config-named cheap model (Architecture B.7, Tech §6 job 1). It is a
pseudo-connector — same rung, same posture, no writes — and its payload is structurally
incapable of carrying a person. See that module for why.
"""

from __future__ import annotations

from typing import Any

from mip_contracts.config import AppConfig
from mip_contracts.connectors import (
    MISS,
    Connector,
    EnrichmentConnector,
    EnrichmentReport,
    FieldLogEntry,
    FieldResult,
    Found,
    Miss,
    PlannedCall,
)
from mip_contracts.domain import CanonicalRecord, HouseholdSnapshot
from mip_contracts.enums import TTLClass
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .cache import EnrichCache, is_fresh, ttl_days
from .light_score import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_TOKENS,
    PROMPT_VERSION,
    LightScorePrompt,
    LightScoreReport,
    LightScoreScreen,
    factors_for,
    is_resolved,
    payload_for,
    record_for,
    render_prompt,
)
from .planner import (
    CONFIDENT_HIT,
    STRENGTH_FLOOR,
    FieldNeed,
    applicable_weight,
    current_strength,
    expected_completeness_gain,
    footprint_leads,
    footprint_verdict,
    open_needs,
    priorities,
    walk,
)
from .planner import plan as plan_calls
from .provenance import REDACTED, is_secret_param, sanitize_query_url
from .record import build_record
from .registry import (
    CONNECTOR_REGISTRY,
    FREE_TIERS,
    TIER_ORDER,
    RegisteredConnector,
    entries,
    is_free,
    may_run,
    order,
)
from .service import ABSENT_CONFIDENCE, EnrichmentPass, declared_completeness


class NullConnector:
    """A free, licensed, completeness-unestablished connector that finds nothing.

    Kept from step 0 and still useful: it is the shape a connector agent copies, and it is
    the fixture that proves MISS is a *value* — only transport failures raise, and the
    planner converts those to UNKNOWN plus a completeness impact (F3.7, Tech §3).
    """

    tier = "internal"
    cost_per_call = 0.0
    license_confirmed = True
    completeness = "unestablished"
    source_id = "null"
    provides: tuple[str, ...] = ("capacity_band",)
    client_claims = {"capacity_band": "A public record supports the household's capacity picture."}
    ttl_class = TTLClass.identity

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        return dict.fromkeys(fields, MISS)


def plan(
    record: HouseholdSnapshot,
    stage: str = "enrich_free",
    *,
    registry: dict[str, EnrichmentConnector] | None = None,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> list[PlannedCall]:
    """Exposed for audit and backtest: the waterfall's intent, before any spend (C.4).

    ``stage`` selects the tiers in play: ``enrich_free`` plans the zero-cost connectors and
    nothing else. Paid stages are not wired in Phase 2, so any other stage plans over the
    whole registry and — with only free connectors registered — comes back the same.
    """
    registered = entries(
        CONNECTOR_REGISTRY if registry is None else registry,
        free_only=stage == "enrich_free",
    )
    return plan_calls(record, registered=registered, inventory=inventory)


def enrich(
    record: HouseholdSnapshot,
    stage: str = "enrich_free",
    *,
    store: Any,
    config: AppConfig | None = None,
    registry: dict[str, EnrichmentConnector] | None = None,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
    **_: Any,
) -> EnrichmentReport:
    """Run the waterfall over one record (Architecture C.4).

    With no connectors registered this is a real pass that finds nothing and spends nothing
    — which is the honest behaviour of an empty registry, not a stub.
    """
    registered = entries(
        CONNECTOR_REGISTRY if registry is None else registry,
        free_only=stage == "enrich_free",
    )
    return EnrichmentPass(
        store=store,
        config=config or AppConfig(),
        registered=registered,
        inventory=inventory,
    ).run(record)


__all__ = [
    "ABSENT_CONFIDENCE",
    "CONFIDENT_HIT",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_TOKENS",
    "PROMPT_VERSION",
    "CONNECTOR_REGISTRY",
    "FREE_TIERS",
    "MISS",
    "REDACTED",
    "STRENGTH_FLOOR",
    "TIER_ORDER",
    "Connector",
    "EnrichCache",
    "EnrichmentConnector",
    "EnrichmentPass",
    "EnrichmentReport",
    "FieldLogEntry",
    "FieldNeed",
    "FieldResult",
    "Found",
    "LightScorePrompt",
    "LightScoreReport",
    "LightScoreScreen",
    "Miss",
    "NullConnector",
    "PlannedCall",
    "RegisteredConnector",
    "applicable_weight",
    "build_record",
    "current_strength",
    "declared_completeness",
    "enrich",
    "entries",
    "expected_completeness_gain",
    "factors_for",
    "footprint_leads",
    "footprint_verdict",
    "is_free",
    "is_fresh",
    "is_resolved",
    "is_secret_param",
    "may_run",
    "open_needs",
    "order",
    "payload_for",
    "plan",
    "priorities",
    "record_for",
    "render_prompt",
    "sanitize_query_url",
    "ttl_days",
    "walk",
]
