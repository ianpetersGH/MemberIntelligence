"""Per-output deterministic, shape-preserving source fixture redaction."""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import math
import os
import re
import stat
import struct
import tempfile
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import timedelta
from itertools import chain
from pathlib import Path
from typing import Any, BinaryIO, TextIO
from uuid import uuid4

from mip_contracts.source_chassis import CaptureFormat

from .source_raw import (
    DEFAULT_STREAM_BOUNDS,
    RawRow,
    RecordFailure,
    SourceRecordError,
    StreamBounds,
    StreamCheckpoint,
    _ByteCursor,
    _DocumentRecord,
    _iter_json_document_events,
    _skip_json_space,
    csv_stream_fieldnames,
    escape_path_segment,
    flatten_document,
    iter_text_rows,
    validate_flat_row,
)

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE = re.compile(r"^\+?[\d ()-]{7,}$")
_TIME_HINTS = ("date", "time", "created", "updated", "observed", "timestamp", "_at")
REDACTION_KEY_ENV = "MIP_REDACTION_KEY"


def _digest(path: str, value: Any, *, key: bytes) -> str:
    return hmac.new(key, path.encode() + b"\0" + str(value).encode(), hashlib.sha256).hexdigest()


def _token(path: str, value: Any, *, key: bytes) -> str:
    digest = _digest(path, value, key=key)[:32]
    text = str(value)
    if _EMAIL.fullmatch(text):
        return f"member-{digest}@example.invalid"
    if _PHONE.fullmatch(text):
        return f"+1-555-{int(digest, 16) % 10**16:016d}"
    return f"redacted-{digest}"


def _time_shift_days(key: bytes) -> int:
    digest = hmac.new(key, b"time-shift", hashlib.sha256).digest()
    return 365 + int.from_bytes(digest[:4]) % 3_650


def _affine_permutation(value: int, *, size: int, seed: bytes) -> int:
    """Keyed permutation of ``range(size)``; unlike modulo hashing it is injective."""

    if size <= 1:
        return value
    # A non-zero keyed rotation is a derangement and a permutation for every domain
    # size (unlike truncating a digest or choosing an unchecked affine multiplier).
    offset = 1 + int.from_bytes(seed, "big") % (size - 1)
    return (value + offset) % size


def _redact_integer(path: str, value: int, *, key: bytes) -> int:
    magnitude = abs(value)
    digits = len(str(magnitude))
    lower = 0 if value >= 0 and digits == 1 else (1 if digits == 1 else 10 ** (digits - 1))
    upper = 10**digits
    seed = hmac.new(
        key,
        f"integer-permutation\0{path}\0{value < 0}\0{digits}".encode(),
        hashlib.sha256,
    ).digest()
    redacted = lower + _affine_permutation(magnitude - lower, size=upper - lower, seed=seed)
    return -redacted if value < 0 else redacted


def _redact_float(path: str, value: float, *, key: bytes) -> float:
    if not math.isfinite(value):
        raise ValueError("non-finite numeric source values are prohibited")
    if value.is_integer() and abs(value) <= 2**53:
        # JSON numeric equality treats 1 and 1.0 (and signed zero) as one partition.
        # Reuse the integer permutation while preserving the output's float type.
        return float(_redact_integer(path, int(value), key=key))
    if value == 0.0:
        return value
    magnitude = abs(value)
    decimal_exponent = math.floor(math.log10(magnitude))
    lower_value = 10.0**decimal_exponent
    upper_value = 10.0 ** (decimal_exponent + 1)
    lower_bits = struct.unpack(">Q", struct.pack(">d", lower_value))[0] if lower_value else 1
    upper_bits = (
        struct.unpack(">Q", struct.pack(">d", upper_value))[0]
        if math.isfinite(upper_value)
        else 0x7FF0000000000000
    )
    magnitude_bits = struct.unpack(">Q", struct.pack(">d", magnitude))[0]
    size = upper_bits - lower_bits
    seed = hmac.new(
        key,
        f"float-decimal-permutation\0{path}\0{value < 0}\0{decimal_exponent}".encode(),
        hashlib.sha256,
    ).digest()
    transformed_bits = lower_bits + _affine_permutation(
        magnitude_bits - lower_bits, size=size, seed=seed
    )
    transformed = struct.unpack(">d", transformed_bits.to_bytes(8, "big"))[0]
    return -transformed if value < 0 else transformed


