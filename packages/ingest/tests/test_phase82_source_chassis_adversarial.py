from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    EvidenceScope,
    MappingProposal,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    canonical_json,
    mapping_proposal_checksum,
    observation_identity,
)
from mip_contracts.testing import InMemoryStore
from mip_ingest import source_raw
from mip_ingest.source_chassis import (
    CaptureService,
    FileDropKeyError,
    ReplayService,
    approve_mapping,
)
from mip_ingest.source_mapping import diff_mappings, lint_mapping, propose_mapping
from mip_ingest.source_profile import (
    MAX_PROFILE_DISTINCT,
    profile_for_presentation,
    profile_rows,
)
from mip_ingest.source_raw import (
    DEFAULT_STREAM_BOUNDS,
    RecordFailure,
    StreamBounds,
    escape_path_segment,
    iter_rows,
    redacted_schema_label,
    unescape_path_segment,
)
from mip_ingest.source_redaction import redact_file, redact_value
from mip_ingest.vault import Vault, VaultKeyError

NOW = datetime(2026, 8, 8, tzinfo=UTC)
LEGACY_SOURCE_FIXTURE_FINGERPRINTS = {
    "packages/contracts/tests/fixtures/attributed_notes_v1.json": "4af1b396ab3171646729105ef4429b8d8b6c0fa852f6336d5fceef110ebb03ff",
    "packages/contracts/tests/fixtures/contact_points.json": "2bde2ca58d985aad8b5467c6b53d10887e52b746472f81256b9ee6e4bf0aa108",
    "packages/orchestrator/tests/fixtures/epic614/coverage_snapshots.json": "25aa89245b88a7a55cfdc580037444c57be66457c4a29db8503a4a75a73479ae",
    "packages/retrieval/tests/fixtures/parallel_task/create_202_queued.json": "a8244e6b19ea74d11444f061512a1688df21246e98de4034c53ec480185da212",
    "packages/retrieval/tests/fixtures/parallel_task/error_401_unauthorized.json": "136ddd14dfcd1cbf240c75bb1a102391a133e8068969026ac34c588e1c9bf894",
    "packages/retrieval/tests/fixtures/parallel_task/malformed_create_missing_fields.json": "87808d8169c5489d68f0cc25edcf7a05ee599f85e4c1d91bf170c9081afd98b4",
    "packages/retrieval/tests/fixtures/parallel_task/malformed_result_basis_missing_reasoning.json": "82b23f3c1422829a76d498cce48e48388625171a4fc135e9ba5af243c1b23ae9",
    "packages/retrieval/tests/fixtures/parallel_task/malformed_result_citation_missing_url.json": "2c3713a90c01472c168c3ae863a291ac615c931e4c800d51640c7842b81b9839",
    "packages/retrieval/tests/fixtures/parallel_task/malformed_result_status_not_completed.json": "ed44a9c8f6bcf4e1f0b262222b647930cf82629dbdae31424387950f0c5ceeaf",
    "packages/retrieval/tests/fixtures/parallel_task/result_completed_json.json": "f52201dcd85adc5b4168490d4467f0f77e452b6f585ed1ec370413312a132c0e",
    "packages/retrieval/tests/fixtures/parallel_task/result_completed_text.json": "a372ae86f0d44879fdfa64b6af4c8a6f50bdc3b30ea8559a249566ec836a10f4",
    "packages/retrieval/tests/fixtures/parallel_task/status_action_required.json": "a8244e6b19ea74d11444f061512a1688df21246e98de4034c53ec480185da212",
    "packages/retrieval/tests/fixtures/parallel_task/status_cancelled.json": "a8244e6b19ea74d11444f061512a1688df21246e98de4034c53ec480185da212",
    "packages/retrieval/tests/fixtures/parallel_task/status_cancelling.json": "1548e5ea3b971e64a72364ada0ab0369d2d95c9b2b278a36d64e6abd1e7ae1be",
    "packages/retrieval/tests/fixtures/parallel_task/status_completed.json": "a8244e6b19ea74d11444f061512a1688df21246e98de4034c53ec480185da212",
    "packages/retrieval/tests/fixtures/parallel_task/status_failed.json": "3c8571b7c5e305c0926a61edebd7ac856f0c49897e9616128659f28b3b8f60d8",
    "packages/retrieval/tests/fixtures/parallel_task/status_running.json": "a8244e6b19ea74d11444f061512a1688df21246e98de4034c53ec480185da212",
    "packages/retrieval/tests/fixtures/parallel_task/status_undocumented.json": "a8244e6b19ea74d11444f061512a1688df21246e98de4034c53ec480185da212",
    "packages/watch/tests/fixtures/precision_corpus/corpus.json": "ee8027c9d48fc5a62bf14d3bc26eb99800f052ba7003ea9655a0c646ef35da8c",
    "packages/ingest/tests/fixtures/roster/example-roster.csv": "3a8a43ffcd4430c8564f2cfd22967296e0e3159bfc109d68413c72362397f7b8",
}


@pytest.mark.parametrize(
    ("format_", "payload", "expected"),
    [
        (CaptureFormat.csv, b"id,nested\n1,value\n", {"id": "1", "nested": "value"}),
        (CaptureFormat.json, b'[{"id":1,"nested":{"flag":true}}]', {"id": 1, "nested.flag": True}),
        (
            CaptureFormat.ndjson,
            b'{"id":1,"nested":{"flag":true}}\n',
            {"id": 1, "nested.flag": True},
        ),
    ],
)
def test_streaming_parser_format_matrix(format_, payload, expected) -> None:
    assert next(iter_rows(payload, format_)) == expected


