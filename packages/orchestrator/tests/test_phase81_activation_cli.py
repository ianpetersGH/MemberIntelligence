"""Operator-facing Phase 8.1 readiness and append-only activation commands."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import fixture_store
import pytest

from mip_contracts.activation import CapabilityKey
from mip_contracts.enums import ActivationState, CapabilityKind, RequirementPredicateKind
from mip_orchestrator.cli import activation as activation_cli
from mip_orchestrator.cli import main


@pytest.fixture(autouse=True)
def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    fixture_store.reset()
    return tmp_path


def _write_config(path: Path, *, state: str, resweep_days: int = 60) -> None:
    path.write_text(
        f"""
runtime:
  store: fixture_store:shared_store
activation:
  capabilities:
    - capability: {{kind: patron_crm}}
      desired_state: {state}
cadence:
  resweep_days: {resweep_days}
operational:
  sources:
    - source_id: patron_crm-test
      capability: {{kind: patron_crm}}
""".strip()
        + "\n",
        encoding="utf-8",
    )


def _write_vendor_config(path: Path, *, state: str = "active") -> None:
    path.write_text(
        f"""
runtime:
  store: fixture_store:shared_store
activation:
  capabilities:
    - capability: {{kind: paid_vendor, instance: fixture-vendor}}
      desired_state: {state}
operational:
  sources:
    - source_id: fixture-vendor-source
      capability: {{kind: paid_vendor, instance: fixture-vendor}}
""".strip()
        + "\n",
        encoding="utf-8",
    )


def _run(*argv: str) -> tuple[int, str]:
    output = io.StringIO()
    code = main(["--config", "config.yaml", *argv], out=output)
    return code, output.getvalue()


def _allow_fixture_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The production CLI refuses this fake; focused command tests opt in explicitly."""

    monkeypatch.setattr(
        activation_cli,
        "_durable_activation_store",
        activation_cli._activation_store,
    )
    monkeypatch.setattr(
        activation_cli,
        "_activation_write_store",
        activation_cli._activation_store,
    )
    monkeypatch.setattr(
        activation_cli,
        "_mutation_foundation",
        lambda config_path: activation_cli.build_foundation(config_path=config_path),
    )


def _record_patron_crm_requirements() -> None:
    for predicate in (
        RequirementPredicateKind.source_contract_recorded,
        RequirementPredicateKind.identity_map_available,
        RequirementPredicateKind.schema_version_supported,
    ):
        code, output = _run(
            "activation",
            "observe",
            "patron_crm",
            predicate.value,
            "--satisfied",
            "--subject",
            f"subject:{predicate.value}",
            "--observed",
            "satisfied",
        )
        assert code == 0, output
    code, output = _run(
        "activation",
        "terms",
        "patron_crm",
        "--terms-ref",
        "terms:patron_crm",
        "--permitted-use",
        "research",
        "--commercial-basis",
        "none_required",
        "--actor",
        "operator@example.com",
    )
    assert code == 0, output


def _record_fixture_vendor_terms(*, commercial_basis: str, credential_ref: str) -> None:
    code, output = _run(
        "activation",
        "terms",
        "paid_vendor",
        "--instance",
        "fixture-vendor",
        "--terms-ref",
        "terms:fixture-vendor-v1",
        "--permitted-use",
        "research",
        "--prohibited-use",
        "direct delivery",
        "--commercial-basis",
        commercial_basis,
        "--credential-ref",
        credential_ref,
        "--actor",
        "fixture-operator",
    )
    assert code == 0, output


