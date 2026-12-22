"""Durable temporal-affiliation paths and organization aliases (issue #257 S4)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.affiliation import (
    AffiliationOrganizationKind,
    AffiliationPath,
    AffiliationRebuildReceipt,
)
from mip_contracts.errors import (
    GraphRebuildConcurrent,
    GraphRebuildNotLeased,
    GraphRebuildVersionReused,
)
from mip_contracts.ids import HouseholdId

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


#: Separate from the graph lock, but deliberately under the same graph-operator authority.
AFFILIATION_REBUILD_LOCK_KEY = 8_600_517_240_913_773


@dataclass(frozen=True)
class OrganizationAlias:
    """One immutable, sourced normalization override.

    This is deliberately a small store row rather than an orchestrator type: the store may
    depend on contracts, never an application consumer.  Its attributes match S7's narrow
    structural protocol, including ``created`` for append-or-return-existing semantics.
    """

    alias_key: str
    canonical_key: str
    organization_kind: AffiliationOrganizationKind
    basis: str
    source_refs: tuple[str, ...]
    decision_ref: str | None = None
    created: bool = True


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


class AffiliationRepo(_PostgresBase):
    """The replace-set path store, its immutable receipts/history, and aliases."""

    _affiliation_lease_version: str | None = None

    @contextmanager
    def affiliation_rebuild_lease(self, *, rebuild_version: str) -> Iterator[None]:
        """Refuse concurrent affiliation rebuilds instead of queuing stale work."""

        if self._affiliation_lease_version is not None:
            raise GraphRebuildConcurrent(
                f"affiliation rebuild {self._affiliation_lease_version} already owns the lease"
            )
        row = self._fetchone(
            "SELECT pg_try_advisory_lock(%s) AS acquired", (AFFILIATION_REBUILD_LOCK_KEY,)
        )
        if not (row and row["acquired"]):
            raise GraphRebuildConcurrent(
                f"affiliation rebuild {rebuild_version} refused: another rebuild holds the lease"
            )
        self._affiliation_lease_version = rebuild_version
        try:
            yield
        finally:
            self._affiliation_lease_version = None
            self._conn.execute("SELECT pg_advisory_unlock(%s)", (AFFILIATION_REBUILD_LOCK_KEY,))

    def commit_affiliation_rebuild(
        self, *, paths: list[AffiliationPath], receipt: AffiliationRebuildReceipt
    ) -> AffiliationRebuildReceipt:
        """Atomically retire the prior set, replace it, and append one receipt."""

        if self._affiliation_lease_version != receipt.rebuild_version:
            raise GraphRebuildNotLeased(
                f"affiliation rebuild {receipt.rebuild_version} committed without holding its lease"
            )
        if self._fetchone(
            "SELECT 1 AS found FROM affiliation_rebuild_receipt WHERE rebuild_version=%s",
            (receipt.rebuild_version,),
        ):
            raise GraphRebuildVersionReused(
                f"affiliation rebuild version {receipt.rebuild_version} already names a recorded rebuild"
            )
        if any(path.rebuild_version != receipt.rebuild_version for path in paths):
            raise ValueError("every affiliation path must name the receipt rebuild_version")
        if len({path.path_id for path in paths}) != len(paths):
            raise ValueError("path ids are deterministic and must be unique within a rebuild")
        self._conn.execute(
            "SELECT affiliation_commit_rebuild(%s,%s)",
            (
                Jsonb(receipt.model_dump(mode="json")),
                Jsonb([path.model_dump(mode="json") for path in paths]),
            ),
        )
        return receipt

    def affiliation_paths_for(self, household: HouseholdId) -> tuple[AffiliationPath, ...]:
        rows = self._fetchall(
            """SELECT path_json FROM affiliation_path
               WHERE subject_household=%s ORDER BY path_id""",
            (str(household),),
        )
        return tuple(_model(AffiliationPath, row["path_json"]) for row in rows)

    def current_affiliation_paths(self) -> tuple[AffiliationPath, ...]:
        rows = self._fetchall("SELECT path_json FROM affiliation_path ORDER BY path_id")
        return tuple(_model(AffiliationPath, row["path_json"]) for row in rows)

    def expired_affiliation_paths(self) -> tuple[AffiliationPath, ...]:
        rows = self._fetchall("SELECT path_json FROM affiliation_path_history ORDER BY history_seq")
        return tuple(_model(AffiliationPath, row["path_json"]) for row in rows)

    def affiliation_rebuild_receipts(self) -> tuple[AffiliationRebuildReceipt, ...]:
        rows = self._fetchall(
            "SELECT receipt_json FROM affiliation_rebuild_receipt ORDER BY as_of,rebuild_version"
        )
        return tuple(_model(AffiliationRebuildReceipt, row["receipt_json"]) for row in rows)

    def organization_aliases(self) -> tuple[OrganizationAlias, ...]:
        rows = self._fetchall(
            """SELECT alias_key,canonical_key,organization_kind,basis,source_refs,decision_ref
               FROM affiliation_organization_alias ORDER BY organization_kind,alias_key"""
        )
        return tuple(
            OrganizationAlias(
                alias_key=row["alias_key"],
                canonical_key=row["canonical_key"],
                organization_kind=AffiliationOrganizationKind(row["organization_kind"]),
                basis=row["basis"],
                source_refs=tuple(row["source_refs"]),
                decision_ref=row["decision_ref"],
            )
            for row in rows
        )

    def append_organization_alias(
        self,
        *,
        alias_key: str,
        canonical_key: str,
        organization_kind: AffiliationOrganizationKind,
        basis: str,
        source_refs: tuple[str, ...],
        decision_ref: str | None = None,
    ) -> dict[str, object]:
        """Append a sourced alias, or return an exact earlier append without rewriting it."""

        candidate = OrganizationAlias(
            alias_key=alias_key,
            canonical_key=canonical_key,
            organization_kind=AffiliationOrganizationKind(organization_kind),
            basis=basis,
            source_refs=tuple(source_refs),
            decision_ref=decision_ref,
        )
        existing = self._fetchone(
            """SELECT canonical_key,basis,source_refs,decision_ref
               FROM affiliation_organization_alias
               WHERE organization_kind=%s AND alias_key=%s""",
            (candidate.organization_kind.value, candidate.alias_key),
        )
        if existing is not None:
            if (
                existing["canonical_key"] == candidate.canonical_key
                and existing["basis"] == candidate.basis
                and tuple(existing["source_refs"]) == candidate.source_refs
                and existing["decision_ref"] == candidate.decision_ref
            ):
                return _alias_payload(replace(candidate, created=False))
            raise ValueError(
                f"alias_conflict: {candidate.alias_key!r} already names a different canonical/basis"
            )
        self._conn.execute(
            """INSERT INTO affiliation_organization_alias(
                   alias_key,organization_kind,canonical_key,basis,source_refs,decision_ref)
               VALUES(%s,%s,%s,%s,%s,%s)""",
            (
                candidate.alias_key,
                candidate.organization_kind.value,
                candidate.canonical_key,
                candidate.basis,
                Jsonb(list(candidate.source_refs)),
                candidate.decision_ref,
            ),
        )
        return _alias_payload(candidate)


def _alias_payload(alias: OrganizationAlias) -> dict[str, object]:
    """Wire shape consumed by S7 without importing its orchestrator-only model."""

    return {
        "alias_key": alias.alias_key,
        "canonical_key": alias.canonical_key,
        "organization_kind": alias.organization_kind,
        "basis": alias.basis,
        "source_refs": alias.source_refs,
        "decision_ref": alias.decision_ref,
        "created": alias.created,
    }


__all__ = ["AFFILIATION_REBUILD_LOCK_KEY", "AffiliationRepo", "OrganizationAlias"]
