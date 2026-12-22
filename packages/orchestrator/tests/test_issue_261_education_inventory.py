"""Issue #261 S1 — the read-only member education inventory.

This slice does not research, does not enrich, and writes nothing. It walks the roster (or
the named households) and counts what education evidence is already recorded, so #261's
go/no-go has a plain answer to "what is already there" before the live gap-filling run
(#261 S3, a separate slice and explicitly not a closure blocker for this one).

D23 (#616) is already merged: the structured payload accepts primary and secondary
schooling, not only college-level study, provided a source anchors it to the profile. The
tests below assert a ``secondary_school`` record is inventoried exactly like an
``undergraduate_study`` one — nothing here assumes college-only.

The fixture cohort is imported from :mod:`test_issue_320_education_coverage_producer`
(``_Cohort`` and its household/anchor constants) rather than copy-pasted: that fixture
already wires one household with two profiled adults through the real mapper, and this
module's own fixture additions are the parts #320's coverage producer never needed — a
category-only record, a secondary-school record, and a supersession.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from io import StringIO

import pytest
from test_issue_320_education_coverage_producer import (
    CONFIG,
    DUNCAN_ANCHORS,
    HH,
    RENATA_ANCHORS,
    _Cohort,
    _education,
    _supersession,
)

from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    EducationSourceKind,
)
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    FootprintVerdict,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.ids import ClaimId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import ProfileResearchPosture
from mip_contracts.research import ResearchClaim, ResearchEducation, ResearchRunRecord
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.cli.education import cmd_education_inventory
from mip_orchestrator.education_coverage import IDENTITY_REFUSAL_REASON
from mip_orchestrator.education_inventory import (
    LIVE_DSN_ENV_VARS,
    LiveDsnInEnvironment,
    inventory_markdown,
    inventory_member_education,
    refuse_live_dsn_in_environment,
)
from mip_research.mapper import apply_plan_to_claims, plan_profile_mapping

NOW = datetime(2026, 9, 9, 12, tzinfo=UTC)


@pytest.fixture
def cohort() -> _Cohort:
    return _Cohort()


def _bare_education_claim(claim_id: str, run_id: RunId, *, source_date: date) -> ResearchClaim:
    """A category=education claim with no structured payload — a pre-#321 producer shape.

    Prompt versions before ``12-v2.4`` returned no ``.education`` field at all, so the
    mapper writes it as a category-only record attached to the profile: real, sourced
    evidence with no domain shape, never a payload.
    """
    return ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=run_id,
        category=ClaimCategory.education,
        state=ResearchClaimState.CONFIRMED,
        claim="A staff bio names this person's schooling with no further detail retrievable.",
        source_url="https://example.org/staff-bio",
        source_date=source_date,
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
    )


def _secondary_school_education(institution: str, anchor_value: str) -> ResearchEducation:
    return ResearchEducation(
        subtype=EducationRecordSubtype.secondary_school,
        institution_name=institution,
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.employer, value=anchor_value
        ),
        degree_or_program=None,
        degree_level=DegreeLevel.none_stated,
        graduation_year=1994,
        source_kind=EducationSourceKind.firm_or_company_bio,
    )


def _raw_run(
    profile_id: str,
    person_id: str,
    *,
    call_site: CallSite,
    prompt_version: str,
    anchors: list[str],
    claims: list[ResearchClaim],
    footprint_verdict: FootprintVerdict | None = None,
    evaluation_run_id=None,
    gateway: str | None = None,
    search_engine: str | None = None,
) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId(f"run-{call_site.value}-{person_id}-{prompt_version}"),
        evaluation_run_id=evaluation_run_id,
        household_id=HH,
        profile_id=ProfileId(profile_id),
        person_id=PersonId(person_id),
        call_site=call_site,
        prompt_version=prompt_version,
        gateway=gateway,
        search_engine=search_engine,
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=list(anchors),
        footprint_verdict=footprint_verdict,
        outcome=RunOutcome.completed,
        claims=claims,
        claims_returned=len(claims),
        cache_key=f"{profile_id}|{call_site.value}|{prompt_version}",
        completed_at=NOW,
    )


def _research_with_prompt_version(
    cohort: _Cohort,
    profile,
    *,
    prompt_version: str,
    anchors: list[str],
    claims_factory,
    footprint: FootprintVerdict | None = FootprintVerdict.substantial,
    gateway: str | None = None,
    search_engine: str | None = None,
) -> None:
    """The same pipeline ``_Cohort.research`` drives, but with claims this module controls.

    ``_Cohort.research`` only ever adds zero or one ``_education()``-built claim on the
    hardcoded ``12-v2.4`` prompt version, which cannot produce a category-only record (that
    needs a claim with no ``.education`` payload at all) or a non-``12-v2.4`` prompt version.
    Both are exercised here through the same real ``plan_profile_mapping`` /
    ``apply_plan_to_claims`` mapper pipeline the coverage producer's own fixtures use.
    """
    if footprint is not None:
        cohort.store.persist(
            _raw_run(
                str(profile.profile_id),
                str(profile.person_id),
                call_site=CallSite.R1,
                prompt_version=prompt_version,
                anchors=anchors,
                claims=[],
                footprint_verdict=footprint,
            )
        )
    run_id = RunId(f"run-r2-{profile.person_id}-{prompt_version}")
    claims = claims_factory(run_id)
    run = _raw_run(
        str(profile.profile_id),
        str(profile.person_id),
        call_site=CallSite.R2,
        prompt_version=prompt_version,
        anchors=anchors,
        claims=claims,
        gateway=gateway,
        search_engine=search_engine,
    )
    plan = plan_profile_mapping(
        run,
        profile=profile,
        profile_slots=cohort.store.slots_for_profile(HH, profile.person_id),
        snapshot=cohort.store.snapshot(HH),
        facts=cohort.store.facts_for(HH),
        config=CONFIG,
    )
    plan.commit(cohort.store)
    cohort.store.persist(run.model_copy(update={"claims": apply_plan_to_claims(run, plan)}))


# --- basic shape -------------------------------------------------------------------------


def test_an_empty_store_inventories_nothing() -> None:
    """No households at all — a fresh store, not the ``cohort`` fixture's own household."""
    inventory = inventory_member_education(InMemoryStore(), as_of=NOW, cohort_label="empty")
    assert inventory.profiles == ()
    assert inventory.profiles_considered == 0
    assert inventory.snapshot_count == 0
    assert inventory.payload_profile_count == 0


