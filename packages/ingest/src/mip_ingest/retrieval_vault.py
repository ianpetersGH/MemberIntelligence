"""Encrypted raw-artifact sink for retrieval captures (issue #465 G1).

``mip_retrieval`` may not import ``mip_ingest``; this ingest-owned adapter exposes the
vault behind the contracts :class:`~mip_contracts.retrieval.RawArtifactSink` protocol so
later orchestration can inject it by entry-point string
``mip_ingest.retrieval_vault:RetrievalVaultSink`` without an ingest import in the
retrieval package.

Storage model
    Each capture is sealed into a canonical record
    (``RAW_ARTIFACT_RECORD_SCHEMA`` + ``media_type`` + ``envelope`` + base64 body) and
    encrypted with the existing :class:`~mip_ingest.vault.Vault` before any bytes land.
    The content address is ``sha256(canonical record)[:12]`` and deliberately excludes
    ``kind`` and ``call_id``: the landed conformance suite requires identical bodies to
    produce identical receipt checksums regardless of capture kind, and Fernet tokens
    are randomized per encryption — so identical content must resolve to one stored
    file. ``kind`` and ``call_id`` live in the receipt's ``artifact_id``
    (``<kind>:<call_id>:<content12>``), never in a path component a caller controls.

Checksum semantics
    ``RawArtifactReceipt.checksum`` is the SHA-256 of the stored *ciphertext* file,
    exactly as the C3 contract documents — verifiable without holding the key.
    ``byte_size`` is the plaintext body length, as the C4 conformance suite pins.
    The content address in ``artifact_id`` is a different quantity (plaintext record
    digest) and is an identifier, not the contract checksum.

Namespace and D4 handoff
    Artifacts land only under the ``RETRIEVAL_RAW_NAMESPACE`` prefix inside a dedicated
    vault root (``RETRIEVAL_VAULT_ROOT_ENV``, or the constructor argument). The
    territorial-deed retention sweep walks the ingest root's provenance-referenced
    artifacts; retrieval captures must never be classified by it. D4 will add
    retrieval reference tracking and its own deletion/tombstone policy against this
    namespace; G1 only guarantees the prefix and root isolation.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from cryptography.fernet import InvalidToken

from mip_contracts.retrieval import (
    RawArtifactKind,
    RawArtifactPayload,
    RawArtifactReceipt,
    RetrievalError,
)
from mip_contracts.retrieval_retention import (
    RETRIEVAL_ADMITTED_NAMESPACE,
    RETRIEVAL_RAW_NAMESPACE,
    RETRIEVAL_VAULT_NAMESPACES,
    RetrievalRetentionStore,
    is_retrieval_vault_path,
)

from .vault import Vault, VaultKeyError, VaultMaintenanceRoot, VaultPlaintextError, is_fernet_token

#: Environment variable holding the dedicated retrieval vault root. Versioned
#: configuration is not a secret store, so only the root is env-sourced; the Fernet
#: key stays with the Vault's own ``MIP_VAULT_KEY`` handling (an explicit distinct
#: key may be passed via the constructor).
RETRIEVAL_VAULT_ROOT_ENV = "MIP_RETRIEVAL_VAULT_ROOT"

#: The only directory prefix this sink ever creates inside its vault root. D4's
#: reference tracking and tombstone policy key on this namespace.
#: Schema tag sealing the canonical record format.
RAW_ARTIFACT_RECORD_SCHEMA = "mip.retrieval.raw-artifact-v1"

#: The vault's dated layout is a capture-log concept; a content-addressed store is
#: dateless. Pinning the stamp keeps identical content on exactly one path forever.
RETRIEVAL_VAULT_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: Content-address length in the on-disk filename and the ``artifact_id`` tail,
#: aligned with the Vault's own digest width.
_CONTENT_ADDRESS_CHARS = 12

_ARTIFACT_SUFFIX = ".enc"

# Call IDs become receipt metadata only, but they are validated as single safe path
# components anyway so no future path use can inherit an unsafe value.
_CALL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class RetrievalRawSinkError(RetrievalError):
    """The retrieval raw sink refused an operation.

    Messages carry only static, redacted diagnostics — never payload bodies, keys,
    headers, or contact details.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(f"retrieval raw sink: {detail}")
        self.detail = detail


@dataclass(frozen=True)
class RetrievalVaultArtifactMetadata:
    """Path-free metadata used to join vault inventory to store references."""

    checksum: str
    modified_at: datetime
    namespace: str
    device: int
    inode: int
    mode: int
    link_count: int
    byte_size: int
    modified_ns: int
    root_device: int
    root_inode: int


