"""Issue #256 — sourced prospect education as typed, non-scoring evidence.

The eleven test names frozen by `specs/Issue-256-Education-Capture-Spec.md` §6.1 are this
issue's acceptance criteria in executable form. Ten of them live here; the eleventh —
``test_the_signed_issue_239_acceptance_still_verifies_after_the_education_prompt_bump`` —
lives in `packages/research/tests/test_issue_256_education_prompt.py`, beside the prompt
version it is about.

Unlike #252, #253 and #254, these run against a **designed** fixture set rather than the
Issue #239 corpus, because that corpus contains no education claim at all: its Marlowe College,
University of Wyoming and Hollis School of Forestry references are publishers and source
organizations, not statements that anybody attended anywhere (spec §1.1). The #251 matrix
supplies zero rows for this domain, so `specs/evidence/issue-256/education-fixtures.csv`
covers the five scenarios spec §6 names plus the three the rails need, with invented people
and invented sources — writing a real prospect's schooling into a committed fixture would be
manufacturing the very thing this issue exists to refuse.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest

from mip_contracts import education, education_projection
from mip_contracts.education import (
    EARLIEST_EDUCATION_YEAR,
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordDetail,
    EducationRecordSubtype,
    EducationSourceKind,
    education_detail,
    normalize_institution_key,
)
from mip_contracts.education_projection import (
    EXECUTION_ROUTE_ORDER,
    PROVENANCE_LINE_PREFIX,
    REPORT_SOURCE_BUCKETS,
    EducationCoverage,
    EducationOutcome,
    ExecutionRoute,
    ProfileEducationOutcome,
    anchor_matches_profile,
    attendance_phrase,
    coverage_provenance_line,
    coverage_report_markdown,
    degree_phrase,
    education_coverage,
    education_records,
    execution_route_of,
    institutions,
    profile_attachment_refusal,
)
from mip_contracts.enums import (
    NON_SLOT_CLAIM_CATEGORIES,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    FootprintVerdict,
    ResearchClaimState,
)
from mip_contracts.evidence import (
    EVIDENCE_ATTACHMENT_REASONS,
    EvidenceRecord,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.roles import DatePrecision
from mip_contracts.slots import DEFAULT_CATEGORY_TO_SLOTS, DEFAULT_SLOT_INVENTORY

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).with_name("fixtures") / "issue_256_education.csv"

HOUSEHOLD = HouseholdId("hh-fixture-256")
RUN = RunId("run-fixture-256")

EXPECTED_BACKEND_FOR_PROFILE = {
    "local": "codex_web_search_live",
    "low": "gateway_web_plugin",
    "mid": "provider_native",
    "high": "provider_native",
}


def _expected_backend(route: ExecutionRoute) -> str:
    profile = route.value.removeprefix("remote_")
    if profile == "medium":
        profile = "mid"
    return EXPECTED_BACKEND_FOR_PROFILE[profile]


#: The profiles the fixture set maps against, and the anchors each one owns. Under
#: ADR-0023 §5 this is per profile and not per household — which is the whole of
#: ``fx-256-08``.
PROFILE_ANCHORS: dict[str, tuple[str, ...]] = {
    "p-dana": ("Northbrook Capital", "Marcus Whitmore", "Cold Spring, NY"),
    "p-priya": ("Raman Design Studio", "Alderbrook, NY"),
    "p-sam": ("Ortiz Brothers Excavation", "Brackett, NY"),
}

#: Spec §6's five required scenarios, by name, so "the fixture set covers them" is checked
#: against the spec's own list rather than against whatever happens to be in the CSV.
REQUIRED_SCENARIOS = (
    "found_with_explicit_dates",
    "found_with_degree_only",
    "graduation_year_only",
    "graduation_year_projected_to_a_span",
    "ambiguous_identity",
    "not_found",
)

EXPECTED_ROWS = 9


@dataclass(frozen=True)
class Fixture:
    """One CSV row, as the record (or the refusal) it stands for."""

    row: dict[str, str]

    @property
    def fixture_id(self) -> str:
        return self.row["fixture_id"]

    @property
    def scenario(self) -> str:
        return self.row["scenario"]

    @property
    def expected_outcome(self) -> str:
        return self.row["expected_outcome"]

    @property
    def profile(self) -> PersonId:
        return PersonId(self.row["profile"])

    @property
    def footprint(self) -> FootprintVerdict:
        return FootprintVerdict(self.row["footprint"])

    def _year(self, column: str) -> int | None:
        value = self.row[column].strip()
        return int(value) if value else None

    def detail(self) -> EducationRecordDetail:
        anchor = EducationIdentityAnchor(
            kind=EducationAnchorKind(self.row["anchor_kind"]),
            value=self.row["anchor_value"],
        )
        return education_detail(
            subtype=EducationRecordSubtype(self.row["subtype"]),
            institution_name=self.row["institution_name"],
            school_or_division=self.row["school_or_division"].strip() or None,
            degree_or_program=self.row["degree_or_program"].strip() or None,
            degree_level=DegreeLevel(self.row["degree_level"] or "none_stated"),
            attendance_start_year=self._year("attendance_start_year"),
            attendance_end_year=self._year("attendance_end_year"),
            graduation_year=self._year("graduation_year"),
            date_basis=EducationDateBasis(self.row["date_basis"]),
            source_kind=EducationSourceKind(self.row["source_kind"]),
            identity_anchor=anchor,
        )

    def record(self, *, person_id: PersonId | None = None) -> EvidenceRecord:
        """The record this row stands for, attached to its profile.

        ``temporal_status`` is left to :func:`new_evidence_record`'s pessimistic default.
        Education has no currency question — a degree awarded in 2004 does not stop having
        been awarded — but the honest reading of a record whose source states no period is
        still ``unknown``, and inventing ``current`` for education would be the first crack
        in ADR-0021 §5.
        """
        source_date = self.row["source_date"].strip()
        return new_evidence_record(
            household_id=HOUSEHOLD,
            run_id=RUN,
            claim_id=ClaimId(self.fixture_id),
            category=ClaimCategory.education,
            claim=self.row["claim_text"],
            source_url=self.row["source_url"],
            source_date=date.fromisoformat(source_date) if source_date else None,
            date_status=DateStatus.dated if source_date else DateStatus.undated,
            state=ResearchClaimState(self.row["state"] or "CONFIRMED"),
            confidence=ClaimConfidence(self.row["confidence"] or "low"),
            attachment_reason="category_has_no_canonical_slot",
            subject_attribution=EvidenceSubjectAttribution.primary_person,
            person_id=person_id if person_id is not None else self.profile,
            detail=self.detail(),
        )


def _rows() -> Iterator[Fixture]:
    with FIXTURES.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            yield Fixture(row)


FIXTURE_SET = tuple(_rows())
BY_ID = {fixture.fixture_id: fixture for fixture in FIXTURE_SET}
RECORD_ROWS = tuple(f for f in FIXTURE_SET if f.expected_outcome == "record")
ALL_RECORDS = tuple(fixture.record() for fixture in RECORD_ROWS)


# --------------------------------------------------------------------------------------
# The fixture set itself
# --------------------------------------------------------------------------------------


def test_the_fixture_set_covers_every_scenario_the_spec_requires() -> None:
    """Spec §6's sixth acceptance box, checked against the spec's list and not the CSV's."""
    assert len(FIXTURE_SET) == EXPECTED_ROWS
    scenarios = {fixture.scenario for fixture in FIXTURE_SET}
    assert set(REQUIRED_SCENARIOS) <= scenarios
    # The three the rails need beyond the spec's five.
    assert {
        "honorary_degree",
        "bare_name_on_an_alumni_list",
        "anchor_belongs_to_another_profiled_adult",
    } <= scenarios
    # Every row is either a record or explicitly not one. There is no third state.
    assert {fixture.expected_outcome for fixture in FIXTURE_SET} == {
        "record",
        "no_record",
        "no_record_for_this_profile",
    }