def redact_value(path: str, value: Any, *, key: bytes) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        return [redact_value(path, item, key=key) for item in value]
    if isinstance(value, bool):
        return value
    # Dates shift as a group, preserving equality, order, and intervals.
    if isinstance(value, str) and any(hint in path.lower() for hint in _TIME_HINTS):
        from datetime import datetime

        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            shifted = parsed + timedelta(days=_time_shift_days(key))
            rendered = shifted.isoformat()
            return rendered.replace("+00:00", "Z") if value.endswith("Z") else rendered
    if isinstance(value, (int, float)):
        if isinstance(value, int):
            return _redact_integer(path, value, key=key)
        return _redact_float(path, value, key=key)
    return _token(path, value, key=key)


def _managed_key(key: bytes | None) -> bytes:
    resolved = key if key is not None else os.getenv(REDACTION_KEY_ENV, "").encode()
    if len(resolved) < 32:
        raise ValueError(f"{REDACTION_KEY_ENV} must contain at least 32 bytes")
    other_keys = (
        ("MIP_VAULT_KEY", os.getenv("MIP_VAULT_KEY")),
        ("MIP_FILE_DROP_KEY", os.getenv("MIP_FILE_DROP_KEY")),
        ("MIP_MAPPING_TOKEN_KEY", os.getenv("MIP_MAPPING_TOKEN_KEY")),
    )
    for other, value in other_keys:
        if value and hmac.compare_digest(resolved, value.encode()):
            raise ValueError(f"{REDACTION_KEY_ENV} must be distinct from {other}")
    return resolved


def redact_rows(rows: Iterable[RawRow], *, key: bytes | None = None) -> list[RawRow]:
    resolved_key = _managed_key(key)
    return [_redact_flat_row(row, key=resolved_key) for row in rows]


def _redact_flat_row(row: RawRow, *, key: bytes) -> RawRow:
    return {path: redact_value(path, value, key=key) for path, value in row.items()}


def _redact_nested(value: Any, *, path: str = "", key: bytes) -> Any:
    if isinstance(value, dict):
        return {
            name: _redact_nested(
                item,
                path=(f"{path}.{escape_path_segment(name)}" if path else escape_path_segment(name)),
                key=key,
            )
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_nested(item, path=f"{path}[]", key=key) for item in value]
    return redact_value(path or "$value", value, key=key)


