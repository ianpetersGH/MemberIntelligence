"""D4 shared in-memory store plus real encrypted retrieval-vault retention tests."""

from __future__ import annotations

import hashlib
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest
from cryptography.fernet import Fernet

from mip_contracts.retrieval import (
    RetrievalArtifactReference,
    RetrievalBatch,
    RetrievalCallEvent,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalRequest,
    retrieval_request_checksum,
)
from mip_contracts.testing import InMemoryRetrievalStore
from mip_ingest import (
    RETRIEVAL_ADMITTED_NAMESPACE,
    RETRIEVAL_RAW_NAMESPACE,
    RetrievalRawSinkError,
    RetrievalVaultSink,
    Vault,
    run_retrieval_retention,
)

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
CUTOFF = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
OLD = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
YOUNG = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)


def _batch(store: InMemoryRetrievalStore) -> None:
    checksum = "a" * 64
    store.create_batch(
        RetrievalBatch(
            batch_id="batch-retention",
            manifest_checksum=checksum,
            config_version="config-v1",
            config_checksum=checksum,
            pricing_version="pricing-v1",
            pricing_checksum=checksum,
            schema_version="schema-v1",
            schema_checksum=checksum,
            requested_ceiling=20,
            created_at=OLD - timedelta(days=1),
            sealed_at=OLD - timedelta(days=1),
            total_calls=20,
        )
    )


def _ready_call(
    store: InMemoryRetrievalStore,
    call_id: str,
    *,
    at: datetime,
    outcome: str,
    repeat: int,
) -> None:
    request = RetrievalRequest(
        objective="retention test",
        queries=("safe public fact",),
        mode="research",
        idempotency_key=f"idem:{call_id}",
    )
    store.append_call_intent(
        RetrievalCallIntent(
            call_id=call_id,
            batch_id="batch-retention",
            subject_ref=f"subject-{repeat}",
            repeat_ordinal=repeat,
            provider_name="fake-provider",
            mode=request.mode,
            tier=request.tier,
            request_checksum=retrieval_request_checksum(request),
            idempotency_key=request.idempotency_key,
            created_at=at - timedelta(seconds=2),
        ),
        request,
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=f"{call_id}:dispatch",
            call_id=call_id,
            kind="dispatch",
            occurred_at=at - timedelta(seconds=1),
        )
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=f"{call_id}:terminal",
            call_id=call_id,
            kind="terminal",
            outcome=outcome,
            occurred_at=at,
        )
    )


def _record(
    store: InMemoryRetrievalStore,
    call_id: str,
    *,
    at: datetime,
    raw: tuple[RetrievalArtifactReference, ...] = (),
    admitted: tuple[RetrievalArtifactReference, ...] = (),
    outcome: str = "completed",
) -> None:
    store.record_result(
        RetrievalCallResult(
            result_id=f"result:{call_id}",
            call_id=call_id,
            outcome=outcome,
            raw_artifacts=raw,
            admitted_artifacts=admitted,
            recorded_at=at,
        )
    )


def _reference(path: Path, artifact_id: str, role: str) -> RetrievalArtifactReference:
    return RetrievalArtifactReference(
        artifact_id=artifact_id,
        role=role,
        checksum=hashlib.sha256(path.read_bytes()).hexdigest(),
        byte_size=8,
    )


def _land(vault: Vault, namespace: str, body: bytes) -> Path:
    return Path(vault.store(body, source_id=namespace, filename="artifact.enc", at=OLD))