def test_the_fixture_corpus_is_invented_and_says_so() -> None:
    """A committed fixture must not read as a sourced claim about a real person.

    #252-#254 could join the real #239 corpus because that corpus contains their claims.
    This one cannot, and the substitute is not "use the real people with invented
    schooling" — that would manufacture exactly the kind of statement this issue exists to
    refuse. Every source is unresolvable by construction.
    """
    for fixture in FIXTURE_SET:
        url = fixture.row["source_url"]
        assert not url or url.startswith("https://example.org/fixtures/"), fixture.fixture_id


def test_every_record_row_round_trips_through_the_record_contract() -> None:
    for fixture in RECORD_ROWS:
        record = fixture.record()
        restored = EvidenceRecord.model_validate(record.model_dump(mode="json"))
        assert restored == record, fixture.fixture_id
        assert isinstance(restored.detail, EducationRecordDetail)
        assert restored.category is ClaimCategory.education
        assert restored.person_id == fixture.profile


# --------------------------------------------------------------------------------------
# The frozen §6.1 acceptance names
# --------------------------------------------------------------------------------------


def test_an_education_record_is_non_scoring_and_cannot_be_constructed_otherwise() -> None:
    """Spec Ground Rule 2: non-scoring in this issue, with no exceptions.

    Three separate closures, because any one of them alone would leave a door:
    ``scoring_candidate`` is unconstructible on the record, the baseline CHECK refuses it in
    SQL, and ``mip_scoring`` imports none of this layer — so there is no code path from an
    education record to a score even if a field could be set.
    """
    for record in ALL_RECORDS:
        assert record.scoring_eligibility is EvidenceScoringEligibility.non_scoring

    with pytest.raises(ValueError, match="scoring_candidate"):
        ALL_RECORDS[0].model_copy(
            update={"scoring_eligibility": EvidenceScoringEligibility.scoring_candidate}
        ).model_validate(
            {
                **ALL_RECORDS[0].model_dump(mode="json"),
                "scoring_eligibility": "scoring_candidate",
            }
        )

    baseline = (ROOT / "packages/store/src/mip_store/migrations/0001_baseline.sql").read_text(
        encoding="utf-8"
    )
    assert "scoring_eligibility" in baseline
    assert "research_evidence_record_scoring_eligibility_check" in baseline
    assert "ARRAY['non_scoring'::text, 'requires_human_resolution'::text]" in baseline

    for module in (ROOT / "packages/scoring/src/mip_scoring").rglob("*.py"):
        text = module.read_text(encoding="utf-8")
        assert "mip_contracts.evidence" not in text, module
        assert "mip_contracts.education" not in text, module
        assert "mip_contracts.education_projection" not in text, module


def test_an_education_record_never_names_or_resolves_a_canonical_slot() -> None:
    """Spec §2.1. The category maps to no slot **by design**, and the design is asserted.

    Three levels. The inventory offers education nothing, so there is no slot to name; the
    record refuses a ``candidate_slot`` anyway, because ``candidate_slot`` is read back by
    the reviewer loop and an education record naming ``philanthropic_capacity`` would be an
    audit trail claiming education competed for a capacity judgment; and the migration
    repeats the refusal in SQL for a record written past the API.
    """
    assert ClaimCategory.education in NON_SLOT_CLAIM_CATEGORIES
    assert DEFAULT_CATEGORY_TO_SLOTS[ClaimCategory.education] == ()
    for spec in DEFAULT_SLOT_INVENTORY:
        assert ClaimCategory.education not in spec.research_categories, spec.slot_name

    with pytest.raises(ValueError, match="names no candidate_slot"):
        EvidenceRecord.model_validate(
            {
                **ALL_RECORDS[0].model_dump(mode="json"),
                "candidate_slot": "philanthropic_capacity",
            }
        )

    baseline = (ROOT / "packages/store/src/mip_store/migrations/0001_baseline.sql").read_text(
        encoding="utf-8"
    )
    assert "research_evidence_education_names_no_slot" in baseline

    # And the payload has no slot-resolution field to add one to.
    assert not {"slot", "candidate_slot", "resolves"} & set(EducationRecordDetail.model_fields)


