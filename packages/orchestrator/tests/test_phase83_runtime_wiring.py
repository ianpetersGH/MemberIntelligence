from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from mip_contracts.config import AppConfig, FirstPartyConfig
from mip_contracts.enums import EvaluationJobState
from mip_contracts.first_party import (
    CanonicalEventKind,
    DetectorKind,
    DetectorRule,
)
from mip_contracts.testing import InMemoryStore
from mip_orchestrator.cli import build_parser
from mip_orchestrator.first_party import build_first_party_policy

NOW = datetime(2026, 8, 8, tzinfo=UTC)


def _config() -> AppConfig:
    rule = DetectorRule(
        detector=DetectorKind.inbound_lead,
        required_event_kinds=(CanonicalEventKind.crm_lead,),
        approved_binding_ids=("binding-v1",),
        history_window_days=365,
        complete_history_required=False,
        entry_strength=0.4,
        cooldown_seconds=60,
        minimum_count=1,
        normalization_rule="none",
    )
    return AppConfig(
        first_party=FirstPartyConfig(
            policy_version="production-v1",
            policy_created_at=NOW,
            rules=(rule,),
            stronger_entry_order=(DetectorKind.inbound_lead,),
        )
    )


def test_policy_builder_is_closed_and_bound_to_the_full_config_checksum() -> None:
    first = build_first_party_policy(_config())
    changed = build_first_party_policy(
        _config().model_copy(
            update={"dossier_prose_enabled": True, "adversarial_render_review_enabled": True}
        )
    )
    assert first.rules[0].approved_binding_ids == ("binding-v1",)
    assert first.applied_config_checksum != changed.applied_config_checksum
    assert first.policy_checksum != changed.policy_checksum


def test_configured_runtime_refuses_a_store_without_the_exact_execution_protocol() -> None:
    from mip_orchestrator.composition import _configured_candidate_execution_store

    store = InMemoryStore()
    assert _configured_candidate_execution_store(store) is store
    with pytest.raises(TypeError, match="CandidateExecutionStore"):
        _configured_candidate_execution_store(SimpleNamespace())


def test_source_apply_and_status_are_real_cli_commands() -> None:
    parser = build_parser()
    for action in ("apply", "status"):
        args = parser.parse_args(
            [
                "source",
                action,
                "--replay",
                "replay-1",
                "--binding",
                "binding-1",
                "--origin-class",
                "live",
                "--effective-cutoff",
                "2026-08-08T12:00:00Z",
            ]
        )
        assert args.func.__name__ == f"cmd_source_{action}"


def test_first_party_writer_dsn_is_same_target_distinct_and_closed(monkeypatch) -> None:
    import mip_orchestrator.first_party as module

    class Store:
        def __init__(self, *, target, principal, writer, runtime):
            self.target = target
            self.posture = SimpleNamespace(
                principal=principal,
                first_party_authority_allowed=writer,
                runtime_authority_allowed=runtime,
            )
            self.closed = False

        def first_party_target_identity(self):
            return self.target

        def first_party_principal_posture(self):
            return self.posture

        def require_first_party_mutation_authority(self):
            assert self.posture.first_party_authority_allowed

        def close(self):
            self.closed = True

    @dataclass
    class Foundation:
        store: object

    runtime = Store(target=("db", "host", 5432), principal="runtime", writer=False, runtime=True)
    writer = Store(target=("db", "host", 5432), principal="writer", writer=True, runtime=False)
    monkeypatch.setenv(module.FIRST_PARTY_DSN_ENV_VAR, "postgresql://redacted")
    monkeypatch.setattr(module, "load_entrypoint", lambda _reference: lambda *_a, **_k: writer)
    with module.first_party_mutation_foundation(Foundation(runtime)) as foundation:
        assert foundation.store is writer
        assert not writer.closed
    assert writer.closed


def test_phase83_application_queue_requires_and_propagates_exact_effect(monkeypatch) -> None:
    from packages.orchestrator.tests.test_atomic_queue import _job, _run, _seed

    from mip_contracts.evaluation import EvaluationRequest
    from mip_orchestrator.evaluation import EvaluationApplicationService

    inner = InMemoryStore()
    revision = _seed(inner)
    captured = []

    class Store:
        def __getattr__(self, name):
            return getattr(inner, name)

        def seed_revision(self, revision_id):
            stored = inner.seed_revision(revision_id)
            assert stored is not None
            return stored.model_copy(update={"candidate_effect_id": "candidate-admission-1"})

        def queue_evaluation(self, run, job, **kwargs):
            captured.append(job)
            return run.run_id

    service = EvaluationApplicationService(store=Store(), config=AppConfig())
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    preflight = service.preflight(request)
    service.queue_candidate(request, preflight.fingerprint, "candidate-admission-1")
    assert captured[0].candidate_effect_id == "candidate-admission-1"
    assert captured[0].state is EvaluationJobState.queued

    with pytest.raises(ValueError, match="dedicated exact-effect queue path"):
        service.queue(request, service.preflight(request).fingerprint)
    with pytest.raises(ValueError, match="dedicated exact-effect queue path"):
        service.queue_candidate(
            request,
            service.preflight(request).fingerprint,
            "different-candidate-effect",
        )

    legacy_run = _run(revision, "legacy", "a" * 64)
    assert _job(legacy_run.run_id, "legacy-job").candidate_effect_id is None