@dataclass
class _RetrievalStagedDeletion:
    """One descriptor-verified retention rename, retained across the DB boundary."""

    sink: RetrievalVaultSink
    original: Path
    staged: Path
    metadata: RetrievalVaultArtifactMetadata
    root: VaultMaintenanceRoot
    _tombstone_durable: bool = False

    def mark_tombstone_durable(self) -> None:
        """Prevent exception cleanup from restoring a file after a committed tombstone."""

        self._tombstone_durable = True

    def commit(self) -> None:
        self.sink._finalize_staged_retention_artifact(self)

    def restore(self) -> None:
        self.sink._restore_staged_retention_artifact(self)


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _validated_call_id(call_id: str) -> str:
    if not isinstance(call_id, str) or not _CALL_ID_PATTERN.fullmatch(call_id):
        raise RetrievalRawSinkError(
            "call_id must be 1-128 ASCII letters, digits, dot, underscore, or hyphen, "
            "starting with a letter or digit"
        )
    return call_id


def _canonical_record(payload: RawArtifactPayload) -> bytes:
    """Seal the payload into the deterministic plaintext record that gets encrypted.

    ``kind`` and ``call_id`` are deliberately excluded: the content address must be
    identical for identical bodies regardless of capture kind (landed conformance
    contract), and both live in the receipt instead.
    """

    record = {
        "schema": RAW_ARTIFACT_RECORD_SCHEMA,
        "media_type": payload.media_type,
        "envelope": payload.envelope,
        "body_b64": base64.b64encode(payload.body).decode("ascii"),
    }
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")


