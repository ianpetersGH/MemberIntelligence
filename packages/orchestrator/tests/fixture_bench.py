"""Recorded no-network R2 callback for the outer ``mip bench`` CLI test."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from mip_contracts.ids import Money
from mip_contracts.research import ResearchOutput
from mip_contracts.testing import GOLDEN_RESEARCH_RUNS
from mip_gates.bench import normalise


def run_case(**_kwargs: Any) -> SimpleNamespace:
    output = ResearchOutput.model_validate(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)
    run, _claims = normalise(output)
    return SimpleNamespace(
        run=run.model_copy(update={"cost": Money("0.25")}),
        cost=Money("0.25"),
        latency_seconds=0.125,
        cached=False,
    )
