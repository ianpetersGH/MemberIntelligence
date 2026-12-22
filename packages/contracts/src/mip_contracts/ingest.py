"""Ingest adapters (Architecture C.12).

Adapter *output* is what is frozen; adapter internals absorb whatever the vendor exposes
(Architecture E.9). A new source is a new adapter, not a new pipeline.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import SourceKind
from .ids import DeedId, FactId, HouseholdId, PersonId


class DateRange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start: date
    end: date


class RawBatch(BaseModel):
    """What ``pull`` returns. It lands in ``vault/`` (immutable, dated, encrypted) before
    parse — reprocessing is always possible from vault."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    window: DateRange
    vault_path: str
    row_count: int = 0
    payload: list[dict[str, Any]] = Field(default_factory=list)


class CanonicalRow(BaseModel):
    """The frozen output shape. Per-source row models specialise ``body``."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    source_kind: SourceKind
    external_ref: str
    body: dict[str, Any] = Field(default_factory=dict)
    observed_at: datetime | None = None
    #: Client-facing cache derived from the typed birth date carried in ``body`` (F2.5).
    age_band: str | None = None


class IngestReport(BaseModel):
    """The operator's health surface."""

    model_config = ConfigDict(extra="forbid")

    rows: int = 0
    fill_rates: dict[str, float] = Field(default_factory=dict)
    entity_grantees: int = 0
    ignored: int = 0
    errors: list[str] = Field(default_factory=list)


class TerritorialDeedRecord(BaseModel):
    """Sanitised deed staging row shared by ingest and the territorial detector.

    Entity-named deeds cannot attach to ``fact`` because doing so would require inventing a
    person or household.  This typed staging row is the additive seam between the area pull
    and entity resolution.

    The row carries both the parsed street addresses and their join-key hashes. The hashes
    are what entity resolution joins on across the DOS, parcel and deed sources
    (``mip_contracts.address_join``); the plaintext is what the digest and dossier render
    from (ADR-0029, issue #589). The raw source payload stays in the vault under its own
    retention.
    """

    model_config = ConfigDict(extra="forbid")

    deed_id: DeedId
    source_id: str
    instrument_ref: str
    grantee_name: str
    grantee_kind: Literal["person", "entity"]
    household_id: HouseholdId | None = None
    person_id: PersonId | None = None
    fact_ref: FactId | None = None
    consideration_band: str
    municipality: str
    recorded_on: date | None = None
    parcel_ref: str | None = None
    #: The situs address as the source states it — the deed's street number and name with
    #: the municipality, or the parcel roll's location line. ``None`` when the source row
    #: carried none, or for rows ingested before migration 0011 and not yet backfilled.
    property_address: str | None = None
    #: The assessment roll's tax-mailing address, where the parcel join supplied one.
    tax_mailing_address: str | None = None
    property_address_hash: str | None = None
    tax_mailing_address_hash: str | None = None
    vault_path: str
    ingested_at: datetime

    @model_validator(mode="after")
    def _binding_matches_grantee_kind(self) -> TerritorialDeedRecord:
        bindings = (self.household_id, self.person_id, self.fact_ref)
        if self.grantee_kind == "person" and any(value is None for value in bindings):
            raise ValueError("a person-named deed requires household, person, and fact bindings")
        if self.grantee_kind == "entity" and any(value is not None for value in bindings):
            raise ValueError(
                "an entity-named deed must not create or bind a fake person, household, or fact"
            )
        return self


@runtime_checkable
class IngestSource(Protocol):
    source_id: str
    #: Per-feed declaration deciding ABSENT vs UNKNOWN downstream (Tech §2).
    completeness: Literal["complete", "unestablished"]

    def pull(self, window: DateRange) -> RawBatch: ...

    def parse(self, raw: RawBatch) -> list[CanonicalRow]: ...


__all__ = [
    "CanonicalRow",
    "DateRange",
    "IngestReport",
    "IngestSource",
    "RawBatch",
    "TerritorialDeedRecord",
]
