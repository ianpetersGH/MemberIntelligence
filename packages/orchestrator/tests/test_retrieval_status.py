"""O4 status and GET-only reconciliation: idempotent, redacted, crash-safe."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from mip_contracts.enums import Disambiguator
from mip_contracts.errors import ConfigError
from mip_contracts.ids import ProfileId
from mip_contracts.research import ResearchSeed
from mip_contracts.retrieval import (
    RetrievalBatch,
    RetrievalBatchId,
    RetrievalCallIntent,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    retrieval_request_checksum,
)
from mip_contracts.testing.conformance.retrieval import conformance_request
from mip_contracts.testing.retrieval_store import InMemoryRetrievalStore
from mip_orchestrator.cli import main
from mip_orchestrator.retrieval_status import (
    build_batch_status,
    reconcile_batch,
)

_NOW = datetime(2026, 8, 31, tzinfo=UTC)


class _Source:
    def require_read_only_authority(self) -> None:
        pass

    def read_research_seeds(
        self, profile_ids: tuple[ProfileId, ...]
    ) -> dict[ProfileId, ResearchSeed]:
        return {
            profile_id: ResearchSeed(
                name=f"Opaque {index}",
                spouse_name=None,
                municipality="Alderbrook, NY",
                age_band="40s",
                occupation_hint=None,
                disambiguators=(Disambiguator.employer_hint,),
            )
            for index, profile_id in enumerate(profile_ids, start=1)
        }

    def close(self) -> None:
        pass


def _seed_ambiguous_batch(store: InMemoryRetrievalStore) -> str:
    """Create one batch with a dispatched-but-unknown call carrying a run ID."""
    batch_id = "batch-o4-1"
    store.create_batch(
        RetrievalBatch(
            batch_id=RetrievalBatchId(batch_id),
            manifest_checksum="a" * 64,
            config_version="config-v1",
            config_checksum="b" * 64,
            pricing_version="pricing-v1",
            pricing_checksum="c" * 64,
            schema_version="schema-v1",
            schema_checksum="d" * 64,
            requested_ceiling=4,
            created_at=_NOW,
            sealed_at=_NOW,
            total_calls=1,
        )
    )
    request = conformance_request("call-o4-1", subject_ref="profile-o4-a")
    store.append_call_intent(
        RetrievalCallIntent(
            call_id="call-o4-1",
            batch_id=RetrievalBatchId(batch_id),
            subject_ref="profile-o4-a",
            repeat_ordinal=1,
            provider_name="parallel",
            mode=request.mode,
            tier=request.tier,
            request_checksum=retrieval_request_checksum(request),
            idempotency_key=request.idempotency_key,
            created_at=_NOW,
        ),
        request,
    )
    store.append_call_event(_event("event-1", "call-o4-1", "dispatch", _NOW))
    store.append_call_event(
        _event(
            "event-2",
            "call-o4-1",
            "timeout",
            _NOW.replace(microsecond=1),
            provider_run_id="run-unknown-1",
            outcome=RetrievalEventOutcome.outcome_unknown,
        )
    )
    return batch_id


def _event(
    event_id: str,
    call_id: str,
    kind: str,
    occurred_at: datetime,
    *,
    provider_run_id: str | None = None,
    outcome: Any = None,
) -> Any:
    from mip_contracts.retrieval import RetrievalCallEvent

    return RetrievalCallEvent(
        event_id=event_id,
        call_id=call_id,
        kind=kind,
        occurred_at=occurred_at,
        provider_run_id=provider_run_id,
        outcome=outcome,
    )


class _Transport:
    """GET-only scripted provider look-up; records every GET it performs."""

    def __init__(self, status: str, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.gets: list[str] = []

    def fetch_run(self, *, provider_run_id: str, mode: Any, tier: Any) -> Any:
        from types import SimpleNamespace

        self.gets.append(provider_run_id)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(status=self.status)


def test_status_projects_the_durable_ledger_redacted() -> None:
    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    status = build_batch_status(store, batch_id)
    assert status.batch_id == batch_id
    assert status.total_calls == 1
    assert status.calls[0]["status"] == RetrievalCallStatus.outcome_unknown.value
    assert status.calls[0]["provider_run_id"] == "run-unknown-1"
    assert status.calls[0]["reconcilable"] is True
    assert status.calls[0]["has_result"] is False
    rendered = repr(status.as_dict())
    assert "password" not in rendered and "dsn" not in rendered.lower()


def test_status_unknown_batch_fails_closed_without_leakage() -> None:
    from mip_contracts.errors import ConfigError

    store = InMemoryRetrievalStore()
    with pytest.raises(ConfigError):
        build_batch_status(store, "batch-does-not-exist")


def test_reconciliation_is_get_only_and_records_the_observed_terminal_state() -> None:
    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    transport = _Transport("failed")
    outcomes = reconcile_batch(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=2)
    )
    assert len(outcomes) == 1
    assert outcomes[0].observed == "failed"
    assert outcomes[0].event_appended is True
    assert outcomes[0].result_recorded is True
    # Exactly one GET per uncertain call; never a create.
    assert transport.gets == ["run-unknown-1"]
    assert store._calls["call-o4-1"].status is RetrievalCallStatus.failed
    result = store._results["call-o4-1"]
    assert result.outcome is RetrievalCallStatus.failed
    assert result.admitted_artifacts == ()


def test_reconciliation_advances_past_a_later_durable_event_clock() -> None:
    """A wall clock behind the ledger cannot produce a stale reconciliation event."""

    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    store.append_call_event(
        _event(
            "event-clock-ahead",
            "call-o4-1",
            "poll",
            _NOW.replace(microsecond=50),
            provider_run_id="run-unknown-1",
        )
    )
    outcomes = reconcile_batch(
        store,
        batch_id,
        transport=_Transport("failed"),
        now=lambda: _NOW.replace(microsecond=2),
    )
    assert outcomes[0].observed == "failed"
    assert outcomes[0].event_appended is True
    events = store.call_events("call-o4-1")
    reconciliation = next(event for event in events if event.kind == "reconciliation")
    terminal = next(event for event in events if event.kind == "terminal")
    assert reconciliation.occurred_at == _NOW.replace(microsecond=51)
    assert terminal.occurred_at == _NOW.replace(microsecond=52)


def test_reconciliation_is_idempotent_second_run_is_a_no_op() -> None:
    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    transport = _Transport("failed")
    first = reconcile_batch(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=2)
    )
    assert first[0].event_appended is True
    # Second run: the call is now terminal (failed), so calls_requiring_
    # reconciliation no longer lists it — the transport is not contacted again
    # and nothing changes.
    second = reconcile_batch(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=3)
    )
    assert transport.gets == ["run-unknown-1"]
    assert second == ()
    assert len(store._events) == 4  # dispatch, timeout, reconciliation, terminal


def test_crash_between_reconciliation_and_terminal_recovers_from_the_ledger() -> None:
    """A crashed predecessor's durable observation finishes without a second GET."""
    from mip_contracts.retrieval import RetrievalCallEvent

    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    # Simulate the crash: the reconciliation event commits, the process dies
    # before the terminal event and result are recorded.
    store.append_call_event(
        RetrievalCallEvent(
            event_id="event:call-o4-1:reconciliation",
            call_id="call-o4-1",
            kind="reconciliation",
            occurred_at=_NOW.replace(microsecond=2),
            provider_run_id="run-unknown-1",
            outcome=RetrievalEventOutcome.provider_failed,
        )
    )
    assert store._calls["call-o4-1"].status is RetrievalCallStatus.reconciled
    transport = _Transport("failed")  # must NOT be contacted
    outcomes = reconcile_batch(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=3)
    )
    assert len(outcomes) == 1
    assert outcomes[0].observed == "recovered-durable-observation"
    assert outcomes[0].event_appended is False
    assert outcomes[0].result_recorded is True
    assert transport.gets == []
    assert store._calls["call-o4-1"].status is RetrievalCallStatus.failed
    assert store.call_result("call-o4-1") is not None
    assert len(store._events) == 4  # dispatch, timeout, reconciliation, terminal


