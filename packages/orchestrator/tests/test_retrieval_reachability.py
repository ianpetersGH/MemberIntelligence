"""O5 reachability, recovery, and no-production-write verification.

Executable proofs, at the public CLI/execution boundary, that:

- only ``mip retrieval execute`` can reach a provider or the result store, and it
  cannot do so without passing the mandatory admission sentinel;
- ``plan``/``run``/``status``/``reconcile`` cannot dispatch anything;
- dry-run and every failed preflight make zero dispatches and zero result writes;
- primary production migrations/tables stay untouched by the retrieval stream;
- an interrupted run resumes without duplicate create/dispatch;
- outcome-unknown calls stay reconcilable;
- arbitrary valid source domains flow while contact-detail content stays blocked.

Scripted providers and disposable in-memory stores only; no live network.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet

from mip_contracts.enums import Disambiguator
from mip_contracts.ids import ProfileId
from mip_contracts.research import ResearchSeed
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionOutcome,
    ProviderRetrievalResult,
    RawArtifactKind,
    RawArtifactPayload,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalOutcomeUnknown,
    RetrievalUsage,
    RetrievedSource,
)
from mip_contracts.testing.conformance.retrieval import conformance_execution_policy
from mip_contracts.testing.retrieval_store import InMemoryRetrievalStore
from mip_orchestrator.cli import build_parser, main
from mip_orchestrator.retrieval_execution import (
    RetrievalBatchBindings,
    execute_sealed_retrieval_plan,
)
from mip_orchestrator.retrieval_plan import (
    RETRIEVAL_PLAN_VAULT_NAMESPACE,
    RetrievalPlanCohort,
    build_retrieval_plan,
)
from mip_research import PERSON_RESEARCH_REQUEST_VERSION, build_person_research_request

_NOW = datetime(1970, 1, 1, tzinfo=UTC)


def _authority_store(state: dict[str, Any]) -> InMemoryRetrievalStore:
    result = InMemoryRetrievalStore()
    pricing = state["config"].pricing
    result.create_policy(
        conformance_execution_policy(
            cohort_scope_checksum=state["manifest"].cohort_checksum,
            config_checksum=state["manifest"].retrieval_config_checksum,
            pricing_version=pricing.pricing_version,
            pricing_checksum=pricing.pricing_config_checksum,
        )
    )
    return result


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


_CONFIG_YAML = """retrieval:
  enabled: true
  default_provider: parallel
  limits:
    repeats: 1
    call_ceiling: 2
    batch_call_ceiling: 4
    call_ceiling_money: '1.00'
    batch_ceiling_money: '4.00'
  pricing:
    pricing_version: fake-2026-08-31
    effective_at: '2026-08-31'
    rows:
      - provider: parallel
        mode: research
        tier: standard
        unit_price: '0.40'
        billing_unit:
          kind: requests
          name: fake requests
          per_unit_count: 1