def test_a_graduation_year_never_manufactures_an_attendance_interval() -> None:
    """Spec Ground Rule 4, from three directions at once.

    The strongest form of this rule is not a check that refuses the derivation — it is that
    **no function in this package performs it**. ``education_detail`` has no branch that
    fills attendance years from a graduation year, and there is no
    ``estimate_attendance_from_graduation`` anywhere to call. A caller that has genuinely
    projected a span states the years *and* the basis explicitly, in the open.
    """
    graduation_only = BY_ID["fx-256-03"].detail()
    assert graduation_only.graduation_year == 2008
    assert graduation_only.attendance_start_year is None
    assert graduation_only.attendance_end_year is None
    assert graduation_only.date_basis is EducationDateBasis.stated
    assert attendance_phrase(graduation_only) == "graduated 2008"
    assert "attended" not in attendance_phrase(graduation_only)

    # The record itself carries no interval either, and cannot be given one: the payload
    # holds years and the record holds dates, so publishing one as the other would require
    # a month and a day no source gave.
    record = BY_ID["fx-256-03"].record()
    assert record.effective_from is None and record.effective_to is None
    with pytest.raises(ValueError, match="no effective interval"):
        EvidenceRecord.model_validate(
            {**record.model_dump(mode="json"), "effective_from": "2004-01-01"}
        )

    # And there is no arithmetic on a graduation year anywhere in the layer, nor a
    # program-length constant for one to be arithmetic *with*. A typical program length is a
    # population statistic, not a fact about this person, so the way to make "attended
    # 2004-2008" unfabricable is to ship nothing that fabricates it.
    arithmetic = re.compile(r"graduation_year\s*[-+*/]|[-+*/]\s*graduation_year")
    for module in ("education", "education_projection"):
        source = (ROOT / f"packages/contracts/src/mip_contracts/{module}.py").read_text(
            encoding="utf-8"
        )
        assert not arithmetic.search(source), f"{module} performs arithmetic on a graduation year"
        for banned in ("PROGRAM_YEARS", "TYPICAL_PROGRAM", "DEGREE_DURATION"):
            assert banned not in source, f"{module}: {banned}"


def test_an_estimated_date_is_mechanically_distinguishable_from_a_stated_one() -> None:
    """Spec §2.2 and §6's third acceptance box.

    ``fx-256-03`` and ``fx-256-04`` are the **same source** read two ways: one records the
    graduation year the alumni magazine states, the other projects a four-year span from it.
    A reader must be able to tell them apart without reading the claim text, and a consumer
    must be able to tell them apart without reading anything at all.
    """
    stated = BY_ID["fx-256-01"].detail()
    projected = BY_ID["fx-256-04"].detail()

    # Same source URL, different basis. The distinction is a field, not a phrasing.
    assert BY_ID["fx-256-03"].row["source_url"] == BY_ID["fx-256-04"].row["source_url"]
    assert stated.date_basis is EducationDateBasis.stated
    assert projected.date_basis is EducationDateBasis.estimated
    assert stated.has_stated_attendance_years is True
    assert projected.has_stated_attendance_years is False
    assert projected.is_estimated is True

    # An estimate is a projection and must carry the year it was projected from; without
    # that origin it is a guess nobody can check.
    assert projected.graduation_year == 2008
    with pytest.raises(ValueError, match="projected from"):
        education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="Boston College",
            identity_anchor=EducationIdentityAnchor(
                kind=EducationAnchorKind.employer, value="Northbrook Capital"
            ),
            attendance_start_year=2004,
            attendance_end_year=2008,
            date_basis=EducationDateBasis.estimated,
        )
    # And "estimated" with nothing estimated is not a thing either: a stated graduation
    # year is stated.
    with pytest.raises(ValueError, match="nothing in particular was estimated"):
        education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="Boston College",
            identity_anchor=EducationIdentityAnchor(
                kind=EducationAnchorKind.employer, value="Northbrook Capital"
            ),
            graduation_year=2008,
            date_basis=EducationDateBasis.estimated,
        )

    # The render says so too, ahead of the years rather than after them.
    rendered = attendance_phrase(projected)
    assert rendered.startswith("estimated ")
    assert "not stated by the source" in rendered
    assert attendance_phrase(stated) == "attended 2000–2004"


def test_a_bare_alumni_list_name_match_produces_no_education_record() -> None:
    """Spec §3.2 and Ground Rule 5, as an absence rather than as a check.

    The vocabulary's content is what it omits: there is no ``name`` member on
    :class:`EducationAnchorKind`, so a class-notes page listing a name and nothing else has
    no value it could be recorded under. ``fx-256-06`` is that page, and the reason it
    produces no record is that no record could be constructed from it — not that one was
    constructed and rejected.
    """
    bare = BY_ID["fx-256-06"]
    assert bare.expected_outcome == "no_record"
    assert bare.row["anchor_kind"] == ""

    assert "name" not in {kind.value for kind in EducationAnchorKind}
    assert not any("name" in kind.value for kind in EducationAnchorKind)
    with pytest.raises(ValueError):
        EducationIdentityAnchor.model_validate({"kind": "name", "value": "Dana Whitmore"})
    # An anchor is required, so a payload cannot simply omit it either.
    with pytest.raises(ValueError):
        EducationRecordDetail.model_validate(
            {
                "subtype": "undergraduate_study",
                "institution_key": "boston-college",
                "institution_name": "Boston College",
            }
        )
    # A blank anchor value is refused for the same reason: a label records that somebody
    # claims to have anchored, and only the value lets anyone check who.
    with pytest.raises(ValueError):
        EducationIdentityAnchor(kind=EducationAnchorKind.employer, value="   ")


def test_an_anchor_belonging_to_another_profiled_adult_does_not_anchor_this_one() -> None:
    """Spec §3.2 and ADR-0023 §5 — PR #281's name split, applied to anchors.

    ``fx-256-08`` is ``fx-256-01``'s source and anchor mapped against the *other* profile.
    A firm bio tying a degree to Northbrook Capital anchors the partner's own profile and
    says nothing whatever about her neighbour's, and letting it anchor both is the #280
    contamination class arriving through a different door.
    """
    detail = BY_ID["fx-256-08"].detail()
    assert anchor_matches_profile(detail, PROFILE_ANCHORS["p-dana"]) is True
    assert anchor_matches_profile(detail, PROFILE_ANCHORS["p-priya"]) is False

    assert profile_attachment_refusal(detail, profile_anchors=PROFILE_ANCHORS["p-dana"]) is None
    refusal = profile_attachment_refusal(detail, profile_anchors=PROFILE_ANCHORS["p-priya"])
    assert refusal == "education_identity_not_anchored_to_profile"
    # The refusal is a *retention* reason, not a discard: the claim is real sourced
    # evidence about somebody, and it stays, attached to the household and naming nobody.
    assert refusal in EVIDENCE_ATTACHMENT_REASONS
    retained = new_evidence_record(
        household_id=HOUSEHOLD,
        run_id=RUN,
        claim_id=ClaimId("fx-256-08"),
        category=ClaimCategory.education,
        claim=BY_ID["fx-256-08"].row["claim_text"],
        source_url=BY_ID["fx-256-08"].row["source_url"],
        source_date=date(2024, 3, 11),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason=refusal,
    )
    assert retained.person_id is None
    assert retained.detail is None
    assert retained.subject_attribution is EvidenceSubjectAttribution.household
    assert retained.scoring_eligibility is EvidenceScoringEligibility.non_scoring

    # The matcher splits rather than merges when it is unsure: a partial name, and a
    # single-token anchor, match nothing.
    assert anchor_matches_profile(detail, ("Northbrook",)) is False
    assert anchor_matches_profile(detail, ("Capital",)) is False
    assert anchor_matches_profile(detail, ("northbrook capital partners",)) is True