def test_transport_failure_leaves_the_call_reconcilable_and_never_raises() -> None:
    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    transport = _Transport("ignored", error=RuntimeError("provider unreachable"))
    outcomes = reconcile_batch(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=2)
    )
    assert outcomes[0].observed.startswith("transport-error:")
    assert outcomes[0].event_appended is False
    assert store._calls["call-o4-1"].status is RetrievalCallStatus.outcome_unknown
    # A later reconciliation can still succeed.
    retry = reconcile_batch(
        store, batch_id, transport=_Transport("completed"), now=lambda: _NOW.replace(microsecond=4)
    )
    assert retry[0].event_appended is True


def test_nonterminal_provider_status_leaves_the_call_reconcilable() -> None:
    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    transport = _Transport("running")
    outcomes = reconcile_batch(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=2)
    )
    assert outcomes[0].observed == "running"
    assert outcomes[0].event_appended is False
    assert outcomes[0].result_recorded is False
    assert store.call("call-o4-1").status is RetrievalCallStatus.outcome_unknown
    assert len(store.call_events("call-o4-1")) == 2


def test_completed_observation_stays_reconciled_without_fabricated_content() -> None:
    """A completed provider observation never fabricates an admitted artifact."""
    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    transport = _Transport("completed")
    outcomes = reconcile_batch(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=2)
    )
    assert outcomes[0].event_appended is True
    assert outcomes[0].result_recorded is False
    call = store._calls["call-o4-1"]
    assert call.status is RetrievalCallStatus.reconciled
    assert store.call_result("call-o4-1") is None


