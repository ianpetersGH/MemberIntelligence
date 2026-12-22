"""O2 CLI, sealed binding, vault isolation, and zero-dispatch acceptance."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from mip_contracts.enums import Disambiguator
from mip_contracts.ids import ProfileId
from mip_contracts.research import ResearchSeed
from mip_ingest.vault import Vault
from mip_orchestrator import retrieval_preflight
from mip_orchestrator.cli import main
from mip_orchestrator.retrieval_plan import (
    RETRIEVAL_PLAN_VAULT_NAMESPACE,
    RetrievalPlanCohort,
    build_retrieval_plan,
)
from mip_research import PERSON_RESEARCH_REQUEST_VERSION, build_person_research_request
from mip_retrieval.settings import load_retrieval_config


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


@pytest.fixture()
def sealed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], dict[str, object]]:
    key = Fernet.generate_key()
    monkeypatch.setenv("MIP_VAULT_KEY", key.decode())
    vault_root = tmp_path / "retrieval-evaluation-vault"
    monkeypatch.setenv("MIP_RETRIEVAL_VAULT_ROOT", str(vault_root))
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """retrieval:
  enabled: true
  default_provider: fake
  limits:
    repeats: 2
    call_ceiling: 2
    batch_call_ceiling: 4
    call_ceiling_money: '1.00'
    batch_ceiling_money: '4.00'
  pricing:
    pricing_version: fake-2026-08-31
    effective_at: '2026-08-31'
    rows:
      - provider: fake
        mode: research
        tier: standard
        unit_price: '0.40'
        billing_unit:
          kind: requests
          name: fake requests
          per_unit_count: 1
""",
        encoding="utf-8",
    )
    config = load_retrieval_config(config_path)
    cohort = RetrievalPlanCohort(
        cohort_id="o2",
        cohort_version="2026-08-31",
        profile_ids=(ProfileId("profile-o2-a"), ProfileId("profile-o2-b")),
    )
    manifest = build_retrieval_plan(
        cohort,
        source=_Source(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )
    artifact = Vault(vault_root, key=key).store(
        manifest.canonical_bytes(),
        source_id=RETRIEVAL_PLAN_VAULT_NAMESPACE,
        filename="manifest.enc",
        at=datetime(1970, 1, 1, tzinfo=UTC),
    )
    pricing = config.pricing
    assert pricing is not None
    args = [
        "--config",
        str(config_path),
        "retrieval",
        "run",
        "--manifest",
        artifact,
        "--manifest-checksum",
        manifest.manifest_checksum,
        "--pricing-version",
        pricing.pricing_version,
        "--pricing-checksum",
        pricing.pricing_config_checksum,
        "--database-name",
        "mip_retrieval_eval",
        "--cluster-fingerprint",
        "c" * 64,
        "--runtime-role",
        "retrieval_o2_runtime",
    ]
    identity = SimpleNamespace(
        database_name="mip_retrieval_eval",
        cluster_fingerprint="c" * 64,
        runtime_role="retrieval_o2_runtime",
        schema_marker="MIP_RETRIEVAL_SCHEMA:v1",
        schema_version="0001_retrieval_store",
    )
    actual_loader = retrieval_preflight.load_entrypoint
    loaded: list[str] = []

    def loader(reference: str) -> object:
        loaded.append(reference)
        assert "provider" not in reference
        assert "service" not in reference
        assert "open_retrieval_store" not in reference
        if reference == retrieval_preflight.ENVIRONMENT_PREFLIGHT_ENTRYPOINT:
            return lambda **_kwargs: identity
        return actual_loader(reference)

    monkeypatch.setattr(retrieval_preflight, "load_entrypoint", loader)
    return args, {"loaded": loaded, "manifest": manifest, "config_path": config_path}


def _invoke(args: list[str]) -> tuple[int, str]:
    output = io.StringIO()
    return main(args, out=output), output.getvalue()


def test_default_is_dry_run_and_returns_exact_batch_bindings_without_dispatch(
    sealed_run: tuple[list[str], dict[str, object]],
) -> None:
    args, state = sealed_run
    code, output = _invoke(args)
    assert code == 0
    report = json.loads(output)
    manifest = state["manifest"]
    assert report["mode"] == "dry-run"
    assert "execution_authorized" not in report
    assert report["dispatch_available"] is False
    assert "requested_ceiling" not in report
    assert report["manifest_checksum"] == manifest.manifest_checksum
    assert report["config_checksum"] == manifest.retrieval_config_checksum
    assert report["schema_checksum"] == manifest.request_schema_checksum
    assert report["pricing_version"] == "fake-2026-08-31"
    assert report["total_calls"] == 4
    assert report["estimated_cost"] == "1.60"
    assert report["batch_initial_computed_cost"] == "0"
    assert report["provider_reported_cost"] is None
    assert retrieval_preflight.ENVIRONMENT_PREFLIGHT_ENTRYPOINT in state["loaded"]


def test_retired_execute_flag_is_not_a_preflight_authority(
    sealed_run: tuple[list[str], dict[str, object]],
) -> None:
    args, state = sealed_run
    with pytest.raises(SystemExit):
        _invoke([*args, "--execute"])
    assert retrieval_preflight.ENVIRONMENT_PREFLIGHT_ENTRYPOINT not in state["loaded"]


def test_explicit_dry_run_never_reports_execution_authority(
    sealed_run: tuple[list[str], dict[str, object]],
) -> None:
    args, _state = sealed_run
    code, output = _invoke([*args, "--dry-run"])
    assert code == 0
    assert json.loads(output)["mode"] == "dry-run"
    assert "execution_authorized" not in json.loads(output)


def test_retired_operator_ceiling_is_not_a_preflight_authority(
    sealed_run: tuple[list[str], dict[str, object]],
) -> None:
    args, _state = sealed_run
    with pytest.raises(SystemExit):
        _invoke([*args, "--ceiling", "3"])


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--manifest-checksum", "a" * 64, "manifest checksum"),
        ("--pricing-version", "wrong", "pricing version or checksum"),
        ("--pricing-checksum", "b" * 64, "pricing version or checksum"),
    ],
)
def test_operator_seals_fail_closed(
    sealed_run: tuple[list[str], dict[str, object]], flag: str, value: str, message: str
) -> None:
    args, _state = sealed_run
    index = args.index(flag) + 1
    changed = [*args]
    changed[index] = value
    code, output = _invoke(changed)
    assert code == 1
    assert message in output


def test_config_checksum_change_fails_before_environment_preflight(
    sealed_run: tuple[list[str], dict[str, object]],
) -> None:
    args, state = sealed_run
    config_path = state["config_path"]
    assert isinstance(config_path, Path)
    config_path.write_text(
        config_path.read_text().replace("batch_call_ceiling: 4", "batch_call_ceiling: 5")
    )
    code, output = _invoke(args)
    assert code == 1
    assert "configuration checksum" in output
    assert retrieval_preflight.ENVIRONMENT_PREFLIGHT_ENTRYPOINT not in state["loaded"]


def test_manifest_outside_dedicated_vault_is_refused_without_path_leakage(
    sealed_run: tuple[list[str], dict[str, object]], tmp_path: Path
) -> None:
    args, _state = sealed_run
    outside = tmp_path / "outside-secret-name.enc"
    outside.write_bytes(b"not a plan")
    changed = [*args]
    changed[changed.index("--manifest") + 1] = str(outside)
    code, output = _invoke(changed)
    assert code == 1
    assert "dedicated evaluation vault" in output
    assert str(outside) not in output