@pytest.mark.parametrize(
    "payload",
    [b"id,id\n1,2\n", b'{"id":1}\n[]\n', b"[1,2]", b'{"id":1} trailing'],
)
def test_streaming_parsers_reject_ambiguous_or_malformed_shapes(payload) -> None:
    format_ = (
        CaptureFormat.csv
        if payload.startswith(b"id")
        else (CaptureFormat.ndjson if b"\n" in payload else CaptureFormat.json)
    )
    outcomes = list(iter_rows(payload, format_))
    assert any(isinstance(outcome, RecordFailure) for outcome in outcomes)


def test_parser_paths_are_reversibly_escaped_without_collisions() -> None:
    fixture = Path(__file__).parent / "fixtures" / "source_chassis" / "colliding_escaped_names.json"
    row = next(iter_rows(fixture.read_bytes(), CaptureFormat.json))
    assert row == {
        "a~1b": "literal dotted key",
        "a.b": "nested key",
        "items~2~3": "literal brackets",
        "items[]": ["array path"],
    }


def test_parser_still_rejects_depth_bombs() -> None:
    payload = b'{"deep":{"a":{"b":{"c":{"d":{"e":{"f":{"g":{"h":{"i":{"j":{"k":{"l":{"m":{"n":{"o":{"p":{"q":1}}}}}}}}}}}}}}}}}}'
    bounds = StreamBounds(max_nesting_depth=16)
    assert list(iter_rows(payload, CaptureFormat.json, bounds=bounds)) == [
        RecordFailure(
            ordinal=1,
            kind="too_deep",
            detail="record nesting depth exceeds 16",
            byte_offset=len(payload),
        )
    ]


@pytest.mark.parametrize(
    ("fixture_name", "format_", "literal_names"),
    [
        ("email_shaped_header.csv", CaptureFormat.csv, ("person@example.test",)),
        ("street_shaped_header.json", CaptureFormat.json, ("123 Secret Road",)),
        (
            "ssn_and_phone_headers.ndjson",
            CaptureFormat.ndjson,
            ("123-45-6789", "+1 (555) 010-4477"),
        ),
    ],
)
def test_personal_looking_field_names_parse_with_redacted_profile_labels(
    fixture_name, format_, literal_names
) -> None:
    fixture = Path(__file__).parent / "fixtures" / "source_chassis" / fixture_name
    rows = list(iter_rows(fixture.read_bytes(), format_))
    profile = profile_rows(rows, artifact_checksum=hashlib.sha256(fixture.read_bytes()).hexdigest())
    public_profile = profile_for_presentation(profile)
    public_rendered = json.dumps(public_profile, sort_keys=True)

    for literal_name in literal_names:
        encoded = escape_path_segment(literal_name)
        assert encoded != literal_name
        assert unescape_path_segment(encoded) == literal_name
        assert any(encoded in field.path for field in profile.fields)
        assert literal_name not in profile.model_dump_json()
        assert literal_name not in public_rendered
        assert "<redacted:" in redacted_schema_label(encoded)
    assert all(
        sample.startswith("<redacted:")
        for field in profile.fields
        if "<redacted:" in redacted_schema_label(field.path)
        for sample in field.redacted_samples
    )


def test_personal_field_encoding_is_reversible_bounded_and_collision_safe(monkeypatch) -> None:
    shaped_names = (
        "person.name[1]@example.test",
        "other.name[1]@example.test",
        "123-45-6789",
        "+1 (555) 010-4477",
        "123 Secret Road",
    )
    encoded = tuple(escape_path_segment(name) for name in shaped_names)
    public_labels = tuple(redacted_schema_label(path) for path in encoded)
    assert len(set(encoded)) == len(shaped_names)
    assert len(set(public_labels)) == len(shaped_names)
    assert tuple(unescape_path_segment(path) for path in encoded) == shaped_names
    assert all(name not in path for name, path in zip(shaped_names, encoded, strict=True))
    assert escape_path_segment("~4looks-reserved") == "~04looks-reserved"
    assert escape_path_segment(public_labels[0]) != public_labels[0]

    maximum = DEFAULT_STREAM_BOUNDS.max_field_name_bytes
    exact_name = f"{'a' * (maximum - len('@x.test'))}@x.test"
    assert unescape_path_segment(escape_path_segment(exact_name)) == exact_name
    with pytest.raises(ValueError, match="field name exceeds"):
        escape_path_segment(f"a{exact_name}")

    monkeypatch.setattr(source_raw, "_segment", lambda _: "collision")
    with pytest.raises(ValueError, match="paths collide after escaping"):
        source_raw.flatten_document({"first": 1, "second": 2})


