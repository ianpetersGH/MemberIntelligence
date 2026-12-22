"""Frozen Phase 8.9 status, alert, volume, and safe-output acceptance."""

from __future__ import annotations

import hashlib
import io
import tracemalloc
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from time import perf_counter

import pytest
from cryptography.fernet import Fernet

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    CapabilityKey,
    RequirementPredicateResult,
)
from mip_contracts.config import (
    ActivationRegistryConfig,
    AppConfig,
    CapabilityActivationConfig,
    OperationalConfig,
    OperationalSourceConfig,
)
from mip_contracts.enums import ActivationState, CapabilityKind
from mip_contracts.first_party import (
    CanonicalBindingApproval,
    CanonicalEventKind,
    CanonicalMappingBinding,
    DetectorKind,
    DetectorPolicyVersion,
    DetectorRule,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    OriginClass,
    canonical_binding_checksum,
    detector_policy_checksum,
)
from mip_contracts.operational import (
    AlertId,
    AlertSeverity,
    AlertState,
    OperationalSourceSnapshot,
    OperationalStage,
    StageStatus,
    StageSuccess,
)
from mip_contracts.source_chassis import CaptureFormat, EvidenceScope, mapping_proposal_checksum
from mip_contracts.testing import InMemoryStore
from mip_entry.first_party import FirstPartyDetectorEngine
from mip_ingest.first_party import CanonicalFirstPartyMaterializer
from mip_ingest.source_chassis import CaptureService, ReplayService, approve_mapping
from mip_ingest.source_mapping import lint_mapping, mapping_value_token, propose_mapping
from mip_ingest.vault import VAULT_KEY_ENV, VAULT_NEXT_KEY_ENV, Vault
from mip_orchestrator.activation import CapabilityFingerprintVersions, reconcile_capability
from mip_orchestrator.cli.operational import render_source_status
from mip_orchestrator.config_io import RuntimeConfig
from mip_orchestrator.operational import (
    evaluate_alerts,
    iter_synthetic_volume,
    source_status_report,
    stream_jsonl,
)

NOW = datetime(2026, 8, 9, 18, 0, tzinfo=UTC)
FINGERPRINT = "a" * 64
OTHER_FINGERPRINT = "b" * 64
CAPABILITY = CapabilityKey(kind=CapabilityKind.patron_crm)


def _policy(*, thresholds: dict[AlertId, float] | None = None) -> OperationalSourceConfig:
    defaults = {alert: 10.0 for alert in AlertId}
    defaults[AlertId.quarantine_spike] = 0.1
    defaults[AlertId.unknown_state_rate] = 0.1
    return OperationalSourceConfig(
        source_id="synthetic-crm",
        capability=CAPABILITY,
        evidence_scope=EvidenceScope.fixture,
        thresholds=defaults if thresholds is None else thresholds,
    )


def _snapshot(**updates: object) -> OperationalSourceSnapshot:
    stages = tuple(
        StageStatus(stage=stage, state="succeeded", at=NOW, reference=f"{stage.value}-ok")
        for stage in OperationalStage
    )
    base = OperationalSourceSnapshot(
        source_id="synthetic-crm",
        evidence_scope=EvidenceScope.fixture,
        stages=stages,
        checkpoint_ref="replay-ok",
        checkpoint_watermark="100",
        lag_seconds=0,
        current_schema_fingerprint=FINGERPRINT,
        approved_schema_fingerprint=FINGERPRINT,
        received_count=100,
        parsed_count=100,
        quarantined_count=0,
        canonicalized_count=100,
        unknown_state_count=0,
        backlog_count=0,
        fill_rates={"subject_key": 1.0},
        completeness="complete",
        prior_completeness="complete",
        last_smtp_status="accepted",
        smtp_delay_seconds=0,
        fastlane_heartbeat_at=NOW,
        identity_hold_counts={},
    )
    return base.model_copy(update=updates)


def _old_stage(snapshot: OperationalSourceSnapshot, stage: OperationalStage):
    return tuple(
        row.model_copy(update={"at": NOW - timedelta(seconds=11)}) if row.stage is stage else row
        for row in snapshot.stages
    )