def test_households_none_walks_the_whole_roster_via_list_households(cohort) -> None:
    """The default cohort is every household ``list_households`` returns, not an empty one."""
    inventory = inventory_member_education(cohort.store, as_of=NOW, cohort_label="whole roster")
    assert {row.household_id for row in inventory.profiles} == {HH}
    assert {row.person_id for row in inventory.profiles} == {PersonId("duncan"), PersonId("renata")}


def test_a_payload_record_is_counted_as_payload_never_category_only(cohort) -> None:
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="payload"
    )
    by_person = {row.person_id: row for row in inventory.profiles}
    assert by_person[PersonId("duncan")].payload_records == 1
    assert by_person[PersonId("duncan")].category_only_records == 0
    assert by_person[PersonId("renata")].payload_records == 0


# --- category-only (D23-independent: a pre-#321 producer shape) --------------------------


def test_a_category_only_r2_run_is_counted_category_only_never_payload(cohort) -> None:
    """A claim with no structured ``.education`` payload — the ``12-v2.3`` producer shape.

    Attached to the profile with ``detail is None``: real, sourced evidence, no domain
    shape. It must be counted as ``category_only`` and must never inflate ``payload_records``.
    """
    _research_with_prompt_version(
        cohort,
        cohort.duncan,
        prompt_version="12-v2.3",
        anchors=DUNCAN_ANCHORS,
        claims_factory=lambda run_id: [
            _bare_education_claim("claim-bare-duncan", run_id, source_date=date(2024, 3, 1))
        ],
    )

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="category-only"
    )
    by_person = {row.person_id: row for row in inventory.profiles}
    duncan = by_person[PersonId("duncan")]
    assert duncan.payload_records == 0
    assert duncan.category_only_records == 1
    assert duncan.latest_r2_prompt_version == "12-v2.3"