def test_raw_and_admitted_liveness_unreferenced_expiry_and_tombstones(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key, now=lambda: NOW)
    vault = Vault(root, key=key)
    store = InMemoryRetrievalStore()
    _batch(store)

    old_raw = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"old raw with 555-010-9999")
    old_admitted = _land(vault, RETRIEVAL_ADMITTED_NAMESPACE, b"old admitted safe")
    young_raw = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"young raw")
    young_admitted = _land(vault, RETRIEVAL_ADMITTED_NAMESPACE, b"young admitted")
    old_unreferenced = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"old orphan")
    new_unreferenced = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"new orphan")
    for path in (old_raw, old_admitted, young_raw, young_admitted, old_unreferenced):
        os.utime(path, (OLD.timestamp(), OLD.timestamp()))
    os.utime(new_unreferenced, (YOUNG.timestamp(), YOUNG.timestamp()))

    _ready_call(store, "call-old", at=OLD, outcome="ok", repeat=1)
    _record(
        store,
        "call-old",
        at=OLD,
        raw=(_reference(old_raw, "raw:old", "raw"),),
        admitted=(_reference(old_admitted, "admitted:old", "admitted"),),
    )
    _ready_call(store, "call-young", at=YOUNG, outcome="ok", repeat=2)
    _record(
        store,
        "call-young",
        at=YOUNG,
        raw=(_reference(young_raw, "raw:young", "raw"),),
        admitted=(_reference(young_admitted, "admitted:young", "admitted"),),
    )

    planned = run_retrieval_retention(store, sink, cutoff=CUTOFF, clock=lambda: NOW)
    assert planned.model_dump() == {
        "dry_run": True,
        "cutoff": CUTOFF,
        "active_references": 4,
        "eligible_references": 2,
        "protected_artifacts": 3,
        "eligible_artifacts": 3,
        "unreferenced_artifacts": 1,
        "tombstoned_artifacts": 0,
    }
    assert all(path.exists() for path in root.rglob("*.enc"))

    applied = run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    assert applied.tombstoned_artifacts == 3
    assert not old_raw.exists() and not old_admitted.exists() and not old_unreferenced.exists()
    assert young_raw.exists() and young_admitted.exists() and new_unreferenced.exists()
    remaining = store.retention_candidates(cutoff=CUTOFF)
    assert len(remaining.active_references) == 2
    assert not remaining.eligible_references

    # Tombstones contain no payload, vault path, or contact plaintext.
    durable = repr(store._artifact_tombstones) + repr(store._reference_tombstones)
    assert "555-010-9999" not in durable
    assert str(root) not in durable

    # Exact repeat is a no-op plan: deleted files and live-reference state stay stable.
    repeated = run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    assert repeated.tombstoned_artifacts == 0


def test_late_reference_to_tombstoned_checksum_is_refused_atomically(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    store = InMemoryRetrievalStore()
    _batch(store)
    old = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"old raw")
    os.utime(old, (OLD.timestamp(), OLD.timestamp()))
    reference = _reference(old, "raw:retired", "raw")

    run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    _ready_call(store, "call-late", at=YOUNG, outcome="provider_failed", repeat=3)
    with pytest.raises(ValueError, match="retention-tombstoned"):
        _record(store, "call-late", at=YOUNG, raw=(reference,), outcome="failed")
    assert store.call_result("call-late") is None


def test_store_failure_restores_staged_ciphertext_and_keeps_reference_live(
    tmp_path: Path,
) -> None:
    class FailingStore(InMemoryRetrievalStore):
        def tombstone_retention_artifact(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            raise RuntimeError("simulated retention store failure")

    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    store = FailingStore()
    _batch(store)
    old = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"old referenced raw")
    os.utime(old, (OLD.timestamp(), OLD.timestamp()))
    _ready_call(store, "call-old", at=OLD, outcome="provider_failed", repeat=1)
    _record(store, "call-old", at=OLD, raw=(_reference(old, "raw:old", "raw"),), outcome="failed")

    with pytest.raises(RuntimeError, match="simulated retention store failure"):
        run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    assert old.exists()
    assert len(store.retention_candidates(cutoff=CUTOFF).active_references) == 1