class RetrievalVaultSink:
    """Store retrieval raw captures encrypted and immutable, returning receipts.

    All key handling, owner-only permissions, locking, symlink defense, and
    conflict refusal are the existing Vault's; this adapter only seals the record,
    derives the content address, and assembles the receipt. It never writes
    plaintext: the only bytes ever handed to disk are Fernet tokens.
    """

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        key: str | bytes | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if root is None:
            root = os.getenv(RETRIEVAL_VAULT_ROOT_ENV)
        if root is None or not str(root).strip():
            raise RetrievalRawSinkError(
                f"a dedicated vault root is required: pass root or set {RETRIEVAL_VAULT_ROOT_ENV}"
            )
        self._vault = Vault(root, key=key)
        self._now = now or _utc_now

    def _authenticated_ciphertext(self, target: str | Path, expected: bytes) -> bytes:
        """Read one published token without following paths that changed after publication.

        ``Vault.store`` returns after releasing its publication lock. Reopening that return
        value through ``Path.read_bytes`` would follow a symlink installed in the gap. Walk
        from the authenticated vault root through no-follow directory descriptors instead,
        retain the artifact inode while reading, and prove both its pathname identity and
        decrypted content before allowing its ciphertext checksum into a receipt.
        """

        # Do not resolve here: resolving would silently follow a replacement of the
        # configured vault root before ``O_NOFOLLOW`` has a chance to reject it.
        # Every component is instead opened relative to the no-follow root descriptor.
        root = self._vault.root.absolute()
        candidate = Path(target)
        try:
            relative = candidate.relative_to(root)
        except ValueError as exc:
            raise RetrievalRawSinkError("stored raw artifact escaped the vault root") from exc
        if not relative.parts:
            raise RetrievalRawSinkError("stored raw artifact path is invalid")

        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        directory_fd = os.open(root, directory_flags)
        try:
            for component in relative.parts[:-1]:
                next_fd = os.open(component, directory_flags, dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = next_fd

            name = relative.parts[-1]
            published = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISLNK(published.st_mode):
                raise RetrievalRawSinkError("stored raw artifact must not be a symlink")
            if not stat.S_ISREG(published.st_mode) or published.st_nlink != 1:
                raise RetrievalRawSinkError("stored raw artifact must be one regular file")

            artifact_fd = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_fd,
            )
            with os.fdopen(artifact_fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (published.st_dev, published.st_ino) != (opened.st_dev, opened.st_ino):
                    raise RetrievalRawSinkError("stored raw artifact changed before verification")
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                    raise RetrievalRawSinkError("stored raw artifact must remain one regular file")
                stored = stream.read()
                after_read = os.fstat(stream.fileno())

            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(after_read.st_mode) or after_read.st_nlink != 1:
                raise RetrievalRawSinkError("stored raw artifact changed during verification")
            if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
                raise RetrievalRawSinkError("stored raw artifact path changed during verification")
            stable_fields = (
                "st_dev",
                "st_ino",
                "st_mode",
                "st_nlink",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
            )
            if any(getattr(opened, field) != getattr(after_read, field) for field in stable_fields):
                raise RetrievalRawSinkError("stored raw artifact changed during verification")
            if any(getattr(opened, field) != getattr(current, field) for field in stable_fields):
                raise RetrievalRawSinkError("stored raw artifact path changed during verification")
        finally:
            os.close(directory_fd)

        if not is_fernet_token(stored):
            raise RetrievalRawSinkError("stored raw artifact is not encrypted")
        try:
            decrypted = self._vault._fernet().decrypt(stored)
        except InvalidToken as exc:
            raise RetrievalRawSinkError("stored raw artifact cannot be authenticated") from exc
        if decrypted != expected:
            raise RetrievalRawSinkError(
                "stored raw artifact does not match its immutable content digest"
            )
        return stored

    def put_raw_artifact(self, call_id: str, payload: RawArtifactPayload) -> RawArtifactReceipt:
        """Encrypt, store, and return the immutable receipt for one raw capture."""

        call = _validated_call_id(call_id)
        if not isinstance(payload, RawArtifactPayload):
            raise RetrievalRawSinkError("payload must be a RawArtifactPayload")
        canonical = _canonical_record(payload)
        content_id = hashlib.sha256(canonical).hexdigest()
        try:
            target = self._vault.store(
                canonical,
                source_id=RETRIEVAL_RAW_NAMESPACE,
                filename=f"{content_id[:_CONTENT_ADDRESS_CHARS]}{_ARTIFACT_SUFFIX}",
                at=RETRIEVAL_VAULT_EPOCH,
            )
        except (VaultKeyError, VaultPlaintextError) as exc:
            raise RetrievalRawSinkError(str(exc)) from exc
        try:
            # Reacquire the maintenance lock so key rotation and retention cannot change
            # the artifact while its descriptor identity and ciphertext are authenticated.
            with self._vault.maintenance_lock():
                stored = self._authenticated_ciphertext(target, canonical)
        except RetrievalRawSinkError:
            raise
        except (OSError, ValueError, VaultKeyError, VaultPlaintextError) as exc:
            raise RetrievalRawSinkError(
                "stored raw artifact failed authenticated verification"
            ) from exc
        return RawArtifactReceipt(
            artifact_id=f"{payload.kind.value}:{call}:{content_id[:_CONTENT_ADDRESS_CHARS]}",
            checksum=hashlib.sha256(stored).hexdigest(),
            byte_size=len(payload.body),
            created_at=self._now(),
        )

    def read_raw_artifact(self, artifact_id: str) -> RawArtifactPayload:
        """Authenticate and decode one content-addressed artifact for crash recovery."""

        if not isinstance(artifact_id, str):
            raise RetrievalRawSinkError("raw artifact identity is invalid")
        parts = artifact_id.split(":")
        if len(parts) != 3:
            raise RetrievalRawSinkError("raw artifact identity is invalid")
        kind_text, call_id, content_id = parts
        try:
            kind = RawArtifactKind(kind_text)
        except ValueError as exc:
            raise RetrievalRawSinkError("raw artifact kind is invalid") from exc
        _validated_call_id(call_id)
        if len(content_id) != _CONTENT_ADDRESS_CHARS or any(
            character not in "0123456789abcdef" for character in content_id
        ):
            raise RetrievalRawSinkError("raw artifact content address is invalid")
        path = (
            Path(self._vault.batch_path(RETRIEVAL_RAW_NAMESPACE, RETRIEVAL_VAULT_EPOCH))
            / f"{content_id}{_ARTIFACT_SUFFIX}"
        )
        try:
            canonical = self._vault.read(path)
            if hashlib.sha256(canonical).hexdigest()[:_CONTENT_ADDRESS_CHARS] != content_id:
                raise RetrievalRawSinkError("raw artifact content address does not match")
            document = json.loads(canonical.decode("utf-8"))
            if not isinstance(document, dict) or set(document) != {
                "schema",
                "media_type",
                "envelope",
                "body_b64",
            }:
                raise RetrievalRawSinkError("raw artifact record is invalid")
            if document["schema"] != RAW_ARTIFACT_RECORD_SCHEMA:
                raise RetrievalRawSinkError("raw artifact schema is invalid")
            body = base64.b64decode(document["body_b64"], validate=True)
            payload = RawArtifactPayload(
                kind=kind,
                media_type=document["media_type"],
                envelope=document["envelope"],
                body=body,
            )
            if _canonical_record(payload) != canonical:
                raise RetrievalRawSinkError("raw artifact record is not canonical")
            return payload
        except RetrievalRawSinkError:
            raise
        except Exception as exc:
            raise RetrievalRawSinkError("raw artifact could not be authenticated") from exc

    @staticmethod
    def _stable_artifact_fields(metadata: RetrievalVaultArtifactMetadata) -> tuple[int, ...]:
        return (
            metadata.device,
            metadata.inode,
            metadata.mode,
            metadata.link_count,
            metadata.byte_size,
            metadata.modified_ns,
        )

    @staticmethod
    def _stat_matches_metadata(
        observed: os.stat_result,
        metadata: RetrievalVaultArtifactMetadata,
    ) -> bool:
        return (
            stat.S_ISREG(observed.st_mode)
            and observed.st_nlink == 1
            and (
                observed.st_dev,
                observed.st_ino,
                observed.st_mode,
                observed.st_nlink,
                observed.st_size,
                observed.st_mtime_ns,
            )
            == RetrievalVaultSink._stable_artifact_fields(metadata)
        )

    def _authenticate_retention_payload(self, payload: bytes) -> str:
        """Authenticate a ciphertext without exposing its plaintext to retention."""

        if not is_fernet_token(payload):
            raise RetrievalRawSinkError("retrieval vault artifact is not encrypted")
        try:
            self._vault._fernet().decrypt(payload)
        except InvalidToken as exc:
            raise RetrievalRawSinkError("retrieval vault artifact cannot be authenticated") from exc
        return hashlib.sha256(payload).hexdigest()

    def _retention_files_locked(
        self,
        root: VaultMaintenanceRoot,
        *,
        include_staged: bool = False,
    ) -> dict[str, tuple[Path, RetrievalVaultArtifactMetadata]]:
        """Authenticate normal or crash-staged retrieval artifacts while maintenance is frozen."""

        inventory: dict[str, tuple[Path, RetrievalVaultArtifactMetadata]] = {}
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW

        def scan_directory(directory_fd: int, parts: tuple[str, ...], namespace: str) -> None:
            for name in sorted(os.listdir(directory_fd)):
                published = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISDIR(published.st_mode):
                    child_fd = os.open(name, directory_flags, dir_fd=directory_fd)
                    try:
                        scan_directory(child_fd, (*parts, name), namespace)
                    finally:
                        os.close(child_fd)
                    continue
                staged = ".mip-retention-" in name
                if (
                    name.startswith(".mip-vault-")
                    or ".mip-vault-tmp-" in name
                    or (staged != include_staged)
                ):
                    continue
                if (
                    (not staged and Path(name).suffix != _ARTIFACT_SUFFIX)
                    or not stat.S_ISREG(published.st_mode)
                    or published.st_nlink != 1
                ):
                    raise RetrievalRawSinkError(
                        "retrieval vault artifact must be one regular encrypted file"
                    )
                fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW,
                    dir_fd=directory_fd,
                )
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    payload = stream.read()
                    after = os.fstat(stream.fileno())
                stable = ("st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns")
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1
                    or any(getattr(opened, field) != getattr(after, field) for field in stable)
                    or any(getattr(opened, field) != getattr(published, field) for field in stable)
                ):
                    raise RetrievalRawSinkError("retrieval vault artifact changed during scan")
                checksum = self._authenticate_retention_payload(payload)
                if checksum in inventory:
                    raise RetrievalRawSinkError(
                        "retrieval vault contains duplicate physical artifact identity"
                    )
                metadata = RetrievalVaultArtifactMetadata(
                    checksum=checksum,
                    modified_at=datetime.fromtimestamp(opened.st_mtime, tz=UTC),
                    namespace=namespace,
                    device=opened.st_dev,
                    inode=opened.st_ino,
                    mode=opened.st_mode,
                    link_count=opened.st_nlink,
                    byte_size=opened.st_size,
                    modified_ns=opened.st_mtime_ns,
                    root_device=root.device,
                    root_inode=root.inode,
                )
                inventory[checksum] = (root.path.joinpath(*parts, name), metadata)

        for namespace in sorted(RETRIEVAL_VAULT_NAMESPACES):
            try:
                namespace_stat = os.stat(namespace, dir_fd=root.fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(namespace_stat.st_mode):
                raise RetrievalRawSinkError("retrieval vault namespace must be a directory")
            try:
                namespace_fd = os.open(namespace, directory_flags, dir_fd=root.fd)
            except FileNotFoundError:
                continue
            try:
                scan_directory(namespace_fd, (namespace,), namespace)
            finally:
                os.close(namespace_fd)
        return inventory

    def retention_inventory(self) -> tuple[RetrievalVaultArtifactMetadata, ...]:
        """Return path-free retrieval artifacts in deterministic checksum order."""

        try:
            with self._vault.maintenance_lock() as root:
                inventory = self._retention_files_locked(root)
        except RetrievalRawSinkError:
            raise
        except (OSError, VaultKeyError) as exc:
            raise RetrievalRawSinkError("retrieval vault inventory failed") from exc
        return tuple(inventory[checksum][1] for checksum in sorted(inventory))

    def _open_retention_parent(self, root: VaultMaintenanceRoot, path: Path) -> tuple[int, str]:
        """Open an artifact parent through no-follow directory descriptors."""

        try:
            relative = path.absolute().relative_to(root.path)
        except ValueError as exc:
            raise RetrievalRawSinkError("retention artifact escaped the vault root") from exc
        if len(relative.parts) < 2:
            raise RetrievalRawSinkError("retention artifact path is invalid")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
        directory_fd = os.dup(root.fd)
        try:
            for component in relative.parts[:-1]:
                next_fd = os.open(component, flags, dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = next_fd
        except BaseException:
            os.close(directory_fd)
            raise
        return directory_fd, relative.parts[-1]

    def _verify_retention_name(
        self,
        directory_fd: int,
        name: str,
        metadata: RetrievalVaultArtifactMetadata,
    ) -> None:
        """Prove one directory entry still names the exact authenticated scan result."""

        published = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if not self._stat_matches_metadata(published, metadata):
            raise RetrievalRawSinkError("retention artifact changed since authenticated scan")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
        try:
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not self._stat_matches_metadata(opened, metadata):
                    raise RetrievalRawSinkError("retention artifact changed before verification")
                payload = stream.read()
                after = os.fstat(stream.fileno())
        except BaseException:
            # ``fdopen`` owns the descriptor after success; only close an open failure.
            raise
        if not self._stat_matches_metadata(after, metadata):
            raise RetrievalRawSinkError("retention artifact changed during verification")
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if not self._stat_matches_metadata(current, metadata):
            raise RetrievalRawSinkError("retention artifact path changed during verification")
        if self._authenticate_retention_payload(payload) != metadata.checksum:
            raise RetrievalRawSinkError(
                "retention artifact checksum changed since authenticated scan"
            )

    def _stage_retention_artifact_locked(
        self,
        root: VaultMaintenanceRoot,
        path: Path,
        metadata: RetrievalVaultArtifactMetadata,
    ) -> _RetrievalStagedDeletion:
        """Atomically hide the exact scanned inode using only no-follow descriptors."""

        directory_fd, name = self._open_retention_parent(root, path)
        try:
            self._verify_retention_name(directory_fd, name, metadata)
            staged_name = f".{name}.mip-retention-{uuid4().hex}"
            os.rename(name, staged_name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            staged_stat = os.stat(staged_name, dir_fd=directory_fd, follow_symlinks=False)
            if not self._stat_matches_metadata(staged_stat, metadata):
                raise RetrievalRawSinkError("retention artifact changed during staging")
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return _RetrievalStagedDeletion(self, path, path.with_name(staged_name), metadata, root)

    def _finalize_staged_retention_artifact(self, staged: _RetrievalStagedDeletion) -> None:
        directory_fd, name = self._open_retention_parent(staged.root, staged.staged)
        try:
            self._verify_retention_name(directory_fd, name, staged.metadata)
            os.unlink(name, dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _restore_staged_retention_artifact(self, staged: _RetrievalStagedDeletion) -> None:
        directory_fd, name = self._open_retention_parent(staged.root, staged.staged)
        try:
            self._verify_retention_name(directory_fd, name, staged.metadata)
            try:
                os.stat(staged.original.name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise RetrievalRawSinkError(
                    "retention artifact original path is unexpectedly occupied"
                )
            os.rename(name, staged.original.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            restored = os.stat(staged.original.name, dir_fd=directory_fd, follow_symlinks=False)
            if not self._stat_matches_metadata(restored, staged.metadata):
                raise RetrievalRawSinkError("retention artifact changed during restoration")
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _original_path_for_staged_retention_artifact(path: Path) -> Path:
        """Recover the original basename from our deterministic hidden-stage convention."""

        prefix, marker, _operation = path.name.partition(".mip-retention-")
        if not marker or not prefix.startswith(".") or len(prefix) == 1:
            raise RetrievalRawSinkError("retrieval retention staging name is invalid")
        return path.with_name(prefix[1:])

    def reconcile_retention_staging(
        self,
        store: RetrievalRetentionStore,
        *,
        cutoff: datetime,
        tombstoned_at: datetime,
    ) -> tuple[int, int]:
        """Finalize committed hidden files or safely restore newly-live crash remnants.

        A process can die after the database transaction commits but before the final
        unlink.  Hidden staging files are therefore not ignored forever: a later apply
        sweep authenticates each ciphertext, replays the path-free tombstone operation,
        and either finalizes it or restores it if the current reference snapshot is live.
        """

        if cutoff.tzinfo is None or tombstoned_at.tzinfo is None:
            raise ValueError("retrieval retention reconciliation times must be timezone-aware")
        finalized = restored = 0
        try:
            with self._vault.maintenance_lock() as root:
                staged_inventory = self._retention_files_locked(root, include_staged=True)
                for checksum, (path, metadata) in sorted(staged_inventory.items()):
                    staged = _RetrievalStagedDeletion(
                        self,
                        self._original_path_for_staged_retention_artifact(path),
                        path,
                        metadata,
                        root,
                    )
                    candidates = store.retention_candidates(cutoff=cutoff)
                    expected = tuple(
                        sorted(
                            row.reference_key
                            for row in candidates.active_references
                            if row.checksum == checksum
                        )
                    )
                    try:
                        store.tombstone_retention_artifact(
                            checksum,
                            expected_reference_keys=expected,
                            cutoff=cutoff,
                            tombstoned_at=tombstoned_at,
                        )
                    except ValueError:
                        # A young/new live reference won after staging.  Restore the
                        # exact ciphertext rather than allowing a hidden dangling file.
                        staged.restore()
                        restored += 1
                    except BaseException:
                        # No tombstone was reported as durable, so ordinary store
                        # failures retain the existing reversible-stage semantics.
                        # A real process crash has no exception handler and remains
                        # hidden for this reconciliation path to inspect on retry.
                        staged.restore()
                        raise
                    else:
                        staged.mark_tombstone_durable()
                        staged.commit()
                        finalized += 1
        except RetrievalRawSinkError:
            raise
        except (OSError, VaultKeyError) as exc:
            raise RetrievalRawSinkError("retrieval retention reconciliation failed") from exc
        return finalized, restored

    @contextmanager
    def stage_retention_artifact(
        self,
        checksum: str,
        *,
        expected: RetrievalVaultArtifactMetadata,
    ) -> Iterator[_RetrievalStagedDeletion]:
        """Stage exactly the scanned ciphertext and restore only before DB tombstoning."""

        if (
            not isinstance(checksum, str)
            or len(checksum) != 64
            or any(character not in "0123456789abcdef" for character in checksum)
        ):
            raise RetrievalRawSinkError("retention checksum must be a SHA-256 digest")
        if expected.checksum != checksum:
            raise RetrievalRawSinkError("retention metadata does not bind the requested checksum")
        try:
            with self._vault.maintenance_lock() as root:
                inventory = self._retention_files_locked(root)
                selected = inventory.get(checksum)
                if selected is None or selected[1] != expected:
                    raise RetrievalRawSinkError(
                        "retention candidate changed before staged deletion"
                    )
                staged = self._stage_retention_artifact_locked(root, selected[0], selected[1])
                try:
                    yield staged
                except BaseException:
                    if not staged._tombstone_durable:
                        staged.restore()
                    raise
        except RetrievalRawSinkError:
            raise
        except (OSError, VaultKeyError) as exc:
            raise RetrievalRawSinkError("retrieval vault staged deletion failed") from exc


__all__ = [
    "RAW_ARTIFACT_RECORD_SCHEMA",
    "RETRIEVAL_ADMITTED_NAMESPACE",
    "RETRIEVAL_RAW_NAMESPACE",
    "RETRIEVAL_VAULT_EPOCH",
    "RETRIEVAL_VAULT_ROOT_ENV",
    "RETRIEVAL_VAULT_NAMESPACES",
    "RetrievalRawSinkError",
    "RetrievalVaultArtifactMetadata",
    "RetrievalVaultSink",
    "is_retrieval_vault_path",
]