def test_paid_vendor_activates_on_recorded_terms_without_a_commercial_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_vendor_config(Path("config.yaml"))
    monkeypatch.setenv("FIXTURE_VENDOR_TOKEN", "secret-vendor-value")
    _record_fixture_vendor_terms(
        commercial_basis="none_required", credential_ref="FIXTURE_VENDOR_TOKEN"
    )

    code, output = _run(
        "activation",
        "apply",
        "paid_vendor",
        "--instance",
        "fixture-vendor",
        "--actor",
        "fixture-operator",
        "--evidence-ref",
        "reconcile:fixture-vendor",
        "--reconcile",
    )
    assert code == 0, output
    assert "activation reconcile  paid_vendor:fixture-vendor active" in output

    code, output = _run("activation", "status", "paid_vendor", "--instance", "fixture-vendor")
    assert code == 0, output
    assert "paid_vendor:fixture-vendor active" in output
    assert "ref=terms:fixture-vendor-v1" in output
    assert "commercial_basis=none_required" in output
    assert "credential_ref=FIXTURE_VENDOR_TOKEN" in output
    assert "secret-vendor-value" not in output

    code, output = _run(
        "activation",
        "status",
        "paid_vendor",
        "--instance",
        "fixture-vendor",
        "--format",
        "json",
    )
    assert code == 0
    status = json.loads(output)
    assert status["source_use_terms"]["terms_ref"] == "terms:fixture-vendor-v1"
    assert status["source_use_terms"]["credential_reference"] == "FIXTURE_VENDOR_TOKEN"
    assert "secret-vendor-value" not in output


def test_terms_with_unknown_basis_are_stored_and_leave_the_capability_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_vendor_config(Path("config.yaml"))
    monkeypatch.setenv("FIXTURE_VENDOR_TOKEN", "secret-vendor-value")
    _record_fixture_vendor_terms(commercial_basis="unknown", credential_ref="FIXTURE_VENDOR_TOKEN")

    code, output = _run(
        "activation",
        "apply",
        "paid_vendor",
        "--instance",
        "fixture-vendor",
        "--actor",
        "fixture-operator",
        "--evidence-ref",
        "reconcile:fixture-vendor",
        "--reconcile",
    )
    assert code == 1
    assert "activation reconcile  paid_vendor:fixture-vendor pending" in output
    code, output = _run("activation", "status", "paid_vendor", "--instance", "fixture-vendor")
    assert code == 1
    assert "commercial_basis=unknown" in output
    capability = CapabilityKey(kind=CapabilityKind.paid_vendor, instance="fixture-vendor")
    terms = fixture_store.shared_store().source_use_terms(capability)
    assert len(terms) == 1
    assert terms[0].commercial_basis.value == "unknown"


def test_terms_record_stores_a_credential_reference_not_a_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_vendor_config(Path("config.yaml"))
    secret = "secret-vendor-value"
    monkeypatch.setenv("FIXTURE_VENDOR_TOKEN", secret)
    _record_fixture_vendor_terms(
        commercial_basis="none_required", credential_ref="FIXTURE_VENDOR_TOKEN"
    )

    capability = CapabilityKey(kind=CapabilityKind.paid_vendor, instance="fixture-vendor")
    [terms] = fixture_store.shared_store().source_use_terms(capability)
    assert terms.credential_reference == "FIXTURE_VENDOR_TOKEN"
    assert secret not in terms.model_dump_json()
    code, output = _run("activation", "status", "paid_vendor", "--instance", "fixture-vendor")
    assert code == 0, output
    assert "FIXTURE_VENDOR_TOKEN" in output
    assert secret not in output


def test_checked_config_declares_no_paid_vendor_instance() -> None:
    root = Path(__file__).resolve().parents[3]
    config = activation_cli._load_config_without_environment(root / "config.yaml")
    assert all(
        declaration.capability.kind is not CapabilityKind.paid_vendor
        for declaration in config.activation.capabilities
    )
    assert all(
        source.capability.kind is not CapabilityKind.paid_vendor
        for source in config.operational.sources
    )


def test_config_only_readiness_reads_no_store_network_secret_or_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(Path("config.yaml"), state="disabled")

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("config-only readiness touched a store or environment")

    monkeypatch.setattr(activation_cli, "build_foundation", forbidden)
    monkeypatch.setattr(os, "getenv", forbidden)
    code, output = _run("readiness", "--config-only")

    assert code == 1
    assert "patron_crm  desired=disabled applied=unapplied" in output
    assert "patron_crm  desired=disabled applied=unapplied" in output
    assert "config=uninspected ready=NO" in output
    assert "missing gates  uninspected" in output
    assert "health         uninspected" in output
    assert (
        "durable activation history, gate evidence, and source health were not inspected" in output
    )
    assert "source_contract" in output
    assert "identity_map" in output
    assert " missing    decision=" not in output
    assert "does not match applied state" not in output
    assert "STALE" not in output
    assert "effects        none" in output


