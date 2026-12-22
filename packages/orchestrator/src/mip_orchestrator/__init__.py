"""``orchestrator`` — the stage runner (Architecture B.6).

**Depth: THIN** (MVP §2). Real ``run_state`` with resumability, a real ``BudgetLease`` with
research's reserve-then-reconcile semantics (Tech tenet 7), and real registry execution of
the ladder — which is *config* (:data:`mip_contracts.config.MVP_LADDER`), so reordering it
changes execution order with zero code edits (Architecture E.4).

The runner owns no domain logic and imports no other component. Stages arrive through the
registry as ``"module:callable"`` strings, which is why this package's declared
dependencies are ``mip-contracts`` and PyYAML while the ``mip`` command it ships drives six
components. If the runner grows domain knowledge, that knowledge is in the wrong component.

Phase 4.7 adds cron-friendly ``run_weekly`` / ``run_nightly`` composition services; cron
itself remains an operator deployment choice rather than a framework dependency.
"""

from __future__ import annotations

from mip_contracts.config import MVP_LADDER, StageSpec
from mip_contracts.stages import StageFn

from .bridges import list_households, render_digest, render_dossier
from .budget import INSUFFICIENT_DATA, BudgetBook, RecordBudget, RecordLease
from .cadence import CadenceReport, PhaseReport, run_nightly, run_weekly
from .composition import Composition, build
from .config_io import RuntimeConfig, ladder_with_estimates, load_config
from .entrypoints import EntryPointError, load_entrypoint
from .registry import StageRegistry, missing_stage
from .run_state import (
    InMemoryRunStateStore,
    JsonFileRunStateStore,
    RunStateStore,
    run_id_for,
)
from .runner import Runner, RunReport, StageOutcome
from .stages import assemble, noop_stage

#: Stage functions may register here by name for callers that hold no registry instance.
#: The registry object is the real mechanism; this is the module-level convenience.
STAGE_REGISTRY: dict[str, StageFn] = {}


def register_stage(name: str, fn: StageFn) -> None:
    STAGE_REGISTRY[name] = fn


def ladder() -> tuple[StageSpec, ...]:
    """The configured ladder. Reordering it changes execution order with zero code edits."""
    return MVP_LADDER


__all__ = [
    "INSUFFICIENT_DATA",
    "STAGE_REGISTRY",
    "BudgetBook",
    "CadenceReport",
    "Composition",
    "EntryPointError",
    "InMemoryRunStateStore",
    "JsonFileRunStateStore",
    "RecordBudget",
    "RecordLease",
    "PhaseReport",
    "RunReport",
    "RunStateStore",
    "Runner",
    "RuntimeConfig",
    "StageOutcome",
    "StageRegistry",
    "assemble",
    "build",
    "ladder",
    "ladder_with_estimates",
    "list_households",
    "load_config",
    "load_entrypoint",
    "missing_stage",
    "noop_stage",
    "register_stage",
    "render_digest",
    "render_dossier",
    "run_id_for",
    "run_nightly",
    "run_weekly",
]
