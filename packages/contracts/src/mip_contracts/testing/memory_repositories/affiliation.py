"""In-memory reference implementation of the issue #257 S4 store surface."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from threading import RLock, get_ident
from typing import TYPE_CHECKING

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
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


@dataclass(frozen=True)
class OrganizationAlias:
    alias_key: str
    canonical_key: str
    organization_kind: AffiliationOrganizationKind
    basis: str
    source_refs: tuple[str, ...]
    decision_ref: str | None = None
    created: bool = True


class AffiliationRepo(_InMemoryBase):
    def _affiliation_state(self) -> None:
        if hasattr(self, "_affiliation_current_paths"):
            return
        self._affiliation_current_paths: dict[str, AffiliationPath] = {}
        self._affiliation_path_history: list[AffiliationPath] = []
        self._affiliation_receipts: list[AffiliationRebuildReceipt] = []
        self._organization_aliases: dict[tuple[str, str], OrganizationAlias] = {}
        self._affiliation_lock = RLock()
        self._affiliation_lease_owner: tuple[int, str] | None = None

    @contextmanager
    def affiliation_rebuild_lease(self, *, rebuild_version: str) -> Iterator[None]:
        self._affiliation_state()
        with self._affiliation_lock:
            if self._affiliation_lease_owner is not None:
                raise GraphRebuildConcurrent(
                    f"affiliation rebuild {self._affiliation_lease_owner[1]} already owns the lease"
                )
            self._affiliation_lease_owner = (get_ident(), rebuild_version)
        try:
            yield
        finally:
            with self._affiliation_lock:
                self._affiliation_lease_owner = None

    def _require_affiliation_lease(self, rebuild_version: str) -> None:
        owner = self._affiliation_lease_owner
        if owner is None or owner[1] != rebuild_version:
            raise GraphRebuildNotLeased(
                f"affiliation rebuild {rebuild_version} committed without holding its lease"
            )

    def commit_affiliation_rebuild(
        self, *, paths: list[AffiliationPath], receipt: AffiliationRebuildReceipt
    ) -> AffiliationRebuildReceipt:
        self._affiliation_state()
        self._require_affiliation_lease(receipt.rebuild_version)
        if any(
            row.rebuild_version == receipt.rebuild_version for row in self._affiliation_receipts
        ):
            raise GraphRebuildVersionReused(
                f"affiliation rebuild version {receipt.rebuild_version} already names a recorded rebuild"
            )
        if any(path.rebuild_version != receipt.rebuild_version for path in paths):
            raise ValueError("every affiliation path must name the receipt rebuild_version")
        incoming = {path.path_id: path for path in paths}
        if len(incoming) != len(paths):
            raise ValueError("path ids are deterministic and must be unique within a rebuild")
        with self._affiliation_lock:
            self._affiliation_path_history.extend(
                path
                for path_id, path in sorted(self._affiliation_current_paths.items())
                if path_id not in incoming
            )
            self._affiliation_current_paths = dict(sorted(incoming.items()))
            self._affiliation_receipts.append(receipt)
        return receipt

    def affiliation_paths_for(self, household: HouseholdId) -> tuple[AffiliationPath, ...]:
        self._affiliation_state()
        return tuple(
            path
            for path in self.current_affiliation_paths()
            if path.subject_household_id == household
        )

    def current_affiliation_paths(self) -> tuple[AffiliationPath, ...]:
        self._affiliation_state()
        return tuple(self._affiliation_current_paths.values())

    def expired_affiliation_paths(self) -> tuple[AffiliationPath, ...]:
        self._affiliation_state()
        return tuple(self._affiliation_path_history)

    def affiliation_rebuild_receipts(self) -> tuple[AffiliationRebuildReceipt, ...]:
        self._affiliation_state()
        return tuple(self._affiliation_receipts)

    def organization_aliases(self) -> tuple[OrganizationAlias, ...]:
        self._affiliation_state()
        return tuple(self._organization_aliases[key] for key in sorted(self._organization_aliases))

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
        self._affiliation_state()
        candidate = OrganizationAlias(
            alias_key=alias_key,
            canonical_key=canonical_key,
            organization_kind=AffiliationOrganizationKind(organization_kind),
            basis=basis,
            source_refs=tuple(source_refs),
            decision_ref=decision_ref,
        )
        key = (candidate.organization_kind.value, candidate.alias_key)
        existing = self._organization_aliases.get(key)
        if existing is not None:
            if existing == candidate:
                return _alias_payload(replace(candidate, created=False))
            raise ValueError(
                f"alias_conflict: {candidate.alias_key!r} already names a different canonical/basis"
            )
        self._organization_aliases[key] = candidate
        return _alias_payload(candidate)


def _alias_payload(alias: OrganizationAlias) -> dict[str, object]:
    return {
        "alias_key": alias.alias_key,
        "canonical_key": alias.canonical_key,
        "organization_kind": alias.organization_kind,
        "basis": alias.basis,
        "source_refs": alias.source_refs,
        "decision_ref": alias.decision_ref,
        "created": alias.created,
    }


__all__ = ["AffiliationRepo", "OrganizationAlias"]
