from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet

from mip_contracts.source_chassis import (
    CaptureFormat,
    EvidenceScope,
    MappingProposal,
    QuarantineReason,
    mapping_proposal_checksum,
)
from mip_contracts.testing import InMemoryStore
from mip_ingest.source_chassis import CaptureService, ReplayService, approve_mapping
from mip_ingest.source_mapping import (
    diff_mappings,
    lint_mapping,
    mapping_value_token,
    propose_mapping,
)
from mip_ingest.source_profile import PARSER_VERSION
from mip_ingest.source_raw import iter_rows
from mip_ingest.source_redaction import redact_rows
from mip_ingest.vault import Vault

NOW = datetime(2026, 8, 8, 12, tzinfo=UTC)


def _capture(tmp_path, payload: bytes, *, source: str = "synthetic-crm"):
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    service = CaptureService(vault=vault, store=store)
    artifact = service.capture(
        payload,
        source_id=source,
        filename="rows.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        completeness="complete",
        received_at=NOW,
    )
    return store, vault, service, artifact


def _mapped(proposal: MappingProposal, fields: dict[str, str | None]) -> MappingProposal:
    changed = proposal.model_copy(update={"fields": fields})
    return changed.model_copy(update={"proposal_checksum": mapping_proposal_checksum(changed)})


def test_capture_vaults_exact_encrypted_bytes_before_any_parser_runs(tmp_path, monkeypatch) -> None:
    delivered = b"id,email\n1,person@example.test\n"
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    service = CaptureService(vault=vault, store=store)
    calls: list[str] = []
    original = store.record_captured_artifact

    def record(artifact):
        calls.append("receipt")
        assert vault.read(artifact.vault_path) == delivered
        assert (tmp_path / "vault").resolve() in type((tmp_path / "vault").resolve()).mro()[0](
            artifact.vault_path
        ).resolve().parents
        return original(artifact)

    monkeypatch.setattr(store, "record_captured_artifact", record)
    artifact = service.capture(
        delivered,
        source_id="synthetic",
        filename="input.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW,
    )
    assert calls == ["receipt"]
    assert artifact.artifact_checksum == hashlib.sha256(delivered).hexdigest()
    assert service.plaintext(artifact) == delivered
    encrypted = type((tmp_path / "vault"))(artifact.vault_path).read_bytes()
    assert encrypted != delivered and encrypted.startswith(b"gAAAA")


def test_profile_reports_shape_and_quality_without_exposing_sensitive_values(tmp_path) -> None:
    secret_name, secret_email, secret_address = (
        "Canary Person",
        "canary@private.test",
        "9 Secret Rd",
    )
    payload = (
        "member_id,name,email,address,joined_at,status\n"
        f"1,{secret_name},{secret_email},{secret_address},2025-01-01T00:00:00Z,new\n"
        f"1,{secret_name},{secret_email},,2025-01-02T00:00:00Z,new\n"
    ).encode()
    store, _, service, artifact = _capture(tmp_path, payload)
    profile = service.profile(artifact)
    rendered = profile.model_dump_json()
    assert {field.path for field in profile.fields} == {
        "member_id",
        "name",
        "email",
        "address",
        "joined_at",
        "status",
    }
    assert profile.row_count == 2 and profile.duplicate_row_rate == 0
    assert (
        secret_name not in rendered
        and secret_email not in rendered
        and secret_address not in rendered
    )
    assert all(
        "redacted" in sample
        for field in profile.fields
        if field.path in {"name", "email", "address"}
        for sample in field.redacted_samples
    )
    assert store.source_profile(artifact.artifact_checksum, PARSER_VERSION) == profile


