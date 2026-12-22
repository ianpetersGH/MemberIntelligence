from __future__ import annotations

import pytest

from mip_contracts.source_chassis import (
    CaptureFormat,
    CardinalityBand,
    EvidenceScope,
    FieldProfile,
    QuarantineReason,
    SourceChassisStore,
)
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance.source_chassis import check_source_chassis_store


def test_closed_source_chassis_enums_and_protocol() -> None:
    assert [item.value for item in EvidenceScope] == ["fixture", "shadow", "production"]
    assert [item.value for item in CaptureFormat] == [
        "csv",
        "json",
        "ndjson",
        "encrypted_file_drop",
    ]
    assert [item.value for item in QuarantineReason] == [
        "schema_drift",
        "unknown_mapping_version",
        "invalid_time",
        "missing_identity_key",
        "ambiguous_identity",
        "reversal_inconsistency",
        "prohibited_field",
        "unparseable_record",
    ]
    assert isinstance(InMemoryStore(), SourceChassisStore)


def test_memory_source_chassis_conformance() -> None:
    check_source_chassis_store(InMemoryStore())


def test_source_chassis_state_remains_transaction_rollback_safe() -> None:
    store = InMemoryStore()
    with pytest.raises(RuntimeError, match="rollback"), store.transaction():
        raise RuntimeError("rollback")
    assert store.observations_for_source("none", EvidenceScope.fixture) == ()


@pytest.mark.parametrize(
    "value",
    (
        "",
        " \t\n\r\f\v",
        "\u0085",
        "\u00a0",
        "\u1680",
        "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a",
        "\u2028\u2029\u202f\u205f\u3000",
    ),
)
def test_field_profile_path_uses_the_frozen_contract_whitespace_set(value: str) -> None:
    with pytest.raises(ValueError):
        FieldProfile(
            path=value,
            types=("string",),
            null_count=0,
            fill_count=1,
            fill_rate=1,
            cardinality_band=CardinalityBand.one,
            duplicate_rate=0,
            candidate_key_unique=True,
        )

    assert FieldProfile(
        path=f"\u00a0\u2000member.id\u3000{value}",
        types=("string",),
        null_count=0,
        fill_count=1,
        fill_rate=1,
        cardinality_band=CardinalityBand.one,
        duplicate_rate=0,
        candidate_key_unique=True,
    ).path.endswith(value)