def test_profile_anchor_matching_shares_name_form_initial_and_suffix_tokenization() -> None:
    """S5 handles optional initials and suffixes while preserving their contradictions."""
    detail = (
        BY_ID["fx-256-08"]
        .detail()
        .model_copy(
            update={
                "identity_anchor": EducationIdentityAnchor(
                    kind=EducationAnchorKind.employer,
                    value="Philip W. Thornbury Jr.",
                )
            }
        )
    )

    assert anchor_matches_profile(detail, ("Philip Thornbury",)) is True
    assert anchor_matches_profile(detail, ("Phil Thornbury",)) is False


def test_profile_anchor_matching_rejects_conflicting_initials_suffixes_and_numbers() -> None:
    """Generic anchors retain every discriminator needed by the subset matcher."""
    base = BY_ID["fx-256-08"].detail()
    initials = base.model_copy(
        update={
            "identity_anchor": EducationIdentityAnchor(
                kind=EducationAnchorKind.employer,
                value="James J. Smith",
            )
        }
    )
    suffixes = base.model_copy(
        update={
            "identity_anchor": EducationIdentityAnchor(
                kind=EducationAnchorKind.employer,
                value="John Smith Jr.",
            )
        }
    )
    numeric = base.model_copy(
        update={
            "identity_anchor": EducationIdentityAnchor(
                kind=EducationAnchorKind.locality,
                value="42 Northbrook Capital",
            )
        }
    )

    assert anchor_matches_profile(initials, ("James K. Smith",)) is False
    assert anchor_matches_profile(suffixes, ("John Smith Sr.",)) is False
    assert anchor_matches_profile(numeric, ("42 Northbrook Capital",)) is True
    assert anchor_matches_profile(numeric, ("43 Northbrook Capital",)) is False


@pytest.mark.parametrize(
    ("anchor", "different"),
    [
        ("Acme2 Global Partners", "Acme3 Global Partners"),
        ("Acme_Global Partners Group", "Other_Global Partners Group"),
        ("12.5 Main Street", "14.5 Main Street"),
    ],
)
def test_generic_anchor_tokenization_never_drops_a_discriminator(anchor, different) -> None:
    detail = (
        BY_ID["fx-256-08"]
        .detail()
        .model_copy(
            update={
                "identity_anchor": EducationIdentityAnchor(
                    kind=EducationAnchorKind.employer, value=anchor
                )
            }
        )
    )
    assert anchor_matches_profile(detail, (anchor,)) is True
    assert anchor_matches_profile(detail, (different,)) is False


def test_ambiguous_identity_produces_no_education_record() -> None:
    """Spec §3.2's closing sentence. ADR-0023 §3's refusal is not relaxed for coverage.

    ``fx-256-07`` is the case: two real people plausibly match and no second anchor
    separates them. The run's identity status is AMBIGUOUS, the mapper writes nothing at
    all for an unconfirmed run, and the payload could not be built anyway because the
    sources produced no anchor.
    """
    ambiguous = BY_ID["fx-256-07"]
    assert ambiguous.expected_outcome == "no_record"
    assert ambiguous.footprint is FootprintVerdict.ambiguous
    assert ambiguous.row["anchor_kind"] == ""

    with pytest.raises(ValueError):
        ambiguous.detail()

    # Thin coverage is the expected, acceptable result, and a refusal is not a finding.
    outcome = ProfileEducationOutcome(
        household_id=HOUSEHOLD,
        person_id=ambiguous.profile,
        footprint=ambiguous.footprint,
        execution_route=ExecutionRoute.local,
        search_backend="codex_web_search_live",
        identity_refusals=1,
    )
    assert outcome.outcome is EducationOutcome.refused_identity_not_anchored
    assert outcome.outcome is not EducationOutcome.not_found


def test_an_education_record_attaches_to_a_person_profile_and_never_to_the_household() -> None:
    """Spec §2.3: education is an individual fact.

    There is no such thing as a household's degree. A household-attached education record
    would be a schooling with nobody it belongs to — which is precisely what an unanchored
    alumni-list match looks like — so a record carrying an education payload must name the
    profiled adult it concerns, and ADR-0023's existing rail then forces its attribution to
    ``primary_person``.
    """
    for record in ALL_RECORDS:
        assert record.person_id is not None
        assert record.subject_attribution is EvidenceSubjectAttribution.primary_person

    document = ALL_RECORDS[0].model_dump(mode="json")
    with pytest.raises(ValueError, match="names the profiled adult"):
        EvidenceRecord.model_validate(
            {**document, "person_id": None, "subject_attribution": "household"}
        )
    # Nor as a spouse's, a parent's or anybody else's evidence on somebody's profile: the
    # The subject-attribution rail refuses a person with any attribution but their own.
    for attribution in ("spouse", "parent", "adult_child", "other"):
        with pytest.raises(ValueError, match="subject evidence"):
            EvidenceRecord.model_validate({**document, "subject_attribution": attribution})

    baseline = (ROOT / "packages/store/src/mip_store/migrations/0001_baseline.sql").read_text(
        encoding="utf-8"
    )
    assert "research_evidence_education_names_a_person" in baseline