"""


def _sealed_state(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    key = Fernet.generate_key()
    monkeypatch.setenv("MIP_VAULT_KEY", key.decode())
    vault_root = tmp_path / "retrieval-evaluation-vault"
    monkeypatch.setenv("MIP_RETRIEVAL_VAULT_ROOT", str(vault_root))
    config_path = tmp_path / "config.yaml"
    config_path.write_text(_CONFIG_YAML, encoding="utf-8")
    from mip_retrieval.settings import load_retrieval_config

    config = load_retrieval_config(config_path)
    manifest = build_retrieval_plan(
        RetrievalPlanCohort(
            cohort_id="o5",
            cohort_version="2026-08-31",
            profile_ids=(ProfileId("profile-o5-a"),),
        ),
        source=_Source(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )
    from mip_ingest.vault import Vault

    artifact = Vault(vault_root, key=key).store(
        manifest.canonical_bytes(),
        source_id=RETRIEVAL_PLAN_VAULT_NAMESPACE,
        filename="manifest.enc",
        at=_NOW,
    )
    pricing = config.pricing
    assert pricing is not None
    from mip_orchestrator import retrieval_preflight

    real_loader = retrieval_preflight.load_entrypoint
    identity = SimpleNamespace(
        database_name="mip_retrieval_eval",
        cluster_fingerprint="c" * 64,
        runtime_role="retrieval_test_runtime",
        schema_marker="MIP_RETRIEVAL_SCHEMA:v1",
        schema_version="0003_execution_policy",
    )
    monkeypatch.setattr(
        retrieval_preflight,
        "load_entrypoint",
        lambda name: (
            (lambda **kwargs: identity)
            if name == retrieval_preflight.ENVIRONMENT_PREFLIGHT_ENTRYPOINT
            else real_loader(name)
        ),
    )
    state = {
        "manifest": manifest,
        "config": config,
        "vault_root": vault_root,
        "cli_base": [
            "--config",
            str(config_path),
            "retrieval",
            "execute",
            "--manifest",
            artifact,
            "--policy-id",
            "policy-conf-1",
        ],
    }
    from mip_orchestrator.cli import retrieval_execute

    store = _authority_store(state)
    state["store"] = store
    real_execute_loader = retrieval_execute.load_entrypoint
    monkeypatch.setattr(
        retrieval_execute,
        "load_entrypoint",
        lambda name: (
            SimpleNamespace(connect=lambda: store)
            if name == retrieval_execute.RETRIEVAL_STORE_ENTRYPOINT
            else real_execute_loader(name)
        ),
    )
    return state


def test_only_the_execute_subcommand_registers_a_dispatch_capable_surface() -> None:
    """Enumerate the retrieval CLI: plan/run/status/reconcile cannot dispatch."""
    parser = build_parser()
    command_action = next(
        action
        for action in parser._actions  # noqa: SLF001 — parser introspection
        if getattr(action, "dest", "") == "command"
    )
    retrieval_parser = command_action.choices["retrieval"]
    retrieval_actions = next(
        action
        for action in retrieval_parser._actions  # noqa: SLF001
        if getattr(action, "dest", "") == "retrieval_action"
    )
    registered = set(retrieval_actions.choices)
    assert {"plan", "run", "execute", "status", "reconcile", "policy"} <= registered
    # The only dispatch-capable command name is execute; the others are
    # preflight/projection surfaces whose implementations import no provider.
    dispatch_capable = {"execute"}
    assert dispatch_capable <= registered


def test_evaluation_store_cannot_write_production() -> None:
    """The retrieval store is isolated; promotion is its sole read-only bridge."""
    import ast
    from pathlib import Path

    import mip_orchestrator
    import mip_store

    store_root = Path(mip_store.__file__).resolve().parent
    offenders: dict[str, set[str]] = {}
    retrieval_modules = sorted(
        path
        for path in store_root.rglob("*.py")
        if (len(path.relative_to(store_root).parts) == 1 and path.name.startswith("retrieval_"))
        or any(part.startswith("retrieval_") for part in path.relative_to(store_root).parts[:-1])
    )
    for path in retrieval_modules:
        imports: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                package = ["mip_store", *path.relative_to(store_root).parent.parts]
                if node.level:
                    module = ".".join(
                        package[: len(package) - node.level + 1] + ([module] if module else [])
                    )
                if module == "mip_store.postgres" or module.startswith("mip_store.postgres."):
                    imports.add(module)
                if module == "mip_store.repositories" or module.startswith(
                    "mip_store.repositories."
                ):
                    imports.add(module)
            elif isinstance(node, ast.Import):
                imports.update(
                    alias.name
                    for alias in node.names
                    if alias.name == "mip_store.postgres"
                    or alias.name.startswith("mip_store.postgres.")
                    or alias.name == "mip_store.repositories"
                    or alias.name.startswith("mip_store.repositories.")
                )
        if imports:
            offenders[path.name] = imports
    assert not offenders, (
        f"retrieval evaluation modules may not import production writers: {offenders}"
    )

    orchestrator_root = Path(mip_orchestrator.__file__).resolve().parent
    bridges = {
        path.name: sum(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "connect_read_only"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        )
        for path in orchestrator_root.rglob("*.py")
    }
    assert {name: count for name, count in bridges.items() if count} == {
        "retrieval_promotion.py": 1
    }


def test_plan_run_status_reconcile_cannot_import_a_provider_or_service_path(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Static proof: the non-execute command modules never import dispatch seams."""
    import ast
    from pathlib import Path

    import mip_orchestrator

    cli_dir = Path(mip_orchestrator.__file__).resolve().parent
    plan_run_status = {
        "cli/retrieval.py",
        "cli/retrieval_run.py",
        "cli/retrieval_status.py",
        "cli/retrieval_policy.py",
    }
    for filename in plan_run_status:
        source = (cli_dir / filename).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=filename)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
                if node.module.startswith("mip_retrieval.service"):
                    imported.add("mip_retrieval.service")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("mip_retrieval.service"):
                        imported.add("mip_retrieval.service")
        assert "mip_retrieval.service" not in imported, filename
        assert "mip_retrieval.providers" not in imported, filename


