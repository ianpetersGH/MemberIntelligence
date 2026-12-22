"""Evaluation-only reuse through research-owned persistence seams."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Sequence
from uuid import uuid4

from mip_contracts.domain import NewFact, ResearchFlags
from mip_contracts.enums import ResolvedBy, SlotState, SourceKind
from mip_contracts.ids import ClaimId, EvaluationRunId, HouseholdId, Money, PersonId, RunId


class EvaluationResearchReuser:
    """Copy immutable normalized research into a distinct evaluation sandbox.

    The orchestrator selects the mode; research owns cloning its runs, claims, facts, slots,
    and flags. No cache row or mutable household snapshot is shared with the source run.
    """

    def __init__(self, store: Any) -> None:
        self.store = store

    def reuse(
        self,
        *,
        source_household: HouseholdId,
        source_research_run_ids: Sequence[RunId],
        target_run_id: EvaluationRunId,
        target_household: HouseholdId,
        target_person: PersonId,
    ) -> tuple[tuple[RunId, ...], Money]:
        source_snapshot = self.store.snapshot(source_household)
        run_map: dict[RunId, RunId] = {}
        inherited = Decimal(0)
        copied: list[RunId] = []

        for source_run_id in source_research_run_ids:
            source = self.store.get_run(source_run_id)
            if source is None or source.household_id != source_household:
                raise ValueError("eligible reused research run is missing or crossed households")
            copied_run_id = RunId(f"reuse-{uuid4()}")
            claims = [
                claim.model_copy(
                    update={
                        "claim_id": ClaimId(f"{copied_run_id}-c{index}"),
                        "run_id": copied_run_id,
                    }
                )
                for index, claim in enumerate(source.claims, start=1)
            ]
            copied_run = source.model_copy(
                update={
                    "run_id": copied_run_id,
                    "evaluation_run_id": target_run_id,
                    "household_id": target_household,
                    "claims": claims,
                    "parent_run_id": source.run_id,
                    "cache_key": f"evaluation-reuse:{target_run_id}:{source.cache_key}",
                }
            )
            self.store.persist(copied_run)
            run_map[source.run_id] = copied_run_id
            copied.append(copied_run_id)
            inherited += source.cost

        fact_map: dict[Any, Any] = {}
        for fact in source_snapshot.facts:
            if fact.source_kind is not SourceKind.llm_research:
                continue
            copied_research_run = run_map.get(fact.research_run_id)
            if copied_research_run is None:
                continue
            fact_map[fact.fact_id] = self.store.append(
                NewFact(
                    person_id=target_person if fact.person_id is not None else None,
                    household_id=target_household,
                    half=fact.half,
                    category=fact.category,
                    sensitivity=fact.sensitivity,
                    body=dict(fact.body),
                    source_kind=fact.source_kind,
                    source_url=fact.source_url,
                    source_ref=fact.source_ref,
                    confidence=fact.confidence,
                    source_date=fact.source_date,
                    date_status=fact.date_status,
                    research_run_id=copied_research_run,
                    created_by="research:evaluation_reuse",
                )
            )

        for slot in source_snapshot.slots:
            if (
                slot.state is SlotState.UNKNOWN
                or slot.resolved_by is not ResolvedBy.research
                or slot.fact_ref not in fact_map
            ):
                continue
            self.store.resolve(
                target_household,
                slot.slot_name,
                slot.state,
                fact_map[slot.fact_ref],
                ResolvedBy.research,
            )

        flags = source_snapshot.research
        self.store.set_research_flags(
            target_household,
            ResearchFlags(
                research_blocked_ambiguous=flags.research_blocked_ambiguous,
                research_exhausted=flags.research_exhausted,
                last_run_id=run_map.get(flags.last_run_id),
            ),
        )
        return tuple(copied), Money(inherited)


__all__ = ["EvaluationResearchReuser"]