def test_mapping_lint_and_diff_publish_redacted_personal_field_labels() -> None:
    literal = "person@example.test"
    encoded = escape_path_segment(literal)
    rows = [{encoded: "benign", "member_id": "1"}]
    profile = profile_rows(rows, artifact_checksum="a" * 64)
    proposal = propose_mapping(
        profile,
        source_id="fixture-source",
        evidence_scope=EvidenceScope.fixture,
        version="v1",
        now=NOW,
    )
    unsafe_reference = proposal.model_copy(update={"identity_paths": (literal,)})
    lint = lint_mapping(unsafe_reference, profile, rows, token_key=b"m" * 32)
    assert literal not in lint.model_dump_json()
    assert redacted_schema_label(encoded) in lint.unmapped_fields
    assert redacted_schema_label(literal) in lint.missing_fields

    old = proposal.model_copy(update={"fields": {"member_id": None}})
    old = old.model_copy(update={"proposal_checksum": mapping_proposal_checksum(old)})
    changed = proposal.model_copy(update={"fields": {**proposal.fields, encoded: "identity"}})
    changed = changed.model_copy(update={"proposal_checksum": mapping_proposal_checksum(changed)})
    diff = diff_mappings(old, changed)
    assert diff.added == {redacted_schema_label(encoded): "identity"}
    assert literal not in diff.model_dump_json()


def test_replay_addresses_the_exact_encoded_field_and_vault_keeps_source_bytes(tmp_path) -> None:
    literal = "person@example.test"
    payload = f"{literal},display\nsource-1,Benign\n".encode()
    store = InMemoryStore()
    service = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()), store=store
    )
    artifact = service.capture(
        payload,
        source_id="fixture-source",
        filename="rows.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        completeness="complete",
        received_at=NOW,
    )
    profile = service.profile(artifact)
    encoded = escape_path_segment(literal)
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    proposal = proposal.model_copy(
        update={
            "fields": {encoded: "source_record_id", "display": "display_name"},
            "identity_paths": (encoded,),
        }
    )
    proposal = proposal.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(proposal)}
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:k17-encoded-field",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    receipt = ReplayService(capture=service, store=store).replay(
        artifact,
        mapping=proposal,
        effective_cutoff=NOW,
        watermark="fixture:1",
    )
    observation = store.observations_for_source(artifact.source_id, artifact.evidence_scope)[0]
    assert receipt.canonicalized_count == 1
    assert observation.source_record_id == "source-1"
    assert observation.canonical_fields["display_name"] == "Benign"
    assert service.plaintext(artifact) == payload


def test_previously_parseable_committed_fixture_fingerprints_are_unchanged() -> None:
    root = Path(__file__).parents[3]
    actual: dict[str, str] = {}
    for relative_path in LEGACY_SOURCE_FIXTURE_FINGERPRINTS:
        fixture = root / relative_path
        format_ = CaptureFormat(fixture.suffix.removeprefix("."))
        rows = iter_rows(fixture.read_bytes(), format_)
        actual[relative_path] = profile_rows(rows, artifact_checksum="a" * 64).schema_fingerprint
    assert actual == LEGACY_SOURCE_FIXTURE_FINGERPRINTS


def test_redacted_schema_label_is_not_imported_across_component_boundaries() -> None:
    root = Path(__file__).parents[3]
    importers: list[str] = []
    for path in sorted((root / "packages").glob("*/src/**/*.py")):
        if "packages/ingest/src/mip_ingest" in path.as_posix():
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                alias.name == "redacted_schema_label" for alias in node.names
            ):
                importers.extend([path.relative_to(root).as_posix()])
    assert importers == []


def test_parser_has_no_artifact_limit_but_isolates_an_oversize_record() -> None:
    bounds = StreamBounds(max_record_bytes=32, max_chunk_records=2, max_chunk_bytes=64)
    payload = b'{"id":1}\n' * 20 + b'{"value":"' + b"x" * 32 + b'"}\n{"id":2}\n'
    outcomes = list(iter_rows(payload, CaptureFormat.ndjson, bounds=bounds))
    failures = [outcome for outcome in outcomes if isinstance(outcome, RecordFailure)]
    rows = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    assert len(rows) == 21
    assert failures == [
        RecordFailure(
            ordinal=21,
            kind="oversize_record",
            detail="record is 44 bytes; maximum is 32",
            byte_offset=len(payload) - len(b'{"id":2}\n'),
        )
    ]


def test_profile_is_fixed_memory_conservative_at_high_cardinality_and_suppresses_mixed_time() -> (
    None
):
    rows = (
        {
            "id": index,
            "other": f"value-{index}",
            "occurred_at": "broken" if index == 7 else "2026-01-01T00:00:00Z",
        }
        for index in range(100_000)
    )
    profile = profile_rows(rows, artifact_checksum="f" * 64)
    by_path = {field.path: field for field in profile.fields}
    assert MAX_PROFILE_DISTINCT < 100_000
    assert by_path["id"].cardinality_band.value == "high"
    assert by_path["id"].candidate_key_unique is False
    assert by_path["id"].duplicate_rate is None
    assert by_path["id"].duplicate_rate_lower_bound == 0
    assert by_path["id"].duplicate_rate_upper_bound > 0
    assert profile.duplicate_row_rate is None
    assert by_path["occurred_at"].time_min is None
    assert by_path["occurred_at"].time_max is None


def test_bounded_profile_never_publishes_a_false_exact_rate_after_overflow() -> None:
    rows = [{"id": index} for index in range(MAX_PROFILE_DISTINCT + 1)]
    rows.append({"id": MAX_PROFILE_DISTINCT})
    profile = profile_rows(rows, artifact_checksum="e" * 64)
    field = profile.fields[0]
    actual = 1 / len(rows)
    assert field.duplicate_rate is None
    assert field.duplicate_rate_lower_bound <= actual <= field.duplicate_rate_upper_bound
    assert field.candidate_key_unique is False
    assert profile.duplicate_row_rate is None
    assert (
        profile.duplicate_row_rate_lower_bound <= actual <= profile.duplicate_row_rate_upper_bound
    )


