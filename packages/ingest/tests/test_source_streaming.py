from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from mip_contracts.source_chassis import CaptureFormat, EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_ingest.source_chassis import CaptureService
from mip_ingest.source_profile import PARSER_VERSION, profile_rows
from mip_ingest.source_raw import (
    RecordFailure,
    SourceRecordError,
    StreamBounds,
    StreamCheckpoint,
    iter_file_rows,
    iter_rows,
)
from mip_ingest.source_redaction import redact_file
from mip_ingest.vault import Vault


def _rows(events):
    return [event for event in events if isinstance(event, dict)]


def _failures(events):
    return [event for event in events if isinstance(event, RecordFailure)]


def _nested(depth: int) -> bytes:
    value = b"1"
    for index in range(depth):
        value = b'{"level' + str(index).encode() + b'":' + value + b"}"
    return value


def test_record_byte_boundary_is_inclusive_and_next_record_survives() -> None:
    exact = b'{"v":"' + b"x" * 8 + b'"}'
    assert len(exact) == 16
    oversized = exact[:-1] + b"x" + exact[-1:]
    bounds = StreamBounds(max_record_bytes=16, max_chunk_records=10, max_chunk_bytes=32)
    events = list(
        iter_rows(exact + b"\n" + oversized + b'\n{"id":3}\n', CaptureFormat.ndjson, bounds=bounds)
    )
    assert _rows(events) == [{"v": "xxxxxxxx"}, {"id": 3}]
    assert [(failure.ordinal, failure.kind) for failure in _failures(events)] == [
        (2, "oversize_record")
    ]


def test_depth_and_utf8_field_name_boundaries_are_per_record() -> None:
    depth_bounds = StreamBounds(
        max_record_bytes=1_024,
        max_chunk_records=10,
        max_chunk_bytes=1_024,
        max_nesting_depth=2,
        max_field_name_bytes=32,
    )
    depth_events = list(
        iter_rows(
            _nested(2) + b"\n" + _nested(3) + b'\n{"ok":1}\n',
            CaptureFormat.ndjson,
            bounds=depth_bounds,
        )
    )
    assert len(_rows(depth_events)) == 2
    assert [(failure.ordinal, failure.kind) for failure in _failures(depth_events)] == [
        (2, "too_deep")
    ]

    name_bounds = StreamBounds(
        max_record_bytes=1_024,
        max_chunk_records=10,
        max_chunk_bytes=1_024,
        max_nesting_depth=8,
        max_field_name_bytes=4,
    )
    name_events = list(
        iter_rows(
            '{"éé":1}\n{"ééa":2}\n{"ok":3}\n'.encode(),
            CaptureFormat.ndjson,
            bounds=name_bounds,
        )
    )
    assert _rows(name_events) == [{"éé": 1}, {"ok": 3}]
    failure = _failures(name_events)[0]
    assert failure.kind == "field_name_too_long"
    assert "5 bytes" in failure.detail


def test_deep_and_large_numeric_json_are_diagnostics_and_stream_continues() -> None:
    bounds = StreamBounds(
        max_record_bytes=16_384,
        max_chunk_records=10,
        max_chunk_bytes=256,
        max_nesting_depth=8,
    )
    payload = _nested(100) + b"\n" + b'{"n":' + b"9" * 5_000 + b'}\n{"ok":true}\n'
    events = list(iter_rows(payload, CaptureFormat.ndjson, bounds=bounds))
    assert [(failure.ordinal, failure.kind) for failure in _failures(events)] == [
        (1, "too_deep"),
        (2, "malformed_json"),
    ]
    assert _rows(events) == [{"ok": True}]


def test_json_scanner_ignores_delimiters_in_strings_and_reports_trailing_data() -> None:
    bounds = StreamBounds(max_record_bytes=128, max_chunk_records=2, max_chunk_bytes=16)
    payload = b'[{"text":"comma, bracket] brace} quote\\""},{"id":2}]'
    assert _rows(iter_rows(payload, CaptureFormat.json, bounds=bounds)) == [
        {"text": 'comma, bracket] brace} quote"'},
        {"id": 2},
    ]
    failure = _failures(iter_rows(b"[] garbage", CaptureFormat.json, bounds=bounds))[0]
    assert failure.kind == "malformed_json"
    assert failure.byte_offset == 3