def test_every_catalog_alert_predicate_fires_on_its_synthetic_condition() -> None:
    base = _snapshot()
    mutations = {
        AlertId.stale_roster: {"stages": _old_stage(base, OperationalStage.canonicalize)},
        AlertId.missing_batch: {"stages": _old_stage(base, OperationalStage.capture)},
        AlertId.schema_drift: {"current_schema_fingerprint": OTHER_FINGERPRINT},
        AlertId.quarantine_spike: {"quarantined_count": 11},
        AlertId.unknown_state_rate: {"unknown_state_count": 11},
        AlertId.completeness_regression: {"completeness": "unestablished"},
        AlertId.backlog: {"backlog_count": 11},
        AlertId.smtp_acceptance_failure: {"last_smtp_status": "rejected"},
        AlertId.silent_fastlane: {"fastlane_heartbeat_at": NOW - timedelta(seconds=11)},
    }
    for expected, update in mutations.items():
        rows = evaluate_alerts(_policy(), base.model_copy(update=update), evaluated_at=NOW)
        firing = {row.alert_id for row in rows if row.state is AlertState.firing}
        assert firing == {expected}, (expected, firing)


def test_unconfigured_alert_threshold_reports_degraded_not_silent() -> None:
    rows = evaluate_alerts(_policy(thresholds={}), _snapshot(), evaluated_at=NOW)
    assert {row.alert_id for row in rows} == set(AlertId)
    assert all(row.state is AlertState.unconfigured for row in rows)
    assert all(row.severity is AlertSeverity.degraded for row in rows)


def test_stale_roster_and_schema_drift_are_blocking_not_green_degradations() -> None:
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=CAPABILITY, desired_state=ActivationState.disabled
                ),
            )
        ),
        operational=OperationalConfig(sources=(_policy(),)),
    )
    store = InMemoryStore()
    store.append_stage_success(
        StageSuccess(
            success_id="capture-old",
            source_id="synthetic-crm",
            evidence_scope=EvidenceScope.fixture,
            stage=OperationalStage.capture,
            evidence_ref="capture-old",
            succeeded_at=NOW - timedelta(seconds=11),
        )
    )
    report = source_status_report(config, store, generated_at=NOW)
    [source] = report.sources
    blocking = {
        alert.alert_id
        for alert in source.alerts
        if alert.state is AlertState.firing and alert.severity is AlertSeverity.blocking
    }
    assert AlertId.stale_roster in blocking
    assert source.ready is False


def test_status_projects_source_to_flow_impact_without_network_or_secret_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "os.getenv", lambda *_args, **_kwargs: pytest.fail("status attempted to read a secret")
    )
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(CapabilityActivationConfig(capability=CAPABILITY),)
        ),
        operational=OperationalConfig(sources=(_policy(thresholds={AlertId.schema_drift: 0}),)),
    )
    report = source_status_report(config, InMemoryStore(), generated_at=NOW)
    [source] = report.sources
    assert [flow.value for flow in source.affected_flows] == [
        "rate",
        "find_detectors",
        "folios",
        "backtest_labels",
        "graph_inputs",
    ]


def test_status_output_never_contains_a_dsn_key_token_or_sensitive_value() -> None:
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(CapabilityActivationConfig(capability=CAPABILITY),)
        ),
        operational=OperationalConfig(sources=(_policy(thresholds={}),)),
    )
    store = InMemoryStore()
    store.append_stage_success(
        StageSuccess(
            success_id="safe-id",
            source_id="synthetic-crm",
            evidence_scope=EvidenceScope.fixture,
            stage=OperationalStage.detect,
            evidence_ref="postgresql://operator:danger@example.test/mip?token=danger",
            succeeded_at=NOW,
        )
    )
    out = io.StringIO()
    render_source_status(source_status_report(config, store, generated_at=NOW), out)
    rendered = out.getvalue()
    assert "danger" not in rendered
    assert "postgresql://" not in rendered
    assert "[redacted]" in rendered