def _open_directory_no_symlinks(path: Path, *, create: bool) -> int:
    if not path.is_absolute():
        raise ValueError("redaction destination directory must be absolute")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_fd = os.open("/", flags)
    try:
        for component in path.parts[1:]:
            if component in {"", ".", ".."}:
                raise ValueError("redaction destination contains an unsafe path component")
            try:
                next_fd = os.open(component, flags, dir_fd=directory_fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(component, 0o700, dir_fd=directory_fd)
                next_fd = os.open(component, flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        return directory_fd
    except Exception:
        os.close(directory_fd)
        raise


def _atomic_text_write(path: Path, write: Callable[[TextIO], None]) -> None:
    try:
        directory_fd = _open_directory_no_symlinks(path.parent, create=True)
    except OSError as exc:
        raise ValueError("redaction destination path must not contain symlinks") from exc
    opened_stat = os.fstat(directory_fd)
    try:
        existing = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        os.close(directory_fd)
        if stat.S_ISLNK(existing.st_mode):
            raise ValueError("redaction destination must not be a symlink")
        raise FileExistsError("redaction refuses to overwrite an existing destination")
    temporary = f".{path.name}.mip-redact-{uuid4().hex}"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=directory_fd,
    )
    published = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        # Hard-link publishes atomically and fails if another process created the destination.
        try:
            os.link(
                temporary,
                path.name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError as exc:
            raise FileExistsError("redaction refuses to overwrite an existing destination") from exc
        published = True
        os.unlink(temporary, dir_fd=directory_fd)
        os.fsync(directory_fd)
        try:
            verification_fd = _open_directory_no_symlinks(path.parent, create=False)
        except OSError as exc:
            raise ValueError("redaction destination directory changed during publication") from exc
        verification_stat = os.fstat(verification_fd)
        os.close(verification_fd)
        if (verification_stat.st_dev, verification_stat.st_ino) != (
            opened_stat.st_dev,
            opened_stat.st_ino,
        ):
            os.unlink(path.name, dir_fd=directory_fd)
            os.fsync(directory_fd)
            raise ValueError("redaction destination directory changed during publication")
    except Exception:
        if published:
            with suppress(FileNotFoundError):
                os.unlink(path.name, dir_fd=directory_fd)
                os.fsync(directory_fd)
        raise
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory_fd)
        os.close(directory_fd)


def _snapshot_source(path: Path, *, bounds: StreamBounds) -> BinaryIO:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        source_fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError("redaction source must be a regular non-symlink file") from exc
    snapshot = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115 - ownership passes to caller
    try:
        before = os.fstat(source_fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("redaction source must be a regular file")
        copied = 0
        while True:
            chunk = os.read(source_fd, bounds.max_chunk_bytes)
            if not chunk:
                break
            copied += len(chunk)
            snapshot.write(chunk)
        after = os.fstat(source_fd)
        identity = lambda row: (  # noqa: E731 - compact immutable stat projection
            row.st_dev,
            row.st_ino,
            row.st_size,
            row.st_mtime_ns,
            row.st_ctime_ns,
        )
        if identity(before) != identity(after) or copied != before.st_size:
            raise ValueError("redaction source changed while its snapshot was captured")
        snapshot.seek(0)
        return snapshot
    except Exception:
        snapshot.close()
        raise
    finally:
        os.close(source_fd)


def redact_file(
    source: str | Path,
    destination: str | Path,
    *,
    format_: CaptureFormat,
    key_fields: tuple[str, ...],
    key: bytes | None = None,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
) -> None:
    if not key_fields:
        raise ValueError("redaction requires at least one --key-field")
    source_path = Path(os.path.abspath(os.fspath(source)))
    destination_path = Path(os.path.abspath(os.fspath(destination)))
    if source_path == destination_path:
        raise ValueError("redaction refuses in-place output")
    resolved_key = _managed_key(key)
    snapshot = _snapshot_source(source_path, bounds=bounds)
    stream: TextIO | None = None
    try:
        key_tokens: dict[bytes, bytes] = {}

        def redact_checked(row: RawRow) -> RawRow:
            redacted = _redact_flat_row(row, key=resolved_key)
            original_document = json.dumps(
                [row[field] for field in key_fields],
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
            redacted_document = json.dumps(
                [redacted[field] for field in key_fields],
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
            original_key = hmac.new(
                resolved_key,
                b"redaction-original-key\0" + original_document,
                hashlib.sha256,
            ).digest()
            redacted_key = hmac.new(
                resolved_key,
                b"redaction-output-key\0" + redacted_document,
                hashlib.sha256,
            ).digest()
            previous = key_tokens.setdefault(redacted_key, original_key)
            if previous != original_key:
                raise ValueError("redaction key collision would change source key uniqueness")
            return redacted

        if format_ is CaptureFormat.csv:
            snapshot.seek(0)
            stream = os.fdopen(os.dup(snapshot.fileno()), "r", encoding="utf-8-sig", newline="")
            outcomes = iter(iter_text_rows(stream, format_, bounds=bounds))

            def valid_rows() -> Iterable[RawRow]:
                for outcome in outcomes:
                    if isinstance(outcome, RecordFailure):
                        raise SourceRecordError(outcome)
                    yield outcome

            rows = iter(valid_rows())
            first_row = next(rows, None)
            if first_row is None:
                stream.close()
                snapshot.seek(0)
                with os.fdopen(
                    os.dup(snapshot.fileno()), "r", encoding="utf-8-sig", newline=""
                ) as header_stream:
                    fieldnames = list(csv_stream_fieldnames(header_stream))
            else:
                fieldnames = list(first_row)
            if not set(key_fields) <= set(fieldnames):
                raise ValueError("redaction key fields are absent from source schema")

            def write_csv(output: TextIO) -> None:
                writer = csv.DictWriter(output, fieldnames=fieldnames, lineterminator="\n")
                writer.writeheader()
                source_rows: Iterable[RawRow] = rows
                if first_row is not None:
                    source_rows = chain((first_row,), rows)
                for row in source_rows:
                    redacted = redact_checked(row)
                    writer.writerow(
                        {name: "" if value is None else value for name, value in redacted.items()}
                    )

            write: Callable[[TextIO], None] = write_csv
        elif format_ in {CaptureFormat.ndjson, CaptureFormat.json}:
            snapshot.seek(0)
            json_is_array = False
            if format_ is CaptureFormat.json:
                shape_cursor = _ByteCursor(snapshot, bounds)
                if shape_cursor.peek() == 0xEF:
                    bom = bytes(shape_cursor.get() or 0 for _ in range(3))
                    if bom != b"\xef\xbb\xbf":
                        raise ValueError("JSON source has an invalid UTF-8 byte order mark")
                json_is_array = _skip_json_space(shape_cursor) == 0x5B
                snapshot.seek(0)

            def documents() -> Iterable[tuple[RawRow, dict[str, Any]]]:
                for event in _iter_json_document_events(snapshot, format_, bounds=bounds):
                    if isinstance(event, StreamCheckpoint):
                        continue
                    if isinstance(event, RecordFailure):
                        raise SourceRecordError(event)
                    assert isinstance(event, _DocumentRecord)
                    flat = validate_flat_row(
                        flatten_document(event.value, bounds=bounds),
                        event.ordinal,
                        bounds=bounds,
                    )
                    yield flat, event.value

            document_rows = iter(documents())
            first_document = next(document_rows, None)
            paths = set(first_document[0]) if first_document is not None else set()
            if not set(key_fields) <= paths:
                raise ValueError("redaction key fields are absent from source schema")

            if format_ is CaptureFormat.ndjson:

                def write_ndjson(output: TextIO) -> None:
                    source_documents: Iterable[tuple[RawRow, dict[str, Any]]] = document_rows
                    if first_document is not None:
                        source_documents = chain((first_document,), document_rows)
                    for flat, nested in source_documents:
                        redact_checked(flat)
                        output.write(
                            json.dumps(_redact_nested(nested, key=resolved_key), sort_keys=True)
                        )
                        output.write("\n")

                write = write_ndjson
            else:

                def write_json(output: TextIO) -> None:
                    source_documents: Iterable[tuple[RawRow, dict[str, Any]]] = document_rows
                    if first_document is not None:
                        source_documents = chain((first_document,), document_rows)
                    if json_is_array:
                        output.write("[\n")
                    wrote = False
                    for flat, nested in source_documents:
                        redact_checked(flat)
                        if json_is_array and wrote:
                            output.write(",\n")
                        json.dump(
                            _redact_nested(nested, key=resolved_key),
                            output,
                            indent=2,
                            sort_keys=True,
                        )
                        wrote = True
                    output.write("\n]\n" if json_is_array else "\n")

                write = write_json
        else:
            raise ValueError("encrypted file-drop must be decrypted before fixture redaction")
        _atomic_text_write(destination_path, write)
    finally:
        if stream is not None and not stream.closed:
            stream.close()
        snapshot.close()


__all__ = ["REDACTION_KEY_ENV", "redact_file", "redact_rows", "redact_value"]