def test_retention_inventory_refuses_hardlinks_and_symlinked_namespaces(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"linked raw")
    os.link(artifact, tmp_path / "outside-hardlink.enc")
    with pytest.raises(RetrievalRawSinkError, match="one regular encrypted file"):
        sink.retention_inventory()

    artifact.unlink()
    (tmp_path / "outside-hardlink.enc").unlink()
    namespace = root / RETRIEVAL_ADMITTED_NAMESPACE
    outside = tmp_path / "outside"
    outside.mkdir()
    namespace.symlink_to(outside)
    with pytest.raises(RetrievalRawSinkError, match="namespace must be a directory"):
        sink.retention_inventory()


def test_retention_refuses_a_root_symlink_without_touching_the_target(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    os.chmod(outside, 0o755)
    mode_before = stat.S_IMODE(outside.stat().st_mode)
    root.symlink_to(outside, target_is_directory=True)

    with pytest.raises(RetrievalRawSinkError, match="inventory failed"):
        RetrievalVaultSink(root, key=key).retention_inventory()

    assert stat.S_IMODE(outside.stat().st_mode) == mode_before
    assert not (outside / ".mip-vault-operation.lock").exists()


def test_retention_allows_a_symlinked_ancestor_but_not_a_symlinked_root(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    canonical_parent = tmp_path / "canonical-parent"
    canonical_parent.mkdir()
    alias_parent = tmp_path / "alias-parent"
    alias_parent.symlink_to(canonical_parent, target_is_directory=True)
    root = alias_parent / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"symlinked ancestor")

    assert (
        sink.retention_inventory()[0].checksum == hashlib.sha256(artifact.read_bytes()).hexdigest()
    )
    assert (canonical_parent / "retrieval-vault").is_dir()


def test_retention_fails_closed_when_no_follow_descriptors_are_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "retrieval-vault"
    monkeypatch.delattr(os, "O_NOFOLLOW")

    with pytest.raises(RetrievalRawSinkError, match="inventory failed"):
        RetrievalVaultSink(root, key=Fernet.generate_key()).retention_inventory()

    assert not root.exists()


def test_retention_inventory_stays_on_the_descriptor_root_after_path_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"descriptor-root")
    expected_checksum = hashlib.sha256(artifact.read_bytes()).hexdigest()
    replacement = tmp_path / "replacement-root"
    replacement.mkdir()
    displaced = tmp_path / "displaced-root"
    original_open = sink._vault._open_maintenance_root

    def open_then_replace():  # type: ignore[no-untyped-def]
        descriptor = original_open()
        root.rename(displaced)
        replacement.rename(root)
        return descriptor

    monkeypatch.setattr(sink._vault, "_open_maintenance_root", open_then_replace)
    inventory = sink.retention_inventory()

    assert [row.checksum for row in inventory] == [expected_checksum]
    assert not list(root.rglob("*.enc"))
    assert len(list(displaced.rglob("*.enc"))) == 1


def test_retention_refuses_root_replacement_during_lock_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    _land(Vault(root, key=key), RETRIEVAL_RAW_NAMESPACE, b"lock-acquisition-race")
    replacement = tmp_path / "replacement-root"
    replacement.mkdir(mode=0o755)
    os.chmod(replacement, 0o755)
    mode_before = stat.S_IMODE(replacement.stat().st_mode)
    displaced = tmp_path / "displaced-root"
    original_open = os.open
    swapped = False

    def replace_before_root_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *args: object, **kwargs: object
    ) -> int:  # type: ignore[no-untyped-def]
        nonlocal swapped
        if not swapped and path == root.name and kwargs.get("dir_fd") is not None:
            swapped = True
            root.rename(displaced)
            replacement.rename(root)
        return original_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", replace_before_root_open)
    with pytest.raises(RetrievalRawSinkError, match="inventory failed"):
        sink.retention_inventory()

    assert swapped
    assert stat.S_IMODE(root.stat().st_mode) == mode_before
    assert not (root / ".mip-vault-operation.lock").exists()


