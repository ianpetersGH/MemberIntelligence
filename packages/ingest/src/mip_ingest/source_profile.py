"""Bounded, PII-safe structural profiling for captured source rows."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from mip_contracts.source_chassis import (
    CardinalityBand,
    FieldProfile,
    SourceProfile,
    canonical_json,
)

from .source_raw import DEFAULT_STREAM_BOUNDS, RawRow, StreamBounds, redacted_schema_label

# Per-record failures and the 64-level structural bound must never reuse a profile cached
# under the retired whole-artifact parser contract.
PARSER_VERSION = "source-neutral-v3-streaming"
_SENSITIVE_HINTS = (
    "name",
    "email",
    "phone",
    "mobile",
    "address",
    "street",
    "city",
    "municipality",
    "postal",
    "zip",
    "token",
    "secret",
    "note",
    "description",
)
_TIME_HINTS = ("date", "time", "created", "updated", "observed", "timestamp", "_at")
MAX_PROFILE_DISTINCT = 4_096


def parser_version_for_bounds(bounds: StreamBounds = DEFAULT_STREAM_BOUNDS) -> str:
    """Bind cached profiles and replay identity to the effective parser limits."""

    if bounds == DEFAULT_STREAM_BOUNDS:
        return PARSER_VERSION
    fingerprint = hashlib.sha256(
        json.dumps(vars(bounds), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"{PARSER_VERSION}-bounds-{fingerprint}"


def _canonical(value: Any) -> str:
    return canonical_json(value)


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, list):
        return "array"
    return "string"


def _parse_time(path: str, value: Any) -> datetime | None:
    if not isinstance(value, str) or not any(hint in path.lower() for hint in _TIME_HINTS):
        return None
    candidate = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if len(candidate) != 10:
            return None
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _safe_sample(path: str, type_name: str, ordinal: int) -> str:
    if redacted_schema_label(path) != path or any(
        hint in path.lower() for hint in _SENSITIVE_HINTS
    ):
        return f"<redacted:{type_name}:sample-{ordinal}>"
    return f"<{type_name}:sample-{ordinal}>"


def _band(unique: int) -> CardinalityBand:
    if unique == 0:
        return CardinalityBand.zero
    if unique == 1:
        return CardinalityBand.one
    if unique <= 10:
        return CardinalityBand.few
    if unique <= 100:
        return CardinalityBand.many
    return CardinalityBand.high


@dataclass
class _FieldAccumulator:
    types: set[str] = field(default_factory=set)
    null_count: int = 0
    fill_count: int = 0
    value_counts: dict[str, int] = field(default_factory=dict)
    samples: dict[str, str] = field(default_factory=dict)
    time_min: datetime | None = None
    time_max: datetime | None = None
    time_invalid: bool = False
    distinct_overflow: bool = False
    untracked_count: int = 0

    def add(self, path: str, value: Any) -> None:
        type_name = _type_name(value)
        self.types.add(type_name)
        if value is None:
            self.null_count += 1
            return
        self.fill_count += 1
        digest = hashlib.sha256(_canonical(value).encode()).hexdigest()
        if digest in self.value_counts:
            self.value_counts[digest] += 1
        elif len(self.value_counts) < MAX_PROFILE_DISTINCT:
            self.value_counts[digest] = 1
        else:
            self.distinct_overflow = True
            self.untracked_count += 1
        if len(self.samples) < 3:
            self.samples.setdefault(digest, _safe_sample(path, type_name, len(self.samples) + 1))
        parsed = _parse_time(path, value)
        if (
            any(hint in path.lower() for hint in _TIME_HINTS)
            and isinstance(value, str)
            and parsed is None
        ):
            self.time_invalid = True
        if parsed is not None and not self.time_invalid:
            self.time_min = parsed if self.time_min is None else min(self.time_min, parsed)
            self.time_max = parsed if self.time_max is None else max(self.time_max, parsed)


def profile_rows(
    rows: Iterable[RawRow], *, artifact_checksum: str, parser_version: str = PARSER_VERSION
) -> SourceProfile:
    fields: dict[str, _FieldAccumulator] = {}
    row_hashes: dict[str, int] = {}
    row_distinct_overflow = False
    untracked_row_count = 0
    row_count = 0
    for row in rows:
        row_count += 1
        row_digest = hashlib.sha256(_canonical(row).encode()).hexdigest()
        if row_digest in row_hashes:
            row_hashes[row_digest] += 1
        elif len(row_hashes) < MAX_PROFILE_DISTINCT:
            row_hashes[row_digest] = 1
        else:
            row_distinct_overflow = True
            untracked_row_count += 1
        existing_paths = set(fields)
        for path in existing_paths - set(row):
            fields[path].add(path, None)
        for path, value in row.items():
            accumulator = fields.setdefault(path, _FieldAccumulator(null_count=row_count - 1))
            accumulator.add(path, value)
    profiles: list[FieldProfile] = []
    for path in sorted(fields):
        accumulator = fields[path]
        total = accumulator.fill_count + accumulator.null_count
        duplicates = sum(max(0, count - 1) for count in accumulator.value_counts.values())
        duplicate_lower = duplicates / accumulator.fill_count if accumulator.fill_count else 0
        duplicate_upper = (
            (duplicates + max(0, accumulator.untracked_count - 1)) / accumulator.fill_count
            if accumulator.fill_count
            else 0
        )
        profiles.append(
            FieldProfile(
                path=path,
                types=tuple(sorted(accumulator.types)),
                null_count=accumulator.null_count,
                fill_count=accumulator.fill_count,
                fill_rate=accumulator.fill_count / total if total else 0,
                cardinality_band=(
                    CardinalityBand.high
                    if accumulator.distinct_overflow
                    else _band(len(accumulator.value_counts))
                ),
                duplicate_rate=None if accumulator.distinct_overflow else duplicate_lower,
                duplicate_rate_lower_bound=duplicate_lower,
                duplicate_rate_upper_bound=duplicate_upper,
                candidate_key_unique=(
                    accumulator.fill_count == row_count
                    and len(accumulator.value_counts) == row_count
                    and row_count > 0
                    and not accumulator.distinct_overflow
                ),
                time_min=None if accumulator.time_invalid else accumulator.time_min,
                time_max=None if accumulator.time_invalid else accumulator.time_max,
                redacted_samples=tuple(
                    accumulator.samples[key] for key in sorted(accumulator.samples)
                ),
            )
        )
    schema = [{"path": item.path, "types": item.types} for item in profiles]
    schema_fingerprint = hashlib.sha256(
        json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    duplicate_rows = sum(max(0, count - 1) for count in row_hashes.values())
    duplicate_row_lower = duplicate_rows / row_count if row_count else 0
    duplicate_row_upper = (
        (duplicate_rows + max(0, untracked_row_count - 1)) / row_count if row_count else 0
    )
    return SourceProfile(
        artifact_checksum=artifact_checksum,
        parser_version=parser_version,
        schema_fingerprint=schema_fingerprint,
        row_count=row_count,
        duplicate_row_rate=None if row_distinct_overflow else duplicate_row_lower,
        duplicate_row_rate_lower_bound=duplicate_row_lower,
        duplicate_row_rate_upper_bound=duplicate_row_upper,
        fields=tuple(profiles),
    )


def profile_for_presentation(profile: SourceProfile) -> dict[str, Any]:
    """Render a profile with public labels while retaining canonical paths in the model."""

    rendered = profile.model_dump(mode="json")
    for field_profile in rendered["fields"]:
        field_profile["path"] = redacted_schema_label(field_profile["path"])
    return rendered


__all__ = [
    "PARSER_VERSION",
    "parser_version_for_bounds",
    "profile_for_presentation",
    "profile_rows",
]