def test_canonical_json_vectors_cover_numeric_unicode_escape_and_nested_shape() -> None:
    assert canonical_json(1) == canonical_json(1.0) == "1"
    assert canonical_json(-0.0) == canonical_json(0.0) == "0"
    assert canonical_json(1e20) == "100000000000000000000"
    assert canonical_json(1e-20) == "0.00000000000000000001"
    assert canonical_json({"é": ["line\n\t\u0001", {"a": -0.0}], "😀": 1e-20}) == (
        '{"é":["line\\n\\t\\u0001",{"a":0}],"😀":0.00000000000000000001}'
    )
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="non-finite"):
            canonical_json(value)
    with pytest.raises(ValueError, match=r"U\+0000"):
        canonical_json("\x00")
    with pytest.raises(ValueError, match="six fractional digits"):
        ReplayKey.model_validate_json(
            json.dumps(
                {
                    "source_id": "source",
                    "mapping_id": "mapping",
                    "approved_proposal_checksum": "a" * 64,
                    "artifact_checksum": "b" * 64,
                    "parser_version": "parser",
                    "mapping_version": "v1",
                    "effective_cutoff": "2026-08-08T12:00:00.1234567Z",
                    "evidence_scope": "fixture",
                }
            )
        )


def test_encrypted_file_drop_uses_distinct_key_only_after_exact_ciphertext_capture(
    tmp_path,
) -> None:
    vault_key, drop_key = Fernet.generate_key(), Fernet.generate_key()
    plaintext = b"id,name\n1,Ada\n"
    delivered = Fernet(drop_key).encrypt(plaintext)
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=vault_key)
    service = CaptureService(vault=vault, store=store)
    artifact = service.capture(
        delivered,
        source_id="drop",
        filename="snapshot.enc",
        format_=CaptureFormat.encrypted_file_drop,
        inner_format=CaptureFormat.csv,
        evidence_scope=EvidenceScope.shadow,
        received_at=NOW,
    )
    assert vault.read(artifact.vault_path) == delivered
    assert service.plaintext(artifact, file_drop_key=drop_key) == plaintext
    with pytest.raises(FileDropKeyError):
        service.plaintext(artifact, file_drop_key=vault_key)


def test_encrypted_file_drop_explicitly_refuses_reused_vault_key(tmp_path) -> None:
    shared_key = Fernet.generate_key()
    delivered = Fernet(shared_key).encrypt(b"id\n1\n")
    store = InMemoryStore()
    service = CaptureService(vault=Vault(tmp_path / "vault", key=shared_key), store=store)
    artifact = service.capture(
        delivered,
        source_id="drop",
        filename="snapshot.enc",
        format_=CaptureFormat.encrypted_file_drop,
        inner_format=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW,
    )
    with pytest.raises(FileDropKeyError, match="distinct"):
        service.plaintext(artifact, file_drop_key=shared_key)


def test_vault_path_never_retains_pii_bearing_source_basename(tmp_path) -> None:
    path = Vault(tmp_path / "vault", key=Fernet.generate_key()).store(
        b"id\n1\n",
        source_id="safe-source",
        filename="Jane.Doe-private-roster.csv",
        at=NOW,
    )
    assert "Jane" not in path and "Doe" not in path and Path(path).suffix == ".csv"


def test_vault_refuses_prepositioned_symlink_at_opaque_artifact_path(tmp_path) -> None:
    payload = b"id\n1\n"
    root = tmp_path / "vault"
    target = (
        root
        / "safe-source"
        / NOW.date().isoformat()
        / f"{hashlib.sha256(payload).hexdigest()[:12]}.csv"
    )
    target.parent.mkdir(parents=True)
    hostile = tmp_path / "hostile"
    hostile.write_bytes(b"do not replace")
    target.symlink_to(hostile)
    with pytest.raises(VaultKeyError, match="symlink"):
        Vault(root, key=Fernet.generate_key()).store(
            payload,
            source_id="safe-source",
            filename="input.csv",
            at=NOW,
        )
    assert hostile.read_bytes() == b"do not replace"


def test_vault_write_executes_file_and_directory_fsync_after_atomic_rename(
    tmp_path, monkeypatch
) -> None:
    events: list[tuple[str, str]] = []
    original_fsync, original_link = os.fsync, os.link

    def fsync(fd: int) -> None:
        events.append(("fsync", str(fd)))
        original_fsync(fd)

    def link(source, destination, *args, **kwargs) -> None:
        events.append(("link", Path(destination).name))
        original_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "link", link)
    path = Vault(tmp_path / "vault", key=Fernet.generate_key()).store(
        b"exact", source_id="test", filename="input.csv", at=NOW
    )
    replace_index = next(
        index
        for index, event in enumerate(events)
        if event[0] == "link" and Path(path).name == event[1]
    )
    assert any(event[0] == "fsync" for event in events[:replace_index])
    assert any(event[0] == "fsync" for event in events[replace_index + 1 :])
    assert not list(Path(path).parent.glob("*.mip-vault-tmp-*"))


