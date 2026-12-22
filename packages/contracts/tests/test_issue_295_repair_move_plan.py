"""ADR-0024 slice 3: the pure half of the guarded repair move.

The planner decides everything a profile-aware repair will do to profiles *before* it
writes anything, which is what lets both stores answer identically and (slice 6) lets a dry
run name the successor before it exists. These are its rulings, stated as tests:

* a disposition reference that names only web research is refused, always (ADR-0024 §4);
* a merge supersedes the tombstoned person's profile and the surviving person's profile is
  the successor, inheriting the clock only when the repair had to create it (§2);
* a split supersedes **nothing** and parks its successor at the next ADR-0017 window (§6.2).
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    STANDING_REFRESH_WINDOW_DAYS,
    WEB_ONLY_DISPOSITION_PREFIXES,
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileRepairMove,
    ProfileResearchPosture,
    is_web_only_disposition_ref,
    parked_refresh_due_at,
    plan_merge_profile_move,
    plan_split_profile_move,
    require_first_party_disposition_ref,
    successor_profile_id,
)

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
HH_A, HH_B = HouseholdId("hh-295-plan-a"), HouseholdId("hh-295-plan-b")
PERSON_A, PERSON_B = PersonId("person-295-plan-a"), PersonId("person-295-plan-b")
DISPOSITION = "operator-disposition:295-slice3"


def _profile(household: HouseholdId, person: PersonId, **updates: object) -> PersonProfile:
    payload: dict[str, object] = {
        "profile_id": ProfileId(f"profile-295-plan-{person}"),
        "household_id": household,
        "person_id": person,
        "display_name": str(person).title(),
        "instantiation_basis": ProfileInstantiationBasis.first_party_declaration,
        "instantiation_source_ref": f"patron_crm:{person}",
        "instantiated_at": NOW,
    }
    payload.update(updates)
    return PersonProfile.model_validate(payload)


def _merge(**updates: object) -> ProfileRepairMove | None:
    kwargs: dict[str, object] = {
        "superseded": _profile(HH_B, PERSON_B),
        "existing_successor": None,
        "destination_household_id": HH_A,
        "person_id": PERSON_A,
        "display_name": "Anne",
        "operator": "operator",
        "reason": "filed as two people, is one",
        "disposition_ref": DISPOSITION,
        "repaired_at": NOW,
    }
    kwargs.update(updates)
    return plan_merge_profile_move(**kwargs)  # type: ignore[arg-type]


def _split(**updates: object) -> ProfileRepairMove | None:
    kwargs: dict[str, object] = {
        "source_profile": _profile(HH_A, PERSON_A),
        "destination_household_id": HH_B,
        "person_id": PERSON_B,
        "display_name": "Brett",
        "operator": "operator",
        "reason": "two people filed as one",
        "disposition_ref": DISPOSITION,
        "repaired_at": NOW,
    }
    kwargs.update(updates)
    return plan_split_profile_move(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "reference",
    [
        "https://example.test/found-them",
        "http://example.test",
        "HTTPS://EXAMPLE.TEST",
        "  https://example.test  ",
        "www.example.test",
        "web:linkedin",
        "websearch:brave",
        "search:google",
        "research:R2-441",
        "serp:bing",
    ],
)
def test_a_disposition_reference_that_names_only_web_research_is_refused(reference: str) -> None:
    """ADR-0023 §2 rules web research never instantiates a profile; §4 that it never moves one."""

    assert is_web_only_disposition_ref(reference) is True
    with pytest.raises(ValueError, match="web research alone"):
        require_first_party_disposition_ref(reference)
    with pytest.raises(ValueError, match="web research alone"):
        _merge(disposition_ref=reference)
    with pytest.raises(ValueError, match="web research alone"):
        _split(disposition_ref=reference)


@pytest.mark.parametrize(
    "reference",
    [
        "operator-disposition:295-slice3",
        "patron_crm:member-4471",
        "crm:duplicate-review-2026-08-15",
        "deed:larkspur-county-2019-1184",
        # An operator disposition may quote the page it reviewed. Refusing that would refuse
        # the honest case, which is why the rule is a prefix test on the reference's scheme.
        "operator-disposition: reviewed https://example.test and the CRM record",
    ],
)
def test_a_first_party_or_operator_disposition_reference_is_accepted(reference: str) -> None:
    assert is_web_only_disposition_ref(reference) is False
    assert require_first_party_disposition_ref(reference) == reference.strip()


def test_a_blank_disposition_reference_is_refused_before_anything_is_planned() -> None:
    for reference in ("", "   ", "\t\n"):
        with pytest.raises(ValueError, match="requires a disposition reference"):
            require_first_party_disposition_ref(reference)
        with pytest.raises(ValueError, match="requires a disposition reference"):
            _merge(disposition_ref=reference)


def test_the_refusal_runs_even_when_there_is_no_profile_to_move() -> None:
    """A web-only reference is refused whether or not the repair would have moved anything.

    Otherwise the rule would be enforced only in the cases that happen to reach it, and an
    operator would learn their evidence was unacceptable only on the repair that mattered.
    """

    with pytest.raises(ValueError, match="web research alone"):
        _merge(superseded=None, disposition_ref="https://example.test")
    with pytest.raises(ValueError, match="web research alone"):
        _split(source_profile=None, disposition_ref="https://example.test")
    # With an acceptable reference, an unprofiled repair simply has no profile half.
    assert _merge(superseded=None) is None
    assert _split(source_profile=None) is None


def test_a_merge_supersedes_the_tombstoned_profile_and_names_a_deterministic_successor() -> None:
    superseded = _profile(
        HH_B,
        PERSON_B,
        research_posture=ProfileResearchPosture.thin,
        last_research_attempt_at=NOW - timedelta(days=30),
        next_refresh_due_at=NOW + timedelta(days=150),
    )
    move = _merge(superseded=superseded)
    assert move is not None
    assert move.repair_kind is ProfileRepairKind.MERGE
    assert move.superseded_profile_id == superseded.profile_id
    assert move.successor_profile_id == successor_profile_id(
        repair_kind=ProfileRepairKind.MERGE,
        superseded_profile_id=superseded.profile_id,
        destination_household_id=HH_A,
        person_id=PERSON_A,
    )
    assert move.destination_household_id == HH_A
    assert move.display_name == "Anne"
    # ADR-0024 §2: the confirmed subject is keyed to the person, so the clock carries rather
    # than the ladder being re-bought.
    assert move.research_posture is superseded.research_posture
    assert move.last_research_attempt_at == superseded.last_research_attempt_at
    assert move.next_refresh_due_at == superseded.next_refresh_due_at


def test_a_surviving_profile_is_the_successor_and_keeps_its_own_clock() -> None:
    """`person_profile_person_once` makes this the only shape available, per #326's review.

    The survivor already holds a profile and no profile row is ever deleted, so a fresh
    successor is unrepresentable. There is therefore also nothing to inherit: the successor
    *is* the surviving profile, and writing a cadence would clobber its own.
    """

    survivor = _profile(HH_A, PERSON_A, research_posture=ProfileResearchPosture.confirmed)
    move = _merge(existing_successor=survivor)
    assert move is not None
    assert move.successor_profile_id == survivor.profile_id
    assert move.display_name == survivor.display_name
    assert move.research_posture is None
    assert move.last_research_attempt_at is None
    assert move.next_refresh_due_at is None


def test_a_split_supersedes_nothing_and_parks_its_successor() -> None:
    """The asymmetry ADR-0024 did not anticipate, ruled by the baseline's guarded move.

    A split leaves its source person live in the source household holding every un-moved
    record, and ``person_profile_person_once`` forbids replacing their profile, so
    superseding it would freeze a person who did not move.
    """

    move = _split()
    assert move is not None
    assert move.repair_kind is ProfileRepairKind.SPLIT
    assert move.superseded_profile_id is None
    assert move.successor_profile_id == successor_profile_id(
        repair_kind=ProfileRepairKind.SPLIT,
        superseded_profile_id=_profile(HH_A, PERSON_A).profile_id,
        destination_household_id=HH_B,
        person_id=PERSON_B,
    )
    # ADR-0024 §6.2, ruled by the operator: parked, never queued. A repair spends nothing.
    assert move.research_posture is ProfileResearchPosture.not_yet_researched
    assert move.last_research_attempt_at is None
    assert move.next_refresh_due_at == parked_refresh_due_at(NOW)
    assert move.next_refresh_due_at == NOW + timedelta(days=STANDING_REFRESH_WINDOW_DAYS)


def test_a_move_can_neither_supersede_itself_nor_supersede_on_a_split() -> None:
    common: dict[str, object] = {
        "successor_profile_id": ProfileId("profile-295-plan-successor"),
        "destination_household_id": HH_A,
        "person_id": PERSON_A,
        "display_name": "Anne",
        "operator": "operator",
        "reason": "r",
        "disposition_ref": DISPOSITION,
        "repaired_at": NOW,
    }
    with pytest.raises(ValueError, match="cannot supersede itself"):
        ProfileRepairMove.model_validate(
            {
                **common,
                "repair_kind": ProfileRepairKind.MERGE,
                "superseded_profile_id": ProfileId("profile-295-plan-successor"),
            }
        )
    with pytest.raises(ValueError, match="only a merge supersedes"):
        ProfileRepairMove.model_validate(
            {
                **common,
                "repair_kind": ProfileRepairKind.SPLIT,
                "superseded_profile_id": ProfileId("profile-295-plan-other"),
            }
        )


def test_the_web_only_prefix_list_is_a_closed_named_set() -> None:
    """Pinned, because the baseline states the same rule as a SQL regex.

    ``test_migration_ddl.py`` holds the SQL alternation to this list, and
    ``test_issue_295_repair_move_postgres.py`` proves the two agree on real inputs.
    """

    assert WEB_ONLY_DISPOSITION_PREFIXES == (
        "http://",
        "https://",
        "www.",
        "web:",
        "websearch:",
        "search:",
        "research:",
        "serp:",
    )


def test_a_failed_profile_aware_repair_rolls_the_whole_profile_surface_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #298 shape, closed where slice 2 warned it would open (issue #295 slice 3).

    ``InMemoryStore.identity_transaction()`` rolls back a hand-listed set of collections.
    Slice 2 left the lineage map out of it, which was safe only while no repair wrote one.
    A supersession appended inside the identity-repair transaction and *not* rolled back
    would leave the fake holding a row Postgres discarded — one root cause, two faces, and
    a suite that reports success.
    """

    from mip_contracts.domain import NewFact, Person
    from mip_contracts.enums import (
        DateStatus,
        IdentitySourceKind,
        PersonKind,
        ResolvedBy,
        SlotState,
        SourceKind,
    )
    from mip_contracts.identity import SourceRecordRef
    from mip_contracts.person_profile import SlotRef
    from mip_contracts.testing import InMemoryStore

    store = InMemoryStore()
    for household, person, name in ((HH_A, PERSON_A, "Anne"), (HH_B, PERSON_B, "Brett")):
        store.create_household(
            household,
            name,
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name=name,
                    kind=PersonKind.candidate,
                )
            ],
        )
        store.instantiate_profile(_profile(household, person))
    source_ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="brett-1",
        observed_at=NOW,
        payload_fingerprint="f" * 64,
    )
    store.record_source_ref(PERSON_B, source_ref)
    fact_id = store.append(
        NewFact(
            household_id=HH_B,
            person_id=PERSON_B,
            category="capacity_band",
            body={"claim": "rollback restoration"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    store.link_fact_source_refs(fact_id, [source_ref])
    store.resolve_profile_slot(
        SlotRef(household_id=HH_B, person_id=PERSON_B, slot_name="capacity_band"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )

    def snapshot() -> tuple[object, ...]:
        return (
            dict(store.profile_supersessions),
            dict(store.person_profiles),
            dict(store.profile_slots),
            dict(store.profile_slot_assignments),
            {key: list(value) for key, value in store._household_projection_receipts.items()},
            dict(store.identity_tombstones),
            list(store.merge_decisions),
            dict(store.fact_assignments),
            dict(store.facts),
            dict(store.slots),
            list(store.audit),
            list(store.source_assignments),
        )

    before = snapshot()

    def explode(*_args: object, **_kwargs: object) -> None:
        restored = store.effective_slots_for_profile(HH_A, PERSON_A)
        assert (
            next(slot for slot in restored if slot.slot_name == "capacity_band").fact_ref == fact_id
        )
        raise RuntimeError("injected fault after restoration")

    # `monkeypatch` rather than a manual restore: the method is inherited from the repository
    # mixin, so re-assigning it onto the facade would leave a shadow
    # `test_facade_composition.py` refuses. The fixture deletes it instead.
    monkeypatch.setattr(type(store), "_reproject_repaired_households", explode)
    with pytest.raises(RuntimeError, match="injected fault"):
        store.repair_merge(
            PERSON_A,
            PERSON_B,
            reason="duplicate",
            operator="operator",
            apply=True,
            disposition_ref=DISPOSITION,
        )
    monkeypatch.undo()

    assert snapshot() == before


def test_a_failed_profile_aware_split_rolls_back_profile_slot_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The person-keyed repair overlay participates in the memory repair transaction."""

    from mip_contracts.domain import NewFact, Person
    from mip_contracts.enums import (
        DateStatus,
        IdentitySourceKind,
        PersonKind,
        ResolvedBy,
        SlotState,
        SourceKind,
    )
    from mip_contracts.identity import SourceRecordRef
    from mip_contracts.person_profile import SlotRef
    from mip_contracts.testing import InMemoryStore

    store = InMemoryStore()
    store.create_household(
        HH_A,
        "Fused",
        people=[
            Person(
                person_id=PERSON_A,
                household_id=HH_A,
                full_name="Fused",
                kind=PersonKind.candidate,
            )
        ],
    )
    store.instantiate_profile(_profile(HH_A, PERSON_A))
    selected = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="fused-selected",
        observed_at=NOW,
        payload_fingerprint="f" * 64,
    )
    store.record_source_ref(PERSON_A, selected)
    fact_id = store.append(
        NewFact(
            household_id=HH_A,
            person_id=PERSON_A,
            category="capacity_band",
            body={"claim": "fused capacity"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    store.link_fact_source_refs(fact_id, [selected])
    store.resolve_profile_slot(
        SlotRef(household_id=HH_A, person_id=PERSON_A, slot_name="capacity_band"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )
    before = dict(store.profile_slot_assignments)

    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected fault after split profile move")

    monkeypatch.setattr(type(store), "_reproject_repaired_households", explode)
    with pytest.raises(RuntimeError, match="injected fault"):
        store.repair_split(
            PERSON_A,
            [selected],
            reason="two people filed as one",
            operator="operator",
            new_person_id=PERSON_B,
            new_household_id=HH_B,
            apply=True,
            disposition_ref=DISPOSITION,
        )

    assert store.profile_slot_assignments == before


def test_repair_reprojection_reaches_only_the_effective_profile_slot_read() -> None:
    """Both repair receipt paths are structurally pinned to the canonical current-state read."""

    modules = (
        Path("packages/store/src/mip_store/postgres.py"),
        Path("packages/contracts/src/mip_contracts/testing/memory_repositories/profiles.py"),
    )
    for path in modules:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        function = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_reproject_repaired_household"
        )
        calls = {
            node.func.attr
            for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert "effective_slots_for_profile" in calls
        assert "slots_for_profile" not in calls


def test_repair_restoration_reaches_the_ordinary_resolver_before_reprojection() -> None:
    """Both repair operations restore through the guard between profile move and receipt."""

    repair_modules = (
        (
            Path("packages/store/src/mip_store/postgres.py"),
            ("_repair_merge_locked", "_repair_split_locked"),
        ),
        (
            Path("packages/contracts/src/mip_contracts/testing/memory_store.py"),
            ("repair_merge", "repair_split"),
        ),
    )
    for path, function_names in repair_modules:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for function_name in function_names:
            function = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name == function_name
            )
            calls = [
                (node.lineno, node.func.attr)
                for node in ast.walk(function)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            ]
            line_for = {
                name: min(line for line, call in calls if call == name)
                for name in {
                    "_apply_profile_repair_move",
                    "_restore_successor_slots",
                    "_reproject_repaired_households",
                }
            }
            assert line_for["_apply_profile_repair_move"] < line_for["_restore_successor_slots"]
            assert line_for["_restore_successor_slots"] < line_for["_reproject_repaired_households"]

    resolver_modules = (
        Path("packages/store/src/mip_store/postgres.py"),
        Path("packages/contracts/src/mip_contracts/testing/memory_repositories/profiles.py"),
    )
    for path in resolver_modules:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        helper = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_restore_successor_slots"
        )
        assert any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "resolve_profile_slot"
            for node in ast.walk(helper)
        )
