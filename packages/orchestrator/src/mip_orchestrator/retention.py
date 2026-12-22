"""Operator-visible retention execution (Technical Spec §9)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from mip_contracts.retention import (
    ArtifactClass,
    RetentionPreview,
    RetentionReport,
    VaultRetentionReference,
)
from mip_contracts.retrieval_retention import is_retrieval_vault_path


def preview_retention(
    composition: Any,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
) -> RetentionPreview:
    """Return a read-only current retention preview.

    The store recomputes live references and reads the latest recorded decision for
    every current subject. This call intentionally performs no backfill, audit write,
    tombstone, or filesystem operation.
    """

    return composition.store.retention_preview(at=clock())


def run_retention(
    composition: Any,
    *,
    apply: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
) -> RetentionReport:
    """Plan (default) or apply explicitly classified retention candidates.

    Age and absence of references never establish disposal eligibility. S7 supplies
    recorded concrete decisions; the equal-set reference guard and staged filesystem/
    database transaction remain the final protection once such candidates exist.
    """

    now = clock()
    candidates = composition.store.retention_candidates(now=now)
    vault = composition.vault()
    eligible_references_by_path: dict[Path, list[VaultRetentionReference]] = {}
    for reference in candidates.vault_references:
        # Retrieval owns its raw/admitted namespaces jointly with the dedicated
        # retrieval store.  Territorial-deed retention must not classify a retrieval
        # path even when an operator accidentally points both vaults at one root.
        if is_retrieval_vault_path(vault.root, reference.path):
            continue
        eligible_references_by_path.setdefault(Path(reference.path).resolve(), []).append(reference)
    active_references_by_path: dict[Path, list[VaultRetentionReference]] = {}
    for reference in candidates.active_vault_references:
        if is_retrieval_vault_path(vault.root, reference.path):
            continue
        active_references_by_path.setdefault(Path(reference.path).resolve(), []).append(reference)

    def reference_identity(reference: VaultRetentionReference) -> tuple[object, ...]:
        return (
            reference.owner_kind,
            reference.reference_id,
            reference.subject_kind,
            reference.subject_id,
        )

    references_by_path = {
        path: eligible_references
        for path, eligible_references in eligible_references_by_path.items()
        if {reference_identity(reference) for reference in eligible_references}
        == {reference_identity(reference) for reference in active_references_by_path.get(path, ())}
    }
    try:
        unreferenced: list[Path] = []
        report = RetentionReport(
            dry_run=not apply,
            raw_hits=candidates.raw_hits,
            dnt_hits=0,
            vault_references=sum(len(references) for references in references_by_path.values()),
            vault_files=len(references_by_path),
            vault_unreferenced_files=len(unreferenced),
            indefinite_classes=(
                ArtifactClass.accepted_evidence.value,
                ArtifactClass.useful_history.value,
            ),
            detail=(
                "accepted evidence and useful history are retained indefinitely; "
                "disposal requires a recorded concrete basis covering every live reference; "
                "only recorded eligible disposal decisions supply candidates"
            ),
            at=now,
        )
        if apply:
            raw_hits, _legacy_category_hits = composition.store.apply_expired_raw_hits(
                now=now, expected_subject_ids=candidates.raw_hit_ids
            )
            if raw_hits != candidates.raw_hits:
                raise RuntimeError(
                    "retention raw-hit candidate set changed during apply; refusing to continue"
                )
            for path, references in references_by_path.items():
                with vault.maintenance_lock():
                    staged = vault.stage_delete(path)
                    try:
                        # A deed feed batch can yield multiple grantees/instruments sharing one
                        # raw artifact. The database operation updates every linked provenance
                        # row in one transaction before the staged filesystem deletion commits.
                        composition.store.tombstone_vault_references(
                            references,
                            active_references=active_references_by_path[path],
                            now=now,
                        )
                    except Exception:
                        staged.restore()
                        raise
                    staged.commit()
            for path in unreferenced:
                with vault.maintenance_lock():
                    staged = vault.stage_delete(path)
                    try:
                        composition.store.tombstone_unreferenced_vault_path(path, now=now)
                    except Exception:
                        staged.restore()
                        raise
                    staged.commit()
            report = replace(report, dry_run=False)
        composition.store.record_retention_run(report)
        return report
    except Exception as exc:
        failure = RetentionReport(
            dry_run=not apply,
            raw_hits=candidates.raw_hits,
            dnt_hits=0,
            vault_references=sum(len(references) for references in references_by_path.values()),
            vault_files=len(references_by_path),
            indefinite_classes=(
                ArtifactClass.accepted_evidence.value,
                ArtifactClass.useful_history.value,
            ),
            failed=True,
            detail=f"retention_error:{type(exc).__name__}",
            at=now,
        )
        composition.store.record_retention_run(failure)
        raise


__all__ = ["preview_retention", "run_retention"]