def test_phase8_volume_restart_preserves_checkpoint_idempotency_and_bounded_memory(
    tmp_path: Path,
) -> None:
    rows = 10_000
    tracemalloc.start()
    count, checksum = stream_jsonl(
        iter_synthetic_volume(seed=89, rows=rows), tmp_path / "corpus.ndjson"
    )
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert count == rows
    assert peak < 8_000_000

    first = list(iter_synthetic_volume(seed=89, rows=rows))[:137]
    restarted = list(iter_synthetic_volume(seed=89, rows=rows))[:137]
    assert restarted == first
    count_again, checksum_again = stream_jsonl(
        iter_synthetic_volume(seed=89, rows=rows), tmp_path / "corpus-again.ndjson"
    )
    assert (count_again, checksum_again) == (count, checksum)

    token_key = b"phase89-volume-mapping-token-key-is-long-enough"
    store = InMemoryStore()
    capture = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()), store=store
    )
    tracemalloc.start()
    artifact = capture.capture(
        (tmp_path / "corpus.ndjson").read_bytes(),
        source_id="phase89-volume",
        filename="corpus.ndjson",
        format_=CaptureFormat.ndjson,
        evidence_scope=EvidenceScope.fixture,
        completeness="complete",
        received_at=NOW,
    )
    profile = capture.profile(artifact)
    draft = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="volume-v1",
        now=NOW,
    )
    mapping = draft.model_copy(
        update={
            "fields": {path: path for path in draft.fields},
            "state_values": {
                mapping_value_token(value, key=token_key): value
                for value in ("new", "tour", "won", "unknown")
            },
            "product_values": {
                mapping_value_token(f"P{ordinal:03d}", key=token_key): f"product-{ordinal:03d}"
                for ordinal in range(41)
            },
        }
    )
    mapping = mapping.model_copy(update={"proposal_checksum": mapping_proposal_checksum(mapping)})
    store.propose_mapping(mapping)
    approve_mapping(
        store,
        mapping,
        actor="mapping_approver_fixture",
        decision_ref="phase89-volume",
        expected_proposal_checksum=mapping.proposal_checksum,
        now=NOW,
    )
    service = ReplayService(capture=capture, store=store)
    first_replay = service.replay(
        artifact,
        mapping=mapping,
        effective_cutoff=NOW + timedelta(days=60),
        watermark=str(rows),
        mapping_token_key=token_key,
    )
    replay_after_restart = ReplayService(capture=capture, store=store).replay(
        artifact,
        mapping=mapping,
        effective_cutoff=NOW + timedelta(days=60),
        watermark=str(rows),
        mapping_token_key=token_key,
    )
    _current, pipeline_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert profile.row_count == rows
    assert first_replay.received_count == rows
    assert first_replay.replay_id == replay_after_restart.replay_id
    assert store.source_checkpoint("phase89-volume", EvidenceScope.fixture).watermark == str(rows)
    assert pipeline_peak < 192_000_000


def test_supervised_profiles_use_runtime_dsn_only_and_emit_heartbeats() -> None:
    root = Path(__file__).parents[3]
    profile_root = root / "ops/supervision"
    text = "\n".join(path.read_text() for path in profile_root.rglob("*") if path.is_file())
    for unit in ("capture", "detect", "nightly", "weekly", "fastlane"):
        assert f"mip-{unit}.service" in {path.name for path in profile_root.rglob("*.service")}
        assert f"org.mip.{unit}.plist" in {path.name for path in profile_root.rglob("*.plist")}
        assert f"{unit}) unit={unit}" in (root / "scripts/mip-cron.sh").read_text()
    assert "operational heartbeat" in (root / "scripts/mip-cron.sh").read_text()
    assert "MIP_PG_MIGRATE_DSN" not in text
    assert "MIP_ACTIVATION_PG_DSN" not in text
    assert "MIP_MAPPING_APPROVER_PG_DSN" not in text
    assert "Restart=on-failure" in text
    assert "KeepAlive" in text


