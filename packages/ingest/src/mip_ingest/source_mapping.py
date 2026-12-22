"""Versioned, inert-by-default mapping authoring and linting."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from mip_contracts.source_chassis import (
    EvidenceScope,
    MappingDiff,
    MappingLint,
    MappingProposal,
    QuarantineReason,
    SourceProfile,
    mapping_checksum,
    mapping_proposal_checksum,
    source_profile_checksum,
)

from .source_raw import RawRow, redacted_schema_label

_STATE_HINTS = ("state", "status", "stage", "disposition")
_PRODUCT_HINTS = ("product", "item", "sku", "ticket", "pass")
_IDENTITY_HINTS = ("id", "key", "ref", "number")
_TIME_HINTS = ("date", "time", "created", "updated", "observed", "timestamp", "at")
_PROHIBITED_HINTS = ("password", "secret", "token", "credential", "ssn", "social_security")
MAPPING_TOKEN_KEY_ENV = "MIP_MAPPING_TOKEN_KEY"


def _has_hint(path: str, hints: tuple[str, ...]) -> bool:
    tokens = path.lower().replace("[]", "").replace(".", "_").split("_")
    return any(hint in tokens or path.lower() == hint for hint in hints)


def propose_mapping(
    profile: SourceProfile,
    *,
    source_id: str,
    evidence_scope: EvidenceScope,
    version: str,
    now: datetime | None = None,
) -> MappingProposal:
    """Create an intentionally unmapped proposal; heuristics classify paths, not semantics."""

    fields = {field.path: None for field in profile.fields}
    state_paths = tuple(sorted(path for path in fields if _has_hint(path, _STATE_HINTS)))
    product_paths = tuple(sorted(path for path in fields if _has_hint(path, _PRODUCT_HINTS)))
    identity_paths = tuple(sorted(path for path in fields if _has_hint(path, _IDENTITY_HINTS)))
    time_paths = tuple(sorted(path for path in fields if _has_hint(path, _TIME_HINTS)))
    prohibited_paths = tuple(sorted(path for path in fields if _has_hint(path, _PROHIBITED_HINTS)))
    document: dict[str, object] = {
        "source_id": source_id,
        "evidence_scope": evidence_scope.value,
        "version": version,
        "schema_fingerprint": profile.schema_fingerprint,
        "parser_version": profile.parser_version,
        "profile_checksum": source_profile_checksum(profile),
        "fields": fields,
        "state_paths": list(state_paths),
        "product_paths": list(product_paths),
        "identity_paths": list(identity_paths),
        "time_paths": list(time_paths),
        "prohibited_paths": list(prohibited_paths),
        "state_values": {},
        "product_values": {},
    }
    return MappingProposal(
        mapping_id=f"mapping-{source_id}-{version}-{uuid4().hex[:12]}",
        source_id=source_id,
        evidence_scope=evidence_scope,
        version=version,
        schema_fingerprint=profile.schema_fingerprint,
        parser_version=profile.parser_version,
        profile_checksum=source_profile_checksum(profile),
        fields=fields,
        state_paths=state_paths,
        product_paths=product_paths,
        identity_paths=identity_paths,
        time_paths=time_paths,
        prohibited_paths=prohibited_paths,
        state_values={},
        product_values={},
        proposal_checksum=mapping_checksum(document),
        proposed_at=now or datetime.now(tz=UTC),
    )


def mapping_value_token(value: Any, *, key: bytes) -> str:
    digest = hmac.new(
        key,
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"value:{digest[:12]}"


def lint_mapping(
    proposal: MappingProposal,
    profile: SourceProfile,
    rows: Iterable[RawRow],
    *,
    approved_state_values: frozenset[str] = frozenset(),
    approved_product_values: frozenset[str] = frozenset(),
    token_key: bytes | None = None,
) -> MappingLint:
    raw_key = token_key if token_key is not None else os.getenv(MAPPING_TOKEN_KEY_ENV, "").encode()
    if len(raw_key) < 32:
        raise ValueError(f"{MAPPING_TOKEN_KEY_ENV} must contain at least 32 bytes")
    source_paths = {field.path for field in profile.fields}
    # A mapping document cannot hide a source path by omitting it from ``fields``.
    unmapped_fields = tuple(
        sorted(
            redacted_schema_label(path)
            for path in source_paths
            if proposal.fields.get(path) is None
        )
    )
    referenced_paths = set(proposal.fields)
    for paths in (
        proposal.state_paths,
        proposal.product_paths,
        proposal.identity_paths,
        proposal.time_paths,
        proposal.prohibited_paths,
    ):
        referenced_paths.update(paths)
    missing_fields = tuple(
        sorted(redacted_schema_label(path) for path in referenced_paths - source_paths)
    )
    fill_by_path = {field.path: field.fill_rate for field in profile.fields}
    target_paths: dict[str, list[str]] = {}
    for path, target in sorted(proposal.fields.items()):
        if target is not None:
            target_paths.setdefault(target, []).append(path)
    duplicate_targets = {
        target: tuple(redacted_schema_label(path) for path in paths)
        for target, paths in target_paths.items()
        if len(paths) > 1
    }
    # Ambiguous target fill rates are not collapsed into a misleading single value.
    mapped_fill_rates = {
        target: fill_by_path.get(paths[0], 0)
        for target, paths in target_paths.items()
        if len(paths) == 1
    }
    states: set[str] = set()
    products: set[str] = set()
    impacts: dict[QuarantineReason, list[int]] = {reason: [] for reason in QuarantineReason}
    for ordinal, row in enumerate(rows):
        for path in proposal.state_paths:
            if row.get(path) is not None:
                token = mapping_value_token(row[path], key=raw_key)
                if token not in approved_state_values and token not in proposal.state_values:
                    states.add(token)
        for path in proposal.product_paths:
            if row.get(path) is not None:
                token = mapping_value_token(row[path], key=raw_key)
                if token not in approved_product_values and token not in proposal.product_values:
                    products.add(token)
        if any(row.get(path) not in (None, "", []) for path in proposal.prohibited_paths):
            impacts[QuarantineReason.prohibited_field].append(ordinal)
        if proposal.identity_paths and not any(
            row.get(path) not in (None, "", []) for path in proposal.identity_paths
        ):
            impacts[QuarantineReason.missing_identity_key].append(ordinal)
        for path in proposal.time_paths:
            value = row.get(path)
            if value in (None, ""):
                continue
            try:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError
            except ValueError:
                impacts[QuarantineReason.invalid_time].append(ordinal)
                break
    return MappingLint(
        mapping_id=proposal.mapping_id,
        content_checksum=mapping_proposal_checksum(proposal),
        unmapped_fields=unmapped_fields,
        missing_fields=missing_fields,
        duplicate_targets=duplicate_targets,
        unmapped_states=tuple(sorted(states)),
        unmapped_products=tuple(sorted(products)),
        mapped_fill_rates=mapped_fill_rates,
        quarantine_impact={reason: tuple(rows) for reason, rows in impacts.items() if rows},
    )


def diff_mappings(old: MappingProposal, new: MappingProposal) -> MappingDiff:
    old_fields, new_fields = old.fields, new.fields
    semantic_names = (
        "source_id",
        "evidence_scope",
        "version",
        "schema_fingerprint",
        "parser_version",
        "profile_checksum",
        "state_paths",
        "product_paths",
        "identity_paths",
        "time_paths",
        "prohibited_paths",
        "state_values",
        "product_values",
    )
    path_semantics = {
        "state_paths",
        "product_paths",
        "identity_paths",
        "time_paths",
        "prohibited_paths",
    }
    semantic_changes: dict[str, tuple[object, object]] = {}
    for name in semantic_names:
        before, after = getattr(old, name), getattr(new, name)
        if before == after:
            continue
        if name in path_semantics:
            before = tuple(redacted_schema_label(path) for path in before)
            after = tuple(redacted_schema_label(path) for path in after)
        semantic_changes[name] = (before, after)
    return MappingDiff(
        from_mapping_id=old.mapping_id,
        to_mapping_id=new.mapping_id,
        added={
            redacted_schema_label(key): new_fields[key]
            for key in sorted(new_fields.keys() - old_fields.keys())
        },
        removed={
            redacted_schema_label(key): old_fields[key]
            for key in sorted(old_fields.keys() - new_fields.keys())
        },
        changed={
            redacted_schema_label(key): (old_fields[key], new_fields[key])
            for key in sorted(old_fields.keys() & new_fields.keys())
            if old_fields[key] != new_fields[key]
        },
        semantic_changes=semantic_changes,
    )


__all__ = [
    "MAPPING_TOKEN_KEY_ENV",
    "diff_mappings",
    "lint_mapping",
    "mapping_value_token",
    "propose_mapping",
]