def test_retention_refuses_first_use_parent_replacement_before_root_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    parent = tmp_path / "configured-parent"
    parent.mkdir()
    root = parent / "retrieval-vault"
    replacement = tmp_path / "replacement-parent"
    replacement.mkdir(mode=0o755)
    os.chmod(replacement, 0o755)
    mode_before = stat.S_IMODE(replacement.stat().st_mode)
    displaced = tmp_path / "displaced-parent"
    original_open = os.open
    swapped = False

    def replace_before_parent_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *args: object,
        **kwargs: object,
    ) -> int:  # type: ignore[no-untyped-def]
        nonlocal swapped
        if not swapped and path == parent and kwargs.get("dir_fd") is None:
            swapped = True
            parent.rename(displaced)
            replacement.rename(parent)
        return original_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", replace_before_parent_open)
    with pytest.raises(RetrievalRawSinkError, match="inventory failed"):
        RetrievalVaultSink(root, key=key).retention_inventory()

    assert swapped
    assert not (parent / root.name).exists()
    assert stat.S_IMODE(parent.stat().st_mode) == mode_before
    assert not (parent / ".mip-vault-operation.lock").exists()


def test_retention_nested_first_use_creates_descriptor_anchored_parents(tmp_path: Path) -> None:
    root = tmp_path / "nested" / "parent" / "retrieval-vault"

    assert RetrievalVaultSink(root, key=Fernet.generate_key()).retention_inventory() == ()
    assert root.is_dir()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_retention_refuses_concurrent_nested_parent_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    parent = tmp_path / "missing-parent"
    root = parent / "retrieval-vault"
    original_mkdir = os.mkdir
    competing_creation = False

    def create_competitor_first(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *args: object,
        **kwargs: object,
    ) -> None:  # type: ignore[no-untyped-def]
        nonlocal competing_creation
        if not competing_creation and path == parent.name and kwargs.get("dir_fd") is not None:
            competing_creation = True
            original_mkdir(path, 0o755, dir_fd=kwargs["dir_fd"])  # type: ignore[arg-type]
        original_mkdir(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "mkdir", create_competitor_first)
    with pytest.raises(RetrievalRawSinkError, match="inventory failed"):
        RetrievalVaultSink(root, key=key).retention_inventory()

    assert competing_creation
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert not (parent / root.name).exists()


def test_retention_refuses_nested_parent_symlink_replacement_after_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    parent = tmp_path / "missing-parent"
    root = parent / "retrieval-vault"
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    os.chmod(outside, 0o755)
    outside_mode = stat.S_IMODE(outside.stat().st_mode)
    displaced = tmp_path / "displaced-parent"
    original_mkdir = os.mkdir
    swapped = False

    def create_then_swap(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *args: object,
        **kwargs: object,
    ) -> None:  # type: ignore[no-untyped-def]
        nonlocal swapped
        original_mkdir(path, *args, **kwargs)  # type: ignore[arg-type]
        if not swapped and path == parent.name and kwargs.get("dir_fd") is not None:
            swapped = True
            parent.rename(displaced)
            parent.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(os, "mkdir", create_then_swap)
    with pytest.raises(RetrievalRawSinkError, match="inventory failed"):
        RetrievalVaultSink(root, key=key).retention_inventory()

    assert swapped
    assert stat.S_IMODE(outside.stat().st_mode) == outside_mode
    assert not (outside / root.name).exists()
    assert stat.S_IMODE(displaced.stat().st_mode) == 0o700


