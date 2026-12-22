"""The Stage-1 light-score payload and output (Tech §6 job 1, Architecture B.7).

**Additive to the frozen contracts (Phase 2 step 2.7).** Nothing existing changed shape.

The light score is the one model call that runs over *100% of the pool*, which makes it the
one model call whose payload must be incapable of carrying a person. So the payload here is
**structural only**: a factor is a slot name from the frozen inventory, its family, its
resolved state, its weight, and how it was resolved. There is no free-text field anywhere
in :class:`LightScorePayload` — not on the record, not on the factor — and no field that a
name, an address, an employer, a URL or a fact body could travel in.

That is the same enforcement ``research`` gets from :class:`~mip_contracts.research.
ResearchTaskPayload`, applied harder: research *needs* a name to search for and pays for it
with two-anchor discipline; the light score needs nothing but the shape of what is already
resolved, so it is handed nothing else (Tech tenet 2 — PII stays home; F9.10).

**Resolved factors only.** :class:`LightScoreFactor` forbids
:attr:`~mip_contracts.enums.SlotState.UNKNOWN`. An UNKNOWN slot is the absence of a
finding, and a screen that could see absence would be a screen that could punish it — the
exact thing FR8 and F2.6 forbid. The model sees what is known and nothing about what is not.

**The output is one scoring feature.** :attr:`LightScoreRow.signal_strength`, with a
verdict for the route-or-cut decision config makes (Phase 2 §3 step 2.9). Its schema is
frozen at :func:`mip_contracts.schemas.light_score_output_schema`, and ``llm`` validates
against that artefact rather than against whatever pydantic model a caller passed — so a
model that returns something else fails closed instead of reaching ``scoring``.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import LightScoreVerdict, ResolvedBy, SignalFamily, SlotState, SourceKind
from .ids import HouseholdId

#: The states a factor may carry. UNKNOWN is absent on purpose (see the module docstring).
RESOLVED_STATES: frozenset[SlotState] = frozenset(
    {SlotState.CONFIRMED, SlotState.ABSENT, SlotState.CONTRADICTED}
)


class LightScoreFactor(BaseModel):
    """One resolved slot, as the screen sees it. Structure, never content."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot_name: str
    family: SignalFamily
    state: SlotState
    value_weight: float = Field(gt=0.0, le=1.0)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    #: Month precision. A resolution's *recency* is a signal; the exact day is not, and a
    #: full timestamp is one more thing to leak.
    as_of_month: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    source_kind: SourceKind | None = None
    resolved_by: ResolvedBy | None = None

    @model_validator(mode="after")
    def _resolved_only(self) -> LightScoreFactor:
        if self.state not in RESOLVED_STATES:
            raise ValueError(
                f"light_score factors are resolved slots only; {self.slot_name!r} is "
                f"{self.state}. An UNKNOWN slot is the absence of a finding, and a screen "
                "that could see absence could punish it (FR8, F2.6)."
            )
        return self

    @staticmethod
    def month_of(when: date | None) -> str | None:
        return f"{when.year:04d}-{when.month:02d}" if when is not None else None


class LightScoreRecord(BaseModel):
    """One household in a batch. Identified by its opaque id and nothing else.

    ``household_id`` is a surrogate key, not a person: it is what the reply is joined back
    on. There is deliberately no ``label`` field — a household label is a family name.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    factors: tuple[LightScoreFactor, ...] = ()
    #: Completeness denominator context, so "two resolved of three applicable" and "two of
    #: twenty" are distinguishable to the screen. Counts only.
    applicable_slots: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _factors_are_distinct(self) -> LightScoreRecord:
        names = [factor.slot_name for factor in self.factors]
        if len(names) != len(set(names)):
            raise ValueError("a record carries at most one factor per slot")
        return self


class LightScorePayload(BaseModel):
    """A batch of records for one ``llm.complete(light_score, …)`` call.

    Batched because the economics are the point: this pass runs over the whole pool, and a
    call per record would spend the saving on overhead (Phase 2 §3 — pennies per hundred).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    records: tuple[LightScoreRecord, ...] = Field(min_length=1)
    #: Bounds travel with the payload, as they do for research (F3.14).
    max_tokens: int = Field(default=2_000, gt=0)
    prompt_version: str = "light-score-v1"

    @model_validator(mode="after")
    def _records_are_distinct(self) -> LightScorePayload:
        ids = [str(record.household_id) for record in self.records]
        if len(ids) != len(set(ids)):
            raise ValueError("a batch carries each household at most once")
        return self

    def household_ids(self) -> tuple[str, ...]:
        return tuple(str(record.household_id) for record in self.records)


class LightScoreRow(BaseModel):
    """The screen's answer for one household — one scoring feature plus its verdict."""

    model_config = ConfigDict(extra="forbid")

    household_id: str
    verdict: LightScoreVerdict
    #: The scoring feature. Bounded 0–1 so a mis-scaled reply cannot dominate anything.
    signal_strength: float = Field(ge=0.0, le=1.0)
    families_of_interest: tuple[SignalFamily, ...] = ()


class LightScoreOutput(BaseModel):
    """The frozen reply shape. One row per record, no extras, no prose."""

    model_config = ConfigDict(extra="forbid")

    scores: list[LightScoreRow] = Field(default_factory=list)


__all__ = [
    "RESOLVED_STATES",
    "LightScoreFactor",
    "LightScoreOutput",
    "LightScorePayload",
    "LightScoreRecord",
    "LightScoreRow",
]
