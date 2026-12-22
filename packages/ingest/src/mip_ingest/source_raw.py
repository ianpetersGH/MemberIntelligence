"""Private bounded streaming readers for captured source bytes.

Raw source values stay inside :mod:`mip_ingest`. File readers locate logical records in
binary streams so checkpoints are byte offsets even when a source contains multibyte UTF-8.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal, TextIO, TypeAlias

from mip_contracts.source_chassis import CaptureFormat

RawRow = dict[str, Any]
RecordFailureKind: TypeAlias = Literal[
    "oversize_record",
    "too_deep",
    "malformed_json",
    "field_name_too_long",
    "path_collision",
    "shape_mismatch",
]


@dataclass(frozen=True)
class StreamBounds:
    """Per-record and checkpoint bounds; none is a whole-artifact limit."""

    max_record_bytes: int = 8 * 1024 * 1024
    max_chunk_records: int = 5_000
    max_chunk_bytes: int = 64 * 1024 * 1024
    max_nesting_depth: int = 64
    max_field_name_bytes: int = 4_096

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            if value <= 0:
                raise ValueError(f"{name} must be positive")


DEFAULT_STREAM_BOUNDS = StreamBounds()
_CSV_FIELD_LIMIT_LOCK = threading.Lock()


@dataclass(frozen=True)
class RecordFailure:
    """A redacted diagnostic for exactly one logical input record."""

    ordinal: int
    kind: RecordFailureKind
    detail: str
    byte_offset: int

    def __post_init__(self) -> None:
        if self.ordinal < 1:
            raise ValueError("record failure ordinal must be positive")
        if self.byte_offset < 0:
            raise ValueError("record failure byte_offset must be non-negative")
        if not self.detail:
            raise ValueError("record failure detail must not be empty")


@dataclass(frozen=True)
class StreamCheckpoint:
    """A deterministic boundary immediately after a complete logical record."""

    records_read: int
    byte_offset: int
    chunk_ordinal: int

    def __post_init__(self) -> None:
        if min(self.records_read, self.byte_offset, self.chunk_ordinal) < 0:
            raise ValueError("stream checkpoint values must be non-negative")


RecordOutcome: TypeAlias = RawRow | RecordFailure
StreamEvent: TypeAlias = RecordOutcome | StreamCheckpoint


class SourceRecordError(ValueError):
    """Compatibility error retaining the complete per-record diagnostic."""

    def __init__(self, failure: RecordFailure) -> None:
        self.failure = failure
        super().__init__(
            f"source record {failure.ordinal} failed ({failure.kind}) at byte "
            f"{failure.byte_offset}: {failure.detail}"
        )


class _RecordProblem(ValueError):
    def __init__(self, kind: RecordFailureKind, detail: str) -> None:
        self.kind = kind
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True)
class _ScannedRecord:
    payload: bytes | None
    byte_count: int
    start_offset: int
    end_offset: int
    malformed: bool = False
    too_deep: bool = False


@dataclass(frozen=True)
class _DocumentRecord:
    ordinal: int
    value: dict[str, Any]
    byte_offset: int


_PERSONAL_FIELD_PREFIX = "~4"
_REDACTED_FIELD_PREFIX = "~5"
_PII_KEY = re.compile(
    r"(?:[^@\s]+@[^@\s]+\.[^@\s]+|\+?[\d ()-]{7,}|\d{3}-\d{2}-\d{4}|"
    r"\d+\s+[A-Za-z0-9 .'-]+\s(?:st|street|rd|road|ave|avenue|ln|lane|dr|drive))",
    re.IGNORECASE,
)
_PII_KEY_KINDS = (
    ("email", re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+", re.IGNORECASE)),
    ("ssn", re.compile(r"\d{3}-\d{2}-\d{4}")),
    ("phone", re.compile(r"\+?[\d ()-]{7,}")),
    (
        "street-address",
        re.compile(
            r"\d+\s+[A-Za-z0-9 .'-]+\s(?:st|street|rd|road|ave|avenue|ln|lane|dr|drive)",
            re.IGNORECASE,
        ),
    ),
)


def _personal_field_kind(rendered: str) -> str | None:
    """Classify a source field *name* that resembles personal data, never its value."""

    if _PII_KEY.fullmatch(rendered) is None:
        return None
    return next(kind for kind, pattern in _PII_KEY_KINDS if pattern.fullmatch(rendered))


def _encode_personal_field(rendered: str) -> str:
    encoded = base64.urlsafe_b64encode(rendered.encode()).decode().rstrip("=")
    return f"{_PERSONAL_FIELD_PREFIX}{encoded}"


def _redacted_field_label(rendered: str, kind: str) -> str:
    digest = hashlib.sha256(rendered.encode()).hexdigest()
    return f"{_REDACTED_FIELD_PREFIX}<redacted:{kind}:field-{digest}>"


def _diagnostic_field_label(rendered: str) -> str:
    """Name a rejected field without retaining a literal or reversible key."""

    digest = hashlib.sha256(rendered.encode()).hexdigest()
    return f"<redacted:source-field:{digest}>"


def _field_label(rendered: str) -> str:
    kind = _personal_field_kind(rendered)
    if kind is not None:
        return _redacted_field_label(rendered, kind)
    return rendered.replace("~", "~0").replace(".", "~1").replace("[", "~2").replace("]", "~3")


def escape_path_segment(key: object) -> str:
    """Encode one source field name into the reversible canonical flattened-path form."""

    rendered = str(key)
    size = len(rendered.encode())
    if size > DEFAULT_STREAM_BOUNDS.max_field_name_bytes:
        raise ValueError("source field name exceeds limit")
    if _personal_field_kind(rendered) is not None:
        return _encode_personal_field(rendered)
    return _field_label(rendered)


def unescape_path_segment(segment: str) -> str:
    """Reverse one canonical path segment, including a safely encoded shaped field name."""

    if segment.startswith(_PERSONAL_FIELD_PREFIX):
        payload = segment.removeprefix(_PERSONAL_FIELD_PREFIX)
        try:
            raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("invalid encoded source field name") from exc
        if _personal_field_kind(raw) is None or _encode_personal_field(raw) != segment:
            raise ValueError("invalid encoded source field name")
        return raw
    rendered = segment.replace("~3", "]").replace("~2", "[").replace("~1", ".").replace("~0", "~")
    if escape_path_segment(rendered) != segment:
        raise ValueError("invalid escaped source field name")
    return rendered


def redacted_schema_label(path: str) -> str:
    """Return a deterministic public label for a flattened field path."""

    whole_path_kind = _personal_field_kind(path)
    if whole_path_kind is not None:
        return _redacted_field_label(path, whole_path_kind)
    labels: list[str] = []
    for segment in path.split("."):
        structural_suffix = ""
        while segment.endswith("[]"):
            segment = segment[:-2]
            structural_suffix += "[]"
        if segment.startswith(_PERSONAL_FIELD_PREFIX):
            try:
                rendered = unescape_path_segment(segment)
            except ValueError:
                pass
            else:
                kind = _personal_field_kind(rendered)
                assert kind is not None
                segment = _redacted_field_label(rendered, kind)
        else:
            kind = _personal_field_kind(segment)
            if kind is not None:
                segment = _redacted_field_label(segment, kind)
        labels.append(f"{segment}{structural_suffix}")
    return ".".join(labels)


_segment = escape_path_segment


def _flatten(
    value: Any,
    *,
    bounds: StreamBounds,
    prefix: str = "",
    depth: int = 0,
) -> RawRow:
    if depth > bounds.max_nesting_depth:
        raise _RecordProblem(
            "too_deep",
            f"record nesting depth exceeds {bounds.max_nesting_depth}",
        )
    flattened: RawRow = {}
    if isinstance(value, dict):
        for key in sorted(value):
            rendered = str(key)
            name_bytes = len(rendered.encode())
            if name_bytes > bounds.max_field_name_bytes:
                raise _RecordProblem(
                    "field_name_too_long",
                    f"field {_diagnostic_field_label(rendered)} is {name_bytes} bytes; maximum is "
                    f"{bounds.max_field_name_bytes}",
                )
            path = f"{prefix}.{_segment(key)}" if prefix else _segment(key)
            nested = _flatten(value[key], bounds=bounds, prefix=path, depth=depth + 1)
            collision = flattened.keys() & nested.keys()
            if collision:
                label = redacted_schema_label(sorted(collision)[0])
                raise _RecordProblem(
                    "path_collision", f"source paths collide after escaping at {label}"
                )
            flattened.update(nested)
        return flattened
    if isinstance(value, list):
        path = f"{prefix}[]"
        if all(not isinstance(item, (dict, list)) for item in value):
            flattened[path] = value
            return flattened
        for item in value:
            nested = _flatten(item, bounds=bounds, prefix=path, depth=depth + 1)
            for nested_path, nested_value in nested.items():
                flattened.setdefault(nested_path, []).append(nested_value)
        return flattened
    flattened[prefix or "$value"] = value
    return flattened


def flatten_document(value: Any, *, bounds: StreamBounds = DEFAULT_STREAM_BOUNDS) -> RawRow:
    """Flatten one source document while enforcing per-record structural bounds."""

    try:
        return _flatten(value, bounds=bounds)
    except _RecordProblem as exc:
        raise ValueError(exc.detail) from exc


def validate_flat_row(
    row: RawRow,
    row_count: int,
    *,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
) -> RawRow:
    """Retain the legacy helper while validating only per-record field-name bounds."""

    del row_count
    for path in row:
        size = len(path.encode())
        if size > bounds.max_field_name_bytes:
            raise ValueError(
                f"field {redacted_schema_label(path)} is {size} bytes; maximum is "
                f"{bounds.max_field_name_bytes}"
            )
    return row


def csv_stream_fieldnames(
    stream: TextIO, *, bounds: StreamBounds = DEFAULT_STREAM_BOUNDS
) -> tuple[str, ...]:
    _ensure_csv_field_limit(bounds.max_record_bytes)
    names = next(csv.reader(stream), None)
    if names is None:
        raise ValueError("CSV input has no header")
    if len(names) != len(set(names)):
        raise ValueError("CSV input has duplicate column names")
    return tuple(_encode_csv_field(name, bounds) for name in names)


class _ByteCursor:
    def __init__(self, stream: BinaryIO, bounds: StreamBounds, *, offset: int = 0) -> None:
        self.stream = stream
        self.read_size = max(1, min(64 * 1024, bounds.max_chunk_bytes))
        self.buffer = b""
        self.index = 0
        self.offset = offset

    def get(self) -> int | None:
        if self.index >= len(self.buffer):
            self.buffer = self.stream.read(self.read_size)
            self.index = 0
            if not self.buffer:
                return None
        value = self.buffer[self.index]
        self.index += 1
        self.offset += 1
        return value

    def peek(self) -> int | None:
        if self.index >= len(self.buffer):
            self.buffer = self.stream.read(self.read_size)
            self.index = 0
            if not self.buffer:
                return None
        return self.buffer[self.index]

    def string_run(self) -> bytes:
        """Consume bytes up to a JSON quote or escape without crossing either byte."""

        if self.index >= len(self.buffer):
            self.buffer = self.stream.read(self.read_size)
            self.index = 0
            if not self.buffer:
                return b""
        quote = self.buffer.find(b'"', self.index)
        escape = self.buffer.find(b"\\", self.index)
        stops = [position for position in (quote, escape) if position >= 0]
        end = min(stops) if stops else len(self.buffer)
        run = self.buffer[self.index : end]
        self.index = end
        self.offset += len(run)
        return run


def _append_bounded(buffer: bytearray, byte: int, size: int, maximum: int) -> None:
    if size <= maximum:
        buffer.append(byte)


def _scan_lines(cursor: _ByteCursor, bounds: StreamBounds) -> Iterator[_ScannedRecord]:
    while True:
        start = cursor.offset
        payload = bytearray()
        size = 0
        while True:
            byte = cursor.get()
            if byte is None or byte == 0x0A:
                break
            size += 1
            _append_bounded(payload, byte, size, bounds.max_record_bytes)
        if byte is None and size == 0:
            return
        if payload.endswith(b"\r"):
            payload = payload[:-1]
            size -= 1
        yield _ScannedRecord(
            bytes(payload) if size <= bounds.max_record_bytes else None,
            size,
            start,
            cursor.offset,
        )
        if byte is None:
            return


def _scan_csv_records(cursor: _ByteCursor, bounds: StreamBounds) -> Iterator[_ScannedRecord]:
    while True:
        start = cursor.offset
        payload = bytearray()
        size = 0
        in_quotes = False
        field_start = True
        saw_any = False
        while True:
            byte = cursor.get()
            if byte is None:
                if not saw_any:
                    return
                yield _ScannedRecord(
                    bytes(payload) if size <= bounds.max_record_bytes else None,
                    size,
                    start,
                    cursor.offset,
                    malformed=in_quotes,
                )
                return
            saw_any = True
            if byte == 0x22 and in_quotes:
                if in_quotes and cursor.peek() == 0x22:
                    size += 1
                    _append_bounded(payload, byte, size, bounds.max_record_bytes)
                    escaped = cursor.get()
                    assert escaped is not None
                    size += 1
                    _append_bounded(payload, escaped, size, bounds.max_record_bytes)
                    continue
                in_quotes = False
            elif byte == 0x22 and field_start:
                in_quotes = True
            if byte in {0x0A, 0x0D} and not in_quotes:
                if byte == 0x0D and cursor.peek() == 0x0A:
                    cursor.get()
                yield _ScannedRecord(
                    bytes(payload) if size <= bounds.max_record_bytes else None,
                    size,
                    start,
                    cursor.offset,
                )
                break
            if not in_quotes:
                field_start = byte == 0x2C
            size += 1
            _append_bounded(payload, byte, size, bounds.max_record_bytes)


def _skip_json_space(cursor: _ByteCursor) -> int | None:
    while cursor.peek() in {0x09, 0x0A, 0x0D, 0x20}:
        cursor.get()
    return cursor.peek()


def _scan_json_value(cursor: _ByteCursor, bounds: StreamBounds) -> _ScannedRecord | None:
    _skip_json_space(cursor)
    first = cursor.peek()
    if first is None:
        return None
    start = cursor.offset
    payload = bytearray()
    size = 0
    depth = 0
    too_deep = False
    in_string = False
    escaped = False
    root_string_done = False
    while True:
        if in_string and not escaped:
            run = cursor.string_run()
            if run:
                remaining = max(0, bounds.max_record_bytes - size)
                if remaining:
                    payload.extend(run[:remaining])
                size += len(run)
                continue
        byte = cursor.peek()
        if byte is None:
            malformed = in_string or depth != 0
            return _ScannedRecord(
                bytes(payload) if size <= bounds.max_record_bytes else None,
                size,
                start,
                cursor.offset,
                malformed=malformed,
                too_deep=too_deep,
            )
        if not in_string and depth == 0 and size:
            if byte in {0x2C, 0x5D} or byte in {0x09, 0x0A, 0x0D, 0x20}:
                return _ScannedRecord(
                    bytes(payload) if size <= bounds.max_record_bytes else None,
                    size,
                    start,
                    cursor.offset,
                    malformed=False,
                    too_deep=too_deep,
                )
            if root_string_done:
                return _ScannedRecord(
                    bytes(payload) if size <= bounds.max_record_bytes else None,
                    size,
                    start,
                    cursor.offset,
                    malformed=True,
                    too_deep=too_deep,
                )
        byte = cursor.get()
        assert byte is not None
        size += 1
        _append_bounded(payload, byte, size, bounds.max_record_bytes)
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
                if depth == 0:
                    root_string_done = True
            continue
        if byte == 0x22:
            in_string = True
        elif byte in {0x7B, 0x5B}:
            depth += 1
            if depth > bounds.max_nesting_depth + 1:
                too_deep = True
        elif byte in {0x7D, 0x5D}:
            if depth == 0:
                return _ScannedRecord(
                    bytes(payload) if size <= bounds.max_record_bytes else None,
                    size,
                    start,
                    cursor.offset,
                    malformed=True,
                    too_deep=too_deep,
                )
            depth -= 1
            if depth == 0:
                return _ScannedRecord(
                    bytes(payload) if size <= bounds.max_record_bytes else None,
                    size,
                    start,
                    cursor.offset,
                    too_deep=too_deep,
                )


def _decode_json_record(
    scanned: _ScannedRecord,
    ordinal: int,
    bounds: StreamBounds,
) -> _DocumentRecord | RecordFailure:
    if scanned.byte_count > bounds.max_record_bytes:
        return RecordFailure(
            ordinal,
            "oversize_record",
            f"record is {scanned.byte_count} bytes; maximum is {bounds.max_record_bytes}",
            scanned.end_offset,
        )
    if scanned.too_deep:
        return RecordFailure(
            ordinal,
            "too_deep",
            f"record nesting depth exceeds {bounds.max_nesting_depth}",
            scanned.end_offset,
        )
    if scanned.malformed:
        return RecordFailure(
            ordinal,
            "malformed_json",
            "JSON structure is incomplete or has mismatched delimiters",
            scanned.end_offset,
        )
    # NDJSON records arrive from the newline scanner, so classify depth with the same
    # constant-memory structural pass before calling the recursive stdlib decoder.
    if scanned.payload is not None:
        depth_check = _scan_json_value(
            _ByteCursor(io.BytesIO(scanned.payload), bounds),
            bounds,
        )
        if depth_check is not None and depth_check.too_deep:
            return RecordFailure(
                ordinal,
                "too_deep",
                f"record nesting depth exceeds {bounds.max_nesting_depth}",
                scanned.end_offset,
            )
    try:
        value = json.loads((scanned.payload or b"").decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        return RecordFailure(
            ordinal,
            "malformed_json",
            "record is not valid UTF-8 JSON",
            scanned.end_offset,
        )
    if not isinstance(value, dict):
        return RecordFailure(
            ordinal,
            "shape_mismatch",
            "JSON record must be an object",
            scanned.end_offset,
        )
    return _DocumentRecord(ordinal, value, scanned.end_offset)


def _iter_json_document_events(
    stream: BinaryIO,
    format_: CaptureFormat,
    *,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
    resume_from: StreamCheckpoint | None = None,
) -> Iterator[_DocumentRecord | RecordFailure | StreamCheckpoint]:
    """Internal nested-document stream used by parsing and shape-preserving redaction."""

    start_offset = resume_from.byte_offset if resume_from is not None else 0
    stream.seek(start_offset)
    cursor = _ByteCursor(stream, bounds, offset=start_offset)
    records_read = resume_from.records_read if resume_from is not None else 0
    chunk_ordinal = resume_from.chunk_ordinal if resume_from is not None else 0
    chunk_records = 0
    chunk_start = start_offset

    def emit_checkpoint() -> StreamCheckpoint | None:
        nonlocal chunk_records, chunk_ordinal, chunk_start
        if (
            chunk_records >= bounds.max_chunk_records
            or cursor.offset - chunk_start >= bounds.max_chunk_bytes
        ):
            chunk_ordinal += 1
            chunk_records = 0
            chunk_start = cursor.offset
            return StreamCheckpoint(records_read, cursor.offset, chunk_ordinal)
        return None

    def emit_terminal_checkpoint() -> StreamCheckpoint | None:
        nonlocal chunk_records, chunk_ordinal, chunk_start
        if chunk_records == 0:
            return None
        chunk_ordinal += 1
        chunk_records = 0
        chunk_start = cursor.offset
        return StreamCheckpoint(records_read, cursor.offset, chunk_ordinal)

    if format_ is CaptureFormat.ndjson:
        for scanned in _scan_lines(cursor, bounds):
            if scanned.payload is not None and not scanned.payload.strip():
                continue
            records_read += 1
            chunk_records += 1
            event = _decode_json_record(scanned, records_read, bounds)
            yield event
            checkpoint = emit_checkpoint()
            if checkpoint is not None:
                yield checkpoint
        checkpoint = emit_terminal_checkpoint()
        if checkpoint is not None:
            yield checkpoint
        elif records_read == 0 and chunk_ordinal == 0:
            yield StreamCheckpoint(0, cursor.offset, 1)
        return
    if format_ is not CaptureFormat.json:
        raise ValueError(f"format {format_.value} is not a JSON format")

    if resume_from is None:
        if cursor.peek() == 0xEF:
            bom = bytes(cursor.get() or 0 for _ in range(3))
            if bom != b"\xef\xbb\xbf":
                records_read = 1
                chunk_records = 1
                yield RecordFailure(
                    1, "malformed_json", "invalid UTF-8 byte order mark", cursor.offset
                )
                checkpoint = emit_terminal_checkpoint()
                if checkpoint is not None:
                    yield checkpoint
                return
        first = _skip_json_space(cursor)
        if first is None:
            records_read = 1
            chunk_records = 1
            yield RecordFailure(1, "malformed_json", "empty JSON input", cursor.offset)
            checkpoint = emit_terminal_checkpoint()
            if checkpoint is not None:
                yield checkpoint
            return
        array = first == 0x5B
        if array:
            cursor.get()
        else:
            scanned = _scan_json_value(cursor, bounds)
            assert scanned is not None
            records_read = 1
            event = _decode_json_record(scanned, records_read, bounds)
            yield event
            chunk_records = 1
            _skip_json_space(cursor)
            if cursor.peek() is not None:
                records_read += 1
                yield RecordFailure(
                    records_read,
                    "malformed_json",
                    "trailing data follows the top-level JSON record",
                    cursor.offset,
                )
                chunk_records += 1
            checkpoint = emit_terminal_checkpoint()
            if checkpoint is not None:
                yield checkpoint
            return
    else:
        array = True

    while array:
        marker = _skip_json_space(cursor)
        if resume_from is not None or records_read:
            if marker == 0x2C:
                cursor.get()
                marker = _skip_json_space(cursor)
            elif marker == 0x5D:
                cursor.get()
                _skip_json_space(cursor)
                if cursor.peek() is not None:
                    records_read += 1
                    chunk_records += 1
                    yield RecordFailure(
                        records_read,
                        "malformed_json",
                        "trailing data follows the JSON array",
                        cursor.offset,
                    )
                checkpoint = emit_terminal_checkpoint()
                if checkpoint is not None:
                    yield checkpoint
                return
            else:
                records_read += 1
                chunk_records += 1
                yield RecordFailure(
                    records_read,
                    "malformed_json",
                    "JSON array requires a comma or closing bracket",
                    cursor.offset,
                )
                checkpoint = emit_terminal_checkpoint()
                if checkpoint is not None:
                    yield checkpoint
                return
        elif marker == 0x5D:
            cursor.get()
            _skip_json_space(cursor)
            if cursor.peek() is not None:
                yield RecordFailure(
                    1,
                    "malformed_json",
                    "trailing data follows the JSON array",
                    cursor.offset,
                )
            if records_read == 0 and chunk_ordinal == 0:
                yield StreamCheckpoint(0, cursor.offset, 1)
            return
        if marker is None:
            records_read += 1
            chunk_records += 1
            yield RecordFailure(
                records_read,
                "malformed_json",
                "JSON array is truncated before its closing bracket",
                cursor.offset,
            )
            checkpoint = emit_terminal_checkpoint()
            if checkpoint is not None:
                yield checkpoint
            return
        scanned = _scan_json_value(cursor, bounds)
        if scanned is None:
            records_read += 1
            chunk_records += 1
            yield RecordFailure(
                records_read,
                "malformed_json",
                "JSON array is truncated before its next record",
                cursor.offset,
            )
            checkpoint = emit_terminal_checkpoint()
            if checkpoint is not None:
                yield checkpoint
            return
        records_read += 1
        chunk_records += 1
        event = _decode_json_record(scanned, records_read, bounds)
        yield event
        checkpoint = emit_checkpoint()
        if checkpoint is not None:
            yield checkpoint


def _encode_csv_field(name: str, bounds: StreamBounds) -> str:
    size = len(name.encode())
    if size > bounds.max_field_name_bytes:
        raise _RecordProblem(
            "field_name_too_long",
            f"field {_diagnostic_field_label(name)} is {size} bytes; maximum is "
            f"{bounds.max_field_name_bytes}",
        )
    return _segment(name)


def _ensure_csv_field_limit(required: int) -> None:
    """Raise the process CSV field cap monotonically; per-record bytes remain bounded."""

    with _CSV_FIELD_LIMIT_LOCK:
        if csv.field_size_limit() < required:
            csv.field_size_limit(required)


def _parse_csv_record(payload: bytes, bounds: StreamBounds) -> list[str] | None:
    try:
        _ensure_csv_field_limit(bounds.max_record_bytes)
        text = payload.decode("utf-8-sig")
        rows = list(csv.reader([text], strict=True))
    except (UnicodeDecodeError, csv.Error):
        return None
    return rows[0] if len(rows) == 1 else None


def _iter_csv_events(
    stream: BinaryIO,
    *,
    bounds: StreamBounds,
    resume_from: StreamCheckpoint | None,
    checkpoints: bool,
) -> Iterator[StreamEvent]:
    stream.seek(0)
    header_cursor = _ByteCursor(stream, bounds)
    if header_cursor.peek() == 0xEF:
        bom = bytes(header_cursor.get() or 0 for _ in range(3))
        if bom != b"\xef\xbb\xbf":
            raise ValueError("CSV header has an invalid UTF-8 byte order mark")
    header = next(_scan_csv_records(header_cursor, bounds), None)
    if header is None:
        raise ValueError("CSV input has no header")
    header_values = (
        _parse_csv_record(header.payload or b"", bounds) if not header.malformed else None
    )
    if header_values is None:
        raise ValueError("CSV header is malformed or exceeds the record bound")
    header_problem: _RecordProblem | None = None
    try:
        if len(header_values) != len(set(header_values)):
            raise _RecordProblem("path_collision", "CSV header contains duplicate source paths")
        fieldnames = [_encode_csv_field(name, bounds) for name in header_values]
        if len(fieldnames) != len(set(fieldnames)):
            raise _RecordProblem("path_collision", "CSV source paths collide after escaping")
    except _RecordProblem as exc:
        header_problem = exc
        fieldnames = []

    start_offset = resume_from.byte_offset if resume_from is not None else header.end_offset
    if start_offset < header.end_offset:
        raise ValueError("resume checkpoint precedes the CSV header")
    stream.seek(start_offset)
    cursor = _ByteCursor(stream, bounds, offset=start_offset)
    records_read = resume_from.records_read if resume_from is not None else 0
    chunk_ordinal = resume_from.chunk_ordinal if resume_from is not None else 0
    chunk_records = 0
    chunk_start = start_offset
    for scanned in _scan_csv_records(cursor, bounds):
        if scanned.byte_count == 0:
            continue
        records_read += 1
        chunk_records += 1
        if scanned.byte_count > bounds.max_record_bytes:
            event: RecordOutcome = RecordFailure(
                records_read,
                "oversize_record",
                f"record is {scanned.byte_count} bytes; maximum is {bounds.max_record_bytes}",
                scanned.end_offset,
            )
        elif header_problem is not None:
            event = RecordFailure(
                records_read, header_problem.kind, header_problem.detail, scanned.end_offset
            )
        elif scanned.malformed:
            event = RecordFailure(
                records_read,
                "shape_mismatch",
                "CSV record has an unterminated quoted field",
                scanned.end_offset,
            )
        else:
            values = _parse_csv_record(scanned.payload or b"", bounds)
            if values is None or len(values) > len(fieldnames):
                event = RecordFailure(
                    records_read,
                    "shape_mismatch",
                    f"CSV record has {len(values) if values is not None else 'an invalid number of'} "
                    f"values for {len(fieldnames)} fields",
                    scanned.end_offset,
                )
            else:
                values.extend([""] * (len(fieldnames) - len(values)))
                event = {
                    fieldnames[index]: value if value != "" else None
                    for index, value in enumerate(values)
                }
        yield event
        if checkpoints and (
            chunk_records >= bounds.max_chunk_records
            or cursor.offset - chunk_start >= bounds.max_chunk_bytes
        ):
            chunk_ordinal += 1
            yield StreamCheckpoint(records_read, cursor.offset, chunk_ordinal)
            chunk_records = 0
            chunk_start = cursor.offset
    if checkpoints and chunk_records:
        chunk_ordinal += 1
        yield StreamCheckpoint(records_read, cursor.offset, chunk_ordinal)
    elif checkpoints and records_read == 0 and chunk_ordinal == 0:
        yield StreamCheckpoint(0, cursor.offset, 1)


def _flatten_document_event(
    event: _DocumentRecord | RecordFailure | StreamCheckpoint,
    bounds: StreamBounds,
) -> StreamEvent:
    if isinstance(event, (RecordFailure, StreamCheckpoint)):
        return event
    try:
        return _flatten(event.value, bounds=bounds)
    except _RecordProblem as exc:
        return RecordFailure(event.ordinal, exc.kind, exc.detail, event.byte_offset)


def _iter_binary_events(
    stream: BinaryIO,
    format_: CaptureFormat,
    *,
    bounds: StreamBounds,
    resume_from: StreamCheckpoint | None = None,
    checkpoints: bool = False,
) -> Iterator[StreamEvent]:
    if resume_from is not None and not checkpoints:
        raise ValueError("resume checkpoints are supported only by file event streams")
    if format_ is CaptureFormat.csv:
        yield from _iter_csv_events(
            stream,
            bounds=bounds,
            resume_from=resume_from,
            checkpoints=checkpoints,
        )
        return
    if format_ not in {CaptureFormat.json, CaptureFormat.ndjson}:
        raise ValueError(f"format {format_.value} must be decrypted before parsing")
    for event in _iter_json_document_events(
        stream,
        format_,
        bounds=bounds,
        resume_from=resume_from,
    ):
        flattened = _flatten_document_event(event, bounds)
        if isinstance(flattened, StreamCheckpoint) and not checkpoints:
            continue
        yield flattened


class _TextByteStream:
    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.pending = bytearray()

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = 64 * 1024
        while len(self.pending) < size:
            text = self.stream.read(max(1, (size - len(self.pending)) // 4))
            if not text:
                break
            self.pending.extend(text.encode("utf-8"))
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result

    def seek(self, offset: int) -> int:
        self.stream.seek(0)
        self.pending.clear()
        remaining = offset
        while remaining:
            consumed = self.read(min(remaining, 64 * 1024))
            if not consumed:
                raise ValueError("text stream byte offset exceeds its encoded content")
            remaining -= len(consumed)
        return offset


def iter_text_rows(
    stream: TextIO,
    format_: CaptureFormat,
    *,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
) -> Iterator[RecordOutcome]:
    """Stream per-record outcomes from an already-authenticated text stream."""

    adapter = _TextByteStream(stream)
    for event in _iter_binary_events(adapter, format_, bounds=bounds):  # type: ignore[arg-type]
        assert not isinstance(event, StreamCheckpoint)
        yield event


def iter_rows(
    payload: bytes,
    format_: CaptureFormat,
    *,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
) -> Iterator[RecordOutcome]:
    """Yield per-record outcomes from caller-owned bytes without an artifact-size limit."""

    for event in _iter_binary_events(io.BytesIO(payload), format_, bounds=bounds):
        assert not isinstance(event, StreamCheckpoint)
        yield event


def iter_stream_events(
    payload: bytes,
    format_: CaptureFormat,
    *,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
    resume_from: StreamCheckpoint | None = None,
) -> Iterator[StreamEvent]:
    """Yield bounded records and durable checkpoints from authenticated bytes."""

    yield from _iter_binary_events(
        io.BytesIO(payload),
        format_,
        bounds=bounds,
        resume_from=resume_from,
        checkpoints=True,
    )


def iter_file_rows(
    path: str | Path,
    format_: CaptureFormat,
    *,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
    resume_from: StreamCheckpoint | None = None,
) -> Iterator[StreamEvent]:
    """Stream rows, failures, and deterministic byte-offset checkpoints from a file."""

    with Path(path).open("rb") as stream:
        yield from _iter_binary_events(
            stream,
            format_,
            bounds=bounds,
            resume_from=resume_from,
            checkpoints=True,
        )


def csv_file_fieldnames(
    path: str | Path, *, bounds: StreamBounds = DEFAULT_STREAM_BOUNDS
) -> tuple[str, ...]:
    with Path(path).open("r", encoding="utf-8-sig", newline="") as stream:
        return csv_stream_fieldnames(stream, bounds=bounds)


__all__ = [
    "DEFAULT_STREAM_BOUNDS",
    "RawRow",
    "RecordFailure",
    "RecordOutcome",
    "SourceRecordError",
    "StreamBounds",
    "StreamCheckpoint",
    "StreamEvent",
    "csv_file_fieldnames",
    "csv_stream_fieldnames",
    "escape_path_segment",
    "flatten_document",
    "iter_file_rows",
    "iter_rows",
    "iter_stream_events",
    "iter_text_rows",
    "redacted_schema_label",
    "unescape_path_segment",
    "validate_flat_row",
]