def test_retention_refuses_existing_root_parent_disappearance_and_recreation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    parent = tmp_path / "configured-parent"
    parent.mkdir()
    root = parent / "retrieval-vault"
    _land(Vault(root, key=key), RETRIEVAL_RAW_NAMESPACE, b"parent-recreation-race")
    displaced = tmp_path / "displaced-parent"
    original_open = os.open
    recreated = False

    def recreate_before_parent_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *args: object,
        **kwargs: object,
    ) -> int:  # type: ignore[no-untyped-def]
        nonlocal recreated
        if not recreated and path == parent and kwargs.get("dir_fd") is None:
            recreated = True
            parent.rename(displaced)
            parent.mkdir(mode=0o755)
            os.chmod(parent, 0o755)
        return original_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", recreate_before_parent_open)
    with pytest.raises(RetrievalRawSinkError, match="inventory failed"):
        RetrievalVaultSink(root, key=key).retention_inventory()

    assert recreated
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert not (parent / root.name).exists()
    assert len(list((displaced / root.name).rglob("*.enc"))) == 1


def test_retention_stage_stays_on_the_descriptor_root_after_path_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"descriptor-stage-root")
    expected = sink.retention_inventory()[0]
    replacement = tmp_path / "replacement-root"
    replacement.mkdir()
    displaced = tmp_path / "displaced-root"
    original_open = sink._vault._open_maintenance_root

    def open_then_replace():  # type: ignore[no-untyped-def]
        descriptor = original_open()
        root.rename(displaced)
        replacement.rename(root)
        return descriptor

    monkeypatch.setattr(sink._vault, "_open_maintenance_root", open_then_replace)
    with sink.stage_retention_artifact(expected.checksum, expected=expected) as staged:
        assert not (displaced / artifact.relative_to(root)).exists()
        staged.restore()

    assert (displaced / artifact.relative_to(root)).exists()
    assert not list(root.rglob("*.enc"))


def test_retention_inventory_stays_on_the_descriptor_root_after_ancestor_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    canonical_parent = tmp_path / "canonical-parent"
    canonical_parent.mkdir()
    alias_parent = tmp_path / "alias-parent"
    alias_parent.symlink_to(canonical_parent, target_is_directory=True)
    root = alias_parent / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"descriptor-ancestor")
    expected_checksum = hashlib.sha256(artifact.read_bytes()).hexdigest()
    replacement_parent = tmp_path / "replacement-parent"
    replacement_parent.mkdir()
    original_open = sink._vault._open_maintenance_root

    def open_then_replace_ancestor():  # type: ignore[no-untyped-def]
        descriptor = original_open()
        alias_parent.unlink()
        alias_parent.symlink_to(replacement_parent, target_is_directory=True)
        return descriptor

    monkeypatch.setattr(sink._vault, "_open_maintenance_root", open_then_replace_ancestor)
    inventory = sink.retention_inventory()

    assert [row.checksum for row in inventory] == [expected_checksum]
    assert len(list((canonical_parent / "retrieval-vault").rglob("*.enc"))) == 1
    assert not list(replacement_parent.rglob("*.enc"))


def test_descriptor_anchored_staging_refuses_a_post_scan_path_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"scanned ciphertext")
    replacement = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"replacement ciphertext")
    expected = next(
        row
        for row in sink.retention_inventory()
        if row.checksum == hashlib.sha256(artifact.read_bytes()).hexdigest()
    )
    original = sink._stage_retention_artifact_locked

    def swap_after_scan(root: object, path: Path, metadata: object):
        os.replace(replacement, path)
        return original(root, path, metadata)  # type: ignore[arg-type]

    monkeypatch.setattr(sink, "_stage_retention_artifact_locked", swap_after_scan)
    with (
        pytest.raises(RetrievalRawSinkError, match="changed since authenticated scan"),
        sink.stage_retention_artifact(expected.checksum, expected=expected),
    ):
        pass
    assert artifact.exists()
    assert not list(root.rglob("*.mip-retention-*"))


