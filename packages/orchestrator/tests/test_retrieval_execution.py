"""O3 execution: durable intent, mandatory service composition, and replay safety.

These tests compose the real G3 service, the real content-admission filter, the
real dedicated vault sink, and the in-memory retrieval store.  The Postgres legs
run only under scripts/test-retrieval-postgres.sh (D2/D3 already prove the store
conformance there); without the dedicated DSN nothing here needs one.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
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
    RawArtifactReceipt,
    RetrievalAdmissionAudit,
    RetrievalCallStatus,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalOutcomeUnknown,
    RetrievalProviderFailed,
    RetrievalQuarantineRecord,
    RetrievalRefused,
    RetrievalUsage,
)
from mip_contracts.testing.conformance.retrieval import conformance_execution_policy
from mip_contracts.testing.retrieval_store import InMemoryRetrievalStore
from mip_ingest.retrieval_vault import (
    RETRIEVAL_ADMITTED_NAMESPACE,
    RETRIEVAL_VAULT_EPOCH,
    RetrievalVaultSink,
)
from mip_ingest.vault import Vault
from mip_orchestrator.cli import main
from mip_orchestrator.retrieval_execution import (
    CLOCK_STEP,
    RetrievalBatchBindings,
    _result,
    _sealed_call_id,
    execute_sealed_retrieval_plan,
)
from mip_orchestrator.retrieval_plan import (
    RETRIEVAL_PLAN_VAULT_NAMESPACE,
    RetrievalPlanCohort,
    build_retrieval_plan,
)
from mip_research import PERSON_RESEARCH_REQUEST_VERSION, build_person_research_request
from mip_retrieval.admission import ContentAdmissionFilter
from mip_retrieval.pricing import estimate_sealed_requests
from mip_retrieval.providers.parallel import parallel_capabilities
from mip_retrieval.settings import load_retrieval_config

_LIFECYCLE = datetime(1970, 1, 1, tzinfo=UTC)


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


@pytest.fixture()
def sealed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A one-profile sealed manifest, its config, and operator-pinned CLI args."""
    key = Fernet.generate_key()
    monkeypatch.setenv("MIP_VAULT_KEY", key.decode())
    vault_root = tmp_path / "retrieval-evaluation-vault"
    monkeypatch.setenv("MIP_RETRIEVAL_VAULT_ROOT", str(vault_root))
    config_path = tmp_path / "config.yaml"
    config_path.write_text(_CONFIG_YAML, encoding="utf-8")
    config = load_retrieval_config(config_path)
    manifest = build_retrieval_plan(
        RetrievalPlanCohort(
            cohort_id="o3",
            cohort_version="2026-08-31",
            profile_ids=(ProfileId("profile-o3-a"),),
        ),
        source=_Source(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )
    artifact = Vault(vault_root, key=key).store(
        manifest.canonical_bytes(),
        source_id=RETRIEVAL_PLAN_VAULT_NAMESPACE,
        filename="manifest.enc",
        at=_LIFECYCLE,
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
    cli_args = [
        "--config",
        str(config_path),
        "retrieval",
        "execute",
        "--manifest",
        artifact,
        "--policy-id",
        "policy-conf-1",
    ]
    return {
        "manifest": manifest,
        "config": config,
        "cli_args": cli_args,
        "vault_root": vault_root,
    }


class _ScriptedProvider:
    """One provider operation, scripted; captures raw payloads exactly as A1/A2."""

    name = "parallel"
    capabilities = parallel_capabilities()

    def __init__(
        self,
        capture: Any,
        script: list[tuple[RawArtifactKind, bytes]],
        *,
        fail_with: Exception | None = None,
        reasoning: str = "scripted",
        structured_output: dict[str, Any] | None = None,
    ) -> None:
        self._capture = capture
        self._script = list(script)
        self._fail_with = fail_with
        self._reasoning = reasoning
        self._structured_output = structured_output

    def retrieve(self, request: Any) -> ProviderRetrievalResult:
        for kind, body in self._script:
            self._capture(
                RawArtifactPayload(
                    kind=kind,
                    media_type="application/json",
                    envelope=f"scripted/{kind.value}",
                    body=body,
                )
            )
        if self._fail_with is not None:
            raise self._fail_with
        return ProviderRetrievalResult(
            provider_name=self.name,
            status="completed",
            mode=request.mode,
            tier=request.tier,
            provider_request_id="request-scripted-1",
            provider_run_id="run-scripted-1",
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
                    reasoning=self._reasoning,
                    confidence=RetrievalConfidence.high,
                ),
            ),
            structured_output=self._structured_output,
        )


def _factory_source(
    script: list[tuple[RawArtifactKind, bytes]],
    fail_with: Exception | None = None,
    *,
    reasoning: str = "scripted",
    structured_output: dict[str, Any] | None = None,
) -> Any:
    def factory(capture: Any) -> _ScriptedProvider:
        return _ScriptedProvider(
            capture,
            script,
            fail_with=fail_with,
            reasoning=reasoning,
            structured_output=structured_output,
        )

    return factory