def test_cli_status_and_reconcile_parse_and_stay_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both subcommands are registered and fail closed without a configured store."""
    from io import StringIO

    # The store connect() fails closed without the dedicated DSN; that raises a
    # RuntimeError (not MipError) which would bypass the CLI's value-free
    # rendering, so patch _open_store to the ConfigError-shaped refusal.
    import mip_orchestrator.cli.retrieval_status as status_module

    def refuse() -> None:
        raise ConfigError("dedicated retrieval evaluation store is not configured")

    monkeypatch.setattr(status_module, "_open_store", refuse)

    args_status = ["retrieval", "status", "--batch-id", "batch-x"]
    output = StringIO()
    code = main(args_status, out=output)
    assert code == 1
    assert "configured" in output.getvalue()

    # Reconcile loads its transport first; with no transport entry point
    # configured the command fails closed before touching any store.
    args_reconcile = ["retrieval", "reconcile", "--batch-id", "batch-x"]
    output = StringIO()
    code = main(args_reconcile, out=output)
    assert code == 1
    assert "dedicated provider credential" in output.getvalue()


def test_cli_reconcile_uses_the_shipped_get_only_transport_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The formerly missing production entry point is callable through the CLI."""

    from io import StringIO

    import mip_orchestrator.cli.retrieval_status as status_module
    from mip_orchestrator.entrypoints import load_entrypoint

    builder = load_entrypoint(status_module.RECONCILE_TRANSPORT_ENTRYPOINT)
    assert callable(builder)

    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    transport = _Transport("failed")
    monkeypatch.setattr(status_module, "_open_store", lambda: store)
    monkeypatch.setattr(status_module, "load_entrypoint", lambda _reference: lambda: transport)
    output = StringIO()
    assert main(["retrieval", "reconcile", "--batch-id", batch_id], out=output) == 0
    assert transport.gets == ["run-unknown-1"]
    assert '"call_status": "failed"' in output.getvalue()


def test_abandon_missing_run_id_is_terminal_and_idempotent() -> None:
    from mip_orchestrator.retrieval_status import abandon_call

    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    # Model the crash before any provider identifier was persisted.
    store._events = {
        key: event.model_copy(update={"provider_run_id": None})
        for key, event in store._events.items()
    }
    abandon_call(store, "call-o4-1", now=lambda: _NOW)
    assert store.call("call-o4-1").status is RetrievalCallStatus.cancelled
    assert store.call_result("call-o4-1").outcome is RetrievalCallStatus.cancelled
    assert "missing-provider-run-id" in store.call_events("call-o4-1")[-1].event_id
    before = build_batch_status(store, batch_id)
    abandon_call(store, "call-o4-1", now=lambda: _NOW)
    assert build_batch_status(store, batch_id) == before