def test_config_only_profiles_without_default_use_the_built_in_profile_without_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Path("config.yaml").write_text(
        """
activation:
  capabilities:
    - capability: {kind: patron_crm}
      desired_state: disabled
llm_profiles:
  profiles:
    mid:
      routing:
        entries:
          - task: research_r2
            chain: [producer/model]
          - task: research_review
            chain: [reviewer/model]
      llm:
        gateway: {enabled: true}
        pricing:
          producer/model: {input_per_mtok: "1", output_per_mtok: "1"}
          reviewer/model: {input_per_mtok: "1", output_per_mtok: "1"}
""".strip()
        + "\n",
        encoding="utf-8",
    )

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("config-only profile selection consulted the environment")

    monkeypatch.setattr(os, "getenv", forbidden)
    code, output = _run("readiness", "--config-only")

    assert code == 1


def test_credential_inspection_reads_only_exact_declared_non_smtp_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inspected: list[str] = []

    def inspect(reference: str) -> str | None:
        inspected.append(reference)
        return "present-secret" if reference == "VENDOR_API_KEY" else None

    monkeypatch.setattr(activation_cli.os, "getenv", inspect)
    presence = activation_cli._credential_presence(("VENDOR_API_KEY", "MISSING_VENDOR_KEY"))

    assert presence == {"VENDOR_API_KEY": True, "MISSING_VENDOR_KEY": False}
    assert inspected == ["VENDOR_API_KEY", "MISSING_VENDOR_KEY"]
    assert "UNRELATED_SECRET" not in inspected


def test_readiness_json_is_typed_and_reports_every_missing_gate() -> None:
    _write_config(Path("config.yaml"), state="active")
    code, output = _run("readiness", "--config-only", "--format", "json")

    assert code == 1
    document = json.loads(output)
    row = document["capabilities"][0]
    assert row["desired_state"] == "active"
    assert row["applied_state"] is None
    assert row["config_applied"] is False
    assert row["ready"] is False
    assert row["reasons"] == [
        "durable activation history, gate evidence, and source health were not inspected "
        "(--config-only)"
    ]
    assert row["missing_gates"] == []
    assert [gate["gate"] for gate in row["gate_evidence"]] == [
        "source_contract",
        "identity_map",
    ]
    assert all(gate["inspected"] is False for gate in row["gate_evidence"])
    assert row["effects"] == {
        "delivery": False,
        "queue": False,
        "render": False,
        "score": False,
        "slot_resolution": False,
    }


def test_observe_reconcile_and_history_commands_use_the_append_only_store_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_config(Path("config.yaml"), state="active")
    _record_patron_crm_requirements()

    code, output = _run(
        "activation",
        "apply",
        "patron_crm",
        "--actor",
        "operator@example.com",
        "--evidence-ref",
        "decision:patron_crm-active",
        "--reconcile",
    )
    assert code == 0, output
    assert "activation reconcile  patron_crm active" in output

    code, output = _run("activation", "history", "patron_crm", "--format", "json")
    assert code == 0
    history = json.loads(output)
    assert [row["predicate"] for row in history["requirement_observations"][:3]] == [
        "source_contract_recorded",
        "identity_map_available",
        "schema_version_supported",
    ]
    assert history["transitions"][0]["new_state"] == "active"

    code, output = _run("readiness")
    assert code == 0, output
    assert "desired=active applied=active config=applied ready=yes" in output
    assert "effects        queue, slot_resolution, score, render" in output


def test_every_durable_activation_command_closes_its_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_config(Path("config.yaml"), state="disabled")
    store = fixture_store.shared_store()
    closed: list[None] = []
    monkeypatch.setattr(store, "close", lambda: closed.append(None), raising=False)

    commands = (
        ("readiness",),
        ("activation", "history", "patron_crm"),
        (
            "activation",
            "observe",
            "patron_crm",
            "source_contract_recorded",
            "--satisfied",
            "--subject",
            "source contract",
            "--observed",
            "recorded",
        ),
        (
            "activation",
            "apply",
            "patron_crm",
            "--actor",
            "operator@example.com",
            "--evidence-ref",
            "decision:disabled",
        ),
    )
    for command in commands:
        _run(*command)

    assert len(closed) == len(commands)


