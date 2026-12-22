"""Joint retrieval-store/vault retention sweep (issue #465, slice D4).

The caller supplies an explicit cutoff; this module deliberately owns no CLI or
operator policy.  It joins the store's immutable reference projection to the encrypted
vault inventory by ciphertext checksum, stages one file under the vault maintenance
lock, then atomically appends store tombstones after rechecking exact liveness.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime

from mip_contracts.retrieval_retention import (
    RetrievalRetentionReference,
    RetrievalRetentionReport,
    RetrievalRetentionStore,
)

from .retrieval_vault import RetrievalVaultSink


def run_retrieval_retention(
    store: RetrievalRetentionStore,
    vault: RetrievalVaultSink,
    *,
    cutoff: datetime,
    apply: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
) -> RetrievalRetentionReport:
    """Plan or apply one deterministic, retrieval-only retention cutoff."""

    if cutoff.tzinfo is None:
        raise ValueError("retrieval retention cutoff must be timezone-aware")
    if not isinstance(store, RetrievalRetentionStore):
        raise TypeError("store must satisfy RetrievalRetentionStore")
    if not isinstance(vault, RetrievalVaultSink):
        raise TypeError("vault must be a RetrievalVaultSink")
    tombstoned_at = clock()
    if tombstoned_at.tzinfo is None:
        raise ValueError("retrieval retention clock must return a timezone-aware datetime")
    if tombstoned_at < cutoff:
        raise ValueError("retrieval retention cutoff cannot be later than the sweep time")

    if apply:
        vault.reconcile_retention_staging(store, cutoff=cutoff, tombstoned_at=tombstoned_at)

    candidates = store.retention_candidates(cutoff=cutoff)
    inventory = {artifact.checksum: artifact for artifact in vault.retention_inventory()}
    active_by_checksum: dict[str, list[RetrievalRetentionReference]] = defaultdict(list)
    eligible_keys = {row.reference_key for row in candidates.eligible_references}
    for reference in candidates.active_references:
        active_by_checksum[reference.checksum].append(reference)

    missing = sorted(checksum for checksum in active_by_checksum if checksum not in inventory)
    if missing:
        raise RuntimeError(
            "retrieval retention found a live reference without an authenticated vault artifact"
        )

    eligible: dict[str, tuple[str, ...]] = {}
    protected = 0
    unreferenced = 0
    for checksum, artifact in sorted(inventory.items()):
        references = active_by_checksum.get(checksum, [])
        if references:
            keys = tuple(sorted(row.reference_key for row in references))
            if all(key in eligible_keys for key in keys):
                eligible[checksum] = keys
            else:
                protected += 1
        elif artifact.modified_at < cutoff:
            eligible[checksum] = ()
            unreferenced += 1
        else:
            protected += 1

    tombstoned = 0
    if apply:
        for checksum in sorted(eligible):
            with vault.stage_retention_artifact(checksum, expected=inventory[checksum]) as staged:
                store.tombstone_retention_artifact(
                    checksum,
                    expected_reference_keys=eligible[checksum],
                    cutoff=cutoff,
                    tombstoned_at=tombstoned_at,
                )
                staged.mark_tombstone_durable()
                staged.commit()
            tombstoned += 1

    return RetrievalRetentionReport(
        dry_run=not apply,
        cutoff=cutoff,
        active_references=len(candidates.active_references),
        eligible_references=len(candidates.eligible_references),
        protected_artifacts=protected,
        eligible_artifacts=len(eligible),
        unreferenced_artifacts=unreferenced,
        tombstoned_artifacts=tombstoned,
    )


__all__ = ["run_retrieval_retention"]
