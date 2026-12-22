"""Two stage functions, named as config entry points.

They exist so the CLI's ladder-reorder test reorders *loadable* rungs — proving the order
came from config rather than from a stage failing early. They record their own order, which
is the only thing the test needs to see.
"""

from __future__ import annotations

from mip_contracts.enums import StageStatus
from mip_contracts.ids import Money
from mip_contracts.stages import StageContext, StageResult

ORDER: list[str] = []


def _record(ctx: StageContext, cost: str) -> StageResult:
    ORDER.append(ctx.stage)
    return StageResult(status=StageStatus.advanced, cost=Money(cost), detail={"stage": ctx.stage})


def alpha(ctx: StageContext) -> StageResult:
    return _record(ctx, "0.10")


def beta(ctx: StageContext) -> StageResult:
    return _record(ctx, "0.20")


def reset() -> None:
    ORDER.clear()


__all__ = ["ORDER", "alpha", "beta", "reset"]