def test_csv_embedded_quote_and_quoted_multiline_records_remain_distinct() -> None:
    bounds = StreamBounds(max_record_bytes=128, max_chunk_records=2, max_chunk_bytes=8)
    payload = 'name,n\r\nAbc"Def,1\r\n"héllo\r\nworld",2\r\nGood,3\r\n'.encode()
    assert list(iter_rows(payload, CaptureFormat.csv, bounds=bounds)) == [
        {"name": 'Abc"Def', "n": "1"},
        {"name": "héllo\r\nworld", "n": "2"},
        {"name": "Good", "n": "3"},
    ]


def test_large_csv_scalar_uses_record_bound_and_following_row_survives() -> None:
    scalar = b"x" * 200_000
    exact = b"1," + scalar
    oversized = b"2," + scalar + b"x"
    bounds = StreamBounds(
        max_record_bytes=len(exact),
        max_chunk_records=10,
        max_chunk_bytes=64 * 1024,
    )
    events = list(
        iter_rows(
            b"id,value\n" + exact + b"\n" + oversized + b"\n3,ok\n",
            CaptureFormat.csv,
            bounds=bounds,
        )
    )
    rows = _rows(events)
    assert rows[0]["id"] == "1" and len(rows[0]["value"]) == 200_000
    assert rows[1] == {"id": "3", "value": "ok"}
    assert [(failure.ordinal, failure.kind) for failure in _failures(events)] == [
        (2, "oversize_record")
    ]


def test_csv_blank_lines_and_cr_only_records_match_dict_reader_behavior() -> None:
    payload = b'id,text\r\r1,"hello\rworld"\r\r2,ok\r'
    bounds = StreamBounds(max_record_bytes=128, max_chunk_records=1, max_chunk_bytes=128)
    assert list(iter_rows(payload, CaptureFormat.csv, bounds=bounds)) == [
        {"id": "1", "text": "hello\rworld"},
        {"id": "2", "text": "ok"},
    ]


@pytest.mark.parametrize(
    ("format_", "payload", "expected"),
    [
        (
            CaptureFormat.json,
            '[{"id":1,"text":"é,]"},{"id":2},{"id":3},{"id":4}]'.encode(),
            [{"id": 1, "text": "é,]"}, {"id": 2}, {"id": 3}, {"id": 4}],
        ),
        (
            CaptureFormat.ndjson,
            '{"id":1,"text":"é"}\r\n{"id":2}\r\n{"id":3}\r\n{"id":4}\r\n'.encode(),
            [{"id": 1, "text": "é"}, {"id": 2}, {"id": 3}, {"id": 4}],
        ),
        (
            CaptureFormat.csv,
            'id,text\r\n1,"héllo\r\nworld"\r\n2,a\r\n3,b\r\n4,c\r\n'.encode(),
            [
                {"id": "1", "text": "héllo\r\nworld"},
                {"id": "2", "text": "a"},
                {"id": "3", "text": "b"},
                {"id": "4", "text": "c"},
            ],
        ),
        (
            CaptureFormat.csv,
            'id,text\r1,"héllo\rworld"\r2,a\r3,b\r4,c\r'.encode(),
            [
                {"id": "1", "text": "héllo\rworld"},
                {"id": "2", "text": "a"},
                {"id": "3", "text": "b"},
                {"id": "4", "text": "c"},
            ],
        ),
    ],
)
def test_checkpoints_resume_on_exact_utf8_record_boundaries(
    tmp_path, format_, payload, expected
) -> None:
    source = tmp_path / f"source.{format_.value}"
    source.write_bytes(payload)
    bounds = StreamBounds(max_record_bytes=256, max_chunk_records=2, max_chunk_bytes=256)
    uninterrupted = list(iter_file_rows(source, format_, bounds=bounds))
    assert list(iter_file_rows(source, format_, bounds=bounds)) == uninterrupted
    checkpoints = [event for event in uninterrupted if isinstance(event, StreamCheckpoint)]
    assert [checkpoint.records_read for checkpoint in checkpoints] == [2, 4]
    first = checkpoints[0]
    assert payload[first.byte_offset :].lstrip().startswith((b",", b"{", b"3"))

    resumed = list(iter_file_rows(source, format_, bounds=bounds, resume_from=first))
    combined = _rows(uninterrupted[: uninterrupted.index(first)]) + _rows(resumed)
    assert combined == expected
    assert [event for event in resumed if isinstance(event, StreamCheckpoint)] == checkpoints[1:]


