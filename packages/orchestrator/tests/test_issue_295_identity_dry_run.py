"""Issue #295 slice 6 — ``mip identity ... --dry-run``, the read-only preview.

ADR-0024 §4 asks for *"a dry run that names the successor profile ids it would create and
the acceptance packets it would make stale, before anything is applied"*.  Two properties
carry the whole slice, and both are asserted here against a **real applied repair** rather
than against a fixture of what one would look like:

* **Exactness.**  The successor id, the lineage row count and the re-projected households
  the preview prints are compared for equality with the ones the apply then produces.  A
  preview that were merely of the right *shape* would be worthless: the reason ADR-0024 §4
  requires a deterministic successor id at all is so that a dry run can name it.
* **Read-only-ness.**  Proven three ways — the preview is driven through a store proxy that
  raises on any call outside the six reads, the store's entire state is fingerprinted before
  and after, and (in ``packages/store/tests/test_issue_295_identity_dry_run_postgres.py``)
  the same preview runs over a connection that could not write if it tried.

**What this file cannot prove.**  Every store here is ``InMemoryStore``.  It has no
counterpart to ``human_acceptance_normalize_profile_packet()``, so "the packet is signable"
is not a claim these tests settle — the same boundary slice 4's orchestrator tests flagged.
What is settled here is the *preview*: what it says, what it refuses, and what it touches.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import IdentitySourceKind, PersonKind
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator import cli
from mip_orchestrator.cli import build_parser, main
from mip_orchestrator.identity_dry_run import (
    PREVIEW_IS_NOT_A_RESERVATION,
    UNREADABLE_STORE_REFUSAL,
    ReadOnlyRepairView,
    preview_merge,
    preview_split,
)

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
DISPOSITION = "patron_crm:disposition-295-slice6"
HOUSEHOLDS = [HouseholdId(f"household-{index}") for index in range(5)]
PEOPLE = [PersonId(f"person-{index}") for index in range(5)]
PROFILES = [(str(person), f"Adult {index}") for index, person in enumerate(PEOPLE)]


def _ref(upstream_id: str) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id=upstream_id,
        observed_at=NOW,
        payload_fingerprint=(upstream_id.encode().hex() * 64)[:64],
    )


def _seed(
    *, profiled: tuple[int, ...] = (0, 1, 2, 3, 4), empty: tuple[int, ...] = ()
) -> InMemoryStore:
    """Five bound households — the fixture cohort's shape.

    ``empty`` creates a household with no person at all, which is what a split can legally
    land in: ``repair_split`` refuses a destination that already holds a real person.
    """

    store = InMemoryStore()
    for index, (household, person) in enumerate(zip(HOUSEHOLDS, PEOPLE, strict=True)):
        if index in empty:
            store.create_household(household, f"Household {index}", municipality="Alderbrook, NY")
            continue
        store.create_household(
            household,
            f"Household {index}",
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name=f"Adult {index}",
                    kind=PersonKind.candidate,
                )
            ],
            municipality="Alderbrook, NY",
        )
        if index not in profiled:
            continue
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=f"Adult {index}",
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=NOW,
            )
        )
    store.record_source_ref(PEOPLE[1], _ref("source-295-s6-b"))
    store.record_source_ref(PEOPLE[0], _ref("source-295-s6-a"))
    return store


#: Everything the preview is allowed to call.  Kept here rather than imported from the
#: module under test on purpose: a test that asked the implementation what it is allowed to
#: do would pass however the implementation answered.
_ALLOWED_READS = frozenset(
    {
        "person_by_id",
        "profile_for_person",
        "profiles_for_household",
        "source_refs_for",
        "supersession_for",
    }
)


class _WriteTrap:
    """A store that raises the moment anything but the six reads is touched.

    This is the structural half of the read-only proof.  Counting rows afterwards can only
    show that nothing *did* change; this shows that nothing *could* have, because a call to
    ``repair_merge``, ``instantiate_profile``, ``supersede_profile`` or
    ``append_household_projection`` never reaches the store at all.
    """

    def __init__(self, store: InMemoryStore) -> None:
        self._store = store
        self.touched: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name not in _ALLOWED_READS:
            raise AssertionError(
                f"the read-only preview reached {name!r}, which is not one of its six reads"
            )
        self.touched.append(name)
        return getattr(self._store, name)


def _fingerprint(store: InMemoryStore) -> dict[str, str]:
    """Every attribute of the store, rendered.  Broader than "no row count changed"."""

    return {name: repr(value) for name, value in vars(store).items()}


def _run(store: Any, argv: list[str], monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
    monkeypatch.setattr(cli, "build", lambda **_kwargs: SimpleNamespace(store=store))
    out = io.StringIO()
    return main(argv, out=out), out.getvalue()


def _merge_argv(*extra: str) -> list[str]:
    return [
        "identity",
        "merge",
        str(PEOPLE[0]),
        str(PEOPLE[1]),
        "--reason",
        "filed as two members, is one",
        "--operator",
        "Test Operator",
        *extra,
    ]


def _split_argv(*extra: str) -> list[str]:
    return [
        "identity",
        "split",
        str(PEOPLE[0]),
        "--source",
        "manual_seed:source-295-s6-a",
        "--reason",
        "two people in one source record",
        "--operator",
        "Test Operator",
        *extra,
    ]


def _apply_merge(store: InMemoryStore) -> Any:
    return store.repair_merge(
        PEOPLE[0],
        PEOPLE[1],
        reason="filed as two members, is one",
        operator="Test Operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )


# -- exactness ---------------------------------------------------------------------------


def test_the_merge_preview_names_the_exact_ids_the_apply_then_creates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Equality with the applied result, not similarity to it.

    ADR-0024 §4 requires the successor id to be deterministic *so that* a dry run can name
    it; asserting only that the preview printed some id would leave the whole reason for
    the determinism untested.
    """

    store = _seed()
    preview = preview_merge(
        ReadOnlyRepairView.of(store),  # type: ignore[arg-type]
        PEOPLE[0],
        PEOPLE[1],
        reason="filed as two members, is one",
        operator="Test Operator",
        disposition_ref=DISPOSITION,
    )
    code, printed = _run(
        store, _merge_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )
    assert code == 0

    applied = _apply_merge(store)

    assert applied.applied
    assert preview.successor_profile_id == applied.successor_profile_id
    assert preview.superseded_profile_id == applied.superseded_profile_id
    assert preview.reprojected_household_ids == applied.reprojected_household_ids
    # And the printed lines carry the same values, so the operator sees what was asserted.
    assert f"  successor    {applied.successor_profile_id}" in printed
    assert f"  superseded   {applied.superseded_profile_id}" in printed
    assert f"  reprojected  {', '.join(applied.reprojected_household_ids)}" in printed
    # The survivor already held a profile, so nothing is instantiated: `person_profile_person_once`
    # makes a second profile for that person unrepresentable and the survivor's own is the successor.
    assert preview.successor_already_exists
    assert "already exists — the survivor's own profile is the successor" in printed


