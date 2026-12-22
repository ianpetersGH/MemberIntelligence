"""Encrypted raw-artifact vault (Architecture B.4, Tech §9).

The vault is deliberately small: filenames retain the content digest needed for immutable
idempotency, while file *contents* are Fernet tokens.  There is no plaintext compatibility
mode for reads.  Existing plaintext artifacts must be migrated explicitly with
``mip vault encrypt`` before a consumer may read them.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, RLock
from typing import Any
from uuid import uuid4

try:
    import fcntl
except ImportError:  # pragma: no cover - production vault maintenance is POSIX-only.
    fcntl = None  # type: ignore[assignment]

from cryptography.fernet import Fernet, InvalidToken

#: Environment variable holding the active Fernet key.  It is intentionally not config:
#: versioned configuration is not a secret store.
VAULT_KEY_ENV = "MIP_VAULT_KEY"

#: The sole supported staging name for the attended key-rotation procedure. Keeping the
#: environment surface explicit is also a guard against a typo selecting an unrelated secret.
VAULT_NEXT_KEY_ENV = "MIP_VAULT_KEY_NEXT"

#: Fernet v1 tokens are URL-safe base64 and start with the encoded 0x80 version byte.
#: This is only a *classification* guard.  A token-looking file is always decrypted to
#: prove it belongs to the supplied key; it is never silently double-encrypted.
FERNET_TOKEN_PREFIX = b"gAAAA"

#: Enough of the digest to make collisions a non-problem while keeping paths readable.
_DIGEST_CHARS = 12

# Rotation never makes these files part of the ordinary artifact inventory. They are encrypted
# current-key recovery copies retained only if a filesystem failure defeats automatic rollback.
_ROTATION_STAGING_PREFIX = ".mip-vault-rotation-"
_OPERATION_LOCK_NAME = ".mip-vault-operation.lock"
_CURRENT_KEY_SENTINEL_NAME = ".mip-vault-current-key-sentinel"
_CURRENT_KEY_SENTINEL_PAYLOAD = b"mip-vault-current-key-sentinel-v1"

# ``flock`` serializes independent processes. The in-process lock also serializes threads:
# advisory locks held by one process alone do not provide that guarantee on every platform.
_OPERATION_LOCK_GUARD = Lock()
_OPERATION_LOCKS: dict[tuple[int, int], Any] = {}


class VaultKeyError(RuntimeError):
    """Raised when a vault operation cannot authenticate encrypted material."""


class VaultPlaintextError(RuntimeError):
    """Raised when a reader encounters an artifact not yet migrated to encryption."""


@dataclass(frozen=True)
class VaultMaintenanceRoot:
    """One no-follow, descriptor-anchored vault root held for a maintenance action."""

    path: Path
    fd: int
    device: int
    inode: int


@dataclass(frozen=True)
class VaultMigrationReport:
    encrypted: int = 0
    already_encrypted: int = 0


@dataclass(frozen=True)
class VaultRotationReport:
    rotated: int = 0


@dataclass(frozen=True)
class _VaultRotationArtifact:
    path: Path
    original: bytes
    staged: Path
    backup: Path


@dataclass
class VaultStagedDeletion:
    """A reversible rename used while a DB provenance tombstone commits."""

    original: Path
    staged: Path

    def commit(self) -> None:
        self.staged.unlink()

    def restore(self) -> None:
        if self.staged.exists():
            os.replace(self.staged, self.original)


def is_fernet_token(payload: bytes) -> bool:
    """Return whether ``payload`` looks like a Fernet v1 token.

    The migration command first uses this recognizable prefix, then attempts decryption.
    A prefix match that cannot decrypt is an error (wrong key or corruption), never a
    reason to encrypt ciphertext again.
    """

    return payload.startswith(FERNET_TOKEN_PREFIX)


class Vault:
    """An immutable, dated, owner-only encrypted file store rooted at ``root``."""

    def __init__(self, root: str | Path, *, key: str | bytes | None = None) -> None:
        self.root = Path(root)
        self._key = key

    def _fernet(self, *, key: str | bytes | None = None, env_name: str = VAULT_KEY_ENV) -> Fernet:
        raw = key if key is not None else self._key
        if raw is None:
            if env_name == VAULT_KEY_ENV:
                raw = os.getenv(VAULT_KEY_ENV)
            elif env_name == VAULT_NEXT_KEY_ENV:
                raw = os.getenv(VAULT_NEXT_KEY_ENV)
            else:
                raise VaultKeyError(
                    f"unsupported vault key environment {env_name!r}; use {VAULT_NEXT_KEY_ENV}"
                )
        if raw is None or raw == "":
            raise VaultKeyError(
                f"no vault key: set {env_name}; vault writes and encrypted reads fail closed"
            )
        encoded = raw.encode("ascii") if isinstance(raw, str) else raw
        try:
            return Fernet(encoded)
        except (TypeError, ValueError) as exc:
            raise VaultKeyError(f"invalid Fernet key in {env_name}") from exc

    def _secure_directory(self, directory: Path) -> None:
        """Create every vault directory with owner-only permissions.

        We set the mode at creation time rather than relying on the process umask. Existing
        vault directories are tightened as part of a security operation, too.
        """

        root = self.root.resolve()
        target = directory.resolve()
        try:
            relative = target.relative_to(root)
        except ValueError as exc:
            raise ValueError("vault artifact path escapes the vault root") from exc
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        current = root
        for part in relative.parts:
            current = current / part
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                if not current.is_dir():
                    raise
            os.chmod(current, 0o700)

    @staticmethod
    def _write_owner_only(path: Path, payload: bytes) -> None:
        """Create and durably flush a new vault file at owner-only mode."""

        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            raise

    def _replace_owner_only(self, path: Path, payload: bytes) -> None:
        """Durably land bytes by temp/fsync/atomic-rename/directory-fsync."""

        temporary = path.with_name(f".{path.name}.mip-vault-tmp-{uuid4().hex}")
        self._write_owner_only(temporary, payload)
        try:
            os.replace(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _publish_owner_only(directory_fd: int, name: str, payload: bytes) -> None:
        """Publish relative to an authenticated directory FD without following path races."""

        temporary = f".{name}.mip-vault-tmp-{uuid4().hex}"
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(
                temporary,
                name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
            os.unlink(temporary, dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass

    def _artifact_directory_fd(self, source_id: str, stamp: str) -> tuple[Path, int]:
        """Open/create controlled components and retain the final directory identity."""

        if source_id in {"", ".", ".."} or "/" in source_id or "\0" in source_id:
            raise ValueError("source_id must be one safe vault path component")
        root = self.root.resolve()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        current_fd = os.open(root, flags)
        try:
            for component in (source_id, stamp):
                try:
                    os.mkdir(component, mode=0o700, dir_fd=current_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(component, flags, dir_fd=current_fd)
                os.fchmod(next_fd, 0o700)
                os.close(current_fd)
                current_fd = next_fd
            return root / source_id / stamp, current_fd
        except BaseException:
            os.close(current_fd)
            raise

    def _contained_artifact_path(self, path: str | Path) -> Path:
        """Resolve a vault artifact path and refuse paths outside this vault root."""

        candidate = Path(path).resolve()
        root = self.root.resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("vault artifact path escapes the vault root") from exc
        return candidate

    def _artifact_paths(self) -> list[Path]:
        """Return user artifacts, deliberately excluding private rotation recovery files."""

        if not self.root.exists():
            return []
        return sorted(
            item
            for item in self.root.rglob("*")
            if item.is_file()
            and not self._is_internal_artifact(item)
            # This tracked documentation is not a vault artifact.
            and item != self.root / "database_snapshots" / "README.md"
        )

    def _open_maintenance_root(self) -> VaultMaintenanceRoot:
        """Create/open the configured root without resolving or chmodding symlinks.

        The returned descriptor is the maintenance authority: callers must traverse
        from it rather than reopen ``self.root`` after the lock is acquired.  This
        prevents a root pathname replacement from redirecting a retention action.
        """

        if not hasattr(os, "O_NOFOLLOW"):
            raise VaultKeyError("vault maintenance requires no-follow directory descriptors")
        root = self.root.absolute()
        try:
            configured = root.lstat()
        except FileNotFoundError:
            configured = None
        if configured is not None and stat.S_ISLNK(configured.st_mode):
            raise VaultKeyError("vault root must not be a symlink")
        if root == Path(root.anchor):
            raise VaultKeyError("vault root must not be the filesystem root")

        # System-managed ancestors may legitimately be aliases (macOS maps /var
        # beneath /private/var). Resolve the nearest existing ancestor only, then
        # create every missing configured-parent component by descriptor. A path
        # operation must never fill a newly substituted parent with a vault root.
        missing_parent_components: list[str] = []
        existing_ancestor = root.parent
        while True:
            try:
                existing_ancestor.lstat()
            except FileNotFoundError:
                if existing_ancestor == existing_ancestor.parent:
                    raise VaultKeyError("vault root has no existing parent") from None
                missing_parent_components.append(existing_ancestor.name)
                existing_ancestor = existing_ancestor.parent
            else:
                break
        existing_ancestor_before = existing_ancestor.lstat()
        parent = existing_ancestor.resolve(strict=True)
        existing_ancestor_after = existing_ancestor.lstat()
        if (
            existing_ancestor_after.st_dev,
            existing_ancestor_after.st_ino,
            existing_ancestor_after.st_mode,
        ) != (
            existing_ancestor_before.st_dev,
            existing_ancestor_before.st_ino,
            existing_ancestor_before.st_mode,
        ):
            raise VaultKeyError("vault root parent changed during maintenance lock acquisition")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
        parent_before = parent.lstat()
        if not stat.S_ISDIR(parent_before.st_mode):
            raise VaultKeyError("vault root parent must be a directory")
        current_fd = os.open(parent, flags)
        try:
            parent_opened = os.fstat(current_fd)
            if (
                parent_opened.st_dev,
                parent_opened.st_ino,
                parent_opened.st_mode,
            ) != (
                parent_before.st_dev,
                parent_before.st_ino,
                parent_before.st_mode,
            ):
                raise VaultKeyError("vault root parent changed during maintenance lock acquisition")
            for component in reversed(missing_parent_components):
                try:
                    os.mkdir(component, mode=0o700, dir_fd=current_fd)
                except FileExistsError:
                    raise VaultKeyError(
                        "vault root parent changed during maintenance lock acquisition"
                    ) from None
                component_before = os.stat(component, dir_fd=current_fd, follow_symlinks=False)
                if not stat.S_ISDIR(component_before.st_mode):
                    raise VaultKeyError(
                        "vault root parent changed during maintenance lock acquisition"
                    )
                next_fd = os.open(component, flags, dir_fd=current_fd)
                try:
                    component_opened = os.fstat(next_fd)
                    if (
                        component_opened.st_dev,
                        component_opened.st_ino,
                        component_opened.st_mode,
                    ) != (
                        component_before.st_dev,
                        component_before.st_ino,
                        component_before.st_mode,
                    ):
                        raise VaultKeyError(
                            "vault root parent changed during maintenance lock acquisition"
                        )
                    os.fchmod(next_fd, 0o700)
                except BaseException:
                    os.close(next_fd)
                    raise
                os.close(current_fd)
                current_fd = next_fd
                parent = parent / component
            root_name = root.name
            try:
                os.mkdir(root_name, mode=0o700, dir_fd=current_fd)
            except FileExistsError:
                if configured is None:
                    raise VaultKeyError(
                        "vault root changed during maintenance lock acquisition"
                    ) from None
            next_fd = os.open(root_name, flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
            observed = os.fstat(current_fd)
            if configured is not None and (observed.st_dev, observed.st_ino) != (
                configured.st_dev,
                configured.st_ino,
            ):
                raise VaultKeyError("vault root changed during maintenance lock acquisition")
            os.fchmod(current_fd, 0o700)
            return VaultMaintenanceRoot(
                path=parent / root_name,
                fd=current_fd,
                device=observed.st_dev,
                inode=observed.st_ino,
            )
        except BaseException:
            os.close(current_fd)
            raise

    @staticmethod
    def _is_internal_artifact(path: Path) -> bool:
        """Keep private maintenance metadata out of the user-artifact inventory."""

        return (
            path.name == _OPERATION_LOCK_NAME
            or path.name == _CURRENT_KEY_SENTINEL_NAME
            or path.name.startswith(_ROTATION_STAGING_PREFIX)
            or ".mip-retention-" in path.name
            or ".mip-vault-tmp-" in path.name
        )

    @contextmanager
    def maintenance_lock(self) -> Iterator[VaultMaintenanceRoot]:
        """Serialize retention's stage/tombstone/commit sequence with key rotation.

        The lock is rooted in the vault instead of process memory, so independently invoked
        operator commands cannot replace an artifact while retention has hidden it pending a
        durable database decision. It intentionally guards the whole vault: rotation touches
        every artifact and partial per-path locking would permit an incomplete inventory.
        """

        if fcntl is None:
            raise VaultKeyError("vault maintenance requires POSIX advisory file locking")
        root = self._open_maintenance_root()
        try:
            with _OPERATION_LOCK_GUARD:
                local_lock = _OPERATION_LOCKS.setdefault((root.device, root.inode), RLock())
            with local_lock:
                fd = os.open(
                    _OPERATION_LOCK_NAME,
                    os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=root.fd,
                )
                try:
                    os.fchmod(fd, 0o600)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    yield root
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
        finally:
            os.close(root.fd)

    def _validate_or_initialize_current_key_sentinel(self, fernet: Fernet) -> Path:
        """Authenticate the durable current-key sentinel while the maintenance lock is held.

        The sentinel is an owner-only Fernet token, not key-version metadata or a key
        fingerprint: it proves that a writer possesses the one currently authorized key
        without storing any key material. Legacy roots acquire it only after every existing
        encrypted artifact accepts the supplied key, preventing a stale process from claiming
        a sentinel-less vault that a prior rotation already moved to another key.
        """

        sentinel = self.root.resolve() / _CURRENT_KEY_SENTINEL_NAME
        if sentinel.exists():
            payload = sentinel.read_bytes()
            if not is_fernet_token(payload):
                raise VaultKeyError("vault current-key sentinel is not encrypted")
            try:
                validated = fernet.decrypt(payload)
            except InvalidToken as exc:
                raise VaultKeyError("configured vault key is not the active vault key") from exc
            if validated != _CURRENT_KEY_SENTINEL_PAYLOAD:
                raise VaultKeyError("vault current-key sentinel is invalid")
            os.chmod(sentinel, 0o600)
            return sentinel

        for path in self._artifact_paths():
            payload = path.read_bytes()
            if not is_fernet_token(payload):
                continue
            try:
                fernet.decrypt(payload)
            except InvalidToken as exc:
                raise VaultKeyError(
                    "configured vault key cannot establish the active vault key"
                ) from exc
        self._write_owner_only(sentinel, fernet.encrypt(_CURRENT_KEY_SENTINEL_PAYLOAD))
        return sentinel

    @staticmethod
    def _rotation_path(path: Path, *, phase: str, operation: str) -> Path:
        return path.with_name(f"{_ROTATION_STAGING_PREFIX}{phase}-{operation}-{path.name}")

    @staticmethod
    def _remove_if_present(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def store(
        self,
        payload: bytes,
        *,
        source_id: str,
        filename: str,
        at: datetime | None = None,
    ) -> str:
        """Encrypt and land ``payload`` before it can be parsed.

        A missing key refuses *before* checking idempotency: all attempted vault writes
        require an explicitly configured key, including a duplicate write.
        """

        fernet = self._fernet()
        with self.maintenance_lock():
            self._validate_or_initialize_current_key_sentinel(fernet)
            stamp = (at or datetime.now(tz=UTC)).date().isoformat()
            digest = hashlib.sha256(payload).hexdigest()[:_DIGEST_CHARS]
            suffix = Path(filename).suffix.casefold()
            if suffix not in {".csv", ".json", ".ndjson", ".enc"}:
                suffix = ".artifact"
            target_name = f"{digest}{suffix}"
            directory, directory_fd = self._artifact_directory_fd(source_id, stamp)
            target = directory / target_name
            try:
                try:
                    target_stat = os.stat(target_name, dir_fd=directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    target_stat = None
                if target_stat is not None and stat.S_ISLNK(target_stat.st_mode):
                    raise VaultKeyError("vault artifact destination must not be a symlink")
                if target_stat is not None:
                    existing_fd = os.open(
                        target_name,
                        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=directory_fd,
                    )
                    with os.fdopen(existing_fd, "rb") as stream:
                        existing = stream.read()
                        os.fchmod(stream.fileno(), 0o600)
                else:
                    existing = None
                if existing is not None:
                    if not is_fernet_token(existing):
                        raise VaultPlaintextError(
                            f"existing vault artifact {target} is plaintext; run `mip vault encrypt`"
                        )
                    try:
                        decrypted = fernet.decrypt(existing)
                    except InvalidToken as exc:
                        raise VaultKeyError(
                            f"existing vault artifact {target} cannot be decrypted with the configured key"
                        ) from exc
                    if decrypted != payload:
                        raise VaultKeyError(
                            f"existing vault artifact {target} does not match its immutable content digest"
                        )
                else:
                    self._publish_owner_only(directory_fd, target_name, fernet.encrypt(payload))
                directory_stat = os.stat(directory, follow_symlinks=False)
                opened_stat = os.fstat(directory_fd)
                if (directory_stat.st_dev, directory_stat.st_ino) != (
                    opened_stat.st_dev,
                    opened_stat.st_ino,
                ):
                    if existing is None:
                        os.unlink(target_name, dir_fd=directory_fd)
                        os.fsync(directory_fd)
                    raise VaultKeyError("vault directory changed during artifact publication")
            finally:
                os.close(directory_fd)
            return str(target)

    def read(self, path: str | Path) -> bytes:
        """Authenticate and decrypt one encrypted vault artifact.

        A token is never returned as content: absent/wrong keys and tampering raise a
        redacted :class:`VaultKeyError`. Plaintext artifacts are also refused so an
        operator must consciously run the one-shot migration.
        """

        payload = self._contained_artifact_path(path).read_bytes()
        if not is_fernet_token(payload):
            raise VaultPlaintextError(
                "vault artifact is plaintext; run `mip vault encrypt` before reading it"
            )
        try:
            return self._fernet().decrypt(payload)
        except InvalidToken as exc:
            raise VaultKeyError(
                "vault artifact cannot be decrypted with the configured key"
            ) from exc

    def store_file(self, path: str | Path, *, source_id: str, at: datetime | None = None) -> str:
        source = Path(path)
        return self.store(source.read_bytes(), source_id=source_id, filename=source.name, at=at)

    def batch_path(self, source_id: str, at: datetime | None = None) -> str:
        stamp = (at or datetime.now(tz=UTC)).date().isoformat()
        return str(self.root / source_id / stamp)

    def encrypt_existing(self) -> VaultMigrationReport:
        """Encrypt every existing plaintext artifact in place, exactly once."""

        fernet = self._fernet()
        with self.maintenance_lock():
            self._validate_or_initialize_current_key_sentinel(fernet)
            return self._encrypt_existing_locked(fernet)

    def _encrypt_existing_locked(self, fernet: Fernet) -> VaultMigrationReport:
        """Migrate artifacts after the current key has been authenticated."""

        self._secure_directory(self.root)
        encrypted = already = 0
        for path in self._artifact_paths():
            payload = path.read_bytes()
            if is_fernet_token(payload):
                try:
                    fernet.decrypt(payload)
                except InvalidToken as exc:
                    raise VaultKeyError(
                        f"vault artifact {path} cannot be decrypted with the configured key"
                    ) from exc
                os.chmod(path, 0o600)
                already += 1
                continue
            self._secure_directory(path.parent)
            self._replace_owner_only(path, fernet.encrypt(payload))
            encrypted += 1
        return VaultMigrationReport(encrypted=encrypted, already_encrypted=already)

    def rotate(self, *, new_key_env: str) -> VaultRotationReport:
        """Re-encrypt all files with the key named by ``new_key_env`` safely.

        Every artifact is first authenticated with the current key before *any* path is
        replaced. New ciphertext is staged before the first replacement, and each original
        encrypted token has a same-directory recovery copy while the commit runs. A failed
        commit automatically restores prior paths; an exceptionally failed rollback leaves
        encrypted current-key recovery files rather than a mixed vault with no recovery route.
        """

        current = self._fernet()
        replacement = self._fernet(env_name=new_key_env)
        with self.maintenance_lock():
            return self._rotate_locked(current=current, replacement=replacement)

    def _rotate_locked(self, *, current: Fernet, replacement: Fernet) -> VaultRotationReport:
        """Rotate after :meth:`maintenance_lock` has frozen the artifact inventory."""

        self._secure_directory(self.root)
        sentinel = self._validate_or_initialize_current_key_sentinel(current)
        preflight: list[tuple[Path, bytes, bytes]] = []
        for path in self._artifact_paths():
            payload = path.read_bytes()
            if not is_fernet_token(payload):
                raise VaultPlaintextError(
                    f"vault artifact {path} is plaintext; run `mip vault encrypt` before rotation"
                )
            try:
                plain = current.decrypt(payload)
            except InvalidToken as exc:
                raise VaultKeyError(
                    f"vault artifact {path} cannot be decrypted with the configured key"
                ) from exc
            preflight.append((path, payload, plain))

        rotated = len(preflight)
        preflight.append((sentinel, sentinel.read_bytes(), _CURRENT_KEY_SENTINEL_PAYLOAD))

        operation = uuid4().hex
        artifacts: list[_VaultRotationArtifact] = []
        try:
            for path, original, plain in preflight:
                self._secure_directory(path.parent)
                staged = self._rotation_path(path, phase="new", operation=operation)
                backup = self._rotation_path(path, phase="backup", operation=operation)
                self._write_owner_only(staged, replacement.encrypt(plain))
                artifacts.append(
                    _VaultRotationArtifact(
                        path=path, original=original, staged=staged, backup=backup
                    )
                )
        except BaseException:
            for artifact in artifacts:
                self._remove_if_present(artifact.staged)
            raise

        switched: list[_VaultRotationArtifact] = []
        try:
            for artifact in artifacts:
                self._write_owner_only(artifact.backup, artifact.original)
                os.replace(artifact.staged, artifact.path)
                switched.append(artifact)
        except BaseException as exc:
            rollback_failed = False
            for artifact in reversed(switched):
                try:
                    os.replace(artifact.backup, artifact.path)
                except OSError:
                    rollback_failed = True
            if rollback_failed:
                raise VaultKeyError(
                    "vault rotation failed and automatic rollback was incomplete; "
                    f"encrypted recovery files remain for operation {operation}"
                ) from exc
            for artifact in artifacts:
                self._remove_if_present(artifact.staged)
                self._remove_if_present(artifact.backup)
            raise

        for artifact in artifacts:
            self._remove_if_present(artifact.backup)
        return VaultRotationReport(rotated=rotated)

    def expired_paths(self, *, before: datetime) -> list[Path]:
        """List paths by age for reporting; age alone is never disposal eligibility."""

        return [
            path
            for path in self._artifact_paths()
            if datetime.fromtimestamp(path.stat().st_mtime, tz=UTC) < before
        ]

    def delete(self, path: str | Path) -> None:
        """Delete one known artifact only after the caller chose ``--apply``.

        The path must remain inside the configured vault root. A missing file is an
        inconsistency, not an idempotent success: the caller must record a redacted health
        failure instead of pretending it tombstoned a real artifact.
        """

        candidate = self._contained_artifact_path(path)
        if not candidate.is_file():
            raise FileNotFoundError(f"vault artifact is missing: {candidate}")
        candidate.unlink()

    def stage_delete(self, path: str | Path) -> VaultStagedDeletion:
        """Hide one referenced artifact until its database tombstone succeeds.

        A failed database update restores the original name, so retention never leaves a
        provenance row pointing at a deleted artifact solely because the second half of
        the operation failed. Unreferenced files use :meth:`delete` directly because no
        database tombstone exists for them.
        """

        candidate = self._contained_artifact_path(path)
        if not candidate.is_file():
            raise FileNotFoundError(f"vault artifact is missing: {candidate}")
        staged = candidate.with_name(f".{candidate.name}.mip-retention-{uuid4().hex}")
        os.replace(candidate, staged)
        return VaultStagedDeletion(original=candidate, staged=staged)


__all__ = [
    "FERNET_TOKEN_PREFIX",
    "VAULT_KEY_ENV",
    "VAULT_NEXT_KEY_ENV",
    "Vault",
    "VaultKeyError",
    "VaultMaintenanceRoot",
    "VaultMigrationReport",
    "VaultPlaintextError",
    "VaultRotationReport",
    "VaultStagedDeletion",
    "is_fernet_token",
]