class _TrackedFile:
    def __init__(self, payload: bytes) -> None:
        self.stream = io.BytesIO(payload)
        self.bytes_read = 0
        self.maximum_request = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        self.maximum_request = max(self.maximum_request, size)
        chunk = self.stream.read(size)
        self.bytes_read += len(chunk)
        return chunk

    def seek(self, offset: int) -> int:
        return self.stream.seek(offset)


def test_json_yields_before_full_file_read_and_caps_each_refill(monkeypatch, tmp_path) -> None:
    payload = b'[{"id":1},' + b'{"padding":"' + b"x" * 1_000 + b'"}]'
    source = tmp_path / "source.json"
    source.write_bytes(payload)
    tracked = _TrackedFile(payload)
    original_open = Path.open

    def tracked_open(path: Path, *args, **kwargs):
        if path == source:
            return tracked
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked_open)
    bounds = StreamBounds(max_record_bytes=2_000, max_chunk_records=10, max_chunk_bytes=16)
    events = iter_file_rows(source, CaptureFormat.json, bounds=bounds)
    assert next(events) == {"id": 1}
    assert tracked.bytes_read < len(payload)
    assert tracked.maximum_request <= bounds.max_chunk_bytes


def test_large_valid_artifact_streams_without_retaining_rows(tmp_path) -> None:
    source = tmp_path / "large.ndjson"
    value = b"x" * (1024 * 1024)
    with source.open("wb") as stream:
        for ordinal in range(64):
            stream.write(b'{"ordinal":' + str(ordinal).encode() + b',"value":"' + value + b'"}\n')
    bounds = StreamBounds(
        max_record_bytes=2 * 1024 * 1024,
        max_chunk_records=5,
        max_chunk_bytes=64 * 1024,
    )
    rows_seen = 0
    checkpoints = 0
    for event in iter_file_rows(source, CaptureFormat.ndjson, bounds=bounds):
        if isinstance(event, StreamCheckpoint):
            checkpoints += 1
        else:
            assert isinstance(event, dict)
            assert event["ordinal"] == rows_seen
            rows_seen += 1
    assert source.stat().st_size > 64 * 1024 * 1024
    assert rows_seen == 64
    assert checkpoints == 64


def test_oversize_json_record_is_drained_and_following_record_parses(tmp_path) -> None:
    source = tmp_path / "oversize.json"
    with source.open("wb") as stream:
        stream.write(b'[{"payload":"')
        for _ in range(1_600):
            stream.write(b"x" * (64 * 1024))
        stream.write(b'"},{"id":2}]')
    bounds = StreamBounds(
        max_record_bytes=64 * 1024, max_chunk_records=10, max_chunk_bytes=64 * 1024
    )
    events = list(iter_file_rows(source, CaptureFormat.json, bounds=bounds))
    failure = _failures(events)[0]
    assert failure.kind == "oversize_record"
    assert "payload" not in failure.detail
    assert _rows(events) == [{"id": 2}]


def test_truncated_ndjson_and_csv_shape_errors_are_per_record() -> None:
    bounds = StreamBounds(max_record_bytes=128, max_chunk_records=10, max_chunk_bytes=32)
    ndjson = list(
        iter_rows(b'{"id":1}\n{"secret":"unterminated', CaptureFormat.ndjson, bounds=bounds)
    )
    assert _rows(ndjson) == [{"id": 1}]
    assert _failures(ndjson)[0].kind == "malformed_json"
    assert "secret" not in _failures(ndjson)[0].detail

    csv_events = list(iter_rows(b"id,name\n1,a,extra\n2,b\n", CaptureFormat.csv, bounds=bounds))
    assert _failures(csv_events)[0].kind == "shape_mismatch"
    assert _rows(csv_events) == [{"id": "2", "name": "b"}]