# --- superseded profiles are not counted --------------------------------------------------


def test_a_superseded_profile_is_not_counted(cohort) -> None:
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)
    before = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="before"
    )

    cohort.store.supersede_profile(
        _supersession(cohort.renata.profile_id, cohort.duncan.profile_id)
    )
    after = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="after"
    )

    assert before.profiles_considered == 2
    assert after.profiles_considered == 1
    assert [row.person_id for row in after.profiles] == [PersonId("duncan")]


# --- household-attached identity refusal ---------------------------------------------------


def test_a_household_attached_refusal_counts_against_the_run_that_produced_it(cohort) -> None:
    """A refused record names no person; it is counted against the run's profile only."""
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education(
            "Bucknell University", "the Tamarack Capital page names Renata Rutledge"
        ),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="refusal"
    )
    by_person = {row.person_id: row for row in inventory.profiles}
    assert by_person[PersonId("duncan")].identity_refusals == 1
    assert by_person[PersonId("duncan")].payload_records == 0
    assert by_person[PersonId("duncan")].category_only_records == 0
    assert by_person[PersonId("renata")].identity_refusals == 0
    # The refusal record really is household-attached, per #321's mapper.
    (record,) = cohort.store.evidence_records_for(HH, category=ClaimCategory.education)
    assert record.attachment_reason == IDENTITY_REFUSAL_REASON
    assert record.person_id is None


# --- D23: secondary/primary schooling is inventoried, not assumed away -------------------


def test_a_secondary_school_record_is_inventoried_like_any_other_subtype(cohort) -> None:
    """D23 (#616): the payload accepts sourced secondary schooling, and this inventory does
    not assume college-only — it reads the subtype off the record."""
    _research_with_prompt_version(
        cohort,
        cohort.duncan,
        prompt_version="12-v2.4",
        anchors=DUNCAN_ANCHORS,
        claims_factory=lambda run_id: [
            ResearchClaim(
                claim_id=ClaimId("claim-secondary-duncan"),
                run_id=run_id,
                category=ClaimCategory.education,
                state=ResearchClaimState.CONFIRMED,
                claim="The alumni page names Duncan Rutledge's secondary school.",
                source_url="https://example.org/alumni",
                source_date=date(2024, 6, 1),
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
                education=_secondary_school_education(
                    "Brackett Preparatory School",
                    "the Halyard Robotics bio names Duncan Rutledge",
                ),
            )
        ],
    )

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="secondary school"
    )
    by_person = {row.person_id: row for row in inventory.profiles}
    duncan = by_person[PersonId("duncan")]
    assert duncan.payload_records == 1
    assert duncan.subtypes_present == (EducationRecordSubtype.secondary_school,)


# --- posture, footprint, gateway/search-engine/prompt-version, snapshot ------------------


def test_posture_and_footprint_are_read_not_defaulted(cohort) -> None:
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
        footprint=FootprintVerdict.substantial,
    )
    # No R1 run at all for renata.
    cohort.research(
        cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation, footprint=None
    )

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="footprint"
    )
    by_person = {row.person_id: row for row in inventory.profiles}
    assert by_person[PersonId("duncan")].footprint == FootprintVerdict.substantial
    assert by_person[PersonId("duncan")].posture == ProfileResearchPosture.not_yet_researched
    # "None" means "no such run has been made" — never defaulted to a verdict.
    assert by_person[PersonId("renata")].footprint is None


def test_gateway_and_search_engine_come_from_the_r2_run_without_a_snapshot(cohort) -> None:
    _research_with_prompt_version(
        cohort,
        cohort.duncan,
        prompt_version="12-v2.8",
        anchors=DUNCAN_ANCHORS,
        claims_factory=lambda _run_id: [],
        gateway="parallel",
        search_engine="brave",
    )

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="gateway"
    )
    duncan = next(row for row in inventory.profiles if row.person_id == PersonId("duncan"))
    assert duncan.latest_r2_has_snapshot is False
    assert duncan.latest_r2_prompt_version == "12-v2.8"
    assert duncan.latest_r2_gateway == "parallel"
    assert duncan.latest_r2_search_engine == "brave"


