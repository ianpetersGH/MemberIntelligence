"""Issue #465 O1: sealed, read-only, zero-dispatch retrieval planning."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import BaseModel, ValidationError

from mip_contracts.enums import Disambiguator
from mip_contracts.ids import ProfileId
from mip_contracts.research import ResearchSeed
from mip_contracts.retrieval import (
    AdmittedRetrievalResult,
    RetrievalCallIntent,
    RetrievalRequest,
)
from mip_ingest.vault import Vault
from mip_orchestrator import retrieval_plan
from mip_orchestrator.cli import main
from mip_orchestrator.cli import retrieval as retrieval_cli
from mip_orchestrator.retrieval_plan import (
    RETRIEVAL_COHORT_FORMAT_VERSION,
    RetrievalPlanCohort,
    RetrievalPlanManifest,
    build_retrieval_plan,
    load_retrieval_plan,
)
from mip_research import (
    PERSON_RESEARCH_REQUEST_VERSION,
    build_person_research_request,
    interpret_person_research_run,
    union_person_research_runs,
)
from mip_retrieval.settings import RetrievalConfig, RetrievalLimits
from mip_store.retrieval_postgres import PostgresRetrievalStore

PROFILE_A = ProfileId("profile-o1-a")
PROFILE_B = ProfileId("profile-o1-b")


def _seed(name: str) -> ResearchSeed:
    return ResearchSeed(
        name=name,
        spouse_name=None,
        municipality="Alderbrook, NY",
        age_band="40s",
        occupation_hint=None,
        disambiguators=(Disambiguator.employer_hint,),
    )


def _cohort() -> RetrievalPlanCohort:
    return RetrievalPlanCohort(
        cohort_id="o1-evaluation",
        cohort_version="2026-08-30",
        profile_ids=(PROFILE_A, PROFILE_B),
    )


class _ReadOnlySource:
    def __init__(self) -> None:
        self.authority_checks = 0
        self.reads = 0
        self.closes = 0

    def require_read_only_authority(self) -> None:
        self.authority_checks += 1

    def read_research_seeds(
        self, profile_ids: tuple[ProfileId, ...]
    ) -> dict[ProfileId, ResearchSeed]:
        self.reads += 1
        assert profile_ids == (PROFILE_A, PROFILE_B)
        return {PROFILE_A: _seed("Ada North"), PROFILE_B: _seed("Bea North")}

    def close(self) -> None:
        self.closes += 1


def _config(repeat_count: int = 2) -> RetrievalConfig:
    return RetrievalConfig(
        enabled=True,
        limits=RetrievalLimits(repeats=repeat_count, call_ceiling=max(4, repeat_count)),
    )


def _plan(source: _ReadOnlySource | None = None, *, repeat_count: int = 2) -> RetrievalPlanManifest:
    return build_retrieval_plan(
        _cohort(),
        source=source or _ReadOnlySource(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=_config(repeat_count),
    )


def test_plan_is_deterministic_versioned_and_binds_every_required_checksum() -> None:
    first = _plan()
    second = _plan()

    assert first == second
    assert first.canonical_bytes() == second.canonical_bytes()
    assert first.cohort_checksum == _cohort().checksum
    assert first.repeat_count == RetrievalLimits().repeats == 2
    assert first.request_factory_version == PERSON_RESEARCH_REQUEST_VERSION
    assert first.request_schema_id == first.requests[0].request.schema_id
    assert first.request_schema_version == first.requests[0].request.schema_version
    assert first.request_schema_checksum == first.requests[0].request.schema_checksum
    assert first.retrieval_config_format_version == "mip-retrieval-config-v1"
    assert len(first.retrieval_config_checksum) == 64
    assert len(first.requests_checksum) == 64
    assert len(first.manifest_checksum) == 64
    assert tuple((row.profile_id, row.repeat_ordinal) for row in first.requests) == (
        (PROFILE_A, 1),
        (PROFILE_A, 2),
        (PROFILE_B, 1),
        (PROFILE_B, 2),
    )
    assert len({row.request.idempotency_key for row in first.requests}) == 4
    for one, two in (first.requests[:2], first.requests[2:]):
        assert one.request.model_dump(exclude={"idempotency_key"}) == two.request.model_dump(
            exclude={"idempotency_key"}
        )
        assert one.request.idempotency_key != two.request.idempotency_key
    assert load_retrieval_plan(first.canonical_bytes()) == first


@pytest.mark.parametrize("repeat_count", range(1, 6))
def test_plan_emits_exact_configured_repeat_count_deterministically(
    repeat_count: int,
) -> None:
    config = _config(repeat_count)
    first = build_retrieval_plan(
        _cohort(),
        source=_ReadOnlySource(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )
    second = build_retrieval_plan(
        _cohort(),
        source=_ReadOnlySource(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )

    expected_identities = tuple(
        (profile_id, repeat_ordinal)
        for profile_id in (PROFILE_A, PROFILE_B)
        for repeat_ordinal in range(1, repeat_count + 1)
    )
    assert first == second
    assert first.canonical_bytes() == second.canonical_bytes()
    assert first.repeat_count == repeat_count
    assert (
        tuple((row.profile_id, row.repeat_ordinal) for row in first.requests) == expected_identities
    )
    assert len(first.requests) == len(expected_identities)
    assert len({row.request.idempotency_key for row in first.requests}) == len(first.requests)
    assert first.cohort_checksum == _cohort().checksum
    assert first.retrieval_config_checksum == retrieval_plan.retrieval_config_checksum(config)
    assert load_retrieval_plan(first.canonical_bytes()) == first


def test_checksum_or_content_tampering_fails_closed() -> None:
    plan = _plan()
    document = plan.model_dump(mode="json")
    document["cohort_version"] = "tampered"
    with pytest.raises(ValueError, match="invalid or unsealed"):
        load_retrieval_plan(json.dumps(document).encode())

    row = plan.requests[0]
    with pytest.raises(ValidationError, match="request checksum"):
        type(row)(
            profile_id=row.profile_id,
            repeat_ordinal=row.repeat_ordinal,
            request_checksum="0" * 64,
            request=row.request,
        )


def test_manifest_identity_is_profile_plus_repeat_while_cohort_stays_unique() -> None:
    plan = _plan()
    document = plan.model_dump(mode="json")
    document["requests"][1] = document["requests"][0]
    with pytest.raises(ValidationError, match="duplicate profile/repeat"):
        RetrievalPlanManifest.model_validate(document)

    document = plan.model_dump(mode="json")
    document["requests"][0], document["requests"][1] = (
        document["requests"][1],
        document["requests"][0],
    )
    with pytest.raises(ValidationError, match="profile/repeat order"):
        RetrievalPlanManifest.model_validate(document)

    changed_repeat = plan.requests[1].model_copy(update={"repeat_ordinal": 3})
    assert (
        retrieval_plan._requests_checksum((plan.requests[0], changed_repeat, *plan.requests[2:]))
        != plan.requests_checksum
    )

    document = plan.model_dump(mode="json")
    document["repeat_count"] = 3
    with pytest.raises(ValidationError, match="sealed configured repeat count"):
        RetrievalPlanManifest.model_validate(document)


def test_plan_fails_closed_if_factory_does_not_issue_distinct_repeat_keys() -> None:
    def broken_factory(
        seed: ResearchSeed, *, repeat_ordinal: int, version: str
    ) -> RetrievalRequest:
        del repeat_ordinal
        return build_person_research_request(seed, repeat_ordinal=1, version=version)

    with pytest.raises(ValidationError, match="idempotency keys must be globally unique"):
        build_retrieval_plan(
            _cohort(),
            source=_ReadOnlySource(),
            request_factory=broken_factory,
            request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
            retrieval_config=RetrievalConfig(enabled=True),
        )


def test_plan_fails_closed_if_factory_bypasses_idempotency_key_validation() -> None:
    def broken_factory(
        seed: ResearchSeed, *, repeat_ordinal: int, version: str
    ) -> RetrievalRequest:
        request = build_person_research_request(
            seed, repeat_ordinal=repeat_ordinal, version=version
        )
        return request.model_copy(update={"idempotency_key": "   "})

    with pytest.raises(ValidationError, match="idempotency_key must be a non-empty string"):
        build_retrieval_plan(
            _cohort(),
            source=_ReadOnlySource(),
            request_factory=broken_factory,
            request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
            retrieval_config=_config(1),
        )


class _NonconformingRetrievalConfig(BaseModel):
    limits: object


class _RetrievalConfigSubclass(RetrievalConfig):
    pass


class _MasqueradingRetrievalConfig(BaseModel):
    limits: object


_MasqueradingRetrievalConfig.__module__ = RetrievalConfig.__module__
_MasqueradingRetrievalConfig.__qualname__ = RetrievalConfig.__qualname__


class _CustomInt(int):
    pass


class _CustomDecimal(Decimal):
    pass


def _config_with_bypassed_limit(field_name: str, value: object) -> RetrievalConfig:
    limits = RetrievalLimits().model_copy(update={field_name: value})
    return RetrievalConfig().model_copy(update={"limits": limits})


_INVALID_INTEGER_LIMIT_VALUES = (
    ("bool", True),
    ("float", 2.0),
    ("decimal", Decimal("2")),
    ("string", "2"),
    ("custom-int", _CustomInt(2)),
)
_INVALID_MONEY_LIMIT_VALUES = (
    ("bool", True),
    ("int", 5),
    ("float", 5.0),
    ("string", "5.00"),
    ("custom-decimal", _CustomDecimal("5.00")),
)


@pytest.mark.parametrize(
    "retrieval_config",
    [
        pytest.param({"limits": {"repeats": 2}}, id="untyped-dict"),
        pytest.param(_NonconformingRetrievalConfig(limits={"repeats": 3}), id="unrelated-model"),
        pytest.param(_RetrievalConfigSubclass(), id="subclass"),
        pytest.param(
            _MasqueradingRetrievalConfig(limits=RetrievalLimits()),
            id="nominal-masquerade",
        ),
        pytest.param(
            RetrievalConfig().model_copy(update={"limits": {"repeats": 3}}),
            id="copied-limits-dict",
        ),
        pytest.param(
            RetrievalConfig.model_construct(limits={"repeats": 3}),
            id="constructed-limits-dict",
        ),
        pytest.param(
            RetrievalConfig().model_copy(update={"limits": {"repeats": 5, "call_ceiling": 1}}),
            id="copied-cross-field-dict",
        ),
        pytest.param(
            _config_with_bypassed_limit("repeats", True),
            id="copied-repeats-bool-review-probe",
        ),
        pytest.param(
            RetrievalConfig().model_copy(
                update={"limits": RetrievalLimits.model_construct(repeats=True)}
            ),
            id="constructed-repeats-bool-review-probe",
        ),
        pytest.param(
            RetrievalConfig().model_copy(
                update={
                    "limits": RetrievalLimits().model_copy(update={"repeats": 5, "call_ceiling": 1})
                }
            ),
            id="copied-cross-field-model",
        ),
        pytest.param(
            _config_with_bypassed_limit("repeats", 0),
            id="copied-invalid-count-model",
        ),
        pytest.param(
            RetrievalConfig().model_copy(update={"default_mode": object()}),
            id="serialization-error",
        ),
        *(
            pytest.param(
                _config_with_bypassed_limit(field_name, value),
                id=f"{field_name}-{value_name}",
            )
            for field_name in (
                "max_retry_attempts",
                "repeats",
                "call_ceiling",
                "batch_call_ceiling",
            )
            for value_name, value in _INVALID_INTEGER_LIMIT_VALUES
        ),
        *(
            pytest.param(
                _config_with_bypassed_limit(field_name, value),
                id=f"{field_name}-{value_name}",
            )
            for field_name in ("call_ceiling_money", "batch_ceiling_money")
            for value_name, value in _INVALID_MONEY_LIMIT_VALUES
        ),
    ],
)
def test_plan_rejects_untyped_or_invalid_repeat_config_before_source_read(
    retrieval_config: object,
) -> None:
    source = _ReadOnlySource()
    with pytest.raises((TypeError, ValueError)):
        build_retrieval_plan(
            _cohort(),
            source=source,
            request_factory=build_person_research_request,
            request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
            retrieval_config=retrieval_config,
        )
    assert source.authority_checks == source.reads == 0


def test_plan_uses_one_private_config_snapshot_if_caller_mutates_after_python_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(2)
    expected_checksum = retrieval_plan.retrieval_config_checksum(config)
    original_dump = RetrievalConfig.model_dump

    def dump_then_mutate(self: RetrievalConfig, **kwargs: object) -> dict[str, object]:
        payload = original_dump(self, **kwargs)  # type: ignore[arg-type]
        if self is config:
            self.limits = RetrievalLimits(repeats=5, call_ceiling=5)
        return payload

    monkeypatch.setattr(RetrievalConfig, "model_dump", dump_then_mutate)
    plan = build_retrieval_plan(
        _cohort(),
        source=_ReadOnlySource(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )

    assert config.limits.repeats == 5
    assert plan.repeat_count == 2
    assert plan.retrieval_config_checksum == expected_checksum
    assert tuple(row.repeat_ordinal for row in plan.requests[:2]) == (1, 2)


def test_two_run_plan_hands_exact_operation_identity_to_d2_and_r2() -> None:
    plan = _plan()
    rows = tuple(row for row in plan.requests if row.profile_id == PROFILE_A)
    intents = tuple(
        RetrievalCallIntent(
            call_id=f"call-{row.repeat_ordinal}",
            batch_id="batch-two-run",
            subject_ref=str(row.profile_id),
            repeat_ordinal=row.repeat_ordinal,
            provider_name="fake-provider",
            mode=row.request.mode,
            tier=row.request.tier,
            request_checksum=row.request_checksum,
            idempotency_key=row.request.idempotency_key,
            created_at=datetime(2026, 9, 3, tzinfo=UTC),
        )
        for row in rows
    )
    for intent, row in zip(intents, rows, strict=True):
        PostgresRetrievalStore._validate_intent_request(intent, row.request)
        assert intent.idempotency_key == row.request.idempotency_key
    assert {(intent.subject_ref, intent.repeat_ordinal) for intent in intents} == {
        (str(PROFILE_A), 1),
        (str(PROFILE_A), 2),
    }
    assert len({intent.idempotency_key for intent in intents}) == 2

    confirmed = AdmittedRetrievalResult(
        structured_output={
            "identity_status": "CONFIRMED",
            "identity_anchors_used": ["name+employer", "name+municipality"],
            "resolved_anchors": [],
            "claims": [],
            "unknowns": [],
            "contradictions": [],
            "sources_checked_but_empty": [],
            "narrative": "",
        }
    )
    ambiguous = AdmittedRetrievalResult(
        structured_output={
            "identity_status": "AMBIGUOUS",
            "identity_anchors_used": ["name"],
            "resolved_anchors": [],
            "claims": [],
            "unknowns": [],
            "contradictions": [],
            "sources_checked_but_empty": [],
            "narrative": "",
        }
    )
    interpretations = tuple(
        interpret_person_research_run(row.request, result)
        for row, result in zip(rows, (confirmed, ambiguous), strict=True)
    )
    union = union_person_research_runs(interpretations)
    assert union.is_confirmed
    assert union.confirmations == (interpretations[0],)
    assert tuple(run.request for run in union.runs) == tuple(row.request for row in rows)
    assert union.individual_results == (confirmed, ambiguous)


def test_cohort_refuses_nondeterministic_order_duplicates_and_extra_fields() -> None:
    with pytest.raises(ValidationError, match="deterministic order"):
        RetrievalPlanCohort(cohort_id="x", cohort_version="1", profile_ids=(PROFILE_B, PROFILE_A))
    with pytest.raises(ValidationError, match="duplicate"):
        RetrievalPlanCohort(cohort_id="x", cohort_version="1", profile_ids=(PROFILE_A, PROFILE_A))
    with pytest.raises(ValidationError, match="Extra inputs"):
        RetrievalPlanCohort.model_validate(
            {
                "cohort_id": "x",
                "cohort_version": "1",
                "profile_ids": [PROFILE_A],
                "notes": "a free-text bag has no route",
            }
        )


def test_source_is_authorized_before_one_narrow_read() -> None:
    source = _ReadOnlySource()
    _plan(source)
    assert source.authority_checks == 1
    assert source.reads == 1

    class _WrongSource(_ReadOnlySource):
        def read_research_seeds(self, profile_ids: tuple[ProfileId, ...]) -> dict:  # type: ignore[type-arg]
            self.reads += 1
            return {PROFILE_A: object(), PROFILE_B: object()}

    with pytest.raises(TypeError, match="narrow profiles to ResearchSeed"):
        _plan(_WrongSource())


def test_config_and_each_seed_field_change_the_sealed_plan() -> None:
    baseline = _plan()
    changed_config = build_retrieval_plan(
        _cohort(),
        source=_ReadOnlySource(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=RetrievalConfig(enabled=False),
    )
    assert changed_config.retrieval_config_checksum != baseline.retrieval_config_checksum
    assert changed_config.manifest_checksum != baseline.manifest_checksum

    seed = _seed("Ada North")
    variants = (
        replace(seed, name="Ada South"),
        replace(seed, spouse_name="River North"),
        replace(seed, municipality="Brackett, NY"),
        replace(seed, age_band="50s"),
        replace(seed, occupation_hint="Northstar chair"),
        replace(seed, disambiguators=(Disambiguator.alma_mater_hint,)),
    )
    assert (
        len(
            {
                build_person_research_request(item, repeat_ordinal=1).idempotency_key
                for item in (seed, *variants)
            }
        )
        == 7
    )


def test_cli_encrypts_atomically_and_never_loads_provider_or_result_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    monkeypatch.setenv("MIP_VAULT_KEY", key.decode())
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "retrieval:\n  enabled: true\n  limits:\n    repeats: 5\n    call_ceiling: 5\n",
        encoding="utf-8",
    )
    cohort_path = tmp_path / "cohort.json"
    cohort_path.write_text(_cohort().model_dump_json(indent=2), encoding="utf-8")
    vault_root = tmp_path / "plan-vault"
    source = _ReadOnlySource()
    loaded: list[str] = []
    actual_loader = retrieval_cli.load_entrypoint

    def guarded_loader(reference: str) -> object:
        loaded.append(reference)
        prohibited = ("provider", "service:ConfiguredRetrievalService", "retrieval_postgres")
        assert not any(term in reference for term in prohibited)
        if reference == retrieval_cli.PROFILE_SOURCE_ENTRYPOINT:
            return lambda: source
        return actual_loader(reference)

    monkeypatch.setattr(retrieval_cli, "load_entrypoint", guarded_loader)
    output = io.StringIO()
    code = main(
        [
            "--config",
            str(config_path),
            "retrieval",
            "plan",
            "--cohort",
            str(cohort_path),
            "--output",
            str(vault_root),
        ],
        out=output,
    )

    assert code == 0
    report = json.loads(output.getvalue())
    artifact = Path(report["output"])
    assert artifact.read_bytes().startswith(b"gAAAA")
    assert stat.S_IMODE(artifact.stat().st_mode) == 0o600
    assert stat.S_IMODE(vault_root.stat().st_mode) == 0o700
    manifest = load_retrieval_plan(Vault(vault_root, key=key).read(artifact))
    assert report["manifest_checksum"] == manifest.manifest_checksum
    assert report["profiles"] == 2
    assert report["requests"] == 10
    assert manifest.repeat_count == 5
    assert source.authority_checks == source.reads == source.closes == 1
    assert set(loaded) == {
        retrieval_cli.RETRIEVAL_CONFIG_ENTRYPOINT,
        retrieval_cli.REQUEST_FACTORY_ENTRYPOINT,
        retrieval_cli.TIERED_REQUEST_FACTORY_ENTRYPOINT,
        retrieval_cli.REQUEST_FACTORY_VERSION_ENTRYPOINT,
        retrieval_cli.PROFILE_SOURCE_ENTRYPOINT,
        retrieval_cli.MANIFEST_VAULT_ENTRYPOINT,
    }
    assert not any(path.name.startswith(".mip-vault-tmp-") for path in vault_root.rglob("*"))

    # A deterministic replay reuses the same content-addressed encrypted artifact.
    second = io.StringIO()
    assert (
        main(
            [
                "--config",
                str(config_path),
                "retrieval",
                "plan",
                "--cohort",
                str(cohort_path),
                "--output",
                str(vault_root),
            ],
            out=second,
        )
        == 0
    )
    assert json.loads(second.getvalue())["output"] == report["output"]
    assert len(list(vault_root.rglob("*.enc"))) == 1


def test_missing_key_is_redacted_closes_source_and_writes_no_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MIP_VAULT_KEY", raising=False)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("retrieval: {}\n", encoding="utf-8")
    cohort_path = tmp_path / "cohort.json"
    cohort_path.write_text(_cohort().model_dump_json(), encoding="utf-8")
    source = _ReadOnlySource()
    actual_loader = retrieval_cli.load_entrypoint

    def loader(reference: str) -> object:
        if reference == retrieval_cli.PROFILE_SOURCE_ENTRYPOINT:
            return lambda: source
        return actual_loader(reference)

    monkeypatch.setattr(retrieval_cli, "load_entrypoint", loader)
    output = io.StringIO()
    code = main(
        [
            "--config",
            str(config_path),
            "retrieval",
            "plan",
            "--cohort",
            str(cohort_path),
            "--output",
            str(tmp_path / "vault"),
        ],
        out=output,
    )
    assert code == 1
    assert output.getvalue() == (
        "mip: ConfigError: retrieval plan manifest could not be encrypted and published\n"
    )
    assert source.closes == 1
    assert not list((tmp_path / "vault").rglob("*.enc"))


def _run_retrieval_plan_process(
    *,
    config_path: Path,
    cohort_path: Path,
    output_path: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    process_env = os.environ.copy()
    process_env.pop("MIP_PG_DSN", None)
    process_env.pop("MIP_PG_MIGRATE_DSN", None)
    process_env.pop("MIP_VAULT_KEY", None)
    if env:
        process_env.update(env)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "mip_orchestrator.cli",
            "--config",
            str(config_path),
            "retrieval",
            "plan",
            "--cohort",
            str(cohort_path),
            "--output",
            str(output_path),
        ],
        cwd=config_path.parent,
        env=process_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_redacted_process_failure(
    result: subprocess.CompletedProcess[str],
    *,
    expected: str,
    probes: tuple[str, ...],
) -> None:
    combined = result.stdout + result.stderr
    assert result.returncode == 1
    assert expected in result.stdout
    assert result.stderr == ""
    assert "Traceback" not in combined
    for probe in probes:
        assert probe not in combined


def test_subprocess_missing_config_is_concise_and_does_not_echo_path(
    tmp_path: Path,
) -> None:
    cohort_path = tmp_path / "cohort.json"
    cohort_path.write_text(_cohort().model_dump_json(), encoding="utf-8")
    probe = "probe-secret-missing-config"
    result = _run_retrieval_plan_process(
        config_path=tmp_path / f"{probe}.yaml",
        cohort_path=cohort_path,
        output_path=tmp_path / "vault",
    )
    _assert_redacted_process_failure(
        result,
        expected="retrieval planning configuration could not be loaded",
        probes=(probe, "FileNotFoundError"),
    )


def test_subprocess_malformed_yaml_does_not_echo_source_or_secret(tmp_path: Path) -> None:
    probe = "probe-secret-malformed-yaml"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f'retrieval:\n  api_key: "{probe}\n',
        encoding="utf-8",
    )
    cohort_path = tmp_path / "cohort.json"
    cohort_path.write_text(_cohort().model_dump_json(), encoding="utf-8")
    result = _run_retrieval_plan_process(
        config_path=config_path,
        cohort_path=cohort_path,
        output_path=tmp_path / "vault",
    )
    _assert_redacted_process_failure(
        result,
        expected="retrieval planning configuration could not be loaded",
        probes=(probe, "api_key", "ScannerError"),
    )


def test_subprocess_invalid_dsn_does_not_echo_credentials_or_psycopg_error(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("retrieval: {}\n", encoding="utf-8")
    cohort_path = tmp_path / "cohort.json"
    cohort_path.write_text(_cohort().model_dump_json(), encoding="utf-8")
    user = "probe-secret-dsn-user"
    password = "probe-secret-dsn-password"
    dsn = f"postgresql://{user}:{password}@127.0.0.1:1/probe?connect_timeout=1"
    result = _run_retrieval_plan_process(
        config_path=config_path,
        cohort_path=cohort_path,
        output_path=tmp_path / "vault",
        env={"MIP_PG_DSN": dsn},
    )
    _assert_redacted_process_failure(
        result,
        expected="retrieval planning read-only profile source is unavailable",
        probes=(user, password, dsn, "OperationalError", "psycopg"),
    )


def test_only_plan_is_registered_for_the_retrieval_command_family() -> None:
    parser = retrieval_cli.argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="command", required=True)
    retrieval_cli.add_retrieval_parser(actions)
    parsed = parser.parse_args(
        [
            "retrieval",
            "plan",
            "--cohort",
            "cohort.json",
            "--output",
            "vault",
            "--config",
            "config.yaml",
        ]
    )
    assert parsed.retrieval_action == "plan"
    assert parsed.config == "config.yaml"
    for unowned in ("run", "status", "reconcile"):
        with pytest.raises(SystemExit):
            parser.parse_args(["retrieval", unowned])


def test_manifest_has_no_prohibited_source_policy_or_upstream_profile_fields() -> None:
    payload = _plan().canonical_bytes().decode()
    for prohibited in (
        "behavior",
        "giving_history",
        "internal_score",
        "free_text",
        "blocked_domains",
        "include_domains",
        "exclude_domains",
    ):
        assert prohibited not in payload
    assert RETRIEVAL_COHORT_FORMAT_VERSION == "mip-retrieval-cohort-v1"


def test_bad_cohort_fails_before_source_or_vault_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("retrieval: {}\n", encoding="utf-8")
    cohort_path = tmp_path / "cohort.json"
    cohort_path.write_text('{"profile_ids": ["profile-secret"], "notes": "secret"}')

    def forbidden_loader(reference: str) -> object:
        raise AssertionError(f"entry point loaded after malformed cohort: {reference}")

    monkeypatch.setattr(retrieval_cli, "load_entrypoint", forbidden_loader)
    output = io.StringIO()
    assert (
        main(
            [
                "--config",
                str(config_path),
                "retrieval",
                "plan",
                "--cohort",
                str(cohort_path),
                "--output",
                str(tmp_path / "vault"),
            ],
            out=output,
        )
        == 1
    )
    assert output.getvalue() == "mip: ValueError: invalid retrieval planning cohort\n"


def test_orchestrator_planner_has_no_provider_or_store_result_imports() -> None:
    source = Path(retrieval_plan.__file__).read_text(encoding="utf-8")
    assert "mip_retrieval" not in source
    assert "mip_store" not in source
    assert "RetrievalProvider" not in source
    assert "RetrievalStore" not in source
    assert "AdmittedRetrievalResult" not in source