def test_the_split_preview_names_the_exact_ids_the_apply_then_creates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _seed()
    code, printed = _run(
        store, _split_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )
    assert code == 0
    successor = next(
        line.split()[1] for line in printed.splitlines() if line.startswith("  successor ")
    )
    reprojected = next(
        line.split(maxsplit=1)[1].strip()
        for line in printed.splitlines()
        if line.startswith("  reprojected ")
    )

    parsed = build_parser().parse_args(_split_argv("--disposition-ref", DISPOSITION))
    resolved = cli._resolve_split_request(
        store.source_refs_for(PEOPLE[0]), parsed, PEOPLE[0], io.StringIO()
    )
    assert resolved is not None
    refs, household, new_person = resolved
    applied = store.repair_split(
        PEOPLE[0],
        refs,
        reason="two people in one source record",
        operator="Test Operator",
        new_person_id=new_person,
        new_household_id=household,
        apply=True,
        disposition_ref=DISPOSITION,
    )

    assert applied.applied
    assert successor == applied.successor_profile_id
    assert reprojected == ", ".join(applied.reprojected_household_ids)
    assert "(would be instantiated)" in printed


def test_a_split_preview_promises_no_lineage_row_and_a_merge_promises_exactly_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0024 §1's dated correction of 2026-08-15, as an assertion about output.

    ``repair_kind='split'`` has no producer: a split leaves its source person live in the
    source household and ``person_profile_person_once`` forbids replacing their profile, so
    nothing is superseded.  A preview promising a lineage row for a split would be
    describing a write nothing performs — the easiest possible lie for this command, and
    the one a reader most naturally assumes away, since §1 as accepted names one mechanism
    for both repairs.
    """

    merge_store, split_store = _seed(), _seed()
    _, merged = _run(
        merge_store, _merge_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )
    _, split = _run(
        split_store, _split_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )

    assert "  lineage      1 supersession row" in merged
    assert "  superseded   profile-person-1" in merged

    assert "  lineage      none — a split supersedes nothing (ADR-0024 §1)" in split
    assert "superseded" not in split

    # And the applied split genuinely writes none, so the preview is not merely consistent
    # with itself.
    parsed = build_parser().parse_args(_split_argv("--disposition-ref", DISPOSITION))
    resolved = cli._resolve_split_request(
        split_store.source_refs_for(PEOPLE[0]), parsed, PEOPLE[0], io.StringIO()
    )
    assert resolved is not None
    refs, household, new_person = resolved
    applied = split_store.repair_split(
        PEOPLE[0],
        refs,
        reason="two people in one source record",
        operator="Test Operator",
        new_person_id=new_person,
        new_household_id=household,
        apply=True,
        disposition_ref=DISPOSITION,
    )
    assert applied.superseded_profile_id is None
    assert split_store.supersession_for(ProfileId("profile-person-0")) is None


def test_the_reprojected_households_are_exactly_the_ones_the_apply_reprojects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both stores drop a household with no profile; the preview reads *before* the repair.

    The destination is the interesting one: it may hold nothing at all right now and will
    hold the successor afterwards, so a preview that simply asked "does this household have
    a profile" would under-report a split's brand-new destination.
    """

    store = _seed()
    preview = preview_merge(
        ReadOnlyRepairView.of(store),  # type: ignore[arg-type]
        PEOPLE[0],
        PEOPLE[1],
        reason="filed as two members, is one",
        operator="Test Operator",
        disposition_ref=DISPOSITION,
    )
    assert preview.reprojected_household_ids == ("household-0", "household-1")
    assert preview.reprojected_household_ids == _apply_merge(store).reprojected_household_ids

    # The split's destination household does not exist yet, and is still re-projected.
    fresh = _seed()
    _, printed = _run(
        fresh, _split_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )
    assert "  reprojected  household-0, person-0-split-" in printed


