from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from mip_contracts.errors import ConfigError
from mip_contracts.source_chassis import CapturedArtifact, CaptureFormat, EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_ingest.vault import Vault
from mip_orchestrator.cli import main
from mip_orchestrator.cli.source_chassis import _mapping_approval_store


def _foundation(tmp_path):
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    return SimpleNamespace(store=store, vault=lambda: vault)


def test_capture_profile_and_mapping_cli_are_offline_and_redacted(
    tmp_path, monkeypatch, capsys
) -> None:
    foundation = _foundation(tmp_path)
    monkeypatch.setattr(
        "mip_orchestrator.cli.source_chassis.build_foundation", lambda **kwargs: foundation
    )
    monkeypatch.setattr(
        "mip_orchestrator.cli.source_chassis._mapping_approval_store",
        lambda store: (
            SimpleNamespace(**{"approve_mapping": store.approve_mapping, "close": lambda: None}),
            "mapping-admin",
        ),
    )
    source = tmp_path / "input.csv"
    source.write_text("member_id,email\n1,canary@private.test\n")
    assert (
        main(
            [
                "capture",
                str(source),
                "--source",
                "synthetic",
                "--format",
                "csv",
                "--scope",
                "fixture",
            ]
        )
        == 0
    )
    receipt = json.loads(capsys.readouterr().out)["receipt_id"]
    assert main(["profile", receipt]) == 0
    profile_output = capsys.readouterr().out
    assert "canary@private.test" not in profile_output
    mapping = tmp_path / "mapping.json"
    assert main(["mapping", "propose", receipt, "--version", "v1", "--output", str(mapping)]) == 0
    assert mapping.exists()
    document = json.loads(mapping.read_text())
    assert all(value is None for value in document["fields"].values())
    assert foundation.store.mapping_proposal(document["mapping_id"]) is None
    assert (
        main(
            [
                "mapping",
                "approve",
                str(mapping),
                "--checksum",
                document["proposal_checksum"],
                "--decision-ref",
                "decision:test",
            ]
        )
        == 0
    )
    approval = json.loads(capsys.readouterr().out)
    assert approval["mapping_id"] == document["mapping_id"]
    assert main(["source-health", "synthetic", "--scope", "fixture"]) == 0
    health = json.loads(capsys.readouterr().out)
    assert health["source_id"] == "synthetic" and health["received_count"] == 0


def test_redact_cli_refuses_in_place_and_preserves_no_source_value(
    tmp_path, capsys, monkeypatch
) -> None:
    monkeypatch.setenv("MIP_REDACTION_KEY", "r" * 32)
    source = tmp_path / "input.csv"
    destination = tmp_path / "fixture.csv"
    source.write_text("id,name\n1,Private Person\n")
    assert (
        main(
            [
                "redact",
                str(source),
                str(destination),
                "--format",
                "csv",
                "--key-field",
                "id",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert "Private Person" not in destination.read_text()
    assert (
        main(
            [
                "redact",
                str(source),
                str(source),
                "--format",
                "csv",
                "--key-field",
                "id",
            ]
        )
        == 1
    )
    assert "refuses in-place" in capsys.readouterr().out


def test_note_import_cli_materializes_only_an_explicit_completed_replay(
    monkeypatch, capsys
) -> None:
    artifact = CapturedArtifact(
        receipt_id="capture-note-cli",
        source_id="staff-note-source",
        evidence_scope=EvidenceScope.fixture,
        capture_format=CaptureFormat.csv,
        artifact_checksum="a" * 64,
        byte_count=10,
        vault_path="vault://staff-note-source/capture-note-cli",
        completeness="complete",
        received_at=datetime(2026, 9, 8, tzinfo=UTC),
    )
    calls: dict[str, object] = {}

    class Service:
        def __init__(self, store, **kwargs):
            calls["store"] = store
            calls["constructor"] = kwargs

        def import_replay(self, supplied_artifact, **kwargs):
            calls["artifact"] = supplied_artifact
            calls["import"] = kwargs
            return SimpleNamespace(receipts=(), checkpoint=None)

    store = SimpleNamespace(
        captured_artifact=lambda receipt_id: artifact if receipt_id == artifact.receipt_id else None
    )
    monkeypatch.setattr(
        "mip_orchestrator.cli.source_chassis.build_foundation",
        lambda **_kwargs: SimpleNamespace(store=store),
    )
    monkeypatch.setattr(
        "mip_orchestrator.cli.source_chassis.load_entrypoint", lambda _name: Service
    )

    assert (
        main(
            [
                "note-import",
                artifact.receipt_id,
                "--replay",
                "replay-note-cli",
                "--tenant",
                "example-club",
                "--namespace",
                "current-staff-input",
                "--chunk-size",
                "25",
            ]
        )
        == 0
    )

    assert json.loads(capsys.readouterr().out) == {"receipts": [], "checkpoint": None}
    assert calls == {
        "store": store,
        "constructor": {
            "tenant_id": "example-club",
            "namespace": "current-staff-input",
            "chunk_size": 25,
        },
        "artifact": artifact,
        "import": {"replay_id": "replay-note-cli", "scope": EvidenceScope.fixture},
    }


def test_mapping_approval_store_requires_distinct_target_and_closed_principals(monkeypatch) -> None:
    runtime_posture = SimpleNamespace(
        principal="runtime",
        runtime_authority_allowed=True,
        mapping_authority_allowed=False,
        activation_authority_allowed=False,
    )
    runtime = SimpleNamespace(
        mapping_approval_target_identity=lambda: ("db", "cluster", 5432),
        mapping_approval_principal_posture=lambda: runtime_posture,
    )
    monkeypatch.delenv("MIP_MAPPING_APPROVER_PG_DSN", raising=False)
    with pytest.raises(ConfigError, match="MIP_MAPPING_APPROVER_PG_DSN"):
        _mapping_approval_store(runtime)

    closed = False
    approval = SimpleNamespace(
        mapping_approval_target_identity=lambda: ("other-db", "cluster", 5432),
        mapping_approval_principal_posture=lambda: SimpleNamespace(
            principal="mapping",
            runtime_authority_allowed=False,
            mapping_authority_allowed=True,
            activation_authority_allowed=False,
        ),
        require_mapping_approver=lambda: None,
        close=lambda: None,
    )

    def close() -> None:
        nonlocal closed
        closed = True

    approval.close = close
    monkeypatch.setenv("MIP_MAPPING_APPROVER_PG_DSN", "postgresql://mapping")
    monkeypatch.setattr(
        "mip_orchestrator.cli.source_chassis.load_entrypoint",
        lambda _name: lambda *_a, **_k: approval,
    )
    with pytest.raises(ConfigError, match="targets do not match"):
        _mapping_approval_store(runtime)
    assert closed
