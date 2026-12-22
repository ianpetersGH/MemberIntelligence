"""The manifest and denominator inventory for a coverage report (issue #308 slice 1).

#256's education coverage report was unmeasurable the day it merged: it produced a
percentage with no explicit, sourced denominator, so the number could not be checked
against a real roster. #320/#321 (:mod:`mip_orchestrator.education_coverage`) fixed the
*numerator* — each profiled adult is now measured or excluded with a stated reason. This
module fixes the other half: **the denominator is the point**. It snapshots which
households and profiles exist, where each profile came from, and whether it is still the
live ("effective") owner of its person's identity, so a later coverage percentage has an
identity-anchored roster to be checked against rather than an assumed count.

It is read-only by the same construction as :mod:`mip_orchestrator.education_coverage`:
every function here is typed against :class:`RosterManifestStore`, a protocol that
declares three reads and no writer, so ``mypy`` rejects a call to any store method that
could write. No production writes, no new research, no schema migration — this slice only
reads what :func:`mip_contracts.store.HouseholdReader.list_households` and the #320
producer's own two reads (``profiles_for_household``, ``supersessions_for_household``)
already expose.

Two things the manifest has to get right, because a denominator inventory repeats #256's
defect exactly if it gets them wrong:

* **Every profile row is accounted for, not just the live ones.** A denominator that only
  counted "effective owners" would look identical to one that silently dropped a household
  with a pending repair. The manifest lists every ``PersonProfile`` row a household has —
  live and superseded — and states which is which, so a later reconciliation can tell "no
  such profile" from "superseded, correctly excluded".
* **Effective-owner state is never guessed.** A profile is the effective owner of its
  person's identity precisely when no :class:`~mip_contracts.person_profile.ProfileSupersession`
  names it as ``superseded_profile_id`` (ADR-0024 §1) — the same lineage rule
  :func:`mip_orchestrator.education_coverage._live_profiles` already enforces for the
  numerator side. This module names the rule instead of re-deriving it independently, so
  the two halves of a coverage report cannot silently disagree about who is live.

The manifest is checksummed the way every other frozen manifest in this codebase is
(``mip_ingest.bootstrap_roster``, ``mip_orchestrator.retrieval_plan``): canonical JSON of
the manifest with the checksum field itself excluded, SHA-256 hex. Two snapshots of the
same store state produce the same checksum; nothing about wall-clock time or process
identity enters the hashed document.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileSupersession
from mip_contracts.source_chassis import canonical_json

#: A profile's provenance receipt, straight from ``PersonProfile.instantiation_source_ref``
#: — "the exact first-party record, operator disposition, or the migration marker for
#: legacy profiles. It is never explanatory free text" (person_profile.py). The manifest
#: carries this verbatim rather than re-describing it, so a reconciliation can follow the
#: receipt back to its source without this module inventing a second vocabulary for it.
UNSOURCED_RECEIPT = "unsourced:no_instantiation_source_ref"


@runtime_checkable
class RosterManifestStore(Protocol):
    """The complete surface this inventory is allowed to touch. Three reads, no writer.

    Typed rather than probed for with ``getattr``, matching
    :class:`mip_orchestrator.education_coverage.EducationCoverageStore`: a store that
    cannot answer these reads cannot produce an honest denominator either, and the failure
    that matters is the one where a missing read is quietly treated as an empty roster.
    """

    def list_households(self) -> list[HouseholdId]: ...

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]: ...

    def supersessions_for_household(
        self, household: HouseholdId
    ) -> tuple[ProfileSupersession, ...]: ...


@dataclass(frozen=True)
class ProfileManifestEntry:
    """One profile row exactly as the store holds it, plus its resolved lineage state.

    Every field here is a read, never a derivation the manifest could get wrong twice: the
    source receipt is the profile's own ``instantiation_source_ref``, and
    ``is_effective_owner`` / ``superseded_by`` come straight off the household's
    :class:`~mip_contracts.person_profile.ProfileSupersession` rows (ADR-0024 §1), not off
    the manifest's own guess about who is current.
    """

    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    display_name: str
    instantiation_basis: str
    #: ``UNSOURCED_RECEIPT`` when the store holds no source ref (legacy migration profiles
    #: never carry one; see ``ProfileInstantiationBasis.legacy_single_subject``).
    source_receipt: str
    #: Whether no lineage row names this profile as superseded. ``False`` means it was
    #: retired by a merge/split repair and is excluded from the denominator's live count.
    is_effective_owner: bool
    #: The successor profile id when superseded, else ``None``.
    superseded_by: ProfileId | None

    def as_document(self) -> dict[str, Any]:
        """The exact fields that enter the manifest checksum, in a stable shape."""
        return {
            "household_id": str(self.household_id),
            "person_id": str(self.person_id),
            "profile_id": str(self.profile_id),
            "display_name": self.display_name,
            "instantiation_basis": self.instantiation_basis,
            "source_receipt": self.source_receipt,
            "is_effective_owner": self.is_effective_owner,
            "superseded_by": str(self.superseded_by) if self.superseded_by is not None else None,
        }


@dataclass(frozen=True)
class RosterManifest:
    """A snapshot of every household and profile the store held at read time.

    The denominator this manifest exists to fix is :attr:`effective_owner_count`: the
    number of profiles a coverage report may honestly measure against, distinct from
    :attr:`profile_count`, which also counts retired rows a repair has superseded. A
    coverage report built on the wrong one of these two numbers repeats #256's defect —
    silently, because both numbers look plausible in isolation.
    """

    cohort_label: str
    households: tuple[HouseholdId, ...]
    profiles: tuple[ProfileManifestEntry, ...]
    manifest_checksum: str = field(default="")

    @property
    def household_count(self) -> int:
        return len(self.households)

    @property
    def profile_count(self) -> int:
        """Every profile row the roster holds, live and superseded."""
        return len(self.profiles)

    @property
    def effective_owner_count(self) -> int:
        """The denominator: profiles no lineage row has superseded."""
        return sum(1 for row in self.profiles if row.is_effective_owner)

    @property
    def superseded_count(self) -> int:
        return self.profile_count - self.effective_owner_count

    def reconcile(self) -> tuple[str, ...]:
        """Structural checks a checksum alone cannot make. Empty when the manifest is sound.

        A checksum proves the manifest was not altered after the fact; it proves nothing
        about whether the snapshot it was taken from was internally consistent. This is the
        cheap, always-run check a later coverage report can call before trusting the
        denominator: every household is unique, every profile is unique, every profile
        belongs to a household the manifest also lists, and a superseded profile's
        successor is itself a profile the manifest holds (so "effective owner" never points
        at a row that does not exist).
        """
        problems: list[str] = []
        if len(set(self.households)) != len(self.households):
            problems.append("duplicate household id in manifest")
        profile_ids = [row.profile_id for row in self.profiles]
        if len(set(profile_ids)) != len(profile_ids):
            problems.append("duplicate profile id in manifest")
        household_set = set(self.households)
        profile_id_set = set(profile_ids)
        for row in self.profiles:
            if row.household_id not in household_set:
                problems.append(
                    f"profile {row.profile_id} names household {row.household_id}, "
                    "which is not in this manifest"
                )
            if row.superseded_by is not None and row.superseded_by not in profile_id_set:
                problems.append(
                    f"profile {row.profile_id} is superseded by {row.superseded_by}, "
                    "which is not a profile this manifest holds"
                )
        return tuple(problems)

    def as_document(self) -> dict[str, Any]:
        """The exact document the checksum is computed over. Excludes the checksum itself."""
        return {
            "cohort_label": self.cohort_label,
            "households": sorted(str(household) for household in self.households),
            "profiles": [
                row.as_document()
                for row in sorted(
                    self.profiles, key=lambda row: (str(row.household_id), str(row.profile_id))
                )
            ],
        }


def _manifest_checksum(manifest: RosterManifest) -> str:
    return hashlib.sha256(canonical_json(manifest.as_document()).encode("utf-8")).hexdigest()


def _source_receipt(profile: PersonProfile) -> str:
    ref = profile.instantiation_source_ref
    return ref if ref is not None else UNSOURCED_RECEIPT


def _manifest_entry(
    profile: PersonProfile,
    *,
    superseded_by: ProfileId | None,
) -> ProfileManifestEntry:
    return ProfileManifestEntry(
        household_id=profile.household_id,
        person_id=profile.person_id,
        profile_id=profile.profile_id,
        display_name=profile.display_name,
        instantiation_basis=str(profile.instantiation_basis),
        source_receipt=_source_receipt(profile),
        is_effective_owner=superseded_by is None,
        superseded_by=superseded_by,
    )


def build_roster_manifest(
    store: RosterManifestStore,
    households: Sequence[HouseholdId] | None = None,
    *,
    cohort_label: str,
) -> RosterManifest:
    """Snapshot the roster's denominator. Reads only; writes nothing.

    ``households`` defaults to the whole store (``store.list_households()``) so a caller
    with no cohort in mind still gets a complete inventory; a caller measuring one cohort
    passes its exact household list so the manifest and the coverage report it will later
    back are drawn from the same set. Either way the manifest lists every profile of every
    named household — live and superseded — because a denominator that silently dropped
    the superseded rows would look identical to one that silently dropped a whole
    household, and #308 exists to make that failure visible rather than plausible.
    """
    if not cohort_label.strip():
        raise ValueError(
            "a roster manifest is reconciled against the cohort it snapshotted; an "
            "unlabelled one cannot be told apart from any other (#256 §5.2, #320)"
        )
    # Deduplicate order-preservingly (plan §3): a caller that names a household twice
    # must not have every one of its profiles counted twice in the denominator.
    resolved_households = tuple(
        dict.fromkeys(households if households is not None else store.list_households())
    )
    entries: list[ProfileManifestEntry] = []
    for household in resolved_households:
        supersessions = store.supersessions_for_household(household)
        successor_by_superseded: dict[ProfileId, ProfileId] = {
            row.superseded_profile_id: row.successor_profile_id for row in supersessions
        }
        entries.extend(
            _manifest_entry(
                profile,
                superseded_by=successor_by_superseded.get(profile.profile_id),
            )
            for profile in store.profiles_for_household(household)
        )
    provisional = RosterManifest(
        cohort_label=cohort_label,
        households=resolved_households,
        profiles=tuple(entries),
        manifest_checksum="0" * 64,
    )
    checksum = _manifest_checksum(provisional)
    return RosterManifest(
        cohort_label=provisional.cohort_label,
        households=provisional.households,
        profiles=provisional.profiles,
        manifest_checksum=checksum,
    )


def denominator_inventory_markdown(manifest: RosterManifest) -> str:
    """A short, source-grounded rendering of the denominator a coverage report must match.

    Deliberately not a coverage report — it states no percentage and makes no
    recommendation. It exists so a reviewer of a later coverage number can check it against
    this document without recomputing the manifest, the way #320's exclusion section is
    checked against a coverage table rather than trusted alongside it.
    """
    lines = [
        f"## Roster manifest — {manifest.cohort_label}",
        "",
        f"- Households: {manifest.household_count}",
        f"- Profile rows: {manifest.profile_count}",
        f"- Effective owners (the coverage denominator): {manifest.effective_owner_count}",
        f"- Superseded (excluded from the denominator): {manifest.superseded_count}",
        f"- Manifest checksum: `{manifest.manifest_checksum}`",
        "",
        "| Household | Profile | Person | Source receipt | Effective owner | Superseded by |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    lines.extend(
        f"| `{row.household_id}` | `{row.profile_id}` | {row.display_name} | "
        f"`{row.source_receipt}` | {'yes' if row.is_effective_owner else 'no'} | "
        f"{f'`{row.superseded_by}`' if row.superseded_by is not None else '—'} |"
        for row in sorted(
            manifest.profiles, key=lambda row: (str(row.household_id), str(row.profile_id))
        )
    )
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "UNSOURCED_RECEIPT",
    "ProfileManifestEntry",
    "RosterManifest",
    "RosterManifestStore",
    "build_roster_manifest",
    "denominator_inventory_markdown",
]
