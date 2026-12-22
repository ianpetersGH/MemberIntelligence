"""Portable, content-addressed snapshots of a running MIP PostgreSQL database.

The ordinary backup scripts remain the disaster-recovery boundary.  This module adds the
missing data-vault boundary: deterministic, reviewable NDJSON for every selected public table
and, by default, a custom-format ``pg_dump`` taken from the exact same PostgreSQL snapshot.

Exports are read-only, repeatable-read, owner-only, and atomically published.  DSNs and
credentials are used for the live connection only and never enter the manifest.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote
from uuid import uuid4

import psycopg
from psycopg import sql

FORMAT_VERSION = "mip-database-vault-v1"
DEFAULT_DESTINATION = Path("vault/database_snapshots")
_LOCK_NAME = ".mip-database-vault.lock"
_STAGE_PREFIX = ".mip-database-vault-stage-"
_SAFE_LABEL = re.compile(r"[^a-z0-9]+")

# These are credential-bearing names, not ordinary operational tokens such as token counts,
# replay claim hashes, or idempotency claims.  A non-null match refuses before any export is
# published unless the operator explicitly acknowledges it.
_SENSITIVE_COLUMN_NAMES = frozenset(
    {
        "password",
        "password_hash",
        "passwd",
        "secret",
        "client_secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "bearer_token",
        "private_key",
        "database_url",
        "dsn",
        "smtp_password",
    }
)


class DatabaseVaultError(RuntimeError):
    """The snapshot could not be safely exported or verified."""


@dataclass(frozen=True)
class SnapshotReport:
    path: Path
    snapshot_id: str
    table_count: int
    row_count: int
    byte_count: int
    reused: bool = False


@dataclass(frozen=True)
class VerificationReport:
    path: Path
    snapshot_id: str
    table_count: int
    row_count: int
    byte_count: int
    has_database_dump: bool


def _canonical_json(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _safe_label(value: str) -> str:
    label = _SAFE_LABEL.sub("-", value.casefold()).strip("-")
    if not label:
        raise DatabaseVaultError("snapshot label must contain at least one letter or digit")
    return label[:80]


def _sha256_path(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _write_owner_only(path: Path, payload: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        with suppress(FileNotFoundError):
            path.unlink()
        raise


def _secure_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise DatabaseVaultError(f"snapshot directory is unsafe: {path}")
    os.chmod(path, 0o700)


def _remove_stage(stage: Path, root: Path) -> None:
    """Remove only a staging directory created by this module under the chosen root."""

    resolved_root = root.resolve()
    resolved_stage = stage.resolve()
    try:
        resolved_stage.relative_to(resolved_root)
    except ValueError as exc:  # pragma: no cover - defensive invariant
        raise DatabaseVaultError(
            "refusing to remove a staging path outside the vault root"
        ) from exc
    if not stage.name.startswith(_STAGE_PREFIX):  # pragma: no cover - defensive invariant
        raise DatabaseVaultError("refusing to remove a non-staging snapshot path")
    if stage.exists():
        shutil.rmtree(stage)


def _contained_file(root: Path, relative: str) -> Path:
    candidate = root / relative
    if candidate.is_symlink():
        raise DatabaseVaultError(f"snapshot artifact must not be a symlink: {relative}")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise DatabaseVaultError(f"snapshot artifact escapes its root: {relative}") from exc
    if not resolved.is_file():
        raise DatabaseVaultError(f"snapshot artifact is missing: {relative}")
    return resolved


def _table_names(conn: psycopg.Connection[Any]) -> list[str]:
    rows = conn.execute(
        """
        SELECT c.relname
          FROM pg_catalog.pg_class AS c
          JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public'
           AND c.relkind IN ('r', 'p')
         ORDER BY c.relname
        """
    ).fetchall()
    return [str(row[0]) for row in rows]


def _selected_tables(
    available: Sequence[str], include: Sequence[str], exclude: Sequence[str]
) -> list[str]:
    known = set(available)
    requested = set(include) if include else known
    unknown = sorted((requested | set(exclude)) - known)
    if unknown:
        raise DatabaseVaultError(f"unknown public table(s): {', '.join(unknown)}")
    selected = sorted(requested - set(exclude))
    if not selected:
        raise DatabaseVaultError("snapshot table selection is empty")
    return selected


def _table_schema(conn: psycopg.Connection[Any], table: str) -> dict[str, Any]:
    columns = conn.execute(
        """
        SELECT a.attname,
               pg_catalog.format_type(a.atttypid, a.atttypmod),
               a.attnotnull,
               a.attidentity,
               a.attgenerated
          FROM pg_catalog.pg_attribute AS a
          JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
          JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public'
           AND c.relname = %s
           AND a.attnum > 0
           AND NOT a.attisdropped
         ORDER BY a.attnum
        """,
        (table,),
    ).fetchall()
    constraints = conn.execute(
        """
        SELECT con.conname, con.contype, pg_catalog.pg_get_constraintdef(con.oid, true)
          FROM pg_catalog.pg_constraint AS con
          JOIN pg_catalog.pg_class AS c ON c.oid = con.conrelid
          JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relname = %s
         ORDER BY con.conname
        """,
        (table,),
    ).fetchall()
    indexes = conn.execute(
        """
        SELECT indexname, indexdef
          FROM pg_catalog.pg_indexes
         WHERE schemaname = 'public' AND tablename = %s
         ORDER BY indexname
        """,
        (table,),
    ).fetchall()
    return {
        "name": table,
        "columns": [
            {
                "name": str(name),
                "type": str(type_name),
                "not_null": bool(not_null),
                "identity": str(identity),
                "generated": str(generated),
            }
            for name, type_name, not_null, identity, generated in columns
        ],
        "constraints": [
            {"name": str(name), "type": str(kind), "definition": str(definition)}
            for name, kind, definition in constraints
        ],
        "indexes": [
            {"name": str(name), "definition": str(definition)} for name, definition in indexes
        ],
    }


def _nonempty_sensitive_columns(
    conn: psycopg.Connection[Any], schemas: Sequence[dict[str, Any]]
) -> list[str]:
    hits: list[str] = []
    for table in schemas:
        table_name = str(table["name"])
        for column in table["columns"]:
            column_name = str(column["name"])
            if column_name.casefold() not in _SENSITIVE_COLUMN_NAMES:
                continue
            query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {}.{} WHERE {} IS NOT NULL)").format(
                sql.Identifier("public"),
                sql.Identifier(table_name),
                sql.Identifier(column_name),
            )
            result = conn.execute(query).fetchone()
            if result is None:  # pragma: no cover - SELECT EXISTS always returns one row
                raise DatabaseVaultError(
                    f"credential preflight returned no result for {table_name}.{column_name}"
                )
            if bool(result[0]):
                hits.append(f"{table_name}.{column_name}")
    return hits


def _export_table(
    conn: psycopg.Connection[Any], table: str, stage: Path, ordinal: int
) -> dict[str, Any]:
    temporary = stage / f"table-{ordinal:04d}.ndjson.tmp"
    digest = hashlib.sha256()
    rows = 0
    byte_count = 0
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            query = sql.SQL(
                "SELECT to_jsonb(t)::text FROM {}.{} AS t "
                "ORDER BY md5(to_jsonb(t)::text), to_jsonb(t)::text"
            ).format(sql.Identifier("public"), sql.Identifier(table))
            cursor_name = f"mip_database_vault_{ordinal}_{uuid4().hex[:8]}"
            with conn.cursor(name=cursor_name) as cursor:
                cursor.itersize = 1000
                cursor.execute(query)
                for row in cursor:
                    payload = str(row[0]).encode("utf-8") + b"\n"
                    stream.write(payload)
                    digest.update(payload)
                    rows += 1
                    byte_count += len(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        with suppress(FileNotFoundError):
            temporary.unlink()
        raise

    sha256 = digest.hexdigest()
    filename = f"{sha256[:12]}-{quote(table, safe='')}.ndjson"
    final = stage / filename
    os.replace(temporary, final)
    os.chmod(final, 0o600)
    return {
        "schema": "public",
        "table": table,
        "file": filename,
        "sha256": sha256,
        "rows": rows,
        "bytes": byte_count,
    }


def _run_pg_dump(
    *,
    dsn: str,
    snapshot: str,
    stage: Path,
    tables: Sequence[str],
    all_tables_selected: bool,
) -> dict[str, Any]:
    executable = shutil.which("pg_dump")
    if executable is None:
        raise DatabaseVaultError("pg_dump is required unless --without-dump is used")
    temporary = stage / "database.dump.tmp"
    command = [
        executable,
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        f"--snapshot={snapshot}",
        f"--file={temporary}",
    ]
    if not all_tables_selected:
        command.extend(f"--table=public.{table}" for table in tables)
    command.append(dsn)
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "unknown pg_dump failure").replace(
            dsn, "<redacted-dsn>"
        )
        raise DatabaseVaultError(f"pg_dump failed: {detail.strip()}")
    os.chmod(temporary, 0o600)
    sha256, byte_count = _sha256_path(temporary)
    filename = f"{sha256[:12]}-database.dump"
    final = stage / filename
    os.replace(temporary, final)
    return {"file": filename, "sha256": sha256, "bytes": byte_count, "format": "custom"}


def _snapshot_core(
    *,
    schema_sha256: str,
    tables: Sequence[dict[str, Any]],
    selected_tables: Sequence[str],
    has_database_dump: bool,
) -> dict[str, Any]:
    return {
        "format": FORMAT_VERSION,
        "schema_sha256": schema_sha256,
        "selected_tables": list(selected_tables),
        "has_database_dump": has_database_dump,
        "tables": [
            {
                "table": row["table"],
                "sha256": row["sha256"],
                "rows": row["rows"],
                "bytes": row["bytes"],
            }
            for row in tables
        ],
    }


def export_snapshot(
    *,
    dsn: str,
    destination: str | Path = DEFAULT_DESTINATION,
    label: str = "database-snapshot",
    include_tables: Sequence[str] = (),
    exclude_tables: Sequence[str] = (),
    include_dump: bool = True,
    allow_sensitive_columns: bool = False,
    now: datetime | None = None,
) -> SnapshotReport:
    """Export one consistent, read-only database snapshot and publish it atomically."""

    if not dsn.strip():
        raise DatabaseVaultError("a PostgreSQL DSN is required")
    root = Path(destination).resolve()
    _secure_directory(root)
    lock_path = root / _LOCK_NAME
    lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    os.chmod(lock_path, 0o600)
    stage = root / f"{_STAGE_PREFIX}{uuid4().hex}"
    safe_label = _safe_label(label)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        stage.mkdir(mode=0o700)
        try:
            connection = psycopg.connect(dsn, autocommit=True)
        except psycopg.Error as exc:
            detail = str(exc).replace(dsn, "<redacted-dsn>")
            raise DatabaseVaultError(f"database connection failed: {detail}") from exc
        try:
            connection.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot_row = connection.execute("SELECT pg_export_snapshot()").fetchone()
            source_row = connection.execute(
                "SELECT current_database(), current_setting('server_version')"
            ).fetchone()
            if (
                snapshot_row is None or source_row is None
            ):  # pragma: no cover - PostgreSQL invariant
                raise DatabaseVaultError("database snapshot metadata was unavailable")
            snapshot = str(snapshot_row[0])
            database_name, server_version = source_row
            available = _table_names(connection)
            selected = _selected_tables(available, include_tables, exclude_tables)
            schemas = [_table_schema(connection, table) for table in selected]
            if not allow_sensitive_columns:
                sensitive = _nonempty_sensitive_columns(connection, schemas)
                if sensitive:
                    raise DatabaseVaultError(
                        "refusing to export non-null credential column(s): "
                        + ", ".join(sensitive)
                        + "; move credentials out of PostgreSQL or pass "
                        "--allow-sensitive-columns after explicit review"
                    )

            schema_document = {
                "format": FORMAT_VERSION,
                "schema": "public",
                "tables": schemas,
            }
            schema_payload = _canonical_json(schema_document)
            schema_sha256 = hashlib.sha256(schema_payload).hexdigest()
            schema_filename = f"{schema_sha256[:12]}-schema.json"
            _write_owner_only(stage / schema_filename, schema_payload)

            table_artifacts = [
                _export_table(connection, table, stage, ordinal)
                for ordinal, table in enumerate(selected, start=1)
            ]
            dump_artifact = (
                _run_pg_dump(
                    dsn=dsn,
                    snapshot=snapshot,
                    stage=stage,
                    tables=selected,
                    all_tables_selected=(selected == available),
                )
                if include_dump
                else None
            )
            core = _snapshot_core(
                schema_sha256=schema_sha256,
                tables=table_artifacts,
                selected_tables=selected,
                has_database_dump=dump_artifact is not None,
            )
            content_sha256 = hashlib.sha256(_canonical_json(core)).hexdigest()
            snapshot_id = f"db-vault-{content_sha256[:24]}"
            exported_at = (now or datetime.now(tz=UTC)).astimezone(UTC)
            total_rows = sum(int(row["rows"]) for row in table_artifacts)
            total_bytes = len(schema_payload) + sum(int(row["bytes"]) for row in table_artifacts)
            if dump_artifact is not None:
                total_bytes += int(dump_artifact["bytes"])
            manifest = {
                "format": FORMAT_VERSION,
                "snapshot_id": snapshot_id,
                "content_sha256": content_sha256,
                "label": safe_label,
                "exported_at": exported_at.isoformat(),
                "source": {
                    "database": str(database_name),
                    "server_version": str(server_version),
                    "transaction_snapshot": snapshot,
                },
                "scope": {
                    "schema": "public",
                    "selected_tables": selected,
                    "excluded_tables": sorted(set(available) - set(selected)),
                    "all_public_tables": selected == available,
                },
                "schema_artifact": {
                    "file": schema_filename,
                    "sha256": schema_sha256,
                    "bytes": len(schema_payload),
                },
                "table_artifacts": table_artifacts,
                "database_dump": dump_artifact,
                "summary": {
                    "tables": len(table_artifacts),
                    "rows": total_rows,
                    "bytes": total_bytes,
                },
            }
            _write_owner_only(
                stage / "manifest.json",
                (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )
        finally:
            with suppress(Exception):  # pragma: no cover - connection failure cleanup
                connection.execute("ROLLBACK")
            connection.close()

        staged_verification = verify_snapshot(stage)
        date_dir = root / exported_at.date().isoformat()
        _secure_directory(date_dir)
        final = date_dir / f"{content_sha256[:12]}-{safe_label}"
        if final.exists():
            existing = verify_snapshot(final)
            if existing.snapshot_id != snapshot_id:
                raise DatabaseVaultError(f"snapshot path collision at {final}")
            _remove_stage(stage, root)
            return SnapshotReport(
                path=final,
                snapshot_id=snapshot_id,
                table_count=existing.table_count,
                row_count=existing.row_count,
                byte_count=existing.byte_count,
                reused=True,
            )
        stage.rename(final)
        directory_fd = os.open(date_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return SnapshotReport(
            path=final,
            snapshot_id=staged_verification.snapshot_id,
            table_count=staged_verification.table_count,
            row_count=staged_verification.row_count,
            byte_count=staged_verification.byte_count,
        )
    except BaseException:
        _remove_stage(stage, root)
        raise
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _verify_json_lines(path: Path) -> int:
    rows = 0
    with path.open("rb") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.endswith(b"\n"):
                raise DatabaseVaultError(
                    f"NDJSON line lacks a terminal newline: {path.name}:{line_number}"
                )
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DatabaseVaultError(
                    f"invalid NDJSON: {path.name}:{line_number}: {exc.msg}"
                ) from exc
            if not isinstance(value, dict):
                raise DatabaseVaultError(
                    f"database table row is not a JSON object: {path.name}:{line_number}"
                )
            rows += 1
    return rows


def verify_snapshot(path: str | Path) -> VerificationReport:
    """Verify containment, hashes, row counts, JSON shape, and the optional pg_dump."""

    root = Path(path).resolve()
    if Path(path).is_symlink() or not root.is_dir():
        raise DatabaseVaultError(f"snapshot directory is missing or unsafe: {path}")
    manifest_path = _contained_file(root, "manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DatabaseVaultError("snapshot manifest is not valid JSON") from exc
    if manifest.get("format") != FORMAT_VERSION:
        raise DatabaseVaultError(f"unsupported snapshot format: {manifest.get('format')!r}")

    schema_artifact = manifest.get("schema_artifact") or {}
    schema_path = _contained_file(root, str(schema_artifact.get("file") or ""))
    schema_sha256, schema_bytes = _sha256_path(schema_path)
    if schema_sha256 != schema_artifact.get("sha256"):
        raise DatabaseVaultError("schema artifact checksum mismatch")
    if schema_bytes != schema_artifact.get("bytes"):
        raise DatabaseVaultError("schema artifact byte count mismatch")
    try:
        schema_document = json.loads(schema_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DatabaseVaultError("schema artifact is not valid JSON") from exc
    if schema_document.get("format") != FORMAT_VERSION:
        raise DatabaseVaultError("schema artifact format mismatch")

    table_artifacts = manifest.get("table_artifacts")
    if not isinstance(table_artifacts, list):
        raise DatabaseVaultError("snapshot table artifact inventory is malformed")
    total_rows = 0
    total_bytes = schema_bytes
    seen_tables: set[str] = set()
    for artifact in table_artifacts:
        if not isinstance(artifact, dict):
            raise DatabaseVaultError("snapshot table artifact entry is malformed")
        table = str(artifact.get("table") or "")
        if not table or table in seen_tables:
            raise DatabaseVaultError(f"duplicate or blank table artifact: {table!r}")
        seen_tables.add(table)
        table_path = _contained_file(root, str(artifact.get("file") or ""))
        sha256, byte_count = _sha256_path(table_path)
        if sha256 != artifact.get("sha256"):
            raise DatabaseVaultError(f"table checksum mismatch: {table}")
        if byte_count != artifact.get("bytes"):
            raise DatabaseVaultError(f"table byte count mismatch: {table}")
        rows = _verify_json_lines(table_path)
        if rows != artifact.get("rows"):
            raise DatabaseVaultError(f"table row count mismatch: {table}")
        total_rows += rows
        total_bytes += byte_count

    scope = manifest.get("scope") or {}
    selected_tables = scope.get("selected_tables")
    if selected_tables != sorted(seen_tables):
        raise DatabaseVaultError("manifest table scope does not match its artifacts")
    core = _snapshot_core(
        schema_sha256=schema_sha256,
        tables=table_artifacts,
        selected_tables=selected_tables,
        has_database_dump=manifest.get("database_dump") is not None,
    )
    content_sha256 = hashlib.sha256(_canonical_json(core)).hexdigest()
    if content_sha256 != manifest.get("content_sha256"):
        raise DatabaseVaultError("snapshot content checksum mismatch")
    snapshot_id = f"db-vault-{content_sha256[:24]}"
    if snapshot_id != manifest.get("snapshot_id"):
        raise DatabaseVaultError("snapshot identity mismatch")

    dump = manifest.get("database_dump")
    has_dump = dump is not None
    if dump is not None:
        if not isinstance(dump, dict):
            raise DatabaseVaultError("database dump inventory is malformed")
        dump_path = _contained_file(root, str(dump.get("file") or ""))
        dump_sha256, dump_bytes = _sha256_path(dump_path)
        if dump_sha256 != dump.get("sha256"):
            raise DatabaseVaultError("database dump checksum mismatch")
        if dump_bytes != dump.get("bytes"):
            raise DatabaseVaultError("database dump byte count mismatch")
        total_bytes += dump_bytes
        executable = shutil.which("pg_restore")
        if executable is None:
            raise DatabaseVaultError("pg_restore is required to verify the database dump")
        result = subprocess.run(
            [executable, "--list", str(dump_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise DatabaseVaultError(
                f"database dump inventory is unreadable: {(result.stderr or result.stdout).strip()}"
            )

    summary = manifest.get("summary") or {}
    if summary.get("tables") != len(table_artifacts):
        raise DatabaseVaultError("snapshot summary table count mismatch")
    if summary.get("rows") != total_rows:
        raise DatabaseVaultError("snapshot summary row count mismatch")
    if summary.get("bytes") != total_bytes:
        raise DatabaseVaultError("snapshot summary byte count mismatch")
    return VerificationReport(
        path=root,
        snapshot_id=snapshot_id,
        table_count=len(table_artifacts),
        row_count=total_rows,
        byte_count=total_bytes,
        has_database_dump=has_dump,
    )


__all__ = [
    "DEFAULT_DESTINATION",
    "FORMAT_VERSION",
    "DatabaseVaultError",
    "SnapshotReport",
    "VerificationReport",
    "export_snapshot",
    "verify_snapshot",
]
