"""The stage registry (Architecture C.3, E.4).

Stages are named in config as ``"module:callable"`` and resolved here. The runner never
imports a component; it asks the registry for the callable a config string points at.

Two behaviours matter beyond the import:

* **overrides** — a test registers a :class:`~mip_contracts.testing.fakes.FakeStageFn`
  against the same entry-point string the config names. That is how cut/route/defer/budget/
  resume paths are exercised without a single domain component existing;
* **missing stages** — during the MVP build the ladder names components that are still
  being written. A missing stage resolves to :func:`missing_stage`, which returns
  ``deferred`` and says why: FR4's rule is that an unproven record defers to the next pass
  rather than being discarded, and a stage that never ran is the definition of unproven.
  ``strict=True`` turns the same situation into a startup failure, which is what a
  production config wants.
"""

from __future__ import annotations

from mip_contracts.config import StageSpec
from mip_contracts.enums import StageStatus
from mip_contracts.ids import Money
from mip_contracts.stages import StageContext, StageFn, StageResult

from .entrypoints import EntryPointError, try_load_entrypoint


def missing_stage(reference: str, detail: str = "") -> StageFn:
    """A stage whose component does not exist yet. It defers, and it says so.

    ``deferred``, never ``cut`` and never ``advanced``: a stub that reported ``advanced``
    would be written into ``run_state`` as complete, and the real stage would then be
    skipped forever on resume. The honest status is the one that keeps the work owed.
    """

    def _stage(ctx: StageContext) -> StageResult:
        return StageResult(
            status=StageStatus.deferred,
            cost=Money(0),
            detail={
                "stage": ctx.stage,
                "entrypoint": reference,
                "reason": "stage entry point is not loadable in this build",
                "detail": detail,
            },
        )

    return _stage


class StageRegistry:
    """Resolves :class:`StageSpec` entry points to callables, with a test override map."""

    def __init__(
        self,
        *,
        overrides: dict[str, StageFn] | None = None,
        strict: bool = False,
    ) -> None:
        self.overrides: dict[str, StageFn] = dict(overrides or {})
        self.strict = strict
        #: Entry points that failed to load, kept so the runner can report them once.
        self.unresolved: dict[str, str] = {}

    def register(self, entrypoint: str, fn: StageFn) -> None:
        """Bind a callable to an entry-point name without importing anything."""
        self.overrides[entrypoint] = fn

    def resolve(self, spec: StageSpec) -> StageFn:
        reference = spec.stage_fn_entrypoint
        if reference in self.overrides:
            return self.overrides[reference]
        loaded, error = try_load_entrypoint(reference)
        if loaded is not None:
            if not callable(loaded):
                raise EntryPointError(reference, "entry point is not callable")
            return loaded
        assert error is not None
        if self.strict:
            raise error
        self.unresolved[spec.name] = error.detail
        return missing_stage(reference, error.detail)


__all__ = ["StageRegistry", "missing_stage"]