def test_capture_failure_before_rename_leaves_no_receipt_or_partial_artifact(
    tmp_path, monkeypatch
) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    service = CaptureService(vault=vault, store=store)
    original_link = os.link

    def fail_artifact(source, destination, *args, **kwargs) -> None:
        if Path(destination).suffix == ".csv":
            raise OSError("fault before artifact publish")
        original_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", fail_artifact)
    with pytest.raises(OSError, match="fault before"):
        service.capture(
            b"id\n1\n",
            source_id="fault",
            filename="input.csv",
            format_=CaptureFormat.csv,
            evidence_scope=EvidenceScope.fixture,
            received_at=NOW,
        )
    assert (
        store.captured_artifact_by_checksum(
            "fault", EvidenceScope.fixture, hashlib.sha256(b"id\n1\n").hexdigest()
        )
        is None
    )
    assert not list((tmp_path / "vault").rglob("*input.csv"))


def test_capture_recovers_after_directory_fsync_fault_without_replacing_artifact(
    tmp_path, monkeypatch
) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    service = CaptureService(vault=vault, store=store)
    original_fsync = os.fsync
    failed = False

    def fail_directory_fsync(fd: int) -> None:
        nonlocal failed
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not failed:
            failed = True
            raise OSError("directory fsync fault")
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_fsync)
    with pytest.raises(OSError, match="directory fsync fault"):
        service.capture(
            b"id\n1\n",
            source_id="fault-recovery",
            filename="input.csv",
            format_=CaptureFormat.csv,
            evidence_scope=EvidenceScope.fixture,
            received_at=NOW,
        )
    assert not store.captured_artifact_any_scope(
        "fault-recovery", hashlib.sha256(b"id\n1\n").hexdigest()
    )
    monkeypatch.setattr(os, "fsync", original_fsync)
    recovered = service.capture(
        b"id\n1\n",
        source_id="fault-recovery",
        filename="renamed-source.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW,
    )
    assert service.plaintext(recovered) == b"id\n1\n"


def test_vault_parent_swap_cannot_redirect_publication(tmp_path, monkeypatch) -> None:
    root = tmp_path / "vault"
    vault = Vault(root, key=Fernet.generate_key())
    original_link = os.link
    final_directory = root / "race" / NOW.date().isoformat()
    moved_directory = tmp_path / "opened-original"
    hostile_directory = tmp_path / "hostile-directory"

    def swap_parent_then_link(source, destination, *args, **kwargs) -> None:
        final_directory.rename(moved_directory)
        hostile_directory.mkdir()
        final_directory.symlink_to(hostile_directory, target_is_directory=True)
        original_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", swap_parent_then_link)
    with pytest.raises(VaultKeyError, match="directory changed"):
        vault.store(b"id\n1\n", source_id="race", filename="input.csv", at=NOW)
    assert not tuple(hostile_directory.iterdir())
    assert not tuple(moved_directory.glob("*.csv"))


def test_replay_claim_is_concurrent_idempotent_and_restart_resumable() -> None:
    store = InMemoryStore()
    store.record_captured_artifact(
        CapturedArtifact(
            receipt_id="capture-concurrency",
            source_id="synthetic",
            evidence_scope=EvidenceScope.fixture,
            capture_format=CaptureFormat.csv,
            artifact_checksum="a" * 64,
            byte_count=1,
            vault_path="/vault/concurrency",
            completeness="complete",
            received_at=NOW,
        )
    )
    profile = profile_rows([{"id": "1"}], artifact_checksum="a" * 64)
    store.record_profile(profile)
    proposal = propose_mapping(
        profile,
        source_id="synthetic",
        evidence_scope=EvidenceScope.fixture,
        version="m1",
        now=NOW,
    )
    store.propose_mapping(proposal)
    key = ReplayKey(
        source_id="synthetic",
        mapping_id=proposal.mapping_id,
        approved_proposal_checksum=proposal.proposal_checksum,
        artifact_checksum="a" * 64,
        parser_version=proposal.parser_version,
        mapping_version="m1",
        effective_cutoff=NOW,
        evidence_scope=EvidenceScope.fixture,
    )

    def claim(index: int) -> str:
        return store.claim_replay(
            ReplayReceipt(
                replay_id=f"replay-{index}",
                key=key,
                mapping_id=proposal.mapping_id,
                source_id="synthetic",
                state=ReplayState.running,
                received_count=0,
                parsed_count=0,
                quarantined_count=0,
                canonicalized_count=0,
                schema_fingerprint=profile.schema_fingerprint,
                started_at=datetime.now(tz=UTC),
                lease_expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
                claim_token=(f"{index:064x}"[-64:]),
            )
        ).replay_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = []
        for future in [pool.submit(claim, index) for index in range(32)]:
            try:
                results.append(future.result())
            except ValueError as exc:
                assert "active lease" in str(exc)
    assert len(results) == 1