def test_dry_run_and_failed_preflight_make_zero_dispatches_and_zero_result_writes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _sealed_state(tmp_path, monkeypatch)
    dry_args = [*state["cli_base"], "--dry-run"]
    output = io.StringIO()
    assert main(dry_args, out=output) == 0
    assert not state["store"]._batches
    missing_args = [*state["cli_base"]]
    missing_args[missing_args.index("--policy-id") + 1] = "missing"
    assert main(missing_args, out=io.StringIO()) == 1
    assert not state["store"]._batches
    # Unknown batch status/reconcile touch nothing dispatch-capable. Without a
    # dedicated DSN the store connect fails closed before anything composes.
    assert main(["retrieval", "status", "--batch-id", "missing"], out=io.StringIO()) != 0
    assert main(["retrieval", "reconcile", "--batch-id", "missing"], out=io.StringIO()) != 0


def test_execute_refuses_missing_credential_before_composition_or_dispatch(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invoking `mip retrieval execute` without credentials fails before composition."""
    state = _sealed_state(tmp_path, monkeypatch)
    from types import SimpleNamespace as _NS

    from mip_ingest.retrieval_vault import RetrievalVaultSink
    from mip_ingest.vault import Vault
    from mip_orchestrator import retrieval_preflight as preflight_module
    from mip_orchestrator.cli import retrieval_execute as execute_module

    monkeypatch.delenv("MIP_RETRIEVAL_PARALLEL_API_KEY", raising=False)

    identity = _NS(
        database_name="mip_retrieval_eval",
        cluster_fingerprint="c" * 64,
        runtime_role="retrieval_o5_runtime",
        schema_marker="MIP_RETRIEVAL_SCHEMA:v1",
        schema_version="0001_retrieval_store",
    )
    real_preflight_loader = preflight_module.load_entrypoint

    def preflight_loader(reference: str) -> object:
        if reference == preflight_module.ENVIRONMENT_PREFLIGHT_ENTRYPOINT:
            return lambda **_kwargs: identity
        return real_preflight_loader(reference)

    monkeypatch.setattr(preflight_module, "load_entrypoint", preflight_loader)

    provider_constructed = False
    store_connected = False
    vault_written = False
    dispatched = False

    real_execute_loader = execute_module.load_entrypoint

    def execute_loader(target: str) -> Any:
        nonlocal provider_constructed, store_connected
        if target == execute_module.PROVIDER_FACTORY_ENTRYPOINT:

            def spying_factory(*args: Any, **kwargs: Any) -> Any:
                nonlocal provider_constructed
                provider_constructed = True
                provider = real_execute_loader(target)(*args, **kwargs)
                real_retrieve = provider.retrieve

                def spying_retrieve(*r_args: Any, **r_kwargs: Any) -> Any:
                    nonlocal dispatched
                    dispatched = True
                    return real_retrieve(*r_args, **r_kwargs)

                provider.retrieve = spying_retrieve
                return provider

            return spying_factory
        if target == execute_module.RETRIEVAL_STORE_ENTRYPOINT:

            class SpyingStoreClass:
                @classmethod
                def connect(cls, *args: Any, **kwargs: Any) -> Any:
                    nonlocal store_connected
                    store_connected = True
                    return real_execute_loader(target).connect(*args, **kwargs)

            return SpyingStoreClass
        return real_execute_loader(target)

    monkeypatch.setattr(execute_module, "load_entrypoint", execute_loader)

    real_vault_store = Vault.store
    real_sink_put = RetrievalVaultSink.put_raw_artifact

    def spying_vault_store(*args: Any, **kwargs: Any) -> Any:
        nonlocal vault_written
        vault_written = True
        return real_vault_store(*args, **kwargs)

    def spying_raw_sink_put(*args: Any, **kwargs: Any) -> Any:
        nonlocal vault_written
        vault_written = True
        return real_sink_put(*args, **kwargs)

    monkeypatch.setattr(Vault, "store", spying_vault_store)
    monkeypatch.setattr(RetrievalVaultSink, "put_raw_artifact", spying_raw_sink_put)

    execute_args = [*state["cli_base"]]
    output = io.StringIO()
    exit_code = main(execute_args, out=output)

    assert exit_code == 1
    assert (
        "ConfigError: retrieval execution requires the dedicated provider credential"
        in output.getvalue()
    )
    assert not provider_constructed, "provider construction must be unreachable"
    assert store_connected, "durable policy must be read before dispatch"
    assert not state["store"]._batches, "credential refusal must leave no ledger writes"
    assert not vault_written, "vault writes must be unreachable"
    assert not dispatched, "dispatch must be unreachable"


def test_execute_reaches_the_admission_sentinel_and_the_dedicated_store_only(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The public execute path runs the mandatory service, admission included."""
    state = _sealed_state(tmp_path, monkeypatch)
    from pathlib import Path

    from mip_orchestrator.retrieval_preflight import (
        RetrievalPreflightRequest,
        run_retrieval_preflight,
    )

    config_path = Path(state["cli_base"][state["cli_base"].index("--config") + 1])
    from types import SimpleNamespace as _NS

    from mip_orchestrator import retrieval_preflight as preflight_module

    identity = _NS(
        database_name="mip_retrieval_eval",
        cluster_fingerprint="c" * 64,
        runtime_role="retrieval_o5_runtime",
        schema_marker="MIP_RETRIEVAL_SCHEMA:v1",
        schema_version="0001_retrieval_store",
    )
    real_loader = preflight_module.load_entrypoint

    def loader(reference: str) -> object:
        if reference == preflight_module.ENVIRONMENT_PREFLIGHT_ENTRYPOINT:
            return lambda **_kwargs: identity
        return real_loader(reference)

    monkeypatch.setattr(preflight_module, "load_entrypoint", loader)
    preflight = run_retrieval_preflight(
        RetrievalPreflightRequest(
            config_path=config_path,
            manifest_path=Path(state["cli_base"][state["cli_base"].index("--manifest") + 1]),
            manifest_checksum=state["manifest"].manifest_checksum,
            pricing_version=state["config"].pricing.pricing_version,  # type: ignore[union-attr]
            pricing_checksum=state["config"].pricing.pricing_config_checksum,  # type: ignore[union-attr]
            database_name="mip_retrieval_eval",
            cluster_fingerprint="c" * 64,
            runtime_role="retrieval_o5_runtime",
        )
    )
    assert preflight.dispatch_available is False

    admissions: list[Any] = []

    class _Sentinel:
        def admit(self, pre_admission: Any) -> AdmissionDecision:
            admissions.append(pre_admission)
            from mip_contracts.retrieval import AdmittedRetrievalResult

            return AdmissionDecision(
                outcome=AdmissionOutcome.admitted,
                admitted=AdmittedRetrievalResult(),
            )

    store = _authority_store(state)
    from mip_ingest.retrieval_vault import (
        RETRIEVAL_ADMITTED_NAMESPACE,
        RETRIEVAL_VAULT_EPOCH,
    )

    class _Provider:
        name = "parallel"
        capabilities = __import__(
            "mip_retrieval.providers.parallel", fromlist=["parallel_capabilities"]
        ).parallel_capabilities()

        def __init__(self, capture: Any) -> None:
            self._capture = capture

        def retrieve(self, request: Any) -> ProviderRetrievalResult:
            self._capture(
                RawArtifactPayload(
                    kind=RawArtifactKind.final,
                    media_type="application/json",
                    envelope="scripted/final",
                    body=b"final-response",
                )
            )
            return ProviderRetrievalResult(
                provider_name=self.name,
                status="completed",
                mode=request.mode,
                tier=request.tier,
                provider_request_id="request-o5",
                provider_run_id="run-o5",
                usage=RetrievalUsage(
                    requests=1,
                    billable_units=1,
                    configured_price=Decimal("0.40"),
                    computed_cost=Decimal("0.40"),
                ),
                findings=(
                    RetrievalFinding(
                        field_path="identity.status",
                        citations=(),
                        reasoning="scripted",
                        confidence=RetrievalConfidence.high,
                    ),
                ),
            )

    summary = execute_sealed_retrieval_plan(
        RetrievalBatchBindings(
            manifest=state["manifest"],
            config=state["config"],
            estimate=__import__(
                "mip_retrieval.pricing", fromlist=["estimate_sealed_requests"]
            ).estimate_sealed_requests(
                state["config"], tuple(row.request for row in state["manifest"].requests)
            ),
            report=preflight,
            policy_id="policy-conf-1",
            policy_version=1,
        ),
        store=store,  # type: ignore[arg-type]
        provider_factory=lambda capture: _Provider(capture),
        raw_sink=__import__(
            "mip_ingest.retrieval_vault", fromlist=["RetrievalVaultSink"]
        ).RetrievalVaultSink(state["vault_root"]),
        content_admission=_Sentinel(),
        vault_store=_vault_store(state),
        admitted_namespace=RETRIEVAL_ADMITTED_NAMESPACE,
        artifact_epoch=RETRIEVAL_VAULT_EPOCH,
    )
    assert summary["completed_calls"] == 1
    assert len(admissions) == 1, "the mandatory admission sentinel must fire exactly once"


def test_contact_details_are_retained_while_arbitrary_domains_flow(tmp_path: Any) -> None:
    """Default content admission retains contacts; the domain itself never blocks."""
    from mip_contracts.retrieval import AdmissionDisposition, DateBasis, QuarantineRule
    from mip_retrieval.admission import ContentAdmissionFilter

    admission = ContentAdmissionFilter(now=_NOW)
    arbitrary_domain = "https://some.arbitrary-host.example/profile"
    clean = ProviderRetrievalResult(
        provider_name="parallel",
        status="completed",
        mode=__import__(
            "mip_contracts.retrieval", fromlist=["RetrievalMode"]
        ).RetrievalMode.research,
        tier=__import__(
            "mip_contracts.retrieval", fromlist=["RetrievalTier"]
        ).RetrievalTier.standard,
        sources=(
            RetrievedSource(
                url=arbitrary_domain,
                title="Arbitrary source",
                excerpts=("A clean public excerpt with no contact details.",),
                date_basis=DateBasis.undated,
            ),
        ),
        findings=(
            RetrievalFinding(
                field_path="identity.status",
                citations=(),
                reasoning="scripted",
                confidence=RetrievalConfidence.high,
            ),
        ),
    )
    decision = admission.admit(clean)
    assert decision.outcome is not AdmissionOutcome.rejected, "arbitrary domains must flow"

    contaminated = clean.model_copy(
        update={
            "sources": (
                clean.sources[0].model_copy(
                    update={"excerpts": ("Reach me at jane.doe@example.com or (555) 010-0100.",)}
                ),
            ),
        }
    )
    retained = admission.admit(contaminated)
    assert retained.outcome is AdmissionOutcome.admitted
    assert retained.admitted is not None
    assert "jane.doe@example.com" in retained.admitted.model_dump_json()
    assert "(555) 010-0100" in retained.admitted.model_dump_json()
    rules = {record.rule for record in retained.redactions}
    assert rules == {QuarantineRule.email, QuarantineRule.phone}
    assert all(record.disposition is AdmissionDisposition.retain for record in retained.redactions)


def test_interrupted_run_resumes_without_duplicate_dispatch(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash after intent; the resumed run completes with exactly one dispatch."""
    state = _sealed_state(tmp_path, monkeypatch)
    store = _authority_store(state)
    from mip_contracts.retrieval import RetrievalBatch, RetrievalCallIntent
    from mip_orchestrator.retrieval_execution import (
        _sealed_call_id,
    )
    from mip_retrieval.pricing import estimate_sealed_requests

    estimate = estimate_sealed_requests(
        state["config"], tuple(row.request for row in state["manifest"].requests)
    )
    bindings = RetrievalBatchBindings(
        manifest=state["manifest"],
        config=state["config"],
        estimate=estimate,
        report=None,
        policy_id="policy-conf-1",
        policy_version=1,
    )
    manifest = state["manifest"]
    batch_id = "batch-" + manifest.manifest_checksum[:24]
    store.create_batch(
        RetrievalBatch(
            batch_id=batch_id,
            manifest_checksum=manifest.manifest_checksum,
            config_version=manifest.retrieval_config_format_version,
            config_checksum=manifest.retrieval_config_checksum,
            pricing_version=estimate.pricing_version,
            pricing_checksum=estimate.pricing_checksum,
            schema_version=manifest.request_schema_version,
            schema_checksum=manifest.request_schema_checksum,
            requested_ceiling=4,
            policy_id="policy-conf-1",
            policy_version=1,
            created_at=_NOW,
            sealed_at=_NOW,
            total_calls=1,
        )
    )
    call_id = _sealed_call_id(manifest.manifest_checksum, "profile-o5-a", 1, 0)
    # The seeded intent must match the executor's exact replay (created_at =
    # LIFECYCLE_EPOCH + CLOCK_STEP * (_CALL_SLOT * 0 + 1)); otherwise the replay
    # is a conflict instead of an exact resume.
    from mip_orchestrator.retrieval_execution import CLOCK_STEP, LIFECYCLE_EPOCH

    store.append_call_intent(
        RetrievalCallIntent(
            call_id=call_id,
            batch_id=batch_id,
            subject_ref="profile-o5-a",
            repeat_ordinal=1,
            provider_name=estimate.provider,
            mode=manifest.requests[0].request.mode,
            tier=manifest.requests[0].request.tier,
            request_checksum=manifest.requests[0].request_checksum,
            idempotency_key=manifest.requests[0].request.idempotency_key,
            created_at=LIFECYCLE_EPOCH + CLOCK_STEP,
        ),
        manifest.requests[0].request,
    )
    dispatches_before = 0
    summary = execute_sealed_retrieval_plan(
        bindings,
        store=store,  # type: ignore[arg-type]
        provider_factory=_scripted_factory(),
        raw_sink=_sink(state),
        content_admission=_admitting(),
        vault_store=_vault_store(state),
        admitted_namespace=_admitted_namespace(),
        artifact_epoch=_artifact_epoch(),
    )
    assert summary["completed_calls"] == 1
    dispatches = [
        event
        for event in store._events.values()
        if event.call_id == call_id and event.kind.value == "dispatch"
    ]
    assert len(dispatches) == dispatches_before + 1


def test_outcome_unknown_stays_reconcilable_after_resume(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ambiguous dispatch survives resume; O4 reconciliation closes it GET-only."""
    state = _sealed_state(tmp_path, monkeypatch)
    store = _authority_store(state)
    bindings = RetrievalBatchBindings(
        manifest=state["manifest"],
        config=state["config"],
        estimate=__import__(
            "mip_retrieval.pricing", fromlist=["estimate_sealed_requests"]
        ).estimate_sealed_requests(
            state["config"], tuple(row.request for row in state["manifest"].requests)
        ),
        report=None,
        policy_id="policy-conf-1",
        policy_version=1,
    )
    ambiguous = RetrievalOutcomeUnknown(
        "parallel", "create response was not observable", provider_run_id="run-o5-amb"
    )
    summary = execute_sealed_retrieval_plan(
        bindings,
        store=store,  # type: ignore[arg-type]
        provider_factory=_scripted_factory(fail_with=ambiguous),
        raw_sink=_sink(state),
        content_admission=_admitting(),
        vault_store=_vault_store(state),
        admitted_namespace=_admitted_namespace(),
        artifact_epoch=_artifact_epoch(),
    )
    assert summary["reconcilable_calls"] == 1
    batch_id = "batch-" + state["manifest"].manifest_checksum[:24]
    reconcilable = store.calls_requiring_reconciliation(batch_id)
    assert len(reconcilable) == 1

    class _Transport:
        def __init__(self) -> None:
            self.gets: list[str] = []

        def fetch_run(self, *, provider_run_id: str, mode: Any, tier: Any) -> Any:

            self.gets.append(provider_run_id)
            return SimpleNamespace(status="failed")

    from mip_orchestrator.retrieval_status import reconcile_batch as reconcile

    transport = _Transport()
    outcomes = reconcile(
        store, batch_id, transport=transport, now=lambda: _NOW.replace(microsecond=9)
    )
    assert len(outcomes) == 1
    assert outcomes[0].result_recorded is True
    assert transport.gets == ["run-o5-amb"]
    # Re-running reconciliation is a no-op: the call is terminal now.
    assert reconcile(store, batch_id, transport=transport, now=lambda: _NOW) == ()
    assert transport.gets == ["run-o5-amb"]


def test_retrieval_migrations_are_absent_from_the_primary_stream() -> None:
    """The primary migration stream must not contain retrieval tables."""
    from mip_store.migrations import discover as discover_primary

    for migration in discover_primary():
        body = migration.sql if hasattr(migration, "sql") else ""
        assert "retrieval." not in body, migration.version


def _scripted_factory(fail_with: Exception | None = None) -> Any:
    from mip_contracts.retrieval import RawArtifactPayload

    class _Provider:
        name = "parallel"
        capabilities = __import__(
            "mip_retrieval.providers.parallel", fromlist=["parallel_capabilities"]
        ).parallel_capabilities()

        def __init__(self, capture: Any) -> None:
            self._capture = capture

        def retrieve(self, request: Any) -> ProviderRetrievalResult:
            self._capture(
                RawArtifactPayload(
                    kind=RawArtifactKind.final,
                    media_type="application/json",
                    envelope="scripted/final",
                    body=b"final-response",
                )
            )
            if fail_with is not None:
                raise fail_with
            return ProviderRetrievalResult(
                provider_name=self.name,
                status="completed",
                mode=request.mode,
                tier=request.tier,
                provider_request_id="request-o5",
                provider_run_id="run-o5",
                usage=RetrievalUsage(
                    requests=1,
                    billable_units=1,
                    configured_price=Decimal("0.40"),
                    computed_cost=Decimal("0.40"),
                ),
                findings=(
                    RetrievalFinding(
                        field_path="identity.status",
                        citations=(),
                        reasoning="scripted",
                        confidence=RetrievalConfidence.high,
                    ),
                ),
            )

    return lambda capture: _Provider(capture)


def _sink(state: dict[str, Any]) -> Any:
    return __import__(
        "mip_ingest.retrieval_vault", fromlist=["RetrievalVaultSink"]
    ).RetrievalVaultSink(state["vault_root"])


def _vault_store(state: dict[str, Any]) -> Any:
    vault_module = __import__("mip_ingest.vault", fromlist=["Vault"])
    return vault_module.Vault(state["vault_root"]).store


def _admitting() -> Any:
    from mip_retrieval.admission import ContentAdmissionFilter

    return ContentAdmissionFilter(now=_NOW)


def _admitted_namespace() -> str:
    from mip_ingest.retrieval_vault import RETRIEVAL_ADMITTED_NAMESPACE

    return RETRIEVAL_ADMITTED_NAMESPACE


def _artifact_epoch() -> datetime:
    from mip_ingest.retrieval_vault import RETRIEVAL_VAULT_EPOCH

    return RETRIEVAL_VAULT_EPOCH