def test_no_deep_run_at_all_records_absence_rather_than_excluding_the_profile(cohort) -> None:
    """Unlike education_coverage's exclusion, this inventory has no denominator to protect:
    a profile with no R2 run is still counted, with its R2 fields recorded as absent."""
    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="no run"
    )
    by_person = {row.person_id: row for row in inventory.profiles}
    for row in by_person.values():
        assert row.latest_r2_has_snapshot is False
        assert row.latest_r2_prompt_version is None
        assert row.latest_r2_gateway is None
        assert row.identity_refusals == 0
    assert len(by_person) == 2


# --- the store is never written -----------------------------------------------------------


def test_the_producer_writes_nothing(cohort) -> None:
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    def _readable_state() -> tuple[object, ...]:
        return (
            cohort.store.evidence_records_for(HH),
            cohort.store.profiles_for_household(HH),
            cohort.store.facts_for(HH),
            cohort.store.slots_for_profile(HH, PersonId("duncan")),
            cohort.store.slots_for_profile(HH, PersonId("renata")),
        )

    before = _readable_state()
    inventory_member_education(cohort.store, households=[HH], as_of=NOW, cohort_label="write check")
    after = _readable_state()
    assert before == after


# --- env-DSN refusal -----------------------------------------------------------------------


def test_refuses_to_start_when_a_live_dsn_env_var_is_set() -> None:
    for name in LIVE_DSN_ENV_VARS:
        with pytest.raises(LiveDsnInEnvironment):
            refuse_live_dsn_in_environment({name: "postgresql://example/db"})


def test_does_not_refuse_when_the_environment_is_clean() -> None:
    refuse_live_dsn_in_environment(
        {key: value for key, value in os.environ.items() if key not in LIVE_DSN_ENV_VARS}
    )


def test_inventory_cli_reaches_the_live_dsn_refusal_before_opening_a_store(
    monkeypatch, tmp_path
) -> None:
    """The production command, not only the guard helper, rejects an exported live DSN."""
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://example.invalid/live")
    args = type(
        "InventoryArgs",
        (),
        {
            "dsn": "postgresql://example.invalid/inline",
            "config": "config.yaml",
            "household": [],
            "cohort_label": "test",
            "output": str(tmp_path),
        },
    )()
    with pytest.raises(LiveDsnInEnvironment):
        cmd_education_inventory(args, StringIO())


# --- JSON: byte-stable and never carries fabricable content -------------------------------


def test_json_is_byte_stable_across_two_runs(cohort) -> None:
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    first = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="stable"
    )
    second = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="stable"
    )
    assert first.to_json_bytes() == second.to_json_bytes()


def test_json_contains_no_display_name_claim_or_institution_name_key(cohort) -> None:
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="no-leak"
    )
    payload = json.loads(inventory.to_json_bytes())

    def _walk_keys(node: object) -> set[str]:
        keys: set[str] = set()
        if isinstance(node, dict):
            for key, value in node.items():
                keys.add(key)
                keys |= _walk_keys(value)
        elif isinstance(node, list):
            for item in node:
                keys |= _walk_keys(item)
        return keys

    forbidden = {"display_name", "claim", "institution_name"}
    assert _walk_keys(payload) & forbidden == set()


def test_markdown_first_paragraph_states_prompt_version_snapshots_and_payload_existence(
    cohort,
) -> None:
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    inventory = inventory_member_education(
        cohort.store, households=[HH], as_of=NOW, cohort_label="doc"
    )
    document = inventory_markdown(inventory, configured_prompt_version="12-v2.9")
    # The prompt version, the with/without-snapshot count, and whether any payload row
    # exists at all must all appear ahead of the first table.
    first_table_index = document.index("| Posture")
    lede = document[:first_table_index]
    assert "configured research prompt version is `12-v2.9`" in lede
    assert "12-v2.4" in lede
    assert "1 of 2" in lede or "2 of 2" in lede
    assert "payload education record exists" in lede
