"""Phase 7.6 vault encryption, fail-closed key handling, and file modes."""

from __future__ import annotations

import io
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Event, Thread

import pytest
from cryptography.fernet import Fernet

from mip_ingest import vault as vault_module
from mip_ingest.vault import (
    VAULT_NEXT_KEY_ENV,
    Vault,
    VaultKeyError,
    VaultPlaintextError,
    is_fernet_token,
)
from mip_orchestrator.cli import main


def test_vault_write_produces_ciphertext_on_disk(tmp_path: Path) -> None:
    payload = b"DOB=1979-04-02; private note"
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())

    path = Path(vault.store(payload, source_id="test", filename="raw.txt"))

    assert path.read_bytes() != payload
    assert is_fernet_token(path.read_bytes())
    assert vault.read(path) == payload


def test_vault_store_supports_standard_temporary_directory_ancestors() -> None:
    """macOS may expose its system temporary directory through /var -> /private/var."""

    with tempfile.TemporaryDirectory() as temporary:
        vault = Vault(Path(temporary) / "vault", key=Fernet.generate_key())
        path = Path(vault.store(b"temporary-directory", source_id="test", filename="raw.txt"))

        assert vault.read(path) == b"temporary-directory"


def test_vault_write_without_key_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MIP_VAULT_KEY", raising=False)

    with pytest.raises(VaultKeyError, match="no vault key"):
        Vault(tmp_path / "vault").store(b"private", source_id="test", filename="raw.txt")


def test_vault_read_with_wrong_key_raises_not_returns_ciphertext(tmp_path: Path) -> None:
    writer = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = writer.store(b"private", source_id="test", filename="raw.txt")

    with pytest.raises(VaultKeyError, match="cannot be decrypted"):
        Vault(tmp_path / "vault", key=Fernet.generate_key()).read(path)


def test_vault_read_refuses_a_path_outside_its_root(tmp_path: Path) -> None:
    key = Fernet.generate_key()
    outside = tmp_path / "outside-vault-token"
    outside.write_bytes(Fernet(key).encrypt(b"private"))

    with pytest.raises(ValueError, match="escapes the vault root"):
        Vault(tmp_path / "vault", key=key).read(outside)


@pytest.mark.skipif(
    os.name == "nt", reason="POSIX owner mode assertions are meaningless on Windows"
)
def test_vault_files_are_owner_only(tmp_path: Path) -> None:
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = Path(vault.store(b"private", source_id="test", filename="raw.txt"))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "vault").stat().st_mode) == 0o700


@pytest.mark.skipif(
    os.name == "nt", reason="POSIX owner mode assertions are meaningless on Windows"
)
def test_current_key_sentinel_is_owner_only_and_excluded_from_artifact_inventory(
    tmp_path: Path,
) -> None:
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = Path(vault.store(b"private", source_id="test", filename="raw.txt"))
    sentinel = tmp_path / "vault" / ".mip-vault-current-key-sentinel"

    assert sentinel.is_file()
    assert stat.S_IMODE(sentinel.stat().st_mode) == 0o600
    assert vault._artifact_paths() == [path]


def test_encrypt_command_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", key)
    root = tmp_path / "vault"
    plaintext = root / "legacy" / "2026-01-01" / "raw.txt"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_bytes(b"legacy private artifact")
    config = tmp_path / "config.yaml"
    config.write_text(f"runtime:\n  vault_dir: {root}\n", encoding="utf-8")

    first = io.StringIO()
    second = io.StringIO()
    assert main(["--config", str(config), "vault", "encrypt"], out=first) == 0
    encrypted = plaintext.read_bytes()
    assert main(["--config", str(config), "vault", "encrypt"], out=second) == 0

    assert is_fernet_token(encrypted)
    assert plaintext.read_bytes() == encrypted
    assert "encrypted=1 already_encrypted=0" in first.getvalue()
    assert "encrypted=0 already_encrypted=1" in second.getvalue()
    assert Vault(root).read(plaintext) == b"legacy private artifact"