def test_memory_store_atomically_deduplicates_distinct_replays_with_occurrence_provenance(
    tmp_path,
) -> None:
    store = InMemoryStore()
    capture = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()), store=store
    )
    artifact = capture.capture(
        b"id\n1\n",
        source_id="dedup-race",
        filename="rows.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW,
    )
    profile = capture.profile(artifact)
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    proposal = proposal.model_copy(update={"fields": {"id": "source_record_id"}})
    proposal = proposal.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(proposal)}
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:dedup-race",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    receipts: list[ReplayReceipt] = []
    observations: list[CanonicalObservation] = []
    for index in range(2):
        key = ReplayKey(
            source_id=artifact.source_id,
            mapping_id=proposal.mapping_id,
            approved_proposal_checksum=proposal.proposal_checksum,
            artifact_checksum=artifact.artifact_checksum,
            parser_version=proposal.parser_version,
            mapping_version=proposal.version,
            effective_cutoff=NOW + timedelta(seconds=index),
            evidence_scope=artifact.evidence_scope,
        )
        receipt = ReplayReceipt(
            replay_id=f"replay-memory-dedup-{index}",
            key=key,
            mapping_id=proposal.mapping_id,
            source_id=artifact.source_id,
            state=ReplayState.running,
            received_count=0,
            parsed_count=0,
            quarantined_count=0,
            canonicalized_count=0,
            schema_fingerprint=profile.schema_fingerprint,
            started_at=datetime.now(tz=UTC),
            lease_expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
            claim_token=f"{index + 1:064x}",
        )
        receipts.append(store.claim_replay(receipt))
        observations.append(
            CanonicalObservation(
                observation_id=observation_identity(
                    source_id=artifact.source_id,
                    evidence_scope=artifact.evidence_scope,
                    source_record_id="1",
                    mapping_version=proposal.version,
                    canonical_fields={"source_record_id": "1"},
                    observed_at=None,
                ),
                replay_id=receipt.replay_id,
                source_id=artifact.source_id,
                source_record_id="1",
                artifact_checksum=artifact.artifact_checksum,
                row_ordinal=0,
                mapping_version=proposal.version,
                evidence_scope=artifact.evidence_scope,
                canonical_fields={"source_record_id": "1"},
            )
        )

    def complete(index: int) -> ReplayReceipt:
        return store.complete_replay(
            receipts[index].model_copy(
                update={"state": ReplayState.complete, "completed_at": datetime.now(tz=UTC)}
            ),
            (observations[index],),
            (),
            expected_checkpoint_generation=0,
            checkpoint=None,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        completed = list(pool.map(complete, range(2)))
    assert sorted((row.canonicalized_count, row.deduplicated_count) for row in completed) == [
        (0, 1),
        (1, 0),
    ]
    assert len(store.observations_for_source(artifact.source_id, artifact.evidence_scope)) == 1
    assert len(store._observation_occurrences) == 2


def test_replay_refuses_caller_edited_mapping_and_two_sources_never_share_identity(
    tmp_path,
) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    service = CaptureService(vault=vault, store=store)
    artifacts = [
        service.capture(
            b"id,email\n1,private@example.test\n",
            source_id=source,
            filename="input.csv",
            format_=CaptureFormat.csv,
            evidence_scope=EvidenceScope.fixture,
            received_at=NOW,
        )
        for source in ("source-a", "source-b")
    ]
    assert artifacts[0].receipt_id != artifacts[1].receipt_id
    proposals: list[MappingProposal] = []
    for artifact in artifacts:
        profile = service.profile(artifact)
        proposal = propose_mapping(
            profile,
            source_id=artifact.source_id,
            evidence_scope=artifact.evidence_scope,
            version="v1",
            now=NOW,
        )
        changed = proposal.model_copy(update={"fields": {"id": "source_record_id", "email": None}})
        proposal = changed.model_copy(
            update={"proposal_checksum": mapping_proposal_checksum(changed)}
        )
        if not proposals:
            inert = ReplayService(capture=service, store=store).replay(
                artifact, mapping=proposal, effective_cutoff=NOW, watermark="unpersisted"
            )
            assert inert.quarantined_count == inert.received_count == 1
            assert inert.canonicalized_count == 0
            assert store.mapping_proposal(proposal.mapping_id) == proposal
            assert any(
                row.action == "propose_source_mapping_inert"
                and row.object_id == proposal.mapping_id
                for row in store.audit
            )
        store.propose_mapping(proposal)
        approve_mapping(
            store,
            proposal,
            actor="approver",
            decision_ref="decision:test",
            expected_proposal_checksum=proposal.proposal_checksum,
            now=NOW,
        )
        proposals.append(proposal)
    tampered = proposals[0].model_copy(
        update={"fields": {"id": "source_record_id", "email": "contact"}}
    )
    tampered = tampered.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(tampered)}
    )
    with pytest.raises(ValueError, match="immutable stored proposal"):
        ReplayService(capture=service, store=store).replay(
            artifacts[0], mapping=tampered, effective_cutoff=NOW, watermark="one"
        )
    receipts = [
        ReplayService(capture=service, store=store).replay(
            artifact, mapping=proposal, effective_cutoff=NOW, watermark="one"
        )
        for artifact, proposal in zip(artifacts, proposals, strict=True)
    ]
    assert receipts[0].key.fingerprint() != receipts[1].key.fingerprint()


def test_capture_refuses_cross_scope_relabel_before_second_vault_write(
    tmp_path, monkeypatch
) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    service = CaptureService(vault=vault, store=store)
    service.capture(
        b"id\n1\n",
        source_id="same",
        filename="one.csv",
        format_=CaptureFormat.csv,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW,
    )
    monkeypatch.setattr(vault, "store", lambda *args, **kwargs: pytest.fail("vault write reached"))
    with pytest.raises(ValueError, match="across evidence scopes"):
        service.capture(
            b"id\n1\n",
            source_id="same",
            filename="two.csv",
            format_=CaptureFormat.csv,
            evidence_scope=EvidenceScope.shadow,
            received_at=NOW,
        )