def test_missing_education_is_unknown_and_never_lowers_a_score() -> None:
    """Spec Ground Rule 7 and §5.1's framing rule — this issue's likeliest harm.

    Education coverage correlates with published-bio availability, which correlates with
    exactly the researchability bias #259 exists to measure. So an absence has to be
    structurally incapable of costing anybody anything: it produces no record, it produces
    no negative value, and the render produces no clause saying it is missing.
    """
    absent = BY_ID["fx-256-09"]
    assert absent.expected_outcome == "no_record"
    outcome = ProfileEducationOutcome(
        household_id=HOUSEHOLD,
        person_id=absent.profile,
        footprint=absent.footprint,
        execution_route=ExecutionRoute.local,
        search_backend="codex_web_search_live",
    )
    assert outcome.outcome is EducationOutcome.not_found
    assert outcome.details == ()

    # Nothing negative is representable: the payload has no field that could carry one, and
    # the record cannot reach a score at all.
    assert not {"weight", "score", "rank", "penalty", "deficit"} & set(
        EducationRecordDetail.model_fields
    )
    coverage = education_coverage([outcome])
    assert coverage.records == 0
    assert coverage.profiles_with_no_records == 1
    assert coverage.identity_refusals == 0

    # A degree-only record renders no date clause at all rather than "dates not
    # established" — an ordinary bio must not read as a deficient one (§5.1).
    degree_only = BY_ID["fx-256-02"].detail()
    assert attendance_phrase(degree_only) == ""
    assert degree_phrase(degree_only) == "graduate study — MBA — Harvard Business School"


def test_school_prestige_reaches_a_derived_feature_only_through_a_sourced_table() -> None:
    """Spec Ground Rule 8. C33 cannot derive a value from this payload or projection.

    The rail is the absence of anything that could carry prestige: no tier, no selectivity,
    no ranking, no ordering on ``DegreeLevel``, and no function anywhere that compares two
    institutions or two degrees. ``institutions()`` returns keys rather than a count for the
    same reason ``role_projection.organizations()`` does — a number is one step from a
    feature, and #259 owns whether any education-derived feature exists at all.
    """
    banned = {"tier", "selectivity", "ranking", "rank", "prestige", "elite", "weight", "score"}
    assert not banned & set(EducationRecordDetail.model_fields)
    assert not banned & set(EducationIdentityAnchor.model_fields)

    # Not a grep over prose — both modules *discuss* prestige at length, which is the
    # point. The assertion is over the names either module exports: nothing a consumer can
    # call or read carries a prestige word.
    for module in (education, education_projection):
        for name in module.__all__:
            lowered = name.lower()
            for word in ("tier", "selectiv", "rank", "prestige", "elite", "score"):
                assert word not in lowered, f"{module.__name__}.{name}"

    # The projection names institutions; it never counts them per profile.
    keys = institutions(ALL_RECORDS)
    assert keys == (
        "harvard-college",
        "harvard-business-school",
        "university-of-wyoming",
        "marlowe-college",
    )
    assert not hasattr(ProfileEducationOutcome, "institution_count")

    # DegreeLevel is unordered by construction: a StrEnum's members compare as strings, and
    # nothing in this layer sorts, maxes or ranks them.
    for module in ("education", "education_projection"):
        source = (ROOT / f"packages/contracts/src/mip_contracts/{module}.py").read_text(
            encoding="utf-8"
        )
        assert "DEGREE_RANK" not in source
        assert "max(DegreeLevel" not in source

    # And a render states the program in the source's words with no adjective attached.
    rendered = degree_phrase(BY_ID["fx-256-01"].detail())
    assert rendered == "undergraduate study — BA, Geology — Harvard College"
    for adjective in ("prestigious", "selective", "elite", "top"):
        assert adjective not in rendered.lower()


# --------------------------------------------------------------------------------------
# The payload's own rails
# --------------------------------------------------------------------------------------


def test_the_institution_key_splits_rather_than_merges_when_it_is_unsure() -> None:
    """A normalizer that folded "college" would merge two real institutions (spec §2.2)."""
    assert (
        normalize_institution_key("The University of Wyoming")
        == normalize_institution_key("University of Wyoming")
        == normalize_institution_key("  university   of wyoming  ")
        == "university-of-wyoming"
    )
    # The folds that #252's organization key performs are exactly the folds this one must
    # not: "College" and "University" distinguish real institutions.
    assert normalize_institution_key("Harvard College") != normalize_institution_key(
        "Harvard University"
    )
    assert normalize_institution_key("Boston College") != normalize_institution_key(
        "Boston University"
    )
    assert normalize_institution_key("Hollis School of Forestry") != normalize_institution_key(
        "University of Wyoming"
    )
    assert normalize_institution_key("St. John's University") == "st-johns-university"
    with pytest.raises(ValueError, match="institution name"):
        normalize_institution_key("   ")
    with pytest.raises(ValueError, match="normalization"):
        EducationRecordDetail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_key="harvard-university",
            institution_name="Harvard College",
            identity_anchor=EducationIdentityAnchor(
                kind=EducationAnchorKind.employer, value="Northbrook Capital"
            ),
        )


def test_an_honorary_degree_is_conferred_and_never_attended() -> None:
    """Spec §2.2. A trustee's honorary doctorate must not read as one they studied for."""
    honorary = BY_ID["fx-256-05"].detail()
    assert honorary.is_honorary
    assert honorary.degree_level is DegreeLevel.honorary
    assert honorary.attendance_start_year is None and honorary.attendance_end_year is None
    assert attendance_phrase(honorary) == "graduated 2016"

    anchor = EducationIdentityAnchor(kind=EducationAnchorKind.employer, value="Northbrook Capital")
    # Both directions are refused: an honorary subtype at a studied level would read as a
    # degree earned, and a studied subtype at honorary level would file a real one as a
    # ceremony.
    with pytest.raises(ValueError, match="honorary"):
        education_detail(
            subtype=EducationRecordSubtype.honorary_degree,
            institution_name="Marlowe College",
            degree_level=DegreeLevel.doctorate,
            identity_anchor=anchor,
        )
    with pytest.raises(ValueError, match="honorary"):
        education_detail(
            subtype=EducationRecordSubtype.doctoral_study,
            institution_name="Marlowe College",
            degree_level=DegreeLevel.honorary,
            identity_anchor=anchor,
        )
    with pytest.raises(ValueError, match="no attendance years"):
        education_detail(
            subtype=EducationRecordSubtype.honorary_degree,
            institution_name="Marlowe College",
            degree_level=DegreeLevel.honorary,
            attendance_start_year=2014,
            attendance_end_year=2016,
            identity_anchor=anchor,
        )