def test_mapping_lint_enumerates_unmapped_fields_states_and_quarantine_impact(tmp_path) -> None:
    payload = b"member_id,status,product,password,occurred_at\n1,new,day,secret,broken\n,old,pass,,2026-01-01T00:00:00Z\n"
    _, _, service, artifact = _capture(tmp_path, payload)
    profile = service.profile(artifact)
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    lint = lint_mapping(proposal, profile, service.rows(artifact), token_key=b"m" * 32)
    repeated = lint_mapping(proposal, profile, service.rows(artifact), token_key=b"m" * 32)
    assert lint.unmapped_states == repeated.unmapped_states
    assert lint.unmapped_products == repeated.unmapped_products
    assert lint.unmapped_fields == tuple(sorted(field.path for field in profile.fields))
    assert len(lint.unmapped_states) == 2 and len(lint.unmapped_products) == 2
    assert lint.quarantine_impact[QuarantineReason.prohibited_field] == (0,)
    assert lint.quarantine_impact[QuarantineReason.missing_identity_key] == (1,)
    assert lint.quarantine_impact[QuarantineReason.invalid_time] == (0,)
    rendered = lint.model_dump_json()
    assert "secret" not in rendered and "new" not in rendered and "day" not in rendered

    hidden_and_ambiguous = proposal.model_copy(
        update={
            "fields": {
                "member_id": "identity",
                "status": "classification",
                "product": "classification",
                "occurred_at": "observed_at",
                # password is deliberately omitted and must remain visible to lint.
            },
            "identity_paths": ("member_id", "missing_identity_path"),
        }
    )
    hidden_and_ambiguous = hidden_and_ambiguous.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(hidden_and_ambiguous)}
    )
    exhaustive = lint_mapping(
        hidden_and_ambiguous, profile, service.rows(artifact), token_key=b"m" * 32
    )
    assert exhaustive.unmapped_fields == ("password",)
    assert exhaustive.missing_fields == ("missing_identity_path",)
    assert exhaustive.duplicate_targets == {"classification": ("product", "status")}
    assert "classification" not in exhaustive.mapped_fill_rates


def test_mapping_value_maps_are_keyed_versioned_and_part_of_semantic_diff(tmp_path) -> None:
    _, _, service, artifact = _capture(
        tmp_path, b"member_id,status,product\n1,new,day\n2,old,pass\n"
    )
    profile = service.profile(artifact)
    key = b"m" * 32
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    mapped = proposal.model_copy(
        update={
            "state_values": {mapping_value_token("new", key=key): "active"},
            "product_values": {mapping_value_token("day", key=key): "day-pass"},
        }
    )
    mapped = mapped.model_copy(update={"proposal_checksum": mapping_proposal_checksum(mapped)})
    lint = lint_mapping(mapped, profile, service.rows(artifact), token_key=key)
    assert lint.unmapped_states == (mapping_value_token("old", key=key),)
    assert lint.unmapped_products == (mapping_value_token("pass", key=key),)
    assert mapping_value_token("new", key=key) != mapping_value_token("new", key=b"n" * 32)

    changed = mapped.model_copy(
        update={"profile_checksum": "f" * 64, "state_values": {}, "product_values": {}}
    )
    changed = changed.model_copy(update={"proposal_checksum": mapping_proposal_checksum(changed)})
    diff = diff_mappings(mapped, changed)
    assert set(diff.semantic_changes) == {
        "profile_checksum",
        "state_values",
        "product_values",
    }


def test_replay_applies_approved_value_maps_and_quarantines_unknown_tokens(tmp_path) -> None:
    store, _, service, artifact = _capture(
        tmp_path, b"member_id,status,product\n1,new,day\n2,unknown,pass\n"
    )
    profile = service.profile(artifact)
    key = b"m" * 32
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    proposal = proposal.model_copy(
        update={
            "fields": {
                "member_id": "source_record_id",
                "status": "membership_state",
                "product": "membership_product",
            },
            "state_values": {mapping_value_token("new", key=key): "active"},
            "product_values": {mapping_value_token("day", key=key): "day-pass"},
        }
    )
    proposal = proposal.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(proposal)}
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:value-maps",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    receipt = ReplayService(capture=service, store=store).replay(
        artifact,
        mapping=proposal,
        effective_cutoff=NOW,
        watermark="file:1",
        mapping_token_key=key,
    )
    assert receipt.canonicalized_count == 1 and receipt.quarantined_count == 1
    observation = store.observations_for_source(artifact.source_id, artifact.evidence_scope)[0]
    assert observation.canonical_fields["membership_state"] == "active"
    assert observation.canonical_fields["membership_product"] == "day-pass"