def test_a_replayed_repair_is_named_a_replay_rather_than_a_repair_about_to_happen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0024 §4: replay is idempotence, and the preview has to be able to see it.

    After the merge has run, the same command previews again.  The lineage row is *already*
    written — ``person_profile_supersede()`` refuses a second — so an apply would change
    nothing, and a preview announcing "1 supersession row" as future work would describe a
    repair that happened rather than one about to.  The marker is the durable one each
    shape leaves: the lineage row for a merge, the successor profile at the deterministic
    id for a split, which is the same fact that makes the store's own retry a no-op.
    """

    store = _seed()
    _, first = _run(store, _merge_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch)
    assert "  replay" not in first
    applied = _apply_merge(store)
    assert applied.applied

    _, again = _run(store, _merge_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch)
    assert "  replay       the profile half of this repair is already applied" in again
    assert "  lineage      1 supersession row (already written)" in again
    # And the store agrees: a second apply is the no-op the locked plan reports.
    assert _apply_merge(store).idempotent

    # A split's marker is the successor, since it writes no lineage row to look for.
    #
    # Driven through ``preview_split`` rather than the CLI, and that is a finding rather
    # than a convenience: ``mip identity split`` cannot be replayed through the CLI at all,
    # because ``_resolve_split_request`` looks the named sources up on the *source* person
    # and an applied split has already moved them to the destination. That is pre-existing
    # — it is how the locked plan has always resolved ``--source`` — and slice 6 neither
    # introduces nor fixes it. The store's own ``idempotent`` branch does accept refs
    # attached to either person, so the behaviour is reachable below the CLI.
    split_store = _seed()
    parsed = build_parser().parse_args(_split_argv("--disposition-ref", DISPOSITION))
    resolved = cli._resolve_split_request(
        split_store.source_refs_for(PEOPLE[0]), parsed, PEOPLE[0], io.StringIO()
    )
    assert resolved is not None
    refs, household, new_person = resolved

    def _split_preview() -> Any:
        view = ReadOnlyRepairView.of(split_store)
        assert view is not None
        return preview_split(
            view,
            PEOPLE[0],
            new_person_id=new_person,
            new_household_id=household,
            selected_source_refs=("manual_seed:source-295-s6-a",),
            reason="two people in one source record",
            operator="Test Operator",
            disposition_ref=DISPOSITION,
        )

    assert not _split_preview().profile_move_already_applied
    split_store.repair_split(
        PEOPLE[0],
        refs,
        reason="two people in one source record",
        operator="Test Operator",
        new_person_id=new_person,
        new_household_id=household,
        apply=True,
        disposition_ref=DISPOSITION,
    )
    replayed = _split_preview()
    assert replayed.profile_move_already_applied
    assert replayed.supersession_rows == 0


def test_a_profile_already_superseded_into_someone_else_is_refused_not_called_a_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lineage row is compared against *this plan's* successor, not merely counted.

    The baseline supersedes a profile at most once, so a row naming a different successor means
    an earlier, different repair already retired it.  The apply raises; calling that a
    replay would tell the operator the opposite of what is about to happen — the one place
    where "already applied" and "cannot be applied" look identical to a counting check.
    """

    store = _seed()
    assert _apply_merge(store).applied  # person-1 retired into person-0's profile

    argv = [
        "identity",
        "merge",
        str(PEOPLE[2]),
        str(PEOPLE[1]),
        "--reason",
        "a second, different merge of the same person",
        "--operator",
        "Test Operator",
        "--disposition-ref",
        DISPOSITION,
        "--dry-run",
    ]
    code, printed = _run(store, argv, monkeypatch)

    assert code == 2
    assert "is already superseded, into profile-person-0 rather than by this repair" in printed
    assert "replay" not in printed
    assert PREVIEW_IS_NOT_A_RESERVATION in printed

    # And the apply agrees that this cannot be done — for its own reason, reached earlier.
    with pytest.raises(ValueError, match="tombstoned participant"):
        store.repair_merge(
            PEOPLE[2],
            PEOPLE[1],
            reason="a second, different merge of the same person",
            operator="Test Operator",
            apply=True,
            disposition_ref=DISPOSITION,
        )