def test_unrelated_config_edit_preserves_scoped_reconcile_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    config_path = Path("config.yaml")
    _write_config(config_path, state="capture_only", resweep_days=60)
    code, output = _run(
        "activation",
        "apply",
        "patron_crm",
        "--actor",
        "operator@example.com",
        "--evidence-ref",
        "decision:capture-approved",
        "--reconcile",
    )
    assert code == 0, output

    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    first = fixture_store.shared_store().latest_activation_transition(capability)
    assert first is not None
    assert first.prior_state is ActivationState.disabled
    assert first.new_state is ActivationState.capture_only

    _write_config(config_path, state="capture_only", resweep_days=61)
    code, output = _run("activation", "status", "patron_crm")
    assert code == 0, output
    assert "patron_crm active" in output
    transitions = fixture_store.shared_store().activation_transitions(capability)
    assert len(transitions) == 1


def test_unchanged_active_reconcile_is_idempotent_until_a_predicate_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_config(Path("config.yaml"), state="active")
    _record_patron_crm_requirements()

    apply_args = (
        "activation",
        "apply",
        "patron_crm",
        "--actor",
        "operator@example.com",
        "--evidence-ref",
        "decision:patron_crm-active",
        "--reconcile",
    )
    code, output = _run(*apply_args)
    assert code == 0, output
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    assert len(fixture_store.shared_store().activation_transitions(capability)) == 1

    code, output = _run(*apply_args)
    assert code == 0, output
    assert "activation reconcile  patron_crm active" in output
    assert len(fixture_store.shared_store().activation_transitions(capability)) == 1

    code, output = _run(
        "activation",
        "observe",
        "patron_crm",
        RequirementPredicateKind.source_contract_recorded.value,
        "--unsatisfied",
        "--subject",
        "source contract",
        "--observed",
        "revoked",
    )
    assert code == 0, output

    code, output = _run(*apply_args)
    assert code == 1
    assert "activation reconcile  patron_crm suspended" in output
    assert len(fixture_store.shared_store().activation_transitions(capability)) == 2


def test_plural_capability_commands_require_an_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_config(Path("config.yaml"), state="disabled")
    code, output = _run(
        "activation",
        "history",
        "paid_vendor",
    )
    assert code == 1
    assert "requires a non-empty instance" in output


def test_mutation_requires_separate_activation_dsn_and_history_requires_durability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MIP_ACTIVATION_PG_DSN", raising=False)
    _write_config(Path("config.yaml"), state="capture_only")
    mutation_commands = (
        (
            "activation",
            "apply",
            "patron_crm",
            "--actor",
            "operator@example.com",
            "--evidence-ref",
            "decision:capture",
        ),
        (
            "activation",
            "observe",
            "patron_crm",
            "source_contract_recorded",
            "--satisfied",
            "--subject",
            "source contract",
            "--observed",
            "recorded",
        ),
    )
    for argv in mutation_commands:
        code, output = _run(*argv)
        assert code == 1
        assert "requires MIP_ACTIVATION_PG_DSN" in output

    code, output = _run("activation", "history", "patron_crm")
    assert code == 1
    assert "require durable Postgres" in output

    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    assert fixture_store.shared_store().activation_transitions(capability) == ()
    assert fixture_store.shared_store().activation_gate_evidence(capability) == ()


def test_database_permission_error_is_a_concise_operator_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_fixture_store(monkeypatch)
    _write_config(Path("config.yaml"), state="disabled")
    store = fixture_store.shared_store()
    closed: list[None] = []
    monkeypatch.setattr(store, "close", lambda: closed.append(None), raising=False)

    class PermissionDenied(Exception):
        sqlstate = "42501"

    monkeypatch.setattr(
        type(fixture_store.shared_store()),
        "append_requirement_observation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionDenied("raw database detail")),
    )
    code, output = _run(
        "activation",
        "observe",
        "patron_crm",
        "source_contract_recorded",
        "--satisfied",
        "--subject",
        "source contract",
        "--observed",
        "recorded",
    )
    assert code == 1
    assert "login lacks separate least-privilege activation_operator authority" in output
    assert "raw database detail" not in output
    assert closed == [None]