def _policy(state: dict[str, Any]) -> Any:
    pricing = state["config"].pricing
    return conformance_execution_policy(
        cohort_scope_checksum=state["manifest"].cohort_checksum,
        config_checksum=state["manifest"].retrieval_config_checksum,
        pricing_version=pricing.pricing_version,
        pricing_checksum=pricing.pricing_config_checksum,
    )


def _bindings(state: dict[str, Any]) -> RetrievalBatchBindings:
    estimate = estimate_sealed_requests(
        state["config"], tuple(row.request for row in state["manifest"].requests)
    )
    return RetrievalBatchBindings(
        manifest=state["manifest"],
        config=state["config"],
        estimate=estimate,
        report=None,
        policy_id="policy-conf-1",
        policy_version=1,
    )


def _script() -> list[tuple[RawArtifactKind, bytes]]:
    return [
        (RawArtifactKind.create, b"create-response"),
        (RawArtifactKind.final, b"final-response"),
    ]


def _admitting() -> ContentAdmissionFilter:
    return ContentAdmissionFilter(now=_LIFECYCLE)


def _run(
    state: dict[str, Any],
    store: InMemoryRetrievalStore,
    *,
    factory: Any,
    admission: Any,
) -> dict[str, Any]:
    vault = Vault(state["vault_root"])
    store.create_policy(_policy(state))
    return execute_sealed_retrieval_plan(
        _bindings(state),
        store=store,  # type: ignore[arg-type]
        provider_factory=factory,
        raw_sink=RetrievalVaultSink(state["vault_root"]),
        content_admission=admission,
        vault_store=vault.store,
        admitted_namespace=RETRIEVAL_ADMITTED_NAMESPACE,
        artifact_epoch=RETRIEVAL_VAULT_EPOCH,
    )


def _call_id(state: dict[str, Any]) -> str:
    return _sealed_call_id(state["manifest"].manifest_checksum, "profile-o3-a", 1, 0)