# -- read-only ----------------------------------------------------------------------------


def test_the_preview_writes_nothing_and_cannot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both halves: it did not write, and there was nothing there for it to write with.

    The fingerprint is every attribute of the store rendered, which is stricter than "no
    row count changed" — a reordering or an in-place edit that left counts equal would
    fail it too.  The trap is the structural half: the preview never sees a store at all,
    only an object that raises on the seventh method.
    """

    store = _seed()
    trap = _WriteTrap(store)
    before = _fingerprint(store)

    merge_code, merged = _run(
        trap, _merge_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )
    split_code, split = _run(
        trap, _split_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )

    assert merge_code == 0 and split_code == 0
    assert _fingerprint(store) == before
    # Not a vacuous pass: the preview really did read the store through the trap.
    assert set(trap.touched) == _ALLOWED_READS


def test_the_read_only_view_exposes_the_five_reads_and_nothing_else() -> None:
    """The view is the runtime half of "cannot write"; pin its surface so it stays so."""

    view = ReadOnlyRepairView.of(_seed())
    assert view is not None
    public = {name for name in dir(view) if not name.startswith("_")}
    assert public == _ALLOWED_READS | {"REQUIRED_READS", "missing_reads", "of"}
    for writer in (
        "repair_merge",
        "repair_split",
        "instantiate_profile",
        "supersede_profile",
        "append_household_projection",
        "resolve_profile_slot",
    ):
        assert not hasattr(view, writer)
        with pytest.raises(AttributeError):
            getattr(view, writer)


def test_a_store_that_cannot_answer_the_reads_is_refused_rather_than_previewed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed, loudly, naming what is missing.

    A preview that printed "0 packets would go stale" because it could not read the
    profile surface is the worst output this command has available, and slice 4 handed
    slice 6 that warning explicitly.  This is the *reachable* version of it: slice 4's own
    ``live_profile_reading`` returns ``None`` on a blind store, but the view always carries
    the two methods that check probes for, so through the CLI that branch cannot fire and
    this one must.
    """

    class _Blind:
        def person_by_id(self, _person_id: PersonId) -> None:
            return None

    code, printed = _run(
        _Blind(), _merge_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )

    assert code == 2
    assert UNREADABLE_STORE_REFUSAL in printed
    assert "supersession_for" in printed
    assert PREVIEW_IS_NOT_A_RESERVATION in printed


# -- the refusal the preview predicts -----------------------------------------------------


