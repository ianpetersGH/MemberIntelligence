"""ADR-0024 slice 2: the profile-lineage contract and its deterministic successor id.

Nothing here performs a repair.  ADR-0024 rules that a profile never follows a person: a
repair supersedes the old profile and operator-instantiates a successor, and the link
between the two is appended, never edited.  These are the pure-contract halves of that —
the frozen record, and the derivation that makes a replayed repair a no-op.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    ProfileRepairKind,
    ProfileSupersession,
    successor_profile_id,
)

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
SUPERSEDED = ProfileId("profile-295-superseded")
SUCCESSOR = ProfileId("profile-295-successor")


def _record(**updates: object) -> ProfileSupersession:
    payload: dict[str, object] = {
        "superseded_profile_id": SUPERSEDED,
        "successor_profile_id": SUCCESSOR,
        "repair_kind": ProfileRepairKind.MERGE,
        "operator": "reviewer",
        "reason": "filed as two people, is one",
        "disposition_ref": "operator-disposition:295",
        "repaired_at": NOW,
    }
    payload.update(updates)
    return ProfileSupersession.model_validate(payload)


def test_a_lineage_record_is_frozen_and_names_two_distinct_profiles() -> None:
    record = _record()
    assert record.model_config["frozen"] is True
    with pytest.raises(ValidationError):
        record.reason = "rewritten"  # type: ignore[misc]
    with pytest.raises(ValidationError, match="cannot supersede itself"):
        _record(successor_profile_id=SUPERSEDED)


def test_a_lineage_record_requires_its_authority_and_its_reason() -> None:
    """ADR-0024 §6.3 accepts a *named* operator string as sufficient authority, which makes
    the string's presence the whole of the check — a blank one asserts nothing at all."""

    for field in ("operator", "reason", "disposition_ref"):
        with pytest.raises(ValidationError):
            _record(**{field: "   "})
    with pytest.raises(ValidationError):
        _record(repaired_at=datetime(2026, 8, 15, 12))  # noqa: DTZ001 - naive, on purpose


def test_a_lineage_record_admits_no_extra_field() -> None:
    """In particular, no household: a merge successor may land in the surviving household
    or another one, and that adjudication belongs to the repair, not to the record."""

    with pytest.raises(ValidationError):
        _record(household_id="hh-295")


def test_the_successor_profile_id_is_a_pure_function_of_the_repair() -> None:
    args = {
        "repair_kind": ProfileRepairKind.SPLIT,
        "superseded_profile_id": SUPERSEDED,
        "destination_household_id": HouseholdId("hh-295-destination"),
        "person_id": PersonId("person-295"),
    }
    assert successor_profile_id(**args) == successor_profile_id(**args)  # type: ignore[arg-type]


def test_every_component_of_the_repair_changes_the_successor_id() -> None:
    """ADR-0024 §4: "A random successor id would make a retry create a second profile and
    silently defeat the whole property."  The converse matters too — an id that ignored one
    of its inputs would collide two different repairs onto one successor."""

    ids = {
        successor_profile_id(
            repair_kind=kind,
            superseded_profile_id=superseded,
            destination_household_id=household,
            person_id=person,
        )
        for kind in ProfileRepairKind
        for superseded in (SUPERSEDED, ProfileId("profile-295-other"))
        for household in (HouseholdId("hh-295-a"), HouseholdId("hh-295-b"))
        for person in (PersonId("person-295-a"), PersonId("person-295-b"))
    }
    assert len(ids) == 16


def test_the_successor_id_follows_the_cli_split_id_shape() -> None:
    """The CLI already derives split ids as ``sha256(...)[:12]``; a second convention for
    the same job would be a second thing to get wrong."""

    generated = successor_profile_id(
        repair_kind=ProfileRepairKind.MERGE,
        superseded_profile_id=SUPERSEDED,
        destination_household_id=HouseholdId("hh-295-destination"),
        person_id=PersonId("person-295"),
    )
    assert generated.startswith("profile-merge-")
    digest = generated.removeprefix("profile-merge-")
    assert len(digest) == 12
    assert set(digest) <= set("0123456789abcdef")