@pytest.mark.parametrize(
    "refusal",
    [
        "older-version",
        "newer-version",
        "superseded",
        "provider",
        "cohort",
        "config",
        "money",
        "pricing",
        "environment",
        "request-content",
    ],
)
def test_execution_authority_refusal_writes_nothing(
    sealed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    from dataclasses import replace

    from mip_contracts.errors import ConfigError
    from mip_orchestrator import retrieval_preflight

    store = InMemoryRetrievalStore()
    policy = _policy(sealed)
    bindings = _bindings(sealed)
    if refusal.endswith("version"):
        bindings = replace(bindings, policy_version=0 if refusal == "older-version" else 2)
    elif refusal == "provider":
        policy = policy.model_copy(update={"provider_set": ("other",)})
    elif refusal == "cohort":
        policy = policy.model_copy(update={"cohort_scope_checksum": "0" * 64})
    elif refusal == "config":
        policy = policy.model_copy(update={"config_checksum": "0" * 64})
    elif refusal == "money":
        policy = policy.model_copy(update={"budget_ceiling_money": Decimal("0.01")})
    elif refusal == "pricing":
        policy = policy.model_copy(update={"pricing_checksum": "0" * 64})
    elif refusal == "environment":

        def unavailable(name: str) -> Any:
            raise RuntimeError("private cluster identity")

        monkeypatch.setattr(retrieval_preflight, "load_entrypoint", unavailable)
    elif refusal == "request-content":
        row = bindings.manifest.requests[0]
        changed = row.model_copy(update={"profile_id": ProfileId("outside-cohort")})
        bindings = replace(
            bindings, manifest=bindings.manifest.model_copy(update={"requests": (changed,)})
        )
    store.create_policy(policy)
    if refusal == "superseded":
        successor = policy.model_copy(update={"policy_id": "successor", "policy_version": 2})
        store.create_policy(successor)
        store.supersede_policy(policy.policy_id, successor.policy_id)
    before = repr((store._batches, store._calls, store._events, store._results, store._policies))
    with pytest.raises(ConfigError, match="^retrieval execution authority validation failed$"):
        execute_sealed_retrieval_plan(
            bindings,
            store=store,
            provider_factory=lambda _: pytest.fail("provider must remain unreachable"),
            raw_sink=None,
            content_admission=None,
            vault_store=lambda **_: "",
            admitted_namespace="admitted",
            artifact_epoch=_LIFECYCLE,
        )
    assert (
        repr((store._batches, store._calls, store._events, store._results, store._policies))
        == before
    )
    assert all(not rows for rows in (store._batches, store._calls, store._events, store._results))


def test_execution_authority_call_budget_refuses_before_intent(sealed: dict[str, Any]) -> None:
    from mip_contracts.errors import ConfigError

    state = dict(sealed)
    config = sealed["config"].model_copy(
        update={"limits": sealed["config"].limits.model_copy(update={"repeats": 2})}
    )
    state["config"] = config
    state["manifest"] = build_retrieval_plan(
        RetrievalPlanCohort(
            cohort_id="o3", cohort_version="2026-08-31", profile_ids=(ProfileId("profile-o3-a"),)
        ),
        source=_Source(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )
    store = InMemoryRetrievalStore()
    store.create_policy(_policy(state).model_copy(update={"budget_ceiling_calls": 1}))
    with pytest.raises(ConfigError, match="authority validation"):
        execute_sealed_retrieval_plan(
            _bindings(state),
            store=store,
            provider_factory=lambda _: pytest.fail("provider must remain unreachable"),
            raw_sink=None,
            content_admission=None,
            vault_store=lambda **_: "",
            admitted_namespace="admitted",
            artifact_epoch=_LIFECYCLE,
        )
    assert all(not rows for rows in (store._batches, store._calls, store._events, store._results))


def test_retrieval_policy_in_memory_conformance_and_teeth() -> None:
    from mip_contracts.testing.conformance.retrieval import check_retrieval_policy_store_conformance

    check_retrieval_policy_store_conformance(InMemoryRetrievalStore())

    class Incomplete:
        def active_policy(self, policy_id: str) -> None:
            return None

    with pytest.raises(AttributeError):
        check_retrieval_policy_store_conformance(Incomplete())


@pytest.mark.parametrize("refusal", ["spent-money", "batch-authority", "resume"])
def test_existing_batch_cost_and_policy_are_checked_before_replay_writes(
    sealed: dict[str, Any],
    refusal: str,
) -> None:
    from dataclasses import replace

    from mip_contracts.errors import ConfigError

    store = InMemoryRetrievalStore()
    policy = _policy(sealed)
    if refusal in {"spent-money", "resume"}:
        policy = policy.model_copy(update={"budget_ceiling_money": Decimal("0.70")})
    store.create_policy(policy)
    bindings = _bindings(sealed)

    def run(current: RetrievalBatchBindings) -> Any:
        return execute_sealed_retrieval_plan(
            current,
            store=store,
            provider_factory=_factory_source(_script()),
            raw_sink=RetrievalVaultSink(sealed["vault_root"]),
            content_admission=_admitting(),
            vault_store=Vault(sealed["vault_root"]).store,
            admitted_namespace=RETRIEVAL_ADMITTED_NAMESPACE,
            artifact_epoch=RETRIEVAL_VAULT_EPOCH,
        )

    assert run(bindings)["completed_calls"] == 1
    batch = next(iter(store._batches.values()))
    assert batch.computed_cost == Decimal("0.40")
    if refusal == "batch-authority":
        successor = policy.model_copy(update={"policy_id": "successor", "policy_version": 2})
        store.create_policy(successor)
        bindings = replace(bindings, policy_id=successor.policy_id, policy_version=2)
    if refusal == "resume":
        assert run(bindings)["skipped_calls"] == 1
        return
    if refusal == "spent-money":
        store._batches[str(batch.batch_id)] = batch.model_copy(
            update={"computed_cost": Decimal("0.80")}
        )
    before = repr((store._batches, store._calls, store._events, store._results))
    with pytest.raises(ConfigError, match="authority validation"):
        run(bindings)
    assert repr((store._batches, store._calls, store._events, store._results)) == before


def test_dry_run_never_reaches_the_execution_command(
    sealed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit dry-run validates authority and cannot construct a provider."""
    from mip_orchestrator.cli import retrieval_execute

    store = InMemoryRetrievalStore()
    store.create_policy(_policy(sealed))
    real_loader = retrieval_execute.load_entrypoint

    def loader(name: str) -> Any:
        if name == retrieval_execute.RETRIEVAL_STORE_ENTRYPOINT:
            return SimpleNamespace(connect=lambda: store)
        assert name != retrieval_execute.PROVIDER_FACTORY_ENTRYPOINT
        return real_loader(name)

    monkeypatch.setattr(retrieval_execute, "load_entrypoint", loader)
    args = [*sealed["cli_args"], "--dry-run"]
    output = io.StringIO()
    code = main(args, out=output)
    assert code == 0
    assert not store._batches and not store._calls and not store._events and not store._results


def test_execute_requires_a_durable_policy_id(sealed: dict[str, Any]) -> None:
    args = [*sealed["cli_args"]]
    args = args[: args.index("--policy-id")]
    output = io.StringIO()
    with pytest.raises(SystemExit):
        main(args, out=output)


def test_policy_cli_mints_visible_limits_and_execute_dispatches_without_operator_flags(
    sealed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mip_orchestrator import retrieval_preflight
    from mip_orchestrator.cli import retrieval_execute, retrieval_policy

    store = InMemoryRetrievalStore()
    real_loader = retrieval_execute.load_entrypoint
    provider_constructions = []

    def loader(name: str) -> Any:
        if name == retrieval_execute.RETRIEVAL_STORE_ENTRYPOINT:
            return SimpleNamespace(connect=lambda: store)
        if name == retrieval_preflight.ENVIRONMENT_PREFLIGHT_ENTRYPOINT:
            return retrieval_preflight.load_entrypoint(name)
        if name == retrieval_execute.SECRETS_ENTRYPOINT:
            return lambda: SimpleNamespace(parallel_api_key="fixture-key")
        if name == retrieval_execute.PROVIDER_FACTORY_ENTRYPOINT:

            def provider_factory(_capabilities: Any, **kwargs: Any) -> Any:
                provider_constructions.append(name)
                return _factory_source(_script())(kwargs["raw_capture"])

            return provider_factory
        return real_loader(name)

    monkeypatch.setattr(retrieval_execute, "load_entrypoint", loader)
    monkeypatch.setattr(retrieval_policy, "load_entrypoint", loader)
    cli = sealed["cli_args"]
    prefix = cli[:3]
    create = [
        *prefix,
        "policy",
        "create",
        "--manifest",
        cli[5],
        "--policy-id",
        "policy-conf-1",
        "--policy-version",
        "1",
        "--database-name",
        "mip_retrieval_eval",
        "--cluster-fingerprint",
        "c" * 64,
        "--runtime-role",
        "retrieval_test_runtime",
    ]
    assert main(create, out=io.StringIO()) == 0
    assert not provider_constructions
    policy = store.active_policy("policy-conf-1")
    assert policy.budget_ceiling_money == sealed["config"].limits.batch_ceiling_money
    assert policy.budget_ceiling_calls == sealed["config"].limits.batch_call_ceiling
    assert main([*prefix, "policy", "show", "--policy-id", "policy-conf-1"], out=io.StringIO()) == 0
    assert not provider_constructions
    output = io.StringIO()
    assert main(cli, out=output) == 0
    assert json.loads(output.getvalue())["completed_calls"] == 1
    assert len(store._results) == 1
    before = len(provider_constructions)
    successor = list(create)
    successor[successor.index("--policy-id") + 1] = "policy-conf-2"
    successor[successor.index("--policy-version") + 1] = "2"
    assert main(successor, out=io.StringIO()) == 0
    assert (
        main(
            [
                *prefix,
                "policy",
                "supersede",
                "--policy-id",
                "policy-conf-1",
                "--superseded-by",
                "policy-conf-2",
            ],
            out=io.StringIO(),
        )
        == 0
    )
    assert len(provider_constructions) == before
    assert store.active_policy("policy-conf-1") is None
    history = io.StringIO()
    assert main([*prefix, "policy", "show", "--policy-id", "policy-conf-1"], out=history) == 0
    assert json.loads(history.getvalue())["superseded_by"] == "policy-conf-2"
    assert len(provider_constructions) == before


def test_execute_exits_nonzero_when_every_call_is_refused(
    sealed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """40-for-40 provider refusals (issue #819's 2026-09-25 pilot) must not exit 0."""
    from mip_orchestrator.cli import retrieval_execute

    store = InMemoryRetrievalStore()
    store.create_policy(_policy(sealed))
    real_loader = retrieval_execute.load_entrypoint

    def loader(name: str) -> Any:
        if name == retrieval_execute.RETRIEVAL_STORE_ENTRYPOINT:
            return SimpleNamespace(connect=lambda: store)
        if name == retrieval_execute.SECRETS_ENTRYPOINT:
            return lambda: SimpleNamespace(parallel_api_key="fixture-key")
        if name == retrieval_execute.PROVIDER_FACTORY_ENTRYPOINT:

            def provider_factory(_capabilities: Any, **kwargs: Any) -> Any:
                return _factory_source(
                    [(RawArtifactKind.error, b"refused-response")],
                    fail_with=RetrievalRefused("parallel", "create rejected with HTTP 402"),
                )(kwargs["raw_capture"])

            return provider_factory
        return real_loader(name)

    monkeypatch.setattr(retrieval_execute, "load_entrypoint", loader)
    output = io.StringIO()
    code = main(sealed["cli_args"], out=output)
    assert code != 0
    lines = output.getvalue().splitlines()
    summary = json.loads(lines[0])
    assert summary["completed_calls"] == 0
    assert summary["failed_calls"] == 1
    # A plain-English line, not just JSON, so an operator scanning the terminal
    # sees the failure without parsing anything.
    plain = lines[-1]
    assert "0 of 1" in plain
    assert "failed" in plain


def test_execute_still_exits_zero_when_some_calls_complete(
    sealed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unchanged behaviour: any completion keeps the command reporting success."""
    from mip_orchestrator.cli import retrieval_execute

    store = InMemoryRetrievalStore()
    store.create_policy(_policy(sealed))
    real_loader = retrieval_execute.load_entrypoint

    def loader(name: str) -> Any:
        if name == retrieval_execute.RETRIEVAL_STORE_ENTRYPOINT:
            return SimpleNamespace(connect=lambda: store)
        if name == retrieval_execute.SECRETS_ENTRYPOINT:
            return lambda: SimpleNamespace(parallel_api_key="fixture-key")
        if name == retrieval_execute.PROVIDER_FACTORY_ENTRYPOINT:

            def provider_factory(_capabilities: Any, **kwargs: Any) -> Any:
                return _factory_source(_script())(kwargs["raw_capture"])

            return provider_factory
        return real_loader(name)

    monkeypatch.setattr(retrieval_execute, "load_entrypoint", loader)
    output = io.StringIO()
    code = main(sealed["cli_args"], out=output)
    assert code == 0
    summary = json.loads(output.getvalue().splitlines()[0])
    assert summary["completed_calls"] == 1


def test_zero_or_negative_policy_ceiling_fails_closed(sealed: dict[str, Any]) -> None:
    for ceiling in (0, -1):
        with pytest.raises(ValueError):
            conformance_execution_policy(budget_ceiling_calls=ceiling)


def test_intent_precedes_dispatch_and_terminal_lands_last(
    sealed: dict[str, Any],
) -> None:
    store = InMemoryRetrievalStore()
    summary = _run(sealed, store, factory=_factory_source(_script()), admission=_admitting())
    assert summary["total_calls"] == 1
    assert summary["completed_calls"] == 1
    assert summary["failed_calls"] == 0
    call_id = _call_id(sealed)
    kinds = [event.kind.value for event in store._events.values() if event.call_id == call_id]
    assert kinds[0] == "dispatch"
    assert kinds[-1] == "terminal"
    assert store._calls[call_id].status is RetrievalCallStatus.completed


def test_completed_call_carries_raw_and_admitted_vault_references(
    sealed: dict[str, Any],
) -> None:
    store = InMemoryRetrievalStore()
    _run(sealed, store, factory=_factory_source(_script()), admission=_admitting())
    result = store._results[_call_id(sealed)]
    assert result.outcome is RetrievalCallStatus.completed
    assert result.admitted_artifacts
    assert all(ref.role == "admitted" for ref in result.admitted_artifacts)
    assert {ref.artifact_id.split(":")[0] for ref in result.raw_artifacts} == {"create", "final"}
    # The admitted bytes are encrypted in the dedicated vault's admitted namespace.
    admitted_dir = Path(str(sealed["vault_root"])) / "retrieval-admitted"
    assert admitted_dir.is_dir()
    ciphertext = next(admitted_dir.rglob("*.enc")).read_bytes()
    assert b"identity.status" not in ciphertext


def test_default_contact_retain_is_durable_without_provider_content_in_audit(
    sealed: dict[str, Any],
) -> None:
    store = InMemoryRetrievalStore()
    phone = "212-555-0199"
    email = "research@example.test"
    structured = {email: {"detail": f"Call {phone} about the fund."}}
    _run(
        sealed,
        store,
        factory=_factory_source(_script(), structured_output=structured),
        admission=_admitting(),
    )

    call_id = _call_id(sealed)
    [admitted_path] = (Path(str(sealed["vault_root"])) / "retrieval-admitted").rglob("*.enc")
    admitted = Vault(sealed["vault_root"]).read(admitted_path).decode("utf-8")
    assert phone in admitted
    assert email in admitted
    assert json.loads(admitted)["structured_output"] == structured

    [audit] = store.admission_audit_records(call_id)
    assert isinstance(audit.source, RetrievalAdmissionAudit)
    assert audit.source.outcome is AdmissionOutcome.admitted
    assert {(row.rule.value, row.disposition.value) for row in audit.source.redactions} == {
        ("email", "retain"),
        ("phone", "retain"),
    }
    assert not hasattr(audit.source, "admitted")
    assert phone not in repr(audit)
    assert email not in repr(audit)
    assert all(email not in row.location for row in audit.source.redactions)
    assert store.quarantine_records(call_id) == ()
    assert store.quarantine_count(call_id) == 0


def test_outcome_unknown_is_reconcilable_never_recreated_and_resultless(
    sealed: dict[str, Any],
) -> None:
    ambiguous = RetrievalOutcomeUnknown(
        "parallel", "create response was not observable", provider_run_id="run-ambiguous-9"
    )
    store = InMemoryRetrievalStore()
    summary = _run(
        sealed, store, factory=_factory_source([], fail_with=ambiguous), admission=_admitting()
    )
    assert summary["reconcilable_calls"] == 1
    call_id = _call_id(sealed)
    assert store._calls[call_id].status is RetrievalCallStatus.outcome_unknown
    assert _call_id(sealed) not in {str(key) for key in store._results}
    reconcilable = store.calls_requiring_reconciliation(
        "batch-" + sealed["manifest"].manifest_checksum[:24]
    )
    assert tuple(call.call_id for call in reconcilable) == (call_id,)

    # Re-running the same seal must not dispatch again.
    second = _run(sealed, store, factory=_factory_source(_script()), admission=_admitting())
    assert second["completed_calls"] == 0
    assert second["reconcilable_calls"] + second["skipped_calls"] == 1


def test_provider_failure_becomes_a_terminal_failed_call(sealed: dict[str, Any]) -> None:
    store = InMemoryRetrievalStore()
    summary = _run(
        sealed,
        store,
        factory=_factory_source(
            _script(), fail_with=RetrievalProviderFailed("parallel", "upstream refused")
        ),
        admission=_admitting(),
    )
    assert summary["failed_calls"] == 1
    call_id = _call_id(sealed)
    assert store._calls[call_id].status is RetrievalCallStatus.failed
    result = store._results[call_id]
    assert result.outcome is RetrievalCallStatus.failed


def test_refused_call_carries_its_short_reason_in_the_summary(sealed: dict[str, Any]) -> None:
    """A provider refusal's short reason (e.g. 'HTTP 402') is never durably recorded

    (no schema field fits it without a migration), so it must surface in the
    summary that ``execute`` itself returns/prints instead.
    """
    store = InMemoryRetrievalStore()
    summary = _run(
        sealed,
        store,
        factory=_factory_source(
            [(RawArtifactKind.error, b"refused-response")],
            fail_with=RetrievalRefused("parallel", "create rejected with HTTP 402"),
        ),
        admission=_admitting(),
    )
    assert summary["failed_calls"] == 1
    assert summary["refusal_reasons"] == ("create rejected with HTTP 402",)
    # Never leak provider bodies or secrets into the surfaced reason.
    assert "response" not in summary["refusal_reasons"][0]


def test_fully_rejected_admission_closes_failed_with_redacted_evidence(
    sealed: dict[str, Any],
) -> None:
    class _Rejecting:
        def admit(self, pre_admission: Any) -> AdmissionDecision:
            from mip_contracts.retrieval import QuarantineRule

            return AdmissionDecision(
                outcome=AdmissionOutcome.rejected,
                admitted=None,
                quarantines=(
                    RetrievalQuarantineRecord(
                        rule=QuarantineRule.email,
                        location="sources[0].excerpts[0]",
                        source_url=None,
                        detail="digest sha256:" + "d" * 64 + "; redacted",
                        detected_at=_LIFECYCLE,
                    ),
                ),
            )

    store = InMemoryRetrievalStore()
    summary = _run(sealed, store, factory=_factory_source(_script()), admission=_Rejecting())
    assert summary["failed_calls"] == 1
    call_id = _call_id(sealed)
    assert store._calls[call_id].status is RetrievalCallStatus.failed
    quarantines = store.quarantine_records(call_id)
    assert len(quarantines) == 1
    assert quarantines[0].source.outcome is AdmissionOutcome.rejected
    assert "final-response" not in json.dumps(quarantines[0].source.model_dump(mode="json"))
    # No admitted artifact exists for a fully rejected result.
    assert store._results[call_id].admitted_artifacts == ()


def test_crash_between_intent_and_dispatch_resumes_without_duplicates(
    sealed: dict[str, Any],
) -> None:
    """Kill the run after the intent commits; the resume completes exactly once."""
    from mip_contracts.retrieval import RetrievalBatch, RetrievalCallIntent

    store = InMemoryRetrievalStore()
    store.create_policy(_policy(sealed))
    bindings = _bindings(sealed)
    manifest = sealed["manifest"]
    batch_id = "batch-" + manifest.manifest_checksum[:24]
    store.create_batch(
        RetrievalBatch(
            batch_id=batch_id,
            manifest_checksum=manifest.manifest_checksum,
            config_version=manifest.retrieval_config_format_version,
            config_checksum=manifest.retrieval_config_checksum,
            pricing_version=bindings.estimate.pricing_version,
            pricing_checksum=bindings.estimate.pricing_checksum,
            schema_version=manifest.request_schema_version,
            schema_checksum=manifest.request_schema_checksum,
            requested_ceiling=4,
            policy_id="policy-conf-1",
            policy_version=1,
            created_at=_LIFECYCLE,
            sealed_at=_LIFECYCLE,
            total_calls=1,
        )
    )
    call_id = _call_id(sealed)
    store.append_call_intent(
        RetrievalCallIntent(
            call_id=call_id,
            batch_id=batch_id,
            subject_ref="profile-o3-a",
            repeat_ordinal=1,
            provider_name=bindings.estimate.provider,
            mode=manifest.requests[0].request.mode,
            tier=manifest.requests[0].request.tier,
            request_checksum=manifest.requests[0].request_checksum,
            idempotency_key=manifest.requests[0].request.idempotency_key,
            created_at=_LIFECYCLE + CLOCK_STEP,
        ),
        manifest.requests[0].request,
    )
    summary = _run(sealed, store, factory=_factory_source(_script()), admission=_admitting())
    assert summary["completed_calls"] == 1
    intents = [
        event
        for event in store._events.values()
        if event.call_id == call_id and event.kind.value == "dispatch"
    ]
    assert len(intents) == 1
    dispatches = [
        event
        for event in store._events.values()
        if event.call_id == call_id and event.kind.value == "dispatch"
    ]
    assert len(dispatches) == 1


def test_replay_recovers_run_id_from_durable_create_artifact_without_another_create(
    sealed: dict[str, Any],
) -> None:
    """The live-run crash window closes from encrypted evidence, never a second POST."""

    from mip_contracts.retrieval import RetrievalBatch, RetrievalCallEvent, RetrievalCallIntent
    from mip_retrieval.providers.parallel import recover_parallel_task_run_id

    store = InMemoryRetrievalStore()
    store.create_policy(_policy(sealed))
    bindings = _bindings(sealed)
    manifest = sealed["manifest"]
    batch_id = "batch-" + manifest.manifest_checksum[:24]
    call_id = _call_id(sealed)
    request = manifest.requests[0].request
    store.create_batch(
        RetrievalBatch(
            batch_id=batch_id,
            manifest_checksum=manifest.manifest_checksum,
            config_version=manifest.retrieval_config_format_version,
            config_checksum=manifest.retrieval_config_checksum,
            pricing_version=bindings.estimate.pricing_version,
            pricing_checksum=bindings.estimate.pricing_checksum,
            schema_version=manifest.request_schema_version,
            schema_checksum=manifest.request_schema_checksum,
            requested_ceiling=4,
            policy_id="policy-conf-1",
            policy_version=1,
            created_at=_LIFECYCLE,
            sealed_at=_LIFECYCLE,
            total_calls=1,
        )
    )
    intent_at = _LIFECYCLE + CLOCK_STEP
    store.append_call_intent(
        RetrievalCallIntent(
            call_id=call_id,
            batch_id=batch_id,
            subject_ref="profile-o3-a",
            repeat_ordinal=1,
            provider_name=bindings.estimate.provider,
            mode=request.mode,
            tier=request.tier,
            request_checksum=manifest.requests[0].request_checksum,
            idempotency_key=request.idempotency_key,
            created_at=intent_at,
        ),
        request,
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=f"event:{call_id}:dispatch",
            call_id=call_id,
            kind="dispatch",
            occurred_at=intent_at + CLOCK_STEP,
        )
    )
    sink = RetrievalVaultSink(sealed["vault_root"])
    receipt = sink.put_raw_artifact(
        call_id,
        RawArtifactPayload(
            kind=RawArtifactKind.create,
            media_type="application/json",
            envelope="parallel-task/v1 /v1/tasks/runs",
            body=b'{"run_id":"trun_live_recovery","status":"queued"}',
        ),
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=f"event:{call_id}:raw:create:1",
            call_id=call_id,
            kind="poll",
            occurred_at=_LIFECYCLE.replace(microsecond=50),
            payload_artifact_id=receipt.artifact_id,
        )
    )

    def no_second_create(_capture: Any) -> Any:
        raise AssertionError("provider construction must stay unreachable on replay")

    vault = Vault(sealed["vault_root"])
    summary = execute_sealed_retrieval_plan(
        bindings,
        store=store,
        provider_factory=no_second_create,
        raw_sink=sink,
        content_admission=_admitting(),
        vault_store=vault.store,
        admitted_namespace=RETRIEVAL_ADMITTED_NAMESPACE,
        artifact_epoch=RETRIEVAL_VAULT_EPOCH,
        provider_run_id_recovery=lambda artifact_id: recover_parallel_task_run_id(
            sink.read_raw_artifact(artifact_id)
        ),
    )
    assert summary["reconcilable_calls"] == 1
    events = store.call_events(call_id)
    assert [event.kind.value for event in events][-2:] == ["provider_id_observed", "timeout"]
    assert events[-2].provider_run_id == "trun_live_recovery"
    assert events[-2].occurred_at == _LIFECYCLE.replace(microsecond=51)
    assert events[-1].occurred_at == _LIFECYCLE.replace(microsecond=52)
    assert store.call(call_id).status is RetrievalCallStatus.outcome_unknown
    assert len(store.calls_requiring_reconciliation(batch_id)) == 1


def test_deterministic_call_ids_satisfy_the_service_identity_pattern(
    sealed: dict[str, Any],
) -> None:
    checksum = sealed["manifest"].manifest_checksum
    for index in range(3):
        call_id = _sealed_call_id(checksum, "profile-withWeird ID/", index + 1, index)
        assert call_id[0].isalnum()
        assert all(character.isalnum() or character in "._-" for character in call_id)
        assert len(call_id) <= 128


def test_result_artifact_references_collapse_identical_receipts() -> None:
    """Repeated snapshots with identical metadata collapse into one stable reference."""
    r1 = RawArtifactReceipt(
        artifact_id="art-repeat",
        checksum="a" * 64,
        byte_size=100,
        created_at=_LIFECYCLE,
    )
    r2 = RawArtifactReceipt(
        artifact_id="art-repeat",
        checksum="a" * 64,
        byte_size=100,
        created_at=_LIFECYCLE,
    )
    recorder = SimpleNamespace(
        raw_receipts=[("poll", r1), ("poll", r2)],
        usage=None,
        admitted_reference=None,
        provider_run_id=None,
        provider_request_id=None,
    )
    res = _result(
        call_id="call-repeat",
        outcome=RetrievalCallStatus.completed,
        recorded_at=_LIFECYCLE,
        recorder=recorder,  # type: ignore[arg-type]
    )
    assert len(res.raw_artifacts) == 1
    assert res.raw_artifacts[0].artifact_id == "art-repeat"
    assert res.raw_artifacts[0].checksum == "a" * 64
    assert res.raw_artifacts[0].byte_size == 100


def test_result_artifact_references_fail_closed_on_conflicting_metadata() -> None:
    """Same artifact ID with conflicting checksum or size raises fail-closed ValueError."""
    r1 = RawArtifactReceipt(
        artifact_id="art-conflict",
        checksum="a" * 64,
        byte_size=100,
        created_at=_LIFECYCLE,
    )
    r_bad_checksum = RawArtifactReceipt(
        artifact_id="art-conflict",
        checksum="b" * 64,
        byte_size=100,
        created_at=_LIFECYCLE,
    )
    recorder_checksum = SimpleNamespace(
        raw_receipts=[("poll", r1), ("poll", r_bad_checksum)],
        usage=None,
        admitted_reference=None,
        provider_run_id=None,
        provider_request_id=None,
    )
    with pytest.raises(
        ValueError, match="conflicting metadata for raw artifact art-conflict: checksum"
    ):
        _result(
            call_id="call-conflict",
            outcome=RetrievalCallStatus.completed,
            recorded_at=_LIFECYCLE,
            recorder=recorder_checksum,  # type: ignore[arg-type]
        )

    r_bad_size = RawArtifactReceipt(
        artifact_id="art-conflict",
        checksum="a" * 64,
        byte_size=200,
        created_at=_LIFECYCLE,
    )
    recorder_size = SimpleNamespace(
        raw_receipts=[("poll", r1), ("poll", r_bad_size)],
        usage=None,
        admitted_reference=None,
        provider_run_id=None,
        provider_request_id=None,
    )
    with pytest.raises(
        ValueError, match="conflicting metadata for raw artifact art-conflict: .*byte_size"
    ):
        _result(
            call_id="call-conflict",
            outcome=RetrievalCallStatus.completed,
            recorded_at=_LIFECYCLE,
            recorder=recorder_size,  # type: ignore[arg-type]
        )


def test_cli_reconcile_recovers_through_production_composition(sealed, monkeypatch) -> None:
    from io import StringIO

    import mip_orchestrator.cli.retrieval_execute as execution_module
    import mip_orchestrator.cli.retrieval_status as status_module
    from mip_orchestrator.cli import main

    store = InMemoryRetrievalStore()
    summary = _run(
        sealed,
        store,
        factory=_factory_source(
            [(RawArtifactKind.create, b"create-response")],
            fail_with=RetrievalOutcomeUnknown("parallel", "lost", provider_run_id="run-scripted-1"),
        ),
        admission=_admitting(),
    )
    gets = []

    class KnownProvider(_ScriptedProvider):
        def retrieve(self, request):
            pytest.fail("recovery tried to send a new call")

        def reconcile(self, request, provider_run_id):
            gets.append(provider_run_id)
            return super().retrieve(request)

    real_loader = status_module.load_entrypoint

    def loader(reference):
        if reference == status_module.RECONCILE_TRANSPORT_ENTRYPOINT:
            return lambda: SimpleNamespace(
                fetch_run=lambda **_: SimpleNamespace(status="completed")
            )
        if reference == execution_module.SECRETS_ENTRYPOINT:
            return lambda: SimpleNamespace(parallel_api_key="fake-key")
        if reference == execution_module.PROVIDER_FACTORY_ENTRYPOINT:
            return lambda *args, **kwargs: KnownProvider(
                kwargs["raw_capture"],
                [(RawArtifactKind.final, b"recovered-final")],
            )
        return real_loader(reference)

    monkeypatch.setattr(status_module, "load_entrypoint", loader)
    monkeypatch.setattr(status_module, "_open_store", lambda: store)
    output = StringIO()
    assert (
        main(
            sealed["cli_args"][:2] + ["retrieval", "reconcile", "--batch-id", summary["batch_id"]],
            out=output,
        )
        == 0
    )
    assert gets == ["run-scripted-1"]
    result = store.call_result(_call_id(sealed))
    assert result.outcome is RetrievalCallStatus.completed
    assert result.admitted_artifacts and result.raw_artifacts
    assert '"result_recorded": true' in output.getvalue()