def test_an_education_date_is_never_more_precise_than_a_year() -> None:
    """The payload has no field finer than a year, so no precision may claim one."""
    anchor = EducationIdentityAnchor(kind=EducationAnchorKind.employer, value="Northbrook Capital")
    base = {
        "subtype": "undergraduate_study",
        "institution_key": "harvard-college",
        "institution_name": "Harvard College",
        "identity_anchor": anchor.model_dump(mode="json"),
    }
    for precision in ("day", "month"):
        with pytest.raises(ValueError, match="finer than any field"):
            EducationRecordDetail.model_validate(
                {**base, "graduation_year": 2004, "date_precision": precision}
            )
    # A year without its precision, and a precision without its year, are both refused.
    with pytest.raises(ValueError, match="states year precision"):
        EducationRecordDetail.model_validate({**base, "graduation_year": 2004})
    with pytest.raises(ValueError, match="does not have"):
        EducationRecordDetail.model_validate({**base, "date_precision": "year"})
    # And the factory derives it, so a caller cannot get it wrong at all.
    assert (
        education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="Harvard College",
            graduation_year=2004,
            identity_anchor=anchor,
        ).date_precision
        is DatePrecision.year
    )
    assert (
        education_detail(
            subtype=EducationRecordSubtype.attendance_without_stated_degree,
            institution_name="Harvard College",
            identity_anchor=anchor,
        ).date_precision
        is DatePrecision.unknown
    )


def test_a_year_outside_the_plausible_range_is_a_transcription_error() -> None:
    anchor = EducationIdentityAnchor(kind=EducationAnchorKind.employer, value="Northbrook Capital")
    for year in (EARLIEST_EDUCATION_YEAR - 1, 20_008):
        with pytest.raises(ValueError, match="transcription error"):
            education_detail(
                subtype=EducationRecordSubtype.undergraduate_study,
                institution_name="Harvard College",
                graduation_year=year,
                identity_anchor=anchor,
            )
    with pytest.raises(ValueError, match="precedes"):
        education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="Harvard College",
            attendance_start_year=2008,
            attendance_end_year=2004,
            identity_anchor=anchor,
        )


def test_the_vocabulary_represents_primary_and_secondary_schooling() -> None:
    members = {subtype.value for subtype in EducationRecordSubtype}
    assert {"primary_school", "secondary_school"} <= members
    detail = education_detail(
        subtype=EducationRecordSubtype.secondary_school,
        institution_name="Northfield Mount Hermon",
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.employer,
            value="Northbrook Capital",
        ),
    )
    assert detail.subtype is EducationRecordSubtype.secondary_school


def test_an_education_payload_may_carry_incidental_contact_detail() -> None:
    anchor = EducationIdentityAnchor(kind=EducationAnchorKind.employer, value="Northbrook Capital")
    contact = education_detail(
        subtype=EducationRecordSubtype.undergraduate_study,
        institution_name="Harvard College, admissions 617-555-0142",
        identity_anchor=anchor,
    )
    assert "617-555-0142" in contact.institution_name
    # A campus street address is not a contact detail (ADR-0029).
    detail = education_detail(
        subtype=EducationRecordSubtype.undergraduate_study,
        institution_name="Harvard College, 86 Brattle Street",
        identity_anchor=anchor,
    )
    assert detail.institution_name == "Harvard College, 86 Brattle Street"
    identity = EducationIdentityAnchor(
        kind=EducationAnchorKind.locality, value="reachable at dana@example.org"
    )
    assert "dana@example.org" in identity.value


# --------------------------------------------------------------------------------------
# The coverage report (spec §5.2)
# --------------------------------------------------------------------------------------


def _cohort(route: ExecutionRoute = ExecutionRoute.local) -> list[ProfileEducationOutcome]:
    """The fixture set as a cohort: three profiles, one of each outcome.

    ``route`` defaults to ``local`` rather than to a remote profile so that the fixture
    cohort never quietly resembles the paid production route it is not.
    """
    dana = tuple(
        fixture.record() for fixture in RECORD_ROWS if fixture.profile == PersonId("p-dana")
    )
    priya = tuple(
        fixture.record() for fixture in RECORD_ROWS if fixture.profile == PersonId("p-priya")
    )
    return [
        ProfileEducationOutcome(
            household_id=HOUSEHOLD,
            person_id=PersonId("p-dana"),
            footprint=FootprintVerdict.substantial,
            execution_route=route,
            search_backend=_expected_backend(route),
            records=dana,
            identity_refusals=1,  # fx-256-06, the bare alumni-list match
        ),
        ProfileEducationOutcome(
            household_id=HOUSEHOLD,
            person_id=PersonId("p-priya"),
            footprint=FootprintVerdict.substantial,
            execution_route=route,
            search_backend=_expected_backend(route),
            records=priya,
            identity_refusals=1,  # fx-256-08, an anchor belonging to another profile
        ),
        ProfileEducationOutcome(
            household_id=HOUSEHOLD,
            person_id=PersonId("p-sam"),
            footprint=FootprintVerdict.thin,
            execution_route=route,
            search_backend=_expected_backend(route),
        ),
    ]


def test_the_coverage_report_measures_every_thing_the_spec_names() -> None:
    """Spec §5.2's five "at minimum" measures, over the fixture cohort.

    This asserts the *machinery*. The number that matters is not here and must not be: the
    measured report comes from the first live cohort the operator authorizes, and inventing one now
    would corrupt exactly the evidence #261's gate is supposed to read.
    """
    coverage = education_coverage(_cohort())

    # 1. records per profiled adult, and the proportion with zero.
    assert coverage.profiles == 3
    assert coverage.households == 1
    assert coverage.records == 5
    assert coverage.profiles_with_records == 2
    assert coverage.profiles_with_no_records == 1

    # 2. the stated/estimated split — counted per record, not per profile, and over any
    #    sourced year rather than only an attendance span: a bio that states a graduation
    #    year has given a real date, and counting it as dateless would understate coverage
    #    in the one direction #261's gate must not be misled in.
    assert coverage.stated_dates == 3  # fx-256-01, fx-256-03, fx-256-05
    assert coverage.estimated_dates == 1  # fx-256-04
    assert coverage.no_dates == 1  # fx-256-02, the degree with no year at all
    assert coverage.stated_dates + coverage.estimated_dates + coverage.no_dates == coverage.records

    # 3. the split by source type, in §5.2's four buckets.
    assert coverage.by_source_bucket == {
        "firm_bio": 1,
        "news_profile": 2,
        "university_publication": 2,
        "other": 0,
    }
    assert set(REPORT_SOURCE_BUCKETS.values()) == set(coverage.by_source_bucket)

    # 4. refusals, counted separately from "not found". Conflating them would overstate
    #    coverage and hide how often the anchoring rule is doing work.
    assert coverage.identity_refusals == 2
    assert coverage.profiles_refused_on_identity == 0  # both refusing profiles also found one
    assert coverage.profiles_with_no_records == 1  # and that one is a genuine absence

    # 5. missingness by researchability — a raw 2x2, never a ratio.
    assert coverage.missingness_by_researchability == {
        (True, True): 2,
        (True, False): 1,
        (False, True): 0,
        (False, False): 0,
    }