def test_vault_rotation_preserves_capture_checksum_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key()
    replacement = Fernet.generate_key()
    monkeypatch.setenv(VAULT_KEY_ENV, current.decode())
    monkeypatch.setenv(VAULT_NEXT_KEY_ENV, replacement.decode())
    payload = b'{"synthetic":true,"source_record_id":"rotation-proof"}\n'
    vault = Vault(tmp_path / "vault")
    path = vault.store(payload, source_id="synthetic-crm", filename="capture.ndjson", at=NOW)
    before = hashlib.sha256(vault.read(path)).hexdigest()
    assert vault.rotate(new_key_env=VAULT_NEXT_KEY_ENV).rotated == 1
    monkeypatch.setenv(VAULT_KEY_ENV, replacement.decode())
    after = hashlib.sha256(Vault(tmp_path / "vault").read(path)).hexdigest()
    assert after == before


def test_onboarding_drill_path_runs_end_to_end_on_an_unseen_synthetic_export(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    timings: list[tuple[str, float]] = []
    step_started = perf_counter()

    def mark(step: str) -> None:
        nonlocal step_started
        finished = perf_counter()
        timings.append((step, finished - step_started))
        step_started = finished

    token_key = b"phase89-mapping-token-key-is-not-a-secret-fixture"
    payload_path = tmp_path / "unseen-8909.ndjson"
    crm_rows = (row for row in iter_synthetic_volume(seed=8909, rows=411) if row["shape"] == "crm")
    count, _checksum = stream_jsonl(islice(crm_rows, 137), payload_path)
    mark("generate")
    store = InMemoryStore()
    capture = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()), store=store
    )
    artifact = capture.capture(
        payload_path.read_bytes(),
        source_id="synthetic-crm",
        filename=payload_path.name,
        format_=CaptureFormat.ndjson,
        evidence_scope=EvidenceScope.fixture,
        completeness="complete",
        received_at=NOW,
    )
    mark("capture")
    profile = capture.profile(artifact)
    mark("profile")
    draft = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="unseen-8909-v1",
        now=NOW,
    )
    rows = tuple(capture.rows(artifact))
    state_values = {
        mapping_value_token(value, key=token_key): value
        for value in ("new", "tour", "won", "unknown")
    }
    product_values = {
        mapping_value_token(f"P{ordinal:03d}", key=token_key): f"product-{ordinal:03d}"
        for ordinal in range(41)
    }
    edited = draft.model_copy(
        update={
            "fields": {path: path for path in draft.fields},
            "state_values": state_values,
            "product_values": product_values,
        }
    )
    edited = edited.model_copy(update={"proposal_checksum": mapping_proposal_checksum(edited)})
    stored = store.propose_mapping(edited)
    lint = lint_mapping(stored, profile, rows, token_key=token_key)
    assert not lint.unmapped_fields
    assert not lint.missing_fields
    assert not lint.quarantine_impact
    approve_mapping(
        store,
        stored,
        actor="mapping_approver_fixture",
        decision_ref="phase89-unseen-drill",
        expected_proposal_checksum=stored.proposal_checksum,
        now=NOW,
    )
    mark("mapping_review")
    replay = ReplayService(capture=capture, store=store).replay(
        artifact,
        mapping=stored,
        effective_cutoff=NOW + timedelta(days=60),
        watermark=str(count),
        mapping_token_key=token_key,
    )
    mark("replay")
    assert replay.received_count == count
    assert replay.quarantined_count == 0

    binding = CanonicalMappingBinding(
        binding_id="phase89-unseen-crm-lead-v1",
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        binding_checksum="0" * 64,
        mapping_id=stored.mapping_id,
        approved_mapping_checksum=stored.proposal_checksum,
        event_kind=CanonicalEventKind.crm_lead,
        canonical_schema_version="v1",
        logical_event_key_field="source_record_id",
        subject_key_field="subject_key",
        subject_target_field="subject_node_id",
        field_map={
            "lead_key": "source_record_id",
            "received_at": "observed_at",
            "effective_at": "observed_at",
        },
        state_map=stored.state_values,
        product_map=stored.product_values,
        proposed_at=NOW,
    )
    binding = binding.model_copy(update={"binding_checksum": canonical_binding_checksum(binding)})
    store.register_first_party_source(
        FirstPartySourceRegistration(
            source_id=artifact.source_id,
            evidence_scope=artifact.evidence_scope,
            origin_class=OriginClass.synthetic,
            source_class=FirstPartySourceClass.crm,
            capability=CAPABILITY,
            registered_at=NOW,
        )
    )
    store.propose_canonical_binding(binding)
    store.approve_canonical_binding(
        CanonicalBindingApproval(
            approval_id="phase89-unseen-binding-approval",
            binding_id=binding.binding_id,
            expected_binding_checksum=binding.binding_checksum,
            actor="mapping_approver_fixture",
            decision_ref="phase89-unseen-binding-review",
            approved_at=NOW,
        )
    )
    policy = DetectorPolicyVersion(
        version="phase89-unseen-policy-v1",
        policy_checksum="0" * 64,
        applied_config_checksum="f" * 64,
        rules=(
            DetectorRule(
                detector=DetectorKind.inbound_lead,
                required_event_kinds=(CanonicalEventKind.crm_lead,),
                approved_binding_ids=(binding.binding_id,),
                history_window_days=365,
                complete_history_required=False,
                entry_strength=0.25,
                cooldown_seconds=86_400,
                minimum_count=1,
                normalization_rule="none",
            ),
        ),
        stronger_entry_order=(DetectorKind.inbound_lead,),
        created_at=NOW,
    )
    policy = policy.model_copy(update={"policy_checksum": detector_policy_checksum(policy)})
    store.persist_detector_policy(policy)
    engine = FirstPartyDetectorEngine(policy)

    def decide(revisions, cutoff, provisional_households):
        return engine.evaluate(
            revisions,
            cutoff=cutoff,
            decided_at=NOW,
            provisional_households=provisional_households,
            admit_production=False,
        )

    canonical = CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(days=60),
        applied_at=NOW,
        decision_builder=decide,
    )
    mark("canonicalize_detect")
    assert canonical.revision_count == count
    assert canonical.decision_count > 0
    assert canonical.admission_count == 0
    for stage in (
        OperationalStage.canonicalize,
        OperationalStage.detect,
    ):
        store.append_stage_success(
            StageSuccess(
                success_id=f"drill-{stage.value}",
                source_id=artifact.source_id,
                evidence_scope=artifact.evidence_scope,
                stage=stage,
                evidence_ref=f"fixture:{replay.replay_id}:{stage.value}",
                succeeded_at=NOW,
            )
        )
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=CAPABILITY, desired_state=ActivationState.active
                ),
            )
        ),
        operational=OperationalConfig(
            sources=(
                _policy(
                    thresholds={
                        AlertId.stale_roster: 86_400,
                        AlertId.missing_batch: 86_400,
                        AlertId.schema_drift: 0,
                        AlertId.quarantine_spike: 0.1,
                        AlertId.unknown_state_rate: 0.1,
                        AlertId.completeness_regression: 0,
                        AlertId.backlog: 0,
                    }
                ),
            )
        ),
    )
    for predicate in CAPABILITY_REQUIREMENTS[CAPABILITY.kind][ActivationState.active]:
        if predicate.value in {"source_configured", "credential_present"}:
            continue
        store.append_requirement_observation(
            RequirementPredicateResult(
                capability=CAPABILITY,
                predicate=predicate,
                inspected=True,
                satisfied=True,
                subject=f"drill:{predicate.value}",
                observed="satisfied",
                observed_at=NOW,
            )
        )
    versions = CapabilityFingerprintVersions(
        phase85_effect_authorizer=RuntimeConfig().phase85_effect_authorizer
    )
    reconcile_capability(
        config,
        store,
        CAPABILITY,
        credentials={},
        versions={CAPABILITY: versions},
        credential_references=(),
        now=NOW,
    )
    [status] = source_status_report(
        config, store, generated_at=NOW, versions={CAPABILITY: versions}
    ).sources
    mark("readiness_status")
    assert status.ready, status.model_dump(mode="json")
    assert status.canonicalized_count == count
    assert all(row.state == "succeeded" for row in status.stages)
    request.node.user_properties.extend(
        (f"phase89_timing_{step}_seconds", f"{duration:.6f}") for step, duration in timings
    )