def test_mapping_propose_output_is_inert_until_explicitly_approved_and_versioned(tmp_path) -> None:
    store, _, service, artifact = _capture(tmp_path, b"member_id,name\n1,Ada\n")
    profile = service.profile(artifact)
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    proposal = _mapped(proposal, {"member_id": "source_record_id", "name": "display_name"})
    store.propose_mapping(proposal)
    replay = ReplayService(capture=service, store=store).replay(
        artifact, mapping=proposal, effective_cutoff=NOW, watermark="file:1"
    )
    assert replay.canonicalized_count == 0 and replay.quarantined_count == 1
    assert store.source_checkpoint(artifact.source_id, artifact.evidence_scope) is None
    approval = approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:test",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    assert approval.mapping_id == proposal.mapping_id
    with pytest.raises(ValueError, match="checksum changed"):
        approve_mapping(
            store,
            proposal,
            actor="operator",
            decision_ref="decision:test",
            expected_proposal_checksum="f" * 64,
            now=NOW,
        )


def test_replay_by_artifact_mapping_and_cutoff_is_deterministic_and_idempotent(tmp_path) -> None:
    store, _, service, artifact = _capture(tmp_path, b"member_id,name\n1,Ada\n2,Grace\n")
    profile = service.profile(artifact)
    proposal = _mapped(
        propose_mapping(
            profile,
            source_id=artifact.source_id,
            evidence_scope=artifact.evidence_scope,
            version="v1",
            now=NOW,
        ),
        {"member_id": "source_record_id", "name": "display_name"},
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:test",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    service_replay = ReplayService(capture=service, store=store)
    first = service_replay.replay(
        artifact, mapping=proposal, effective_cutoff=NOW, watermark="file:1"
    )
    second = service_replay.replay(
        artifact, mapping=proposal, effective_cutoff=NOW, watermark="file:1"
    )
    assert first == second and first.canonicalized_count == 2
    assert len(store.observations_for_source(artifact.source_id, artifact.evidence_scope)) == 2


def test_observation_identity_distinguishes_equal_canonical_rows_at_different_times(
    tmp_path,
) -> None:
    store, _, service, artifact = _capture(
        tmp_path,
        b"member_id,occurred_at\n1,2026-08-01T00:00:00Z\n1,2026-08-02T00:00:00Z\n",
    )
    profile = service.profile(artifact)
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    proposal = proposal.model_copy(
        update={
            "fields": {"member_id": "source_record_id", "occurred_at": None},
            "identity_paths": ("member_id",),
            "time_paths": ("occurred_at",),
        }
    )
    proposal = proposal.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(proposal)}
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:observed-at-identity",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    receipt = ReplayService(capture=service, store=store).replay(
        artifact,
        mapping=proposal,
        effective_cutoff=NOW,
        watermark="file:observed-times",
    )
    observations = store.observations_for_source(artifact.source_id, artifact.evidence_scope)
    assert receipt.canonicalized_count == 2
    assert len(observations) == 2
    assert observations[0].canonical_fields == observations[1].canonical_fields
    assert observations[0].observed_at != observations[1].observed_at
    assert observations[0].observation_id != observations[1].observation_id