def test_crash_after_tombstone_commit_is_finalized_by_the_next_apply_sweep(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    store = InMemoryRetrievalStore()
    _batch(store)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"crash-after-db")
    os.utime(artifact, (OLD.timestamp(), OLD.timestamp()))
    expected = sink.retention_inventory()[0]

    # Simulate process death after the durable tombstone commits but before unlink.
    with sink.stage_retention_artifact(expected.checksum, expected=expected) as staged:
        store.tombstone_retention_artifact(
            expected.checksum,
            expected_reference_keys=(),
            cutoff=CUTOFF,
            tombstoned_at=NOW,
        )
        staged.mark_tombstone_durable()

    assert not artifact.exists()
    assert len(list(root.rglob("*.mip-retention-*"))) == 1
    repeated = run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    assert repeated.tombstoned_artifacts == 0
    assert not list(root.rglob("*.mip-retention-*"))


def test_unlink_failure_after_tombstone_is_retried_as_a_crash_remnant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    store = InMemoryRetrievalStore()
    _batch(store)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"crash-during-unlink")
    os.utime(artifact, (OLD.timestamp(), OLD.timestamp()))
    original_finalize = sink._finalize_staged_retention_artifact
    attempts = 0

    def fail_once(staged: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("simulated process death after database commit")
        original_finalize(staged)  # type: ignore[arg-type]

    monkeypatch.setattr(sink, "_finalize_staged_retention_artifact", fail_once)
    with pytest.raises(RetrievalRawSinkError, match="staged deletion failed"):
        run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    assert len(list(root.rglob("*.mip-retention-*"))) == 1

    # The next apply recognizes the durable tombstone, authenticates the hidden
    # ciphertext, and completes only the missing unlink.
    repeated = run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    assert repeated.tombstoned_artifacts == 0
    assert not artifact.exists()
    assert not list(root.rglob("*.mip-retention-*"))


def test_crash_staging_restores_when_a_young_live_reference_arrives(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    root = tmp_path / "retrieval-vault"
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    store = InMemoryRetrievalStore()
    _batch(store)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"crash-before-db")
    os.utime(artifact, (OLD.timestamp(), OLD.timestamp()))
    expected = sink.retention_inventory()[0]

    # The stage operation completed, but no database operation did before a crash.
    with sink.stage_retention_artifact(expected.checksum, expected=expected):
        pass
    staged = next(root.rglob("*.mip-retention-*"))
    _ready_call(store, "call-young-after-crash", at=YOUNG, outcome="provider_failed", repeat=9)
    _record(
        store,
        "call-young-after-crash",
        at=YOUNG,
        raw=(
            RetrievalArtifactReference(
                artifact_id="raw:young-after-crash",
                role="raw",
                checksum=expected.checksum,
                byte_size=8,
            ),
        ),
        outcome="failed",
    )

    report = run_retrieval_retention(store, sink, cutoff=CUTOFF, apply=True, clock=lambda: NOW)
    assert report.tombstoned_artifacts == 0
    assert artifact.exists() and not staged.exists()
    assert len(store.retention_candidates(cutoff=CUTOFF).active_references) == 1


def test_rotation_waits_for_descriptor_anchored_retention_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Fernet.generate_key()
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("D4_NEXT_VAULT_KEY", next_key)
    monkeypatch.chdir(tmp_path)
    root = Path("retrieval-vault")
    sink = RetrievalVaultSink(root, key=key)
    vault = Vault(root, key=key)
    absolute_rotator = Vault(tmp_path / root, key=key)
    artifact = _land(vault, RETRIEVAL_RAW_NAMESPACE, b"rotation race")
    expected = next(
        row
        for row in sink.retention_inventory()
        if row.checksum == hashlib.sha256(artifact.read_bytes()).hexdigest()
    )
    staging_entered = Event()
    rotation_finished = Event()

    def rotate() -> None:
        assert staging_entered.wait(timeout=5)
        absolute_rotator.rotate(new_key_env="D4_NEXT_VAULT_KEY")
        rotation_finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(rotate)
        with sink.stage_retention_artifact(expected.checksum, expected=expected) as staged:
            staging_entered.set()
            assert not rotation_finished.wait(timeout=0.1)
            staged.restore()
        future.result(timeout=5)
    assert rotation_finished.is_set()
    assert vault.read(artifact) == b"rotation race"
