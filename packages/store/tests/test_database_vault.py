from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from mip_store.database_vault import (
    FORMAT_VERSION,
    DatabaseVaultError,
    _canonical_json,
    _safe_label,
    _selected_tables,
    _snapshot_core,
    verify_snapshot,
)


def _artifact(path: Path, payload: bytes) -> dict[str, object]:
    path.write_bytes(payload)
    return {
        "file": path.name,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
    }


def _snapshot(tmp_path: Path) -> Path:
    root = tmp_path / "snapshot"
    root.mkdir()
    schema_payload = _canonical_json(
        {
            "format": FORMAT_VERSION,
            "schema": "public",
            "tables": [{"name": "member_import", "columns": []}],
        }
    )
    schema = _artifact(root / "schema.json", schema_payload)
    table_payload = b'{"member_id":"m-2","score":8}\n{"member_id":"m-1","score":5}\n'
    table = {
        **_artifact(root / "member_import.ndjson", table_payload),
        "schema": "public",
        "table": "member_import",
        "rows": 2,
    }
    core = _snapshot_core(
        schema_sha256=str(schema["sha256"]),
        tables=[table],
        selected_tables=["member_import"],
        has_database_dump=False,
    )
    content_sha256 = hashlib.sha256(_canonical_json(core)).hexdigest()
    manifest = {
        "format": FORMAT_VERSION,
        "snapshot_id": f"db-vault-{content_sha256[:24]}",
        "content_sha256": content_sha256,
        "label": "test",
        "exported_at": "2026-08-23T12:00:00+00:00",
        "source": {"database": "test", "server_version": "16", "transaction_snapshot": "x"},
        "scope": {
            "schema": "public",
            "selected_tables": ["member_import"],
            "excluded_tables": [],
            "all_public_tables": True,
        },
        "schema_artifact": schema,
        "table_artifacts": [table],
        "database_dump": None,
        "summary": {
            "tables": 1,
            "rows": 2,
            "bytes": len(schema_payload) + len(table_payload),
        },
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return root


def test_verify_snapshot_checks_the_portable_inventory(tmp_path: Path) -> None:
    root = _snapshot(tmp_path)

    report = verify_snapshot(root)

    assert report.snapshot_id.startswith("db-vault-")
    assert report.table_count == 1
    assert report.row_count == 2
    assert report.has_database_dump is False


def test_verify_snapshot_rejects_a_changed_table(tmp_path: Path) -> None:
    root = _snapshot(tmp_path)
    with (root / "member_import.ndjson").open("ab") as stream:
        stream.write(b'{"member_id":"m-3"}\n')

    with pytest.raises(DatabaseVaultError, match="table checksum mismatch"):
        verify_snapshot(root)


def test_verify_snapshot_rejects_an_artifact_path_escape(tmp_path: Path) -> None:
    root = _snapshot(tmp_path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["table_artifacts"][0]["file"] = "../outside.ndjson"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(DatabaseVaultError, match="escapes its root"):
        verify_snapshot(root)


def test_table_selection_is_closed_and_deterministic() -> None:
    assert _selected_tables(["z", "a", "m"], [], ["m"]) == ["a", "z"]
    assert _selected_tables(["z", "a", "m"], ["z", "a"], []) == ["a", "z"]
    with pytest.raises(DatabaseVaultError, match="unknown public table"):
        _selected_tables(["known"], ["missing"], [])


def test_snapshot_labels_are_path_safe() -> None:
    assert _safe_label(" Post Member/Research Import! ") == "post-member-research-import"
    with pytest.raises(DatabaseVaultError, match="letter or digit"):
        _safe_label("---")