def test_a_profiles_coverage_is_counted_from_its_own_records_alone() -> None:
    """ADR-0023 §5. One adult's degree never counts toward another adult's coverage."""
    with pytest.raises(ValueError, match="attaches to"):
        ProfileEducationOutcome(
            household_id=HOUSEHOLD,
            person_id=PersonId("p-priya"),
            footprint=FootprintVerdict.substantial,
            execution_route=ExecutionRoute.local,
            search_backend="codex_web_search_live",
            records=(BY_ID["fx-256-01"].record(),),  # Dana's
        )
    with pytest.raises(ValueError, match="never negative"):
        ProfileEducationOutcome(
            household_id=HOUSEHOLD,
            person_id=PersonId("p-sam"),
            footprint=FootprintVerdict.thin,
            execution_route=ExecutionRoute.local,
            search_backend="codex_web_search_live",
            identity_refusals=-1,
        )


def test_the_coverage_report_states_what_it_is_not_before_it_states_a_number() -> None:
    """§5.1's framing rule applied to the report itself.

    A coverage table read without its lede turns into a ranking of households by how much of
    their schooling the web happened to publish — which is the researchability bias #259
    exists to measure, arriving as a deliverable.
    """
    report = coverage_report_markdown(education_coverage(_cohort()), cohort_label="fixture set")

    lede_end = report.index("## Coverage")
    lede = report[:lede_end]
    assert "never a weaker profile" in lede
    assert "lowers no score" in lede
    assert "makes no recommendation about #261" in lede
    assert "fixture set" in lede

    assert "Estimated (projected, marked)" in report
    assert "Identity-anchoring refusals" in report
    assert "Counted separately from *not found*" in report
    assert "Missingness by researchability" in report
    # Deterministic: the same cohort renders the same bytes twice.
    assert report == coverage_report_markdown(
        education_coverage(_cohort()), cohort_label="fixture set"
    )


# --------------------------------------------------------------------------------------
# Route and search-backend provenance (issue #304; ADR-0025 §7.2's acceptance condition)
# --------------------------------------------------------------------------------------


def _mixed_cohort() -> list[ProfileEducationOutcome]:
    """Two of the fixture cohort's three profiles on local, one on the remote fallback.

    This is not a hypothetical shape. #308 authorizes the remote fallback **mid-run** — an
    unavailable local CLI falls back without a second authorization — so a cohort that
    started local and finished remote is a legitimate outcome of the authorized run.
    """
    outcomes = _cohort(ExecutionRoute.local)
    fell_back = outcomes[-1]
    outcomes[-1] = ProfileEducationOutcome(
        household_id=fell_back.household_id,
        person_id=fell_back.person_id,
        footprint=fell_back.footprint,
        execution_route=ExecutionRoute.remote_low,
        search_backend="gateway_web_plugin",
        records=fell_back.records,
        identity_refusals=fell_back.identity_refusals,
    )
    return outcomes


def test_the_execution_route_is_carried_from_the_snapshot_and_never_re_derived() -> None:
    """`execution_route_of` reads the two fields the execution snapshot already freezes.

    ``EvaluationExecutionSnapshot`` freezes ``execution`` (``LLMExecutionKind``) and
    ``profile`` (``EvaluationProfile``) before a run is queued, and no worker consults the
    environment afterwards. Those two fields — and nothing else — are what a coverage
    number may be labelled with.
    """
    assert execution_route_of("remote", "low") is ExecutionRoute.remote_low
    assert execution_route_of("remote", "medium") is ExecutionRoute.remote_medium
    assert execution_route_of("remote", "high") is ExecutionRoute.remote_high

    # The profile selector is inert on the local route: the profile catalog resolves any
    # local run to the single `local` config key, so `local_medium` would name a
    # distinction that does not exist in the configuration.
    for profile in ("low", "medium", "high"):
        assert execution_route_of("local", profile) is ExecutionRoute.local

    # A value the snapshot could not have held is refused rather than defaulted. A route
    # guessed wrong outlives the guess, because the number it labels is durable.
    with pytest.raises(ValueError, match="not an execution kind"):
        execution_route_of("production", "low")
    with pytest.raises(ValueError, match="not a profile"):
        execution_route_of("remote", "mid")  # the config key, not the snapshot's vocabulary


def test_the_test_only_profile_expectations_cover_every_execution_route() -> None:
    """S2 can compare real frozen config to an expectation without a production lookup."""
    assert set(EXECUTION_ROUTE_ORDER) == set(ExecutionRoute)
    assert len(EXECUTION_ROUTE_ORDER) == len(ExecutionRoute)
    assert {_expected_backend(route) for route in ExecutionRoute} == {
        "codex_web_search_live",
        "gateway_web_plugin",
        "provider_native",
    }


def test_the_label_is_carried_not_checked_against_a_table() -> None:
    """A changed backend remains the frozen run's truth even on a familiar route."""
    carried = ProfileEducationOutcome(
        household_id=HOUSEHOLD,
        person_id=PersonId("p-sam"),
        footprint=FootprintVerdict.thin,
        execution_route=ExecutionRoute.remote_low,
        search_backend="provider_native",
    )
    assert carried.search_backend == "provider_native"


def test_a_coverage_number_cannot_be_built_without_a_route_for_every_profile() -> None:
    """No default route, and no unattributed profile.

    There is no safe direction to default in: defaulting to remote mislabels a $0 local run
    and defaulting to local mislabels a paid production one. And a hand-built
    :class:`EducationCoverage` whose route counts do not add up to its profile count is not
    route-labelled at all, whatever its ``profiles_by_route`` says.
    """
    with pytest.raises(TypeError, match="execution_route"):
        ProfileEducationOutcome(  # type: ignore[call-arg]
            household_id=HOUSEHOLD,
            person_id=PersonId("p-sam"),
            footprint=FootprintVerdict.thin,
        )

    measured = education_coverage(_cohort())
    fields = {
        name: getattr(measured, name)
        for name in measured.__dataclass_fields__
        if name != "profiles_by_route"
    }
    with pytest.raises(ValueError, match="accounts for 2 of 3 profiles"):
        EducationCoverage(**fields, profiles_by_route={ExecutionRoute.local: 2})
    with pytest.raises(ValueError, match="absent from the mapping"):
        EducationCoverage(
            **fields,
            profiles_by_route={ExecutionRoute.local: 3, ExecutionRoute.remote_low: 0},
        )


