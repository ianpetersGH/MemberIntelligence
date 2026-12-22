"""Shared conformance checks for issue #257 temporal-affiliation persistence."""

from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.affiliation import (
    AFFILIATION_PATH_RULE_VERSION,
    AffiliationOrganizationKind,
    AffiliationPath,
    AffiliationRebuildReceipt,
    OverlapClass,
    affiliation_path_explanation,
    affiliation_path_id,
    affiliation_path_set_checksum,
)
from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.errors import (
    GraphRebuildConcurrent,
    GraphRebuildNotLeased,
    GraphRebuildVersionReused,
)
from mip_contracts.ids import HouseholdId, PersonId

_AS_OF = datetime(2026, 9, 9, tzinfo=UTC)


def seed_conformance_households(store) -> None:
    for household, person, kind in (
        ("aff-subject", "aff-subject-person", PersonKind.candidate),
        ("aff-subject-two", "aff-subject-two-person", PersonKind.candidate),
        ("aff-member", "aff-member-person", PersonKind.member),
    ):
        store.create_household(
            HouseholdId(household),
            household,
            people=[
                Person(
                    person_id=PersonId(person),
                    household_id=HouseholdId(household),
                    full_name=person.replace("-", " ").title(),
                    kind=kind,
                )
            ],
        )


def path_for(
    *, subject_household: str = "aff-subject", version: str = "affiliation-rebuild-1"
) -> AffiliationPath:
    subject_person = f"{subject_household}-person"
    if subject_household == "aff-subject":
        subject_person = "aff-subject-person"
    edge_ids = (
        "affiliation-edge-" + "a" * 64,
        "affiliation-edge-" + ("b" if subject_household == "aff-subject" else "c") * 64,
    )
    return AffiliationPath(
        path_id=affiliation_path_id(edge_ids),
        subject_person_id=PersonId(subject_person),
        subject_household_id=HouseholdId(subject_household),
        counterpart_person_id=PersonId("aff-member-person"),
        counterpart_household_id=HouseholdId("aff-member"),
        counterpart_posture="confirmed",
        organization_kind=AffiliationOrganizationKind.school,
        canonical_organization_key="marlowe-college",
        organization_name="Marlowe College",
        edge_ids=edge_ids,
        overlap=OverlapClass.possible_overlap,
        overlap_interval={
            "end": "2004-12-31",
            "end_precision": "year",
            "basis": "single_year",
        },
        organization_population=2,
        explanation=affiliation_path_explanation(
            organization_kind=AffiliationOrganizationKind.school,
            overlap=OverlapClass.possible_overlap,
            organization_name="Marlowe College",
        ),
        rebuild_version=version,
        as_of=_AS_OF,
    )


def receipt_for(paths: list[AffiliationPath], *, version: str) -> AffiliationRebuildReceipt:
    return AffiliationRebuildReceipt(
        rebuild_version=version,
        rule_version=AFFILIATION_PATH_RULE_VERSION,
        as_of=_AS_OF,
        edge_count=len(paths) * 2,
        path_count=len(paths),
        by_kind=((AffiliationOrganizationKind.school, len(paths)),),
        by_overlap=((OverlapClass.possible_overlap, len(paths)),),
        content_checksum=affiliation_path_set_checksum(paths),
    )


def commit(store, paths: list[AffiliationPath], *, version: str) -> AffiliationRebuildReceipt:
    stamped = [path.model_copy(update={"rebuild_version": version}) for path in paths]
    receipt = receipt_for(stamped, version=version)
    with store.affiliation_rebuild_lease(rebuild_version=version):
        return store.commit_affiliation_rebuild(paths=stamped, receipt=receipt)


def check_affiliation_rebuild_round_trips(store) -> None:
    seed_conformance_households(store)
    path = path_for()
    receipt = commit(store, [path], version="affiliation-rebuild-1")
    stored = store.current_affiliation_paths()
    assert stored == (path,)
    assert affiliation_path_set_checksum(stored) == receipt.content_checksum
    assert store.affiliation_rebuild_receipts() == (receipt,)