def test_existing_idempotent_target_is_validated_and_hardened(tmp_path: Path) -> None:
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = Path(vault.store(b"private", source_id="test", filename="raw.txt"))
    path.chmod(0o644)

    assert vault.store(b"private", source_id="test", filename="raw.txt") == str(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_rotation_reencrypts_with_the_explicit_next_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key().decode("ascii")
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", current)
    monkeypatch.setenv(VAULT_NEXT_KEY_ENV, next_key)
    vault = Vault(tmp_path / "vault")
    path = vault.store(b"private", source_id="test", filename="raw.txt")

    assert vault.rotate(new_key_env=VAULT_NEXT_KEY_ENV).rotated == 1
    assert Vault(tmp_path / "vault", key=next_key).read(path) == b"private"
    with pytest.raises(VaultKeyError, match="cannot be decrypted"):
        Vault(tmp_path / "vault", key=current).read(path)


def test_rotation_refuses_a_stale_vault_process_from_writing_a_new_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key().decode("ascii")
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", current)
    monkeypatch.setenv(VAULT_NEXT_KEY_ENV, next_key)
    root = tmp_path / "vault"
    active = Vault(root)
    first = active.store(b"before rotation", source_id="test", filename="first.txt")
    active.rotate(new_key_env=VAULT_NEXT_KEY_ENV)

    script = """
from mip_ingest.vault import Vault, VaultKeyError
import os
try:
    Vault(os.environ['MIP_TEST_VAULT_ROOT']).store(
        b'after rotation', source_id='test', filename='stale.txt'
    )
except VaultKeyError:
    raise SystemExit(0)
raise SystemExit(1)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "MIP_TEST_VAULT_ROOT": str(root),
            "MIP_VAULT_KEY": current,
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert active._artifact_paths() == [Path(first)]
    assert Vault(root, key=next_key).read(first) == b"before rotation"


def test_stale_writer_waits_for_rotation_then_fails_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key().decode("ascii")
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", current)
    monkeypatch.setenv(VAULT_NEXT_KEY_ENV, next_key)
    root = tmp_path / "vault"
    rotator = Vault(root)
    stale_writer = Vault(root, key=current)
    first = rotator.store(b"before rotation", source_id="test", filename="first.txt")
    original = rotator._rotate_locked
    rotation_holds_lock = Event()
    allow_rotation = Event()
    rotation_finished = Event()
    writer_finished = Event()
    rotation_errors: list[BaseException] = []
    writer_errors: list[BaseException] = []

    def pause_before_rotation(*, current: Fernet, replacement: Fernet):  # type: ignore[no-untyped-def]
        rotation_holds_lock.set()
        assert allow_rotation.wait(timeout=5)
        return original(current=current, replacement=replacement)

    def rotate() -> None:
        try:
            rotator.rotate(new_key_env=VAULT_NEXT_KEY_ENV)
        except BaseException as exc:  # pragma: no cover - asserted after the deterministic join.
            rotation_errors.append(exc)
        finally:
            rotation_finished.set()

    def write_with_stale_key() -> None:
        try:
            stale_writer.store(b"after rotation", source_id="test", filename="stale.txt")
        except BaseException as exc:  # pragma: no cover - asserted after the deterministic join.
            writer_errors.append(exc)
        finally:
            writer_finished.set()

    monkeypatch.setattr(rotator, "_rotate_locked", pause_before_rotation)
    rotation_thread = Thread(target=rotate)
    writer_thread = Thread(target=write_with_stale_key)
    rotation_thread.start()
    assert rotation_holds_lock.wait(timeout=5)
    writer_thread.start()
    assert not writer_finished.wait(timeout=0.2), "writer must wait for the rotation lock"
    allow_rotation.set()
    assert rotation_finished.wait(timeout=5)
    assert writer_finished.wait(timeout=5)
    rotation_thread.join(timeout=5)
    writer_thread.join(timeout=5)

    assert rotation_errors == []
    assert len(writer_errors) == 1 and isinstance(writer_errors[0], VaultKeyError)
    assert stale_writer._artifact_paths() == [Path(first)]
    assert Vault(root, key=next_key).read(first) == b"before rotation"


def test_rotation_preflight_leaves_earlier_valid_artifact_on_current_key_when_later_file_is_bad(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key().decode("ascii")
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", current)
    monkeypatch.setenv(VAULT_NEXT_KEY_ENV, next_key)
    vault = Vault(tmp_path / "vault")
    valid = Path(vault.store(b"private", source_id="test", filename="first.txt"))
    original = valid.read_bytes()
    later_bad = valid.with_name("zz-corrupt-token")
    later_bad.write_bytes(b"not encrypted")

    with pytest.raises(VaultPlaintextError, match="before rotation"):
        vault.rotate(new_key_env=VAULT_NEXT_KEY_ENV)

    assert valid.read_bytes() == original
    assert Vault(tmp_path / "vault", key=current).read(valid) == b"private"
    with pytest.raises(VaultKeyError, match="cannot be decrypted"):
        Vault(tmp_path / "vault", key=next_key).read(valid)


def test_rotation_rolls_back_prepared_replacements_after_a_commit_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key().decode("ascii")
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", current)
    monkeypatch.setenv(VAULT_NEXT_KEY_ENV, next_key)
    vault = Vault(tmp_path / "vault")
    first = Path(vault.store(b"first", source_id="test", filename="first.txt"))
    second = Path(vault.store(b"second", source_id="test", filename="second.txt"))
    replace = vault_module.os.replace
    rotation_commits = 0

    def fail_second_rotation_commit(source: str | Path, destination: str | Path) -> None:
        nonlocal rotation_commits
        if Path(source).name.startswith(".mip-vault-rotation-new-"):
            rotation_commits += 1
            if rotation_commits == 2:
                raise OSError("simulated rotation replacement failure")
        replace(source, destination)

    monkeypatch.setattr(vault_module.os, "replace", fail_second_rotation_commit)

    with pytest.raises(OSError, match="simulated rotation replacement failure"):
        vault.rotate(new_key_env=VAULT_NEXT_KEY_ENV)

    assert Vault(tmp_path / "vault", key=current).read(first) == b"first"
    assert Vault(tmp_path / "vault", key=current).read(second) == b"second"
    assert not list((tmp_path / "vault").rglob(".mip-vault-rotation-*"))


def test_rotation_rolls_back_artifacts_when_current_key_sentinel_commit_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key().decode("ascii")
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", current)
    monkeypatch.setenv(VAULT_NEXT_KEY_ENV, next_key)
    root = tmp_path / "vault"
    vault = Vault(root)
    first = Path(vault.store(b"first", source_id="test", filename="first.txt"))
    replace = vault_module.os.replace

    def fail_sentinel_commit(source: str | Path, destination: str | Path) -> None:
        if (
            Path(source).name.startswith(".mip-vault-rotation-new-")
            and Path(destination).name == ".mip-vault-current-key-sentinel"
        ):
            raise OSError("simulated current-key sentinel replacement failure")
        replace(source, destination)

    monkeypatch.setattr(vault_module.os, "replace", fail_sentinel_commit)

    with pytest.raises(OSError, match="sentinel replacement failure"):
        vault.rotate(new_key_env=VAULT_NEXT_KEY_ENV)

    assert Vault(root, key=current).read(first) == b"first"
    assert Vault(root, key=current).store(
        b"after failed rotation", source_id="test", filename="after.txt"
    )
    with pytest.raises(VaultKeyError, match="active vault key"):
        Vault(root, key=next_key).store(b"next key", source_id="test", filename="next.txt")


def test_encrypt_command_preserves_only_the_database_snapshots_readme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIP_VAULT_KEY", Fernet.generate_key().decode("ascii"))
    root = tmp_path / "vault"
    readme = root / "database_snapshots" / "README.md"
    readme.parent.mkdir(parents=True)
    readme.write_bytes(b"# Database snapshots\nTracked documentation.\n")
    original = readme.read_bytes()
    artifacts = [readme.with_name("backup.dump"), root / "other" / "README.md"]
    for path in artifacts:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"private artifact")
    config = tmp_path / "config.yaml"
    config.write_text(f"runtime:\n  vault_dir: {root}\n", encoding="utf-8")

    for expected in ("encrypted=2 already_encrypted=0", "encrypted=0 already_encrypted=2"):
        output = io.StringIO()
        assert main(["--config", str(config), "vault", "encrypt"], out=output) == 0
        assert readme.read_bytes() == original
        assert expected in output.getvalue()
        for path in artifacts:
            assert is_fernet_token(path.read_bytes())
            assert Vault(root).read(path) == b"private artifact"