def test_a_single_route_cohort_reports_one_route_and_a_mixed_one_reports_both() -> None:
    """The design point: a cohort can legitimately be mixed-route, and must say so.

    #308's remote fallback is authorized mid-run, so a single scalar route field would have
    silently mislabelled a real, permitted outcome — the exact failure #304 exists to
    prevent. The counts are per profile, so "how many of these numbers came from where" is
    answerable rather than inferred.
    """
    single = education_coverage(_cohort(ExecutionRoute.local))
    assert single.profiles_by_route == {ExecutionRoute.local: 3}
    assert single.execution_routes == (ExecutionRoute.local,)
    assert single.search_backends == ("codex_web_search_live",)
    assert not single.is_mixed_route

    mixed = education_coverage(_mixed_cohort())
    assert mixed.profiles_by_route == {ExecutionRoute.local: 2, ExecutionRoute.remote_low: 1}
    assert mixed.execution_routes == (ExecutionRoute.local, ExecutionRoute.remote_low)
    assert mixed.search_backends == (
        "codex_web_search_live",
        "gateway_web_plugin",
    )
    assert mixed.is_mixed_route
    # Everything the report counts is unchanged by the split; only the provenance differs.
    assert mixed.profiles == single.profiles
    assert mixed.records == single.records

    # Two routes sharing one backend collapse in `search_backends` and not in
    # `execution_routes`: the operator made two distinct choices, and one thing searched.
    shared = education_coverage(
        _cohort(ExecutionRoute.remote_medium)[:2] + _cohort(ExecutionRoute.remote_high)[2:]
    )
    assert shared.execution_routes == (ExecutionRoute.remote_medium, ExecutionRoute.remote_high)
    assert shared.search_backends == ("provider_native",)


def test_a_mixed_run_can_never_render_as_a_single_route() -> None:
    """The hard test. Whatever else the line says, it never names one route for a mixed run."""
    mixed = coverage_provenance_line(education_coverage(_mixed_cohort()))
    assert "mixed" in mixed
    for route in (ExecutionRoute.local, ExecutionRoute.remote_low):
        assert f"`{route.value}`" in mixed
        assert f"`{_expected_backend(route)}`" in mixed
    assert "2 profiles" in mixed and "1 profile" in mixed
    # The single-route phrasing — "all N profiled adults" — is unreachable for a mixed run.
    assert "all 3 profiled adults" not in mixed

    for unused in (ExecutionRoute.remote_medium, ExecutionRoute.remote_high):
        assert unused.value not in mixed


def test_the_coverage_report_names_its_route_and_backend_for_every_route_case() -> None:
    """ADR-0025 §7.2's acceptance condition, exercised over the whole closed vocabulary.

    A local number and a production number rendered identically to #261's go/no-go before
    this. Every case below — each of the four routes, the mixed cohort, and the degenerate
    empty one — carries the provenance line, and no case borrows another's route.
    """
    for route in EXECUTION_ROUTE_ORDER:
        report = coverage_report_markdown(
            education_coverage(_cohort(route)), cohort_label="fixture set"
        )
        provenance = report[: report.index("## Coverage")]
        assert PROVENANCE_LINE_PREFIX in provenance
        assert f"`{route.value}`" in provenance
        assert f"`{_expected_backend(route)}`" in provenance
        assert "route-bound" in provenance
        assert "fixture set" in provenance
        # No other route's name leaks into a single-route report.
        for other in EXECUTION_ROUTE_ORDER:
            if other is not route:
                assert f"`{other.value}`" not in provenance

    mixed_report = coverage_report_markdown(
        education_coverage(_mixed_cohort()), cohort_label="fixture set"
    )
    assert coverage_provenance_line(education_coverage(_mixed_cohort())) in mixed_report

    # An empty cohort has no route, and says so rather than inventing one.
    empty = coverage_provenance_line(education_coverage([]))
    assert empty.startswith(PROVENANCE_LINE_PREFIX)
    assert "none" in empty
    for route in EXECUTION_ROUTE_ORDER:
        assert f"`{route.value}`" not in empty

    # Still deterministic: same cohort, same bytes.
    assert mixed_report == coverage_report_markdown(
        education_coverage(_mixed_cohort()), cohort_label="fixture set"
    )


def test_route_provenance_admits_no_scoring_feature() -> None:
    """#304 is provenance, not signal.

    Naming the route a number came from is a statement about the measurement. It must not
    become a per-profile attribute anything could score, and the report must keep saying
    what it is not.
    """
    report = coverage_report_markdown(
        education_coverage(_mixed_cohort()), cohort_label="fixture set"
    )
    assert "makes no recommendation about #261" in report
    assert "never a weaker profile" in report
    assert not {"weight", "score", "rank", "penalty", "quality", "better", "worse"} & set(
        ExecutionRoute.__members__
    )
    assert not {"weight", "score", "rank", "penalty"} & set(EducationCoverage.__dataclass_fields__)


def test_education_records_are_selected_by_payload_and_never_by_category() -> None:
    """An education *claim* the anchoring rule refused is retained without a payload.

    So "the education records" and "the records in the education category" are deliberately
    different sets, and the projection reads the first. Reading the second would put an
    unanchored alumni-list match into a profile's education section, which is the whole
    thing §3.2 refuses.
    """
    unanchored = new_evidence_record(
        household_id=HOUSEHOLD,
        run_id=RUN,
        claim_id=ClaimId("fx-256-06"),
        category=ClaimCategory.education,
        claim=BY_ID["fx-256-06"].row["claim_text"],
        source_url=BY_ID["fx-256-06"].row["source_url"],
        source_date=date(2019, 11, 4),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.low,
        attachment_reason="education_identity_not_anchored_to_profile",
    )
    mixed = (*ALL_RECORDS, unanchored)

    assert unanchored.category is ClaimCategory.education
    assert unanchored not in education_records(mixed)
    assert len(education_records(mixed)) == len(ALL_RECORDS)
    assert unanchored.temporal_status is EvidenceTemporalStatus.unknown
