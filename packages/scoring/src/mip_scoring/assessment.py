"""The six-dimension assessment engine (#596, over the #601 contract).

What changed, and why it is the whole point of the module: the MVP engine multiplied a
capacity number by an archetype-similarity number, so a household with **no resolved
capacity evidence** scored a hard zero and a household whose archetype vector had unread
dimensions was measured as *dissimilar*.  Both read a gap as a finding.  Here, a dimension
with no evidence is ``unknown`` or ``unavailable`` and is excluded from the opportunity
mean entirely: the household is ranked on what is actually known about it, and how much
that is stays visible as ``confidence``, ``completeness`` and ``unavailable_share`` rather
than being folded into the number.

Three separations the module keeps structural:

* **Opportunity is not readiness.**  ``opportunity_point`` answers "how well does this
  household fit the club"; ``readiness_state``/``readiness_point`` answer "is anyone here
  actually considering it".  They are different fields from different measurements and
  ``buying_readiness`` carries weight zero in the opportunity formula.
* **Breadth is measured, not named.**  The ranked lane asks for enough assessed weight
  across enough dimensions.  It never asks for a *particular* dimension, so a household
  with no engagement feed and no affinity evidence is still rankable on capacity, regional
  attachment and use-case fit.
* **A missing relationship is neutral.**  No detected tie leaves the dimension ``unknown``,
  which is excluded rather than scored as zero.

Pure and deterministic, like the engine it replaces: no clock, no I/O, no randomness, so
``backtest`` replays an ``as_of`` snapshot through it unchanged.
"""

from __future__ import annotations

from mip_contracts.assessment import (
    ASSESSED_STATES,
    DEFAULT_PROVISIONAL_WEIGHTS,
    DimensionMeasurement,
    HouseholdAssessment,
    ProvisionalWeights,
    aggregate_household_assessment,
)
from mip_contracts.config import AppConfig
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .legacy_measurements import build_legacy_measurements, group_by_candidate
from .params import DEFAULT_PARAMS, EngineParams

#: The generation stamped on every row this engine produces.
MODEL_VERSION = "scoring-sixdim-1.0.0"


class AssessmentEngine:
    """``snapshot -> HouseholdAssessment``.  The seam #596 S2-S4 and #618 S11 consume.

    The engine reads measurements and nothing else.  Each dimension uses supplied rows
    when at least one is assessed; otherwise the legacy slot adapter supplies that dimension.
    Either way the engine never opens an evidence record, which is what keeps the #283 import rail true.
    """

    model_version = MODEL_VERSION

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        params: EngineParams | None = None,
        model_version: str = MODEL_VERSION,
        inventory: tuple[SlotSpec, ...] | None = None,
    ) -> None:
        self.config = config or AppConfig()
        self.params = params or DEFAULT_PARAMS
        self.model_version = model_version
        self.inventory = inventory or tuple(self.config.slot_inventory) or DEFAULT_SLOT_INVENTORY

    @property
    def weights(self) -> ProvisionalWeights:
        """The stamped formula.  ``AppConfig`` defaults to #601's provisional weight set."""
        try:
            return self.config.assessment.provisional_weights()
        except AttributeError:  # pragma: no cover - only a hand-built partial config
            return DEFAULT_PROVISIONAL_WEIGHTS

    def measurements_for(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> tuple[DimensionMeasurement, ...]:
        """The measurement set this snapshot is assessed on.

        Exposed rather than inlined so fixtures, the S5 before/after report and #618's
        producers can all inspect exactly what the engine saw.
        """
        assessed_dimensions = {
            row.dimension for row in snapshot.measurements if row.state in ASSESSED_STATES
        }
        legacy = build_legacy_measurements(
            snapshot,
            config=self.config,
            params=self.params,
            weights=self.weights,
            include_research=include_research,
            inventory=self.inventory,
        )

        return tuple(
            row for row in snapshot.measurements if row.dimension in assessed_dimensions
        ) + tuple(row for row in legacy if row.dimension not in assessed_dimensions)

    def assess(
        self,
        snapshot: HouseholdSnapshot,
        *,
        include_research: bool = True,
        caps: tuple[str, ...] = (),
        measurements: tuple[DimensionMeasurement, ...] | None = None,
    ) -> HouseholdAssessment:
        if measurements is None:
            measurements = self.measurements_for(snapshot, include_research=include_research)
        return aggregate_household_assessment(
            snapshot.household_id,
            group_by_candidate(measurements),
            weights=self.weights,
            caps=caps,
        )


__all__ = ["MODEL_VERSION", "AssessmentEngine"]