def test_capture_exposes_failures_and_legacy_row_callers_fail_explicitly(tmp_path) -> None:
    payload = b'{"id":1}\n{"private":"unterminated\n{"id":3}\n'
    service = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()),
        store=InMemoryStore(),
    )
    artifact = service.capture(
        payload,
        source_id="fixture",
        filename="records.ndjson",
        format_=CaptureFormat.ndjson,
        evidence_scope=EvidenceScope.fixture,
    )
    events = list(service.events(artifact))
    assert _rows(events) == [{"id": 1}, {"id": 3}]
    assert _failures(events)[0].kind == "malformed_json"
    assert "private" not in _failures(events)[0].detail
    with pytest.raises(SourceRecordError) as raised:
        list(service.rows(artifact))
    assert raised.value.failure == _failures(events)[0]
    profile = service.profile(artifact)
    assert profile.row_count == 2


def test_old_parser_profile_cannot_suppress_current_record_diagnostics(tmp_path) -> None:
    store = InMemoryStore()
    service = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()),
        store=store,
    )
    artifact = service.capture(
        b'{"id":1}\n{"private":"unterminated',
        source_id="fixture",
        filename="records.ndjson",
        format_=CaptureFormat.ndjson,
        evidence_scope=EvidenceScope.fixture,
    )
    old = profile_rows(
        [{"id": 1}],
        artifact_checksum=artifact.artifact_checksum,
        parser_version="source-neutral-v2-bounded-paths",
    )
    store.record_profile(old)
    assert PARSER_VERSION == "source-neutral-v3-streaming"
    current = service.profile(artifact)
    assert current.parser_version == PARSER_VERSION
    assert current.row_count == 1
    assert _failures(service.events(artifact))[0].kind == "malformed_json"


@pytest.mark.parametrize("custom_first", [False, True])
def test_profile_cache_binds_actual_parser_bounds(tmp_path, custom_first) -> None:
    service = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()),
        store=InMemoryStore(),
    )
    payload = _nested(70) if custom_first else b'{"value":"a valid long scalar"}'
    artifact = service.capture(
        payload,
        source_id="fixture",
        filename="records.json",
        format_=CaptureFormat.json,
        evidence_scope=EvidenceScope.fixture,
    )
    if custom_first:
        service.profile(artifact, bounds=StreamBounds(max_nesting_depth=128))
        default = service.profile(artifact)
        assert default.parser_version == PARSER_VERSION
        assert default.row_count == 0
        assert _failures(service.events(artifact))[0].kind == "too_deep"
    else:
        service.profile(artifact)
        strict_bounds = StreamBounds(max_record_bytes=16)
        strict = service.profile(artifact, bounds=strict_bounds)
        assert strict.parser_version != PARSER_VERSION
        assert strict.row_count == 0
        assert _failures(service.events(artifact, bounds=strict_bounds))[0].kind == (
            "oversize_record"
        )


@pytest.mark.parametrize("chunk_bytes", [1, 2, 3])
def test_redaction_preserves_bom_array_shape_with_small_refills(tmp_path, chunk_bytes) -> None:
    source = tmp_path / "source.json"
    destination = tmp_path / "redacted.json"
    source.write_bytes(
        b'\xef\xbb\xbf[{"id":"a","email":"a@example.test"},{"id":"b","email":"b@example.test"}]'
    )
    redact_file(
        source,
        destination,
        format_=CaptureFormat.json,
        key_fields=("id",),
        key=b"k" * 32,
        bounds=StreamBounds(max_chunk_bytes=chunk_bytes),
    )
    result = json.loads(destination.read_text())
    assert isinstance(result, list) and len(result) == 2
    assert all(set(row) == {"id", "email"} for row in result)
    assert "@example.test" not in destination.read_text()