def test_json_redaction_preserves_nested_shape_scalar_types_and_equality(tmp_path) -> None:
    source = tmp_path / "source.json"
    destination = tmp_path / "redacted.json"
    source.write_text(
        json.dumps(
            [
                {
                    "id": 7,
                    "contact": {"email": "a@example.test"},
                    "person@example.test": "benign",
                    "tags": ["x", "x"],
                    "active": True,
                },
                {
                    "id": 8,
                    "contact": {"email": None},
                    "person@example.test": None,
                    "tags": [],
                    "active": False,
                },
            ]
        )
    )
    redact_file(
        source,
        destination,
        format_=CaptureFormat.json,
        key_fields=("id",),
        key=b"r" * 32,
    )
    redacted = json.loads(destination.read_text())
    assert isinstance(redacted[0]["id"], int)
    assert isinstance(redacted[0]["active"], bool)
    assert redacted[0]["tags"][0] == redacted[0]["tags"][1]
    assert redacted[1]["contact"]["email"] is None
    assert "person@example.test" in redacted[0]
    assert set(source_raw.flatten_document(redacted[0])) == set(
        source_raw.flatten_document(json.loads(source.read_text())[0])
    )
    assert "a@example.test" not in destination.read_text()
    with pytest.raises(FileExistsError, match="overwrite"):
        redact_file(
            source,
            destination,
            format_=CaptureFormat.json,
            key_fields=("id",),
            key=b"r" * 32,
        )


def test_redaction_is_same_key_deterministic_and_preserves_empty_csv_schema(tmp_path) -> None:
    source = tmp_path / "source.csv"
    source.write_text("id,name\n1,Private Person\n")
    outputs = (tmp_path / "one.csv", tmp_path / "two.csv")
    for output in outputs:
        redact_file(
            source,
            output,
            format_=CaptureFormat.csv,
            key_fields=("id",),
            key=b"k" * 32,
        )
    assert outputs[0].read_bytes() == outputs[1].read_bytes()
    empty = tmp_path / "empty.csv"
    empty.write_text("id,name\n")
    redacted_empty = tmp_path / "empty-redacted.csv"
    redact_file(
        empty,
        redacted_empty,
        format_=CaptureFormat.csv,
        key_fields=("id",),
        key=b"k" * 32,
    )
    assert redacted_empty.read_text() == "id,name\n"


def test_redaction_numeric_tokens_are_deterministic_and_width_bounded() -> None:
    key = b"n" * 32
    redacted_int = redact_value("member_id", 1234, key=key)
    redacted_float = redact_value("balance", 12.34, key=key)
    assert redacted_int == redact_value("member_id", 1234, key=key)
    assert isinstance(redacted_int, int) and 1_000 <= redacted_int <= 9_999
    assert isinstance(redacted_float, float) and 10 <= redacted_float < 100
    assert redacted_float == redact_value("balance", 12.34, key=key)


@pytest.mark.parametrize("key", (b"a" * 32, b"b" * 32, b"c" * 32))
def test_numeric_redaction_is_injective_within_each_shape_and_preserves_equality(key) -> None:
    one_digit = [redact_value("member_id", value, key=key) for value in range(10)]
    assert len(set(one_digit)) == 10
    assert all(isinstance(value, int) and 0 <= value <= 9 for value in one_digit)
    floats = [1.0, 1.0, 1.25, 9.999, -1.0, -1.25]
    redacted = [redact_value("balance", value, key=key) for value in floats]
    assert redacted[0] == redacted[1]
    assert len(set(redacted)) == len(set(floats))
    assert all(1 <= value < 10 for value in redacted[:4])
    assert all(-10 < value <= -1 for value in redacted[4:])
    assert redact_value("amount", 1, key=key) == redact_value("amount", 1.0, key=key)
    assert redact_value("amount", 0, key=key) == redact_value("amount", -0.0, key=key)


def test_redaction_uses_authenticated_snapshot_when_source_path_is_swapped(
    tmp_path, monkeypatch
) -> None:
    source = tmp_path / "source.ndjson"
    source.write_text('{"id":1,"name":"Original Private Person"}\n')
    destination = tmp_path / "redacted.ndjson"
    displaced = tmp_path / "displaced.ndjson"
    original_link = os.link

    def swap_source_then_publish(*args, **kwargs) -> None:
        source.rename(displaced)
        source.write_text('{"id":999,"name":"Hostile Replacement"}\n')
        original_link(*args, **kwargs)

    monkeypatch.setattr(os, "link", swap_source_then_publish)
    redact_file(
        source,
        destination,
        format_=CaptureFormat.ndjson,
        key_fields=("id",),
        key=b"k" * 32,
    )
    output = destination.read_text()
    assert "Hostile Replacement" not in output
    assert "999" not in output