def test_the_predicted_refusal_is_the_refusal_the_apply_actually_makes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three scopes, each driven through a real apply rather than trusted from the mirror.

    The waiver is keyed on the **plan** in both stores, not on the argument: with no
    profile to move a disposition reference has bought nothing and the household-scoped
    refusal stands.  A planned split adjudicates only its destination.  Each branch below
    asserts the preview's prediction *and* that the apply then refuses (or does not), so a
    mirror that drifted from the store would fail here rather than print a comfortable
    fiction.
    """

    # (1) merge, no disposition reference — both households refused.
    store = _seed()
    code, printed = _run(store, _merge_argv("--dry-run"), monkeypatch)
    assert code == 2
    assert "household-0, household-1" in printed
    assert "no profile move planned" in printed
    with pytest.raises(ValueError, match="before PersonProfile instantiation"):
        store.repair_merge(PEOPLE[0], PEOPLE[1], reason="r", operator="Test Operator", apply=True)

    # (2) split, no disposition reference — source and destination refused.
    store = _seed()
    code, printed = _run(store, _split_argv("--dry-run"), monkeypatch)
    assert code == 2
    assert "household-0" in printed
    parsed = build_parser().parse_args(_split_argv())
    resolved = cli._resolve_split_request(
        store.source_refs_for(PEOPLE[0]), parsed, PEOPLE[0], io.StringIO()
    )
    assert resolved is not None
    refs, household, new_person = resolved
    with pytest.raises(ValueError, match="before PersonProfile instantiation"):
        store.repair_split(
            PEOPLE[0],
            refs,
            reason="r",
            operator="Test Operator",
            new_person_id=new_person,
            new_household_id=household,
            apply=True,
        )

    # (3) merge with a disposition reference — nothing is refused, and the apply succeeds.
    store = _seed()
    code, printed = _run(
        store, _merge_argv("--disposition-ref", DISPOSITION, "--dry-run"), monkeypatch
    )
    assert code == 0
    assert "refused" not in printed
    assert _apply_merge(store).applied


def test_a_web_only_disposition_reference_is_refused_by_the_preview_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0023 §2 / ADR-0024 §4 — web research never moves a profile, previews included.

    Free, and asserted rather than assumed: the preview reaches the refusal because it
    calls the same ``plan_merge_profile_move`` the store does, so a preview that had
    re-derived the successor id by hand would have skipped it.
    """

    store = _seed()
    code, printed = _run(
        store,
        _merge_argv("--disposition-ref", "https://example.test/found-them", "--dry-run"),
        monkeypatch,
    )
    assert code == 1
    assert "web research alone" in printed


# -- the mode itself ----------------------------------------------------------------------


def test_dry_run_and_apply_cannot_be_asked_for_together() -> None:
    """ "Preview it and then do it" is two commands, deliberately.

    A preview that flowed into an apply in one invocation would have re-acquired exactly
    the authority it exists to give up, and its output would then be describing a repair it
    had already performed.
    """

    for argv in (
        _merge_argv("--dry-run", "--apply"),
        _split_argv("--apply", "--dry-run"),
    ):
        with pytest.raises(SystemExit):
            build_parser().parse_args(argv)


def test_the_preview_says_on_every_path_that_it_is_not_a_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The property that distinguishes this from the locked plan, printed every time.

    The locked plan can promise its inputs will not move under it, because it holds the
    locks that stop them.  This cannot — the store's own comment is why the plan and apply
    share one transaction — so an operator holding a successor id from a preview is holding
    a reading, not a reservation.  Every exit path says so, refusals included, because a
    disclaimer that appears only on the happy path is the one an operator never sees when
    it matters.
    """

    cases = [
        (_seed(), _merge_argv("--disposition-ref", DISPOSITION, "--dry-run")),
        (_seed(), _merge_argv("--dry-run")),
        (_seed(), _split_argv("--disposition-ref", DISPOSITION, "--dry-run")),
        (_seed(), _split_argv("--dry-run")),
    ]
    for store, argv in cases:
        _code, printed = _run(store, argv, monkeypatch)
        assert printed.splitlines()[-1] == f"  {PREVIEW_IS_NOT_A_RESERVATION}"


def test_the_locked_plan_is_untouched_by_this_slice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``--dry-run`` the command is the pre-slice-6 one, word for word.

    The read-only preview is an addition, not a replacement: the locked plan is still the
    authoritative artifact and is still what an operator reviews before ``--apply``.
    """

    store = _seed()
    code, printed = _run(store, _merge_argv("--disposition-ref", DISPOSITION), monkeypatch)

    assert code == 0
    assert printed.splitlines()[0] == "identity merge  DRY RUN"
    assert "  no changes — rerun with --apply after reviewing this plan" in printed
    assert PREVIEW_IS_NOT_A_RESERVATION not in printed
    # And it really did not apply.
    assert PEOPLE[1] not in store.identity_tombstones