def test_mutation_refuses_a_wrong_activation_database_before_authority_or_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(Path("config.yaml"), state="disabled")
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://runtime-secret")
    monkeypatch.setenv("MIP_ACTIVATION_PG_DSN", "postgresql://activation-secret")

    class TargetStore:
        def __init__(self, target: tuple[str, str, int]) -> None:
            self.target = target
            self.closed = False

        def activation_target_identity(self) -> tuple[str, str, int]:
            return self.target

        def close(self) -> None:
            self.closed = True

    runtime = TargetStore(("runtime_db", "127.0.0.1", 5432))
    activation = TargetStore(("wrong_db", "127.0.0.1", 5432))
    opened = iter((runtime, activation))
    authority_checked = False

    monkeypatch.setattr(activation_cli, "_durable_activation_store", lambda store: store)

    def forbidden_authority_check(store: object) -> object:
        nonlocal authority_checked
        authority_checked = True
        return store

    monkeypatch.setattr(activation_cli, "_activation_write_store", forbidden_authority_check)
    monkeypatch.setattr(
        activation_cli,
        "load_entrypoint",
        lambda reference: lambda *_args, **_kwargs: next(opened),
    )

    code, output = _run(
        "activation",
        "apply",
        "patron_crm",
        "--actor",
        "operator@example.com",
        "--evidence-ref",
        "decision:must-not-land",
    )

    assert code == 1
    assert "runtime and activation database targets do not match" in output
    assert "runtime-secret" not in output and "activation-secret" not in output
    assert authority_checked is False
    assert runtime.closed is True and activation.closed is True


def test_mutation_refuses_the_same_activation_principal_in_both_dsn_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(Path("config.yaml"), state="disabled")
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://same-activation-secret")
    monkeypatch.setenv("MIP_ACTIVATION_PG_DSN", "postgresql://same-activation-secret")

    class Posture:
        principal = "activation_operator"
        activation_authority_allowed = True
        runtime_authority_allowed = False

    class PrincipalStore:
        def __init__(self) -> None:
            self.closed = False

        def activation_target_identity(self) -> tuple[str, str, int]:
            return ("mip", "127.0.0.1", 5432)

        def activation_principal_posture(self) -> Posture:
            return Posture()

        def close(self) -> None:
            self.closed = True

    runtime = PrincipalStore()
    activation = PrincipalStore()
    opened = iter((runtime, activation))
    authority_checked = False

    monkeypatch.setattr(activation_cli, "_durable_activation_store", lambda store: store)

    def forbidden_authority_check(store: object) -> object:
        nonlocal authority_checked
        authority_checked = True
        return store

    monkeypatch.setattr(activation_cli, "_activation_write_store", forbidden_authority_check)
    monkeypatch.setattr(
        activation_cli,
        "load_entrypoint",
        lambda _reference: lambda *_args, **_kwargs: next(opened),
    )

    code, output = _run(
        "activation",
        "apply",
        "patron_crm",
        "--actor",
        "operator@example.com",
        "--evidence-ref",
        "decision:must-not-land",
    )

    assert code == 1
    assert "must use distinct database principals" in output
    assert "same-activation-secret" not in output
    assert "activation_operator" not in output
    assert authority_checked is False
    assert runtime.closed is True and activation.closed is True


def test_mutation_requires_runtime_dsn_for_target_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_config(Path("config.yaml"), state="disabled")
    monkeypatch.setenv("MIP_ACTIVATION_PG_DSN", "postgresql://activation-secret")
    monkeypatch.delenv("MIP_PG_DSN", raising=False)

    code, output = _run(
        "activation",
        "apply",
        "patron_crm",
        "--actor",
        "operator@example.com",
        "--evidence-ref",
        "decision:must-not-land",
    )

    assert code == 1
    assert "requires durable MIP_PG_DSN target verification" in output
    assert "activation-secret" not in output
