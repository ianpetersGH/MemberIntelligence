"""The one stage the orchestrator owns: Stage 0 assembly.

The MVP ladder's first rung is ``mip_orchestrator.stages:assemble``
(:data:`mip_contracts.config.MVP_LADDER`). It is orchestrator-owned because it has no
domain content: it reads the record the runner already handed it, reports what is there,
and admits it to the ladder. Every *other* rung belongs to the component that owns its
meaning, reached by entry-point name and never by import.

Assembly is a **route** stage, not a cut (FR2). It never eliminates a record on thinness —
a thin record is exactly the one the ladder exists to spend on.
"""

from __future__ import annotations

from mip_contracts.enums import SlotState, StageStatus
from mip_contracts.ids import Money
from mip_contracts.stages import StageContext, StageResult


def assemble(ctx: StageContext) -> StageResult:
    """Stage 0 — assemble the record and admit it.

    A record with no applicable slots was never seeded.
    That defers rather than cuts: there is nothing to prove it *should not* be here, only
    an absence of anything to work with (FR4).
    """
    record = ctx.record
    applicable = [slot for slot in record.slots if slot.applicable]
    resolved = [slot for slot in applicable if slot.state is not SlotState.UNKNOWN]
    detail = {
        "stage": ctx.stage,
        "household": record.household_id,
        "label": record.label,
        "people": len(record.people),
        "facts": len(record.facts),
        "slots_applicable": len(applicable),
        "slots_resolved": len(resolved),
        "slots_unknown": len(applicable) - len(resolved),
        "surfaced_by": record.entry.surfaced_by if record.entry else None,
        "research_blocked_ambiguous": record.research.research_blocked_ambiguous,
    }
    if not applicable:
        return StageResult(
            status=StageStatus.deferred,
            cost=Money(0),
            detail={**detail, "reason": "no applicable slots — nothing has been seeded"},
        )
    return StageResult(status=StageStatus.advanced, cost=Money(0), detail=detail)


def noop_stage(ctx: StageContext) -> StageResult:
    """A stage that does nothing and says so.

    ``deferred``, not ``cut``: FR4's rule is that a record failing at low completeness is
    *unproven* and defers to the next pass rather than being discarded. A stub reporting
    ``advanced`` would be written into ``run_state`` as complete and skipped forever.
    """
    return StageResult(
        status=StageStatus.deferred,
        cost=Money(0),
        detail={"stage": ctx.stage, "reason": "stage not implemented"},
    )


__all__ = ["assemble", "noop_stage"]