def test_schema_drift_quarantines_without_advancing_the_last_good_checkpoint(tmp_path) -> None:
    store, vault, service, artifact = _capture(tmp_path, b"member_id,name\n1,Ada\n")
    profile = service.profile(artifact)
    proposal = _mapped(
        propose_mapping(
            profile,
            source_id=artifact.source_id,
            evidence_scope=artifact.evidence_scope,
            version="v1",
            now=NOW,
        ),
        {"member_id": "source_record_id", "name": "display_name"},
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:test",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    first = ReplayService(capture=service, store=store).replay(
        artifact, mapping=proposal, effective_cutoff=NOW, watermark="file:1"
    )
    assert first.canonicalized_count == 1
    changed = CaptureService(vault=vault, store=store).capture(
        b"member_id,name,new_field\n2,Grace,x\n",
        source_id=artifact.source_id,
        filename="changed.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW + timedelta(hours=1),
    )
    service.profile(changed)
    drift = ReplayService(capture=service, store=store).replay(
        changed,
        mapping=proposal,
        effective_cutoff=NOW + timedelta(hours=1),
        watermark="file:2",
        expected_checkpoint_generation=1,
    )
    assert drift.quarantined_count == 1 and drift.canonicalized_count == 0
    assert (
        store.source_checkpoint(artifact.source_id, artifact.evidence_scope).watermark == "file:1"
    )
    health = store.source_health(artifact.source_id, artifact.evidence_scope)
    assert health.last_success_ref == first.replay_id
    assert health.last_attempt_ref == drift.replay_id
    assert health.schema_fingerprint == profile.schema_fingerprint


def test_overlap_windows_do_not_duplicate_or_drop_mutated_source_records(tmp_path) -> None:
    store, vault, service, artifact = _capture(tmp_path, b"member_id,name\n1,Ada\n2,Grace\n")
    profile = service.profile(artifact)
    proposal = _mapped(
        propose_mapping(
            profile,
            source_id=artifact.source_id,
            evidence_scope=artifact.evidence_scope,
            version="v1",
            now=NOW,
        ),
        {"member_id": "source_record_id", "name": "display_name"},
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:test",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    replay = ReplayService(capture=service, store=store)
    replay.replay(artifact, mapping=proposal, effective_cutoff=NOW, watermark="file:1")
    overlap = service.capture(
        b"member_id,name\n1,Ada\n2,Grace Changed\n",
        source_id=artifact.source_id,
        filename="overlap.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW + timedelta(hours=1),
    )
    service.profile(overlap)
    result = replay.replay(
        overlap,
        mapping=proposal,
        effective_cutoff=NOW + timedelta(hours=1),
        watermark="file:2",
        overlap=timedelta(days=1),
        expected_checkpoint_generation=1,
    )
    assert result.canonicalized_count == 1
    observations = store.observations_for_source(artifact.source_id, artifact.evidence_scope)
    assert len(observations) == 3
    assert store.source_checkpoint(artifact.source_id, artifact.evidence_scope).generation == 2


def test_redacted_fixture_preserves_schema_keys_nulls_duplicates_and_time_order() -> None:
    rows = list(
        iter_rows(
            b"id,name,email,joined_at\n1,Ada,a@example.test,2025-01-01T00:00:00Z\n1,Ada,a@example.test,2025-01-02T00:00:00Z\n2,,,\n",
            CaptureFormat.csv,
        )
    )
    redacted = redact_rows(rows, key=b"r" * 32)
    assert [tuple(row) for row in redacted] == [tuple(row) for row in rows]
    for before, after in zip(rows, redacted, strict=True):
        assert {key for key, value in before.items() if value is None} == {
            key for key, value in after.items() if value is None
        }
    assert redacted[0]["id"] == redacted[1]["id"] != redacted[2]["id"]
    assert redacted[0]["name"] == redacted[1]["name"]
    assert redacted[0]["joined_at"] < redacted[1]["joined_at"]
    assert (
        json.dumps(redacted).find("Ada") == -1 and json.dumps(redacted).find("a@example.test") == -1
    )


def test_source_chassis_never_invokes_legacy_resolve_person(tmp_path, monkeypatch) -> None:
    store, _, service, artifact = _capture(
        tmp_path, b"member_id,name,municipality\n1,Same Name,Town\n"
    )
    monkeypatch.setattr(
        "mip_ingest.identity.resolve_person", lambda *a, **k: pytest.fail("forbidden")
    )
    service.profile(artifact)