@pytest.mark.parametrize("format_", [CaptureFormat.json, CaptureFormat.ndjson])
def test_nested_redaction_uses_the_same_escaped_key_path_it_collision_checks(
    tmp_path, format_
) -> None:
    raw_key = "member.id[raw]~"
    escaped_key = "member~1id~2raw~3~0"
    payload = json.dumps({raw_key: "private-key", "name": "Private Person"})
    source = tmp_path / f"source.{format_.value}"
    source.write_text(payload + ("\n" if format_ is CaptureFormat.ndjson else ""))
    destination = tmp_path / f"redacted.{format_.value}"
    key = b"e" * 32
    redact_file(
        source,
        destination,
        format_=format_,
        key_fields=(escaped_key,),
        key=key,
    )
    emitted = json.loads(destination.read_text())
    assert emitted[raw_key] == redact_value(escaped_key, "private-key", key=key)


def test_redaction_refuses_symlink_in_destination_ancestor(tmp_path) -> None:
    source = tmp_path / "source.csv"
    source.write_text("id\n1\n")
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        redact_file(
            source,
            linked_parent / "redacted.csv",
            format_=CaptureFormat.csv,
            key_fields=("id",),
            key=b"k" * 32,
        )
    assert not tuple(real_parent.iterdir())


def test_redaction_refuses_missing_managed_key_and_symlink_destination(
    tmp_path, monkeypatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_text("id\n1\n")
    monkeypatch.delenv("MIP_REDACTION_KEY", raising=False)
    with pytest.raises(ValueError, match="MIP_REDACTION_KEY"):
        redact_file(
            source,
            tmp_path / "out.csv",
            format_=CaptureFormat.csv,
            key_fields=("id",),
        )
    target = tmp_path / "target.csv"
    link = tmp_path / "link.csv"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        redact_file(
            source,
            link,
            format_=CaptureFormat.csv,
            key_fields=("id",),
            key=b"k" * 32,
        )


def test_redaction_fsync_fault_leaves_no_destination_or_staging_file(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.ndjson"
    source.write_text('{"id":1,"name":"Private Person"}\n')
    destination = tmp_path / "redacted.ndjson"

    def fail_fsync(_fd: int) -> None:
        raise OSError("simulated fsync fault")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="simulated fsync fault"):
        redact_file(
            source,
            destination,
            format_=CaptureFormat.ndjson,
            key_fields=("id",),
            key=b"k" * 32,
        )
    assert not destination.exists()
    assert not tuple(tmp_path.glob(".*.mip-redact-*"))


def test_redaction_has_no_total_file_limit_and_uses_bounded_snapshot_reads(
    tmp_path, monkeypatch
) -> None:
    source = tmp_path / "many.ndjson"
    value = b"x" * (1024 * 1024)
    with source.open("wb") as stream:
        for ordinal in range(33):
            stream.write(b'{"id":' + str(ordinal).encode() + b',"padding":"' + value + b'"}\n')
    requested: list[int] = []
    original_read = os.read

    def tracked_read(fd: int, size: int) -> bytes:
        requested.append(size)
        return original_read(fd, size)

    monkeypatch.setattr(os, "read", tracked_read)
    bounds = StreamBounds(
        max_record_bytes=2 * 1024 * 1024,
        max_chunk_records=5,
        max_chunk_bytes=64 * 1024,
    )
    destination = tmp_path / "out.ndjson"
    redact_file(
        source,
        destination,
        format_=CaptureFormat.ndjson,
        key_fields=("id",),
        key=b"k" * 32,
        bounds=bounds,
    )
    assert source.stat().st_size > 32 * 1024 * 1024
    assert len(destination.read_text().splitlines()) == 33
    assert requested and max(requested) == bounds.max_chunk_bytes


def test_redaction_parent_swap_cannot_redirect_output(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.csv"
    source.write_text("id,name\n1,Private Person\n")
    destination_parent = tmp_path / "destination"
    destination_parent.mkdir()
    destination = destination_parent / "redacted.csv"
    moved_parent = tmp_path / "opened-destination"
    hostile_parent = tmp_path / "hostile-destination"
    original_link = os.link

    def swap_parent_then_link(source_name, destination_name, *args, **kwargs) -> None:
        destination_parent.rename(moved_parent)
        hostile_parent.mkdir()
        destination_parent.symlink_to(hostile_parent, target_is_directory=True)
        original_link(source_name, destination_name, *args, **kwargs)

    monkeypatch.setattr(os, "link", swap_parent_then_link)
    with pytest.raises(ValueError, match="directory changed"):
        redact_file(
            source,
            destination,
            format_=CaptureFormat.csv,
            key_fields=("id",),
            key=b"k" * 32,
        )
    assert not tuple(hostile_parent.iterdir())
    assert not tuple(moved_parent.glob("redacted.csv"))


def test_redaction_fsyncs_destination_directory_after_publish(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source.csv"
    source.write_text("id\n1\n")
    destination = tmp_path / "redacted.csv"
    original_link, original_fsync = os.link, os.fsync
    published = False
    directory_fsync_after_publish = False

    def observe_link(*args, **kwargs) -> None:
        nonlocal published
        original_link(*args, **kwargs)
        published = True

    def observe_fsync(fd: int) -> None:
        nonlocal directory_fsync_after_publish
        if published and stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_fsync_after_publish = True
        original_fsync(fd)

    monkeypatch.setattr(os, "link", observe_link)
    monkeypatch.setattr(os, "fsync", observe_fsync)
    redact_file(
        source,
        destination,
        format_=CaptureFormat.csv,
        key_fields=("id",),
        key=b"k" * 32,
    )
    assert directory_fsync_after_publish