def check_affiliation_rebuild_replaces_with_history(store) -> None:
    seed_conformance_households(store)
    first = path_for()
    second = path_for(subject_household="aff-subject-two")
    commit(store, [first], version="affiliation-rebuild-1")
    commit(store, [second], version="affiliation-rebuild-2")
    (current,) = store.current_affiliation_paths()
    assert current.path_id == second.path_id
    assert current.rebuild_version == "affiliation-rebuild-2"
    assert store.expired_affiliation_paths() == (first,)


def check_affiliation_paths_for_is_subject_incident_only(store) -> None:
    seed_conformance_households(store)
    first = path_for()
    second = path_for(subject_household="aff-subject-two")
    commit(store, [first, second], version="affiliation-rebuild-1")
    assert store.affiliation_paths_for(HouseholdId("aff-subject")) == (first,)
    assert store.affiliation_paths_for(HouseholdId("aff-member")) == ()


def check_affiliation_rebuild_requires_its_lease(store) -> None:
    seed_conformance_households(store)
    path = path_for()
    try:
        store.commit_affiliation_rebuild(
            paths=[path], receipt=receipt_for([path], version="affiliation-rebuild-1")
        )
    except GraphRebuildNotLeased:
        pass
    else:  # pragma: no cover
        raise AssertionError("an unleased affiliation rebuild must be refused")


def check_affiliation_rebuild_lease_is_exclusive(store) -> None:
    seed_conformance_households(store)
    with store.affiliation_rebuild_lease(rebuild_version="affiliation-rebuild-1"):
        try:
            with store.affiliation_rebuild_lease(rebuild_version="affiliation-rebuild-2"):
                raise AssertionError("a second affiliation rebuild must not acquire the lease")
        except GraphRebuildConcurrent:
            pass
    commit(store, [path_for()], version="affiliation-rebuild-3")


def check_affiliation_rebuild_version_is_claimed_once(store) -> None:
    seed_conformance_households(store)
    commit(store, [path_for()], version="affiliation-rebuild-1")
    try:
        commit(
            store, [path_for(subject_household="aff-subject-two")], version="affiliation-rebuild-1"
        )
    except GraphRebuildVersionReused:
        pass
    else:  # pragma: no cover
        raise AssertionError("an affiliation rebuild version names exactly one rebuild")


def check_organization_alias_append_is_idempotent_and_conflict_safe(store) -> None:
    first = store.append_organization_alias(
        alias_key="marlowe-college",
        canonical_key="marlowe-university",
        organization_kind=AffiliationOrganizationKind.school,
        basis="same_source_page",
        source_refs=("evidence-1",),
    )
    repeat = store.append_organization_alias(
        alias_key="marlowe-college",
        canonical_key="marlowe-university",
        organization_kind=AffiliationOrganizationKind.school,
        basis="same_source_page",
        source_refs=("evidence-1",),
    )
    assert first["created"] is True
    assert repeat["created"] is False
    assert len(store.organization_aliases()) == 1
    try:
        store.append_organization_alias(
            alias_key="marlowe-college",
            canonical_key="other-school",
            organization_kind=AffiliationOrganizationKind.school,
            basis="same_source_page",
            source_refs=("evidence-1",),
        )
    except ValueError as error:
        assert "alias_conflict" in str(error)
    else:  # pragma: no cover
        raise AssertionError("one alias must not name two canonical organizations")


AFFILIATION_STORE_CHECKS = (
    check_affiliation_rebuild_round_trips,
    check_affiliation_rebuild_replaces_with_history,
    check_affiliation_paths_for_is_subject_incident_only,
    check_affiliation_rebuild_requires_its_lease,
    check_affiliation_rebuild_lease_is_exclusive,
    check_affiliation_rebuild_version_is_claimed_once,
    check_organization_alias_append_is_idempotent_and_conflict_safe,
)


__all__ = [
    "AFFILIATION_STORE_CHECKS",
    "check_affiliation_paths_for_is_subject_incident_only",
    "check_affiliation_rebuild_lease_is_exclusive",
    "check_affiliation_rebuild_replaces_with_history",
    "check_affiliation_rebuild_requires_its_lease",
    "check_affiliation_rebuild_round_trips",
    "check_affiliation_rebuild_version_is_claimed_once",
    "check_organization_alias_append_is_idempotent_and_conflict_safe",
    "commit",
    "path_for",
    "receipt_for",
    "seed_conformance_households",
]