def test_completed_observation_invokes_content_recovery() -> None:
    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    recovered = []

    def recover(call: Any, run_id: str) -> bool:
        recovered.append((call.call_id, run_id))
        return True

    reconcile_batch(
        store,
        batch_id,
        transport=_Transport("completed"),
        now=lambda: _NOW,
        recover_completed=recover,
    )
    assert recovered == [("call-o4-1", "run-unknown-1")]


@pytest.mark.parametrize("recoverable", ["run-id", "create-response"])
def test_abandon_refuses_recoverable_calls(recoverable: str) -> None:
    from mip_orchestrator.retrieval_status import abandon_call

    store = InMemoryRetrievalStore()
    _seed_ambiguous_batch(store)
    if recoverable == "create-response":
        store._events = {
            key: event.model_copy(
                update={"provider_run_id": None, "payload_artifact_id": "create:call-o4-1:saved"}
            )
            for key, event in store._events.items()
        }
    before = dict(store._events)
    with pytest.raises(ConfigError, match="recoverable"):
        abandon_call(store, "call-o4-1", now=lambda: _NOW)
    assert store._events == before
    assert store.call_result("call-o4-1") is None


def test_cli_abandon_needs_no_provider_or_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    from io import StringIO

    import mip_orchestrator.cli.retrieval_status as module

    store = InMemoryRetrievalStore()
    _seed_ambiguous_batch(store)
    store._events = {
        key: event.model_copy(update={"provider_run_id": None})
        for key, event in store._events.items()
    }
    monkeypatch.setattr(module, "_open_store", lambda: store)
    monkeypatch.setattr(module, "load_entrypoint", lambda _: pytest.fail("provider loaded"))
    output = StringIO()
    assert main(["retrieval", "abandon", "--call-id", "call-o4-1"], out=output) == 0
    assert '"reason": "missing-provider-run-id"' in output.getvalue()
    assert store.call_result("call-o4-1").outcome is RetrievalCallStatus.cancelled


@pytest.mark.parametrize("missing", ["config", "vault"])
def test_cli_reconcile_reports_missing_recovery_configuration_and_stays_get_only(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    from io import StringIO
    from pathlib import Path

    import mip_orchestrator.cli.retrieval_status as status_module
    import mip_orchestrator.config_io as config_io
    import mip_orchestrator.retrieval_plan as plan
    from mip_orchestrator.cli import retrieval_execute as execution

    store = InMemoryRetrievalStore()
    batch_id = _seed_ambiguous_batch(store)
    transport = _Transport("completed")
    monkeypatch.setattr(status_module, "_open_store", lambda: store)
    monkeypatch.setattr(
        config_io,
        "resolve_config_path",
        lambda _path: None if missing == "config" else Path("unused-config.yaml"),
    )
    monkeypatch.setattr(plan, "retrieval_config_checksum", lambda _config: "b" * 64)
    monkeypatch.delenv("MIP_RETRIEVAL_VAULT_ROOT", raising=False)

    def load(reference: str) -> Any:
        if reference == status_module.RECONCILE_TRANSPORT_ENTRYPOINT:
            return lambda: transport
        if reference == execution.RETRIEVAL_CONFIG_ENTRYPOINT:
            return lambda _path: object()
        raise AssertionError(f"unexpected dependency: {reference}")

    monkeypatch.setattr(status_module, "load_entrypoint", load)
    reason = (
        "retrieval reconciliation requires the batch configuration"
        if missing == "config"
        else "dedicated retrieval evaluation vault is not configured"
    )
    # The second attempt recovers the durable observation without another status GET.
    for _ in range(2):
        output = StringIO()
        assert main(["retrieval", "reconcile", "--batch-id", batch_id], out=output) == 1
        assert reason in output.getvalue()
        assert len(output.getvalue().splitlines()) == 1
        assert store.call("call-o4-1").status is RetrievalCallStatus.reconciled
        assert store.call_result("call-o4-1") is None
    assert transport.gets == ["run-unknown-1"]
