from __future__ import annotations

from mip_contracts.config import AppConfig
from mip_contracts.evaluation import (
    EvaluationRequest,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import ModelRef
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.evaluation import EvaluationApplicationService, StalePreflight
from mip_workbench.commands import WorkbenchCommands


class _DurableTestStore:
    """Exercises service semantics while Postgres integration remains a separate suite."""

    def __init__(self) -> None:
        self._inner = InMemoryStore()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _config(model: str) -> AppConfig:
    return AppConfig.model_validate(
        {"routing": {"entries": [{"task": "research_r1", "chain": [model]}]}}
    )


def test_stale_preflight_is_rejected_instead_of_silently_recomputed() -> None:
    store = _DurableTestStore()
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("Casey")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    selected = {"low": _config("test/low"), "high": _config("test/high")}
    service = EvaluationApplicationService(
        store=store, config=selected["low"], profile_resolver=lambda profile: selected[profile]
    )
    low_request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    high = service.preflight(
        EvaluationRequest(seed_revision_id=revision.revision_id, profile="high")
    )
    low = service.preflight(low_request)
    assert low.snapshot.routes[0].chain == (ModelRef("test/low"),)
    assert high.snapshot.routes[0].chain == (ModelRef("test/high"),)

    selected["low"] = _config("test/changed")
    try:
        service.queue(low_request, low.fingerprint)
    except StalePreflight:
        pass
    else:  # pragma: no cover - executable assertion, kept explicit for mutation review
        raise AssertionError("queueing a stale preflight must fail")
