"""G1 retrieval raw-artifact sink tests (issue #465).

Uses only temporary directories and generated Fernet keys; no network.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

import mip_ingest.retrieval_vault as retrieval_vault_module
from mip_contracts.retrieval import (
    RawArtifactKind,
    RawArtifactPayload,
    RawArtifactReceipt,
)
from mip_contracts.testing.conformance import check_raw_artifact_sink_conformance
from mip_ingest import (
    RAW_ARTIFACT_RECORD_SCHEMA,
    RETRIEVAL_RAW_NAMESPACE,
    RETRIEVAL_VAULT_ROOT_ENV,
    RetrievalRawSinkError,
    RetrievalVaultSink,
    Vault,
)

# ---------------------------------------------------------------------------
# Fixtures: temp root + generated keys only
# ---------------------------------------------------------------------------


@pytest.fixture()
def vault_root(tmp_path: Path) -> Path:
    return tmp_path / "retrieval-vault"


@pytest.fixture()
def fernet_key() -> str:
    return Fernet.generate_key().decode("ascii")


@pytest.fixture()
def sink(vault_root: Path, fernet_key: str) -> RetrievalVaultSink:
    return RetrievalVaultSink(vault_root, key=fernet_key)


def _payload(
    kind: RawArtifactKind = RawArtifactKind.final, body: bytes = b"raw-provider-json"
) -> RawArtifactPayload:
    return RawArtifactPayload(kind=kind, media_type="application/json", body=body)


# ---------------------------------------------------------------------------
# Conformance: the sink satisfies the landed contract suite
# ---------------------------------------------------------------------------


def test_sink_satisfies_conformance_suite(sink: RetrievalVaultSink) -> None:
    check_raw_artifact_sink_conformance(sink)


# ---------------------------------------------------------------------------
# Encryption-at-rest, permissions, and namespace isolation
# ---------------------------------------------------------------------------


def test_stored_file_is_encrypted_ciphertext_only(
    sink: RetrievalVaultSink, vault_root: Path
) -> None:
    sink.put_raw_artifact("call-a", _payload(body=b"secret-plaintext-fragment"))
    stored = _only_artifact(vault_root).read_bytes()
    assert stored.startswith(b"gAAAA"), "stored artifact must be a Fernet token"
    assert b"secret-plaintext-fragment" not in stored
    assert b"application/json" not in stored
    assert b"raw-artifact" not in stored


def test_owner_only_permissions(sink: RetrievalVaultSink, vault_root: Path) -> None:
    receipt = sink.put_raw_artifact("call-a", _payload())
    artifact = _only_artifact(vault_root)
    assert stat.S_IMODE(artifact.stat().st_mode) == 0o600
    for directory in vault_root.rglob("*"):
        if directory.is_dir():
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700, directory
    assert stat.S_IMODE(vault_root.stat().st_mode) == 0o700
    assert receipt is not None


def test_artifacts_live_only_in_retrieval_namespace(
    sink: RetrievalVaultSink, vault_root: Path
) -> None:
    sink.put_raw_artifact("call-a", _payload())
    files = [p for p in vault_root.rglob("*") if p.is_file()]
    assert files, "expected at least one stored artifact"
    for path in files:
        assert RETRIEVAL_RAW_NAMESPACE in path.relative_to(vault_root).parts or (
            path.parent == vault_root and path.name.startswith(".mip-vault-")
        ), f"artifact escaped the {RETRIEVAL_RAW_NAMESPACE} namespace: {path}"


def test_dedicated_root_env_is_honored(
    tmp_path: Path, fernet_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "env-root"
    monkeypatch.setenv(RETRIEVAL_VAULT_ROOT_ENV, str(root))
    sink = RetrievalVaultSink(key=fernet_key)
    receipt = sink.put_raw_artifact("call-env", _payload())
    assert _only_artifact(root).exists()
    assert receipt.byte_size == len(b"raw-provider-json")


def test_missing_root_fails_closed(fernet_key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(RETRIEVAL_VAULT_ROOT_ENV, raising=False)
    with pytest.raises(RetrievalRawSinkError, match="dedicated vault root"):
        RetrievalVaultSink(key=fernet_key)


# ---------------------------------------------------------------------------
# Vault can authenticate and decrypt the exact original payload
# ---------------------------------------------------------------------------


def test_vault_decrypts_exact_original_payload(vault_root: Path, fernet_key: str) -> None:
    body = b"the-exact-provider-body-\xf3\xab\x1c"
    payload = RawArtifactPayload(kind=RawArtifactKind.create, media_type="text/plain", body=body)
    sink = RetrievalVaultSink(vault_root, key=fernet_key)
    receipt = sink.put_raw_artifact("call-decrypt", payload)
    stored = _only_artifact(vault_root)
    assert hashlib.sha256(stored.read_bytes()).hexdigest() == receipt.checksum
    decrypted = Vault(vault_root, key=fernet_key).read(stored)
    record = json.loads(decrypted.decode("utf-8"))
    assert record["schema"] == RAW_ARTIFACT_RECORD_SCHEMA
    assert base64.b64decode(record["body_b64"]) == body


def test_recovery_reader_authenticates_and_reconstructs_the_raw_payload(
    vault_root: Path, fernet_key: str
) -> None:
    payload = RawArtifactPayload(
        kind=RawArtifactKind.create,
        media_type="application/json",
        envelope="parallel-task/v1 /v1/tasks/runs",
        body=b'{"run_id":"trun_recovery","status":"queued"}',
    )
    sink = RetrievalVaultSink(vault_root, key=fernet_key)
    receipt = sink.put_raw_artifact("call-recovery", payload)
    assert sink.read_raw_artifact(receipt.artifact_id) == payload
    replacement = "0" if receipt.artifact_id[-1] != "0" else "1"
    with pytest.raises(RetrievalRawSinkError, match="authenticated"):
        sink.read_raw_artifact(receipt.artifact_id[:-1] + replacement)


def test_checksum_is_over_stored_ciphertext_not_plaintext(
    vault_root: Path, fernet_key: str
) -> None:
    body = b"checksum-semantics-body"
    receipt = RetrievalVaultSink(vault_root, key=fernet_key).put_raw_artifact(
        "call-ck", _payload(body=body)
    )
    stored = _only_artifact(vault_root)
    assert receipt.checksum != hashlib.sha256(body).hexdigest()
    assert receipt.checksum == hashlib.sha256(stored.read_bytes()).hexdigest()
    decrypted = json.loads(Vault(vault_root, key=fernet_key).read(stored))
    stored_body = base64.b64decode(decrypted["body_b64"])
    assert receipt.byte_size == len(stored_body) == len(body)


# ---------------------------------------------------------------------------
# Fail-closed key handling
# ---------------------------------------------------------------------------


def test_missing_key_fails_closed_and_writes_nothing(
    vault_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MIP_VAULT_KEY", raising=False)
    sink = RetrievalVaultSink(vault_root, key=None)
    with pytest.raises(RetrievalRawSinkError, match="no vault key"):
        sink.put_raw_artifact("call-a", _payload())
    assert not vault_root.exists() or not any(vault_root.rglob("*"))


def test_invalid_key_fails_closed(vault_root: Path) -> None:
    sink = RetrievalVaultSink(vault_root, key="not-a-fernet-key")
    with pytest.raises(RetrievalRawSinkError, match="[Ii]nvalid"):
        sink.put_raw_artifact("call-a", _payload())
    assert not vault_root.exists() or not any(vault_root.rglob("*"))


def test_wrong_key_fails_closed_after_artifacts_exist(vault_root: Path, fernet_key: str) -> None:
    good = RetrievalVaultSink(vault_root, key=fernet_key)
    good.put_raw_artifact("call-a", _payload())
    with pytest.raises(RetrievalRawSinkError):
        RetrievalVaultSink(vault_root, key=Fernet.generate_key().decode("ascii")).put_raw_artifact(
            "call-b", _payload(body=b"other")
        )


# ---------------------------------------------------------------------------
# Content addressing: idempotency and conflict refusal
# ---------------------------------------------------------------------------


def test_identical_body_is_idempotent_across_kinds(
    sink: RetrievalVaultSink, vault_root: Path
) -> None:
    body = b"same-content"
    create = sink.put_raw_artifact("call-a", _payload(RawArtifactKind.create, body))
    final = sink.put_raw_artifact("call-a", _payload(RawArtifactKind.final, body))
    again = sink.put_raw_artifact("call-b", _payload(RawArtifactKind.create, body))
    assert create.checksum == final.checksum == again.checksum
    artifacts = [p for p in vault_root.rglob("*") if p.is_file() and not p.name.startswith(".")]
    assert len(artifacts) == 1, "identical content must dedupe to one stored file"
    for receipt in (create, final, again):
        assert isinstance(receipt, RawArtifactReceipt)


def test_conflicting_content_under_same_address_is_refused(
    vault_root: Path, fernet_key: str
) -> None:
    sink = RetrievalVaultSink(vault_root, key=fernet_key)
    body = b"content-that-will-collide"
    receipt = sink.put_raw_artifact("call-a", _payload(body=body))
    target = _only_artifact(vault_root)
    target_name = f"{receipt.artifact_id.split(':')[2]}.enc"
    assert target.name == target_name
    tampered_bytes = Fernet(fernet_key.encode()).encrypt(b"different-content-under-same-address")
    target.write_bytes(tampered_bytes)
    os.chmod(target, 0o600)
    with pytest.raises(RetrievalRawSinkError, match="immutable content digest"):
        sink.put_raw_artifact("call-a", _payload(body=body))
    assert target.read_bytes() == tampered_bytes, "refusal must never rewrite in place"


# ---------------------------------------------------------------------------
# create / final / error remain distinguishable
# ---------------------------------------------------------------------------


def test_kinds_are_distinguishable_in_receipts_only(sink: RetrievalVaultSink) -> None:
    ids = {
        kind: sink.put_raw_artifact("call-a", _payload(kind, b"kinded-body")).artifact_id
        for kind in RawArtifactKind
    }
    assert len({i.split(":")[0] for i in ids.values()}) == 3
    assert ids[RawArtifactKind.create] != ids[RawArtifactKind.final] != ids[RawArtifactKind.error]


# ---------------------------------------------------------------------------
# Path traversal, call-id validation, and symlink attacks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "../escape",
        "a/b",
        "a\\b",
        ".",
        "..",
        "",
        "   ",
        "call\x00null",
        "x" * 129,
    ],
)
def test_unsafe_call_ids_are_refused(sink: RetrievalVaultSink, bad: str) -> None:
    with pytest.raises(RetrievalRawSinkError, match="call_id"):
        sink.put_raw_artifact(bad, _payload())


def test_filename_and_paths_stay_inside_the_root(
    sink: RetrievalVaultSink, vault_root: Path
) -> None:
    sink.put_raw_artifact("call.path_ok-1", _payload())
    for path in vault_root.rglob("*"):
        resolved = path.resolve()
        assert resolved == vault_root or vault_root in resolved.parents, path


def test_symlinked_artifact_destination_is_refused(
    vault_root: Path, fernet_key: str, tmp_path: Path
) -> None:
    sink = RetrievalVaultSink(vault_root, key=fernet_key)
    body = b"symlink-target-body"
    sink.put_raw_artifact("call-a", _payload(body=body))
    target = _only_artifact(vault_root)
    target.unlink()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"victims")
    target.symlink_to(outside)
    with pytest.raises(RetrievalRawSinkError, match="symlink"):
        sink.put_raw_artifact("call-a", _payload(body=body))
    assert outside.read_bytes() == b"victims", "symlink target must never be written through"


@pytest.mark.parametrize("swap_kind", ["symlink", "replacement"])
def test_post_publication_path_swap_is_refused_before_receipt(
    vault_root: Path,
    fernet_key: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    swap_kind: str,
) -> None:
    sink = RetrievalVaultSink(vault_root, key=fernet_key)
    original_store = sink._vault.store
    outside = tmp_path / "outside.enc"
    outside_token = Fernet(fernet_key.encode()).encrypt(b"external-fernet-token")
    outside.write_bytes(outside_token)

    def store_then_swap(*args: object, **kwargs: object) -> str:
        target = Path(original_store(*args, **kwargs))  # type: ignore[arg-type]
        target.unlink()
        if swap_kind == "symlink":
            target.symlink_to(outside)
        else:
            target.write_bytes(outside_token)
            os.chmod(target, 0o600)
        return str(target)

    monkeypatch.setattr(sink._vault, "store", store_then_swap)

    with pytest.raises(RetrievalRawSinkError, match="symlink|immutable content digest"):
        sink.put_raw_artifact("call-swap", _payload(body=b"intended-capture"))
    assert outside.read_bytes() == outside_token


def test_link_count_change_between_lstat_and_open_is_refused(
    vault_root: Path,
    fernet_key: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink = RetrievalVaultSink(vault_root, key=fernet_key)
    outside_alias = tmp_path / "outside-namespace-alias.enc"
    real_open = retrieval_vault_module.os.open
    injected = False

    def open_with_hard_link(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal injected
        if not injected and isinstance(path, str) and path.endswith(".enc") and dir_fd is not None:
            os.link(path, outside_alias, src_dir_fd=dir_fd, follow_symlinks=False)
            injected = True
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(retrieval_vault_module.os, "open", open_with_hard_link)

    with pytest.raises(RetrievalRawSinkError, match="remain one regular file"):
        sink.put_raw_artifact("call-link-race", _payload(body=b"intended-capture"))

    artifact = _only_artifact(vault_root)
    assert injected, "the regression must insert the link after lstat and before open"
    assert outside_alias.samefile(artifact)
    assert artifact.stat().st_nlink == outside_alias.stat().st_nlink == 2


# ---------------------------------------------------------------------------
# Receipt hygiene: no keys, no plaintext, closed fields
# ---------------------------------------------------------------------------


def test_receipt_carries_no_key_or_plaintext(sink: RetrievalVaultSink, fernet_key: str) -> None:
    secret_body = "body-with-contact-and-555-0100-9999".encode()
    receipt = sink.put_raw_artifact("call-a", _payload(body=secret_body))
    dumped = receipt.model_dump_json()
    assert fernet_key not in dumped
    assert "555-0100-9999" not in dumped
    assert "contact" not in dumped
    assert set(receipt.model_dump()) == {"artifact_id", "checksum", "byte_size", "created_at"}
    assert "key" not in "".join(RawArtifactReceipt.model_fields)


def test_sink_object_never_exposes_the_key(sink: RetrievalVaultSink, fernet_key: str) -> None:
    assert fernet_key not in repr(sink)
    assert not any(
        isinstance(getattr(sink, name, None), (str, bytes))
        and getattr(sink, name) in (fernet_key, fernet_key.encode())
        for name in dir(sink)
    )


def test_created_at_is_timezone_aware(sink: RetrievalVaultSink) -> None:
    receipt = sink.put_raw_artifact("call-a", _payload())
    assert receipt.created_at.tzinfo is not None
    assert receipt.created_at <= datetime.now(tz=UTC)


# ---------------------------------------------------------------------------
# Error messages stay redacted
# ---------------------------------------------------------------------------


def test_error_messages_never_carry_payload_or_key(vault_root: Path) -> None:
    payload_body = b"error-message-hygiene-body"
    bad_key = "definitely-not-a-valid-fernet-key"
    sink = RetrievalVaultSink(vault_root, key=bad_key)
    with pytest.raises(RetrievalRawSinkError) as excinfo:
        sink.put_raw_artifact("call-a", _payload(body=payload_body))
    message = str(excinfo.value)
    assert payload_body.decode() not in message
    assert bad_key not in message


# ---------------------------------------------------------------------------
# No retrieval->ingest dependency; no live network
# ---------------------------------------------------------------------------


def test_retrieval_package_imports_no_ingest() -> None:
    retrieval_src = Path(__file__).resolve().parents[2] / "retrieval" / "src" / "mip_retrieval"
    assert retrieval_src.is_dir()
    for path in sorted(retrieval_src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "mip_ingest" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert (node.module or "").split(".")[0] != "mip_ingest", path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _only_artifact(vault_root: Path) -> Path:
    files = [
        p
        for p in vault_root.rglob("*")
        if p.is_file() and not p.name.startswith(".mip-vault") and "sentinel" not in p.name
    ]
    assert len(files) == 1, f"expected exactly one stored artifact, found {[f.name for f in files]}"
    return files[0]
