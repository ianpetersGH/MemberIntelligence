"""Entity resolution (Architecture C.10).

Only ``confirmed`` carries a household binding. The type makes ``probable.household``
*absent* rather than optional-and-hopefully-unused: a validator rejects any Resolution
below Confirmed that carries one (F3.8, Tech §3).
"""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .address_join import is_address_join_key
from .enums import EntityTier
from .ids import DeedId, HouseholdId


class PersistedRouteEvidence(BaseModel):
    """Sanitised, durable evidence available to deterministic entity routes.

    The key is versioned by :mod:`mip_contracts.address_join`; raw addresses are
    intentionally absent from this contract and its backing table.
    """

    model_config = ConfigDict(extra="forbid")

    entity_name: str
    route: str
    address_join_key: str
    disposition: str
    observed_at: date | None = None
    origin_kind: str
    origin_ref: str

    @model_validator(mode="after")
    def _requires_a_versioned_join_key(self) -> PersistedRouteEvidence:
        if not is_address_join_key(self.address_join_key):
            raise ValueError(
                "persisted entity route evidence requires a versioned address join key"
            )
        return self


class RouteEvidence(BaseModel):
    """One link in the deterministic route chain (parcel tax-mailing -> DOS -> RP-5217 ->
    mortgage instruments -> §206 publication)."""

    model_config = ConfigDict(extra="forbid")

    route: str
    detail: str
    #: The normalized address join key used for deterministic corroboration.
    address_hash: str | None = None
    observed_at: date | None = None
    #: Additive adapter metadata used only to persist the non-renderable route-evidence
    #: record. Existing resolution output consumers may ignore it.
    entity_name: str | None = None
    disposition: str | None = None
    origin_kind: str | None = None
    origin_ref: str | None = None


class DeedInstrument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Stable canonical staging-row key and the audit subject for any R3 work.
    deed_id: DeedId
    instrument_id: str
    grantee_name: str
    parcel_id: str | None = None
    consideration: float | None = None
    recorded_on: date | None = None


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tier: EntityTier
    #: Populated ONLY when ``tier == confirmed`` — validator-enforced.
    household: HouseholdId | None = None
    #: >= 2 independent corroborations required for confirmed (Tech §3).
    corroborations: list[RouteEvidence] = Field(default_factory=list)
    #: probable -> research-note text, never action (F3.8).
    note: str | None = None

    @model_validator(mode="after")
    def _binding_only_when_confirmed(self) -> Resolution:
        if self.tier is EntityTier.confirmed:
            if self.household is None:
                raise ValueError("a confirmed resolution must carry its household binding")
            if len(self.corroborations) < 2:
                raise ValueError(
                    "confirmed requires >= 2 independent corroborations (Tech §3); below that "
                    "the tier is probable or unresolved"
                )
        elif self.household is not None:
            raise ValueError(
                "only tier=confirmed carries a household binding — below Confirmed renders as "
                "unresolved, flagged, never presented as fact (F3.8)"
            )
        return self


@runtime_checkable
class EntityResolutionService(Protocol):
    def resolve(self, grantee_name: str, instrument: DeedInstrument) -> Resolution: ...


__all__ = [
    "DeedInstrument",
    "EntityResolutionService",
    "PersistedRouteEvidence",
    "Resolution",
    "RouteEvidence",
]
