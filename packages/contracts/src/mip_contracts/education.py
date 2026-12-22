"""Sourced prospect education, as a typed evidence payload (issue #256).

None of the 101 unmapped Issue #239 claims establishes that a subject attended a
particular college. The Marlowe College, University of Wyoming and Hollis College of
Business references in that corpus are **publishers and source organizations**, not
education claims (spec §1.1). So unlike :mod:`mip_contracts.roles`,
:mod:`mip_contracts.financial` and :mod:`mip_contracts.regional`, this module retro-fits
nothing: education has to become an explicit research target with a claim category of its
own before there is anything at all for it to shape.

It is the fourth subtype on the same architecture — **a discriminator plus a detail
payload inside the existing** :class:`~mip_contracts.evidence.EvidenceRecord`, no new
table and no new contract (ADR-0021 follow-up 3; spec §2.2).

Five properties are structural here rather than conventional, and each one is a spec
Ground Rule reduced to something a producer cannot get wrong:

* **A year is a year, and there is no field on this payload that can hold a day.**
  ``attendance_start_year``, ``attendance_end_year`` and ``graduation_year`` are integers.
  A ``date`` would let "graduated 2008" become 2008-06-01, and 2008-06-01 is a
  commencement this payload has no source for (Ground Rule 4). The record's own
  ``effective_from``/``effective_to`` stay empty for the same reason, refused by
  :class:`~mip_contracts.evidence.EvidenceRecord` itself.
* **Explicit and estimated are mechanically distinguishable, not stylistically.**
  ``date_basis`` is :class:`EducationDateBasis`, ``estimated`` is representable only where
  there are attendance years to have estimated, and an estimated payload is refused a
  ``graduation_year`` it did not start from. Nothing in this package projects one from the
  other: "attended 2004–2008" derived from "graduated 2008" is a fabricated interval, and
  the way to make it unfabricable is to ship no function that fabricates it.
* **A bare name match has no representable anchor.** :class:`EducationAnchorKind` has no
  ``name`` member, and :class:`EducationRecordDetail` requires an
  :class:`EducationIdentityAnchor`. An alumni list, a commencement program and a
  class-notes page that carry nothing but a name therefore produce **no education record**,
  because there is no value that would let one be constructed (spec §3.2, Ground Rule 5).
* **An honorary degree was conferred, not attended.** It is its own subtype, it is locked
  to ``degree_level='honorary'``, and it may carry no attendance years at all. A trustee's
  honorary doctorate reading as a doctorate the subject studied for is the one way this
  vocabulary could quietly overstate somebody.
* **The source fixes the schooling level.** Primary and secondary schooling can be retained
  when a source anchors it to the profiled person; the contract never infers attendance.

**Nothing here scores, and school prestige reaches no derived feature.** There is no
weight, no rank, no tier, no selectivity and no count on this payload, and no module in
:mod:`mip_scoring` imports it. Whether education means anything at all for a score is
#259's calibration decision (ADR-0022 §7), and #256 does not seek it.

This module is the vocabulary and the payload only. Everything that reads a *record* — the
attendance phrasing a dossier may use, the per-profile anchoring test, and the coverage
report — lives in :mod:`mip_contracts.education_projection`, so this file can be imported
by :mod:`mip_contracts.evidence` without a cycle.
"""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .roles import DatePrecision

#: The earliest and latest year an education record may carry. Wide enough for a
#: grandparent's degree and narrow enough that a transposed digit — 20008, 1080 — is a
#: construction error rather than a stored fact.
EARLIEST_EDUCATION_YEAR = 1900
LATEST_EDUCATION_YEAR = 2100


class EducationRecordSubtype(StrEnum):
    """The frozen #256 vocabulary (spec §2.2).

    Members are separated by *what a consumer must not conflate*. An honorary degree and a
    doctorate are two members because one was studied for and the other was conferred at a
    commencement; an executive or continuing-education program and a graduate degree are
    two members because a two-week program at a business school is not an MBA, and a
    taxonomy that merged them would let a bio's "attended Harvard Business School" read as
    the degree.

    ``attendance_without_stated_degree`` is the honest member for the common case: a bio
    that says where somebody studied and never says what they came away with. It is not a
    weaker degree. It is a different, complete statement.

    Primary and secondary levels are explicit members rather than being coerced into a
    post-secondary subtype.
    """

    undergraduate_study = "undergraduate_study"
    graduate_study = "graduate_study"
    professional_school = "professional_school"
    doctoral_study = "doctoral_study"
    executive_or_continuing_education = "executive_or_continuing_education"
    attendance_without_stated_degree = "attendance_without_stated_degree"
    honorary_degree = "honorary_degree"
    secondary_school = "secondary_school"
    primary_school = "primary_school"


class DegreeLevel(StrEnum):
    """The level a source states, and ``none_stated`` when it states none.

    Separate from :class:`EducationRecordSubtype` because the two answer different
    questions — the subtype says what kind of relationship this is with the institution,
    the level says what the source says was awarded. A source can state one without the
    other in either direction: "studied at Bucknell Law" is a professional school with no
    stated level, and "holds an MBA" is a master's with no stated program.

    ``none_stated`` is never ``unknown``-as-deficiency. Missing education detail is UNKNOWN
    and never negative (spec Ground Rule 7), and there is no ordering on these members: no
    function in this package ranks a doctorate above a bachelor's, because ranking degrees
    is the first step toward the prestige proxy #259 prohibits.
    """

    associate = "associate"
    bachelor = "bachelor"
    master = "master"
    doctorate = "doctorate"
    professional = "professional"
    certificate = "certificate"
    honorary = "honorary"
    none_stated = "none_stated"


class EducationDateBasis(StrEnum):
    """Whether the years came from the source or from a reader (spec §2.2).

    Deliberately **not** :class:`~mip_contracts.roles.DateBasis`, whose members are
    ``stated``/``derived``. #252's ``derived`` means a reader bounded one interval with a
    different fact a source stated — a successor's start date bounding a predecessor's
    tenure — and it is a claim about evidence. #256's ``estimated`` means a reader
    *projected* a span from a single year, and it is a claim about nothing at all: a
    typical program length is a population statistic, not a fact about this person. The
    spec froze the word, and the two vocabularies are kept apart so a consumer cannot read
    a projection as a derivation.

    An ``estimated`` value never narrows, replaces or supplements a ``stated`` one, and it
    always renders as estimated (:mod:`mip_contracts.education_projection`).
    """

    stated = "stated"
    estimated = "estimated"


class EducationSourceKind(StrEnum):
    """What kind of public page established the schooling (spec §3.1, §5.2).

    Stored rather than derived from the URL, for the same reason
    :attr:`~mip_contracts.regional.RegionalTieDetail.in_target_region` is stored: a
    hostname does not say whether a page is a firm's own bio or a news profile, and the
    coverage report's source-type split is the number #261's gate reads. A classifier
    guessing it would be guessing the answer to the question the report exists to ask.

    The five members collapse to §5.2's four report buckets, with ``conference_bio`` and
    ``other_public_page`` reported together as "other": a conference speaker page is a
    published bio like a firm's, and splitting it out further would report a distinction
    the corpus is too thin to support.

    **LinkedIn is not a member and never becomes one.** The excluded-source rails are
    unchanged (spec Ground Rule 6); they are enforced at the gate and the mapper against
    the configured blocklist, and this vocabulary offers no member that would describe a
    page from it.
    """

    firm_or_company_bio = "firm_or_company_bio"
    news_profile = "news_profile"
    university_or_alumni_publication = "university_or_alumni_publication"
    conference_bio = "conference_bio"
    other_public_page = "other_public_page"


class EducationAnchorKind(StrEnum):
    """How the source tied the schooling to the already-anchored person (spec §3.2).

    **The vocabulary's whole content is what it omits.** There is no ``name`` member, no
    ``name_match`` and no ``alumni_list_entry``, so a bare name match on an alumni list, a
    commencement program or a class-notes page has no value it could be recorded under and
    produces no education record. That is the identity-anchoring rule as a rail rather than
    as a prompt instruction — the prompt states it too (both enforcement points, because a
    prompt instruction is not a rail).

    ``first_party_declaration`` and ``operator_confirmation`` are the two non-web anchors
    ADR-0023 §2 already recognises as profile-instantiating bases; a schooling tied to the
    person by one of those is tied by the strongest basis the system has.

    ``other_confirmed_anchor`` is the spec's own "or another confirmed anchor" and is
    deliberately not a loophole: it still requires an :class:`EducationIdentityAnchor`
    whose ``value`` states the evidence, so a reviewer can always read what was matched.

    Deliberately **not** :class:`~mip_contracts.enums.AnchorKind`, which is the watch
    loop's folio-anchor vocabulary and carries a ``name_variant`` member. A name variant is
    the strongest possible statement of the thing this rule exists to refuse, so the two
    vocabularies stay apart rather than sharing a member set one of them must exclude half
    of.
    """

    employer = "employer"
    spouse = "spouse"
    locality = "locality"
    age_band = "age_band"
    first_party_declaration = "first_party_declaration"
    operator_confirmation = "operator_confirmation"
    other_confirmed_anchor = "other_confirmed_anchor"


#: Punctuation and apostrophe handling, identical in shape to :mod:`mip_contracts.roles`
#: and :mod:`mip_contracts.regional`: apostrophes are removed rather than split on, so
#: "St. John's University" stays three tokens and not four.
_PUNCTUATION = re.compile(r"[^0-9a-z]+")
_APOSTROPHES = re.compile(r"[’'`]")


def normalize_institution_key(name: str) -> str:
    """A stable identifier for one institution (spec §2.2).

    Case, punctuation and a leading definite article are all this folds. "The University of
    Wyoming" and "University of Wyoming" are one institution and no two institutions
    differ only by a leading "The", so that fold is free.

    **Nothing else is folded, and the omission is the point.** ``college``, ``university``,
    ``school`` and ``institute`` are the legal-form-looking tokens a normalizer would be
    tempted to drop, and every one of them is load-bearing: Harvard College is not Harvard
    University, Boston College is not Boston University, and the Hollis School of Forestry
    is not the University of Wyoming. :func:`~mip_contracts.roles.normalize_organization_key`
    folds corporate suffixes because "Inc." never distinguishes two firms; there is no
    education equivalent, so this function folds no suffix at all.

    A false split leaves two records about one school unlinked, which a reader can see. A
    false merge silently states that somebody attended a school they did not, which nobody
    can see. This function splits.
    """
    if not name.strip():
        raise ValueError("an institution key needs an institution name")
    folded = _PUNCTUATION.sub(" ", _APOSTROPHES.sub("", name.strip().lower())).strip()
    tokens = folded.split()
    if not tokens:
        raise ValueError(f"{name!r} normalizes to nothing; an institution needs a name")
    if len(tokens) > 1 and tokens[0] == "the":
        tokens = tokens[1:]
    return "-".join(tokens)


class EducationIdentityAnchor(BaseModel):
    """The evidence that tied this schooling to this person, with its kind (spec §3.2).

    Both halves are required, for the reason `12` §2 rule 3 gives about
    ``identity_anchors_used``: a bare label records that somebody claims to have anchored,
    and only the value lets a reviewer check whether they anchored the right person. "The
    firm bio that lists this degree is the same page that lists him as a partner at
    Halyard Robotics" is an anchor; "employer" on its own is a claim about a claim.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: EducationAnchorKind
    #: The anchoring evidence in the source's own terms — the employer, the spouse's name
    #: as the page writes it, the locality, or a sourced contact anchor.
    value: str = Field(min_length=1)

    @model_validator(mode="after")
    def _the_value_is_evidence(self) -> EducationIdentityAnchor:
        if not self.value.strip():
            raise ValueError(
                "an identity anchor states the evidence that tied this schooling to this "
                "person; a blank value records only that somebody claims to have anchored"
            )
        return self


class EducationRecordDetail(BaseModel):
    """The typed payload an education-shaped evidence record carries (spec §2.2).

    Frozen and ``extra="forbid"`` like every contract here, and deliberately narrow: it
    adds domain shape and never re-implements a field the record already owns. There is no
    source URL, no source date, no confidence, no attribution and no proposition key in
    this payload, because :class:`~mip_contracts.evidence.EvidenceRecord` owns all five.

    And there is no weight, rank, tier, selectivity or count, which is what "school
    prestige must never become a value or capacity proxy" means when it is written as a
    type rather than as a rule (spec Ground Rule 8).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subtype: EducationRecordSubtype
    #: :func:`normalize_institution_key` of ``institution_name``, validated to be exactly
    #: that. A hand-set key is how Harvard College quietly becomes Harvard University.
    institution_key: str = Field(min_length=1)
    #: Exactly as the source wrote it, kept beside the key so normalization is auditable.
    institution_name: str = Field(min_length=1)
    #: The school, college or division within the institution, where the source names one
    #: — "Hollis School of Forestry", "Wharton". ``None`` when it names none.
    school_or_division: str | None = None
    #: The degree or program as the source words it — "BS, Marketing", "MBA", "JD". Free
    #: text on purpose: a closed degree vocabulary would have to be maintained against
    #: every institution's own naming, and the mismatches would be silent.
    degree_or_program: str | None = None
    degree_level: DegreeLevel = DegreeLevel.none_stated
    #: Years, never dates, and only where a source explicitly supports them (spec §2.2).
    attendance_start_year: int | None = None
    attendance_end_year: int | None = None
    #: The graduation year a source states. It is **not** an attendance boundary and this
    #: package never treats it as one.
    graduation_year: int | None = None
    #: How precisely the source dated the schooling. ``day`` and ``month`` are refused:
    #: this payload has no field that could hold either, so claiming one would be a
    #: statement about a field that does not exist.
    date_precision: DatePrecision = DatePrecision.unknown
    date_basis: EducationDateBasis = EducationDateBasis.stated
    #: What kind of page this came off. Stored rather than classified from the URL, because
    #: it is one of the five numbers the coverage report has to produce (spec §5.2).
    source_kind: EducationSourceKind = EducationSourceKind.other_public_page
    #: What tied this schooling to this person. Required — see :class:`EducationAnchorKind`.
    identity_anchor: EducationIdentityAnchor

    @model_validator(mode="after")
    def _key_matches_the_name(self) -> EducationRecordDetail:
        expected = normalize_institution_key(self.institution_name)
        if self.institution_key != expected:
            raise ValueError(
                f"institution_key {self.institution_key!r} is not the normalization of "
                f"{self.institution_name!r} ({expected!r}); a hand-set key is how one "
                "institution splits into two, or two collapse into one (#256 §2.2)"
            )
        return self

    @model_validator(mode="after")
    def _years_are_plausible_and_run_forwards(self) -> EducationRecordDetail:
        for label, value in (
            ("attendance_start_year", self.attendance_start_year),
            ("attendance_end_year", self.attendance_end_year),
            ("graduation_year", self.graduation_year),
        ):
            if value is None:
                continue
            if not EARLIEST_EDUCATION_YEAR <= value <= LATEST_EDUCATION_YEAR:
                raise ValueError(
                    f"{label}={value} is outside {EARLIEST_EDUCATION_YEAR}–"
                    f"{LATEST_EDUCATION_YEAR}; a year outside that range is a transcription "
                    "error, not a fact about anybody"
                )
        start, end = self.attendance_start_year, self.attendance_end_year
        if start is not None and end is not None and end < start:
            raise ValueError("attendance_end_year precedes attendance_start_year")
        if self.graduation_year is not None and start is not None and self.graduation_year < start:
            raise ValueError(
                "graduation_year precedes attendance_start_year; a degree awarded before "
                "the studying began is a transcription error"
            )
        return self

    @model_validator(mode="after")
    def _precision_is_a_year_or_nothing(self) -> EducationRecordDetail:
        """A year and its precision are one statement, and the precision cannot exceed it.

        ``day`` and ``month`` are unrepresentable rather than merely discouraged: there is
        no field on this payload finer than a year, so a payload claiming day precision
        would be describing a value it does not carry — and the first consumer to believe
        it would render a commencement date nobody sourced (Ground Rule 4).
        """
        if self.date_precision in {DatePrecision.day, DatePrecision.month}:
            raise ValueError(
                f"date_precision={self.date_precision.value!r} is finer than any field this "
                "payload carries: education dates are years, and a day the source never "
                "gave is exactly the manufactured date #256 refuses (#256 §2.2)"
            )
        has_year = any(
            value is not None
            for value in (
                self.attendance_start_year,
                self.attendance_end_year,
                self.graduation_year,
            )
        )
        if has_year and self.date_precision is not DatePrecision.year:
            raise ValueError(
                "a record carrying a year states year precision; leaving it unknown makes "
                "the year unreadable as what it is"
            )
        if not has_year and self.date_precision is not DatePrecision.unknown:
            raise ValueError(
                f"date_precision={self.date_precision.value!r} with no year at all states "
                "the precision of a boundary this record does not have"
            )
        return self

    @model_validator(mode="after")
    def _an_estimate_is_a_projection_and_says_so(self) -> EducationRecordDetail:
        """Ground Rule 4's mechanical half (spec §2.2).

        ``estimated`` exists for exactly one situation: a reader projected an attendance
        span from a graduation year. So it requires both ends of that — at least one
        attendance year, because there is otherwise nothing that was estimated, and the
        ``graduation_year`` it was projected from, because a projection with no origin is
        an invention rather than an estimate.

        A ``graduation_year`` on its own is always ``stated``: the source said it, and a
        payload carrying only what a source said is not an estimate of anything.
        """
        if self.date_basis is not EducationDateBasis.estimated:
            return self
        if self.attendance_start_year is None and self.attendance_end_year is None:
            raise ValueError(
                "date_basis='estimated' with no attendance year states that nothing in "
                "particular was estimated; a stated graduation year is stated (#256 §2.2)"
            )
        if self.graduation_year is None:
            raise ValueError(
                "an estimated attendance span must carry the graduation_year it was "
                "projected from: a projection whose origin is not recorded cannot be "
                "checked, and an unbounded guess is not an estimate (#256 Ground Rule 4)"
            )
        return self

    @model_validator(mode="after")
    def _an_honorary_degree_was_conferred_not_attended(self) -> EducationRecordDetail:
        """An honorary doctorate is a ceremony, not a course of study (spec §2.2).

        Both directions are refused, because either one alone would let the conflation
        happen: an honorary subtype at a studied level would read as a degree earned, and a
        studied subtype at ``honorary`` level would file a real degree under a ceremony.
        Attendance years are refused outright — there was no attendance to date.
        """
        honorary_subtype = self.subtype is EducationRecordSubtype.honorary_degree
        honorary_level = self.degree_level is DegreeLevel.honorary
        if honorary_subtype != honorary_level:
            raise ValueError(
                "an honorary degree is subtype='honorary_degree' at degree_level='honorary' "
                "or it is neither: a conferred degree recorded as a studied one overstates "
                "what the person did (#256 §2.2)"
            )
        if honorary_subtype and (
            self.attendance_start_year is not None or self.attendance_end_year is not None
        ):
            raise ValueError(
                "an honorary degree carries no attendance years; it was conferred at a "
                "commencement and never attended"
            )
        return self

    @model_validator(mode="after")
    def _free_text_is_text_or_absent(self) -> EducationRecordDetail:
        for field, value in (
            ("school_or_division", self.school_or_division),
            ("degree_or_program", self.degree_or_program),
        ):
            if value is not None and not value.strip():
                raise ValueError(
                    f"{field} is what the source wrote or is absent; a blank is neither"
                )
        return self

    @property
    def entity_display_name(self) -> str:
        """The institution, for a render that must name it.

        Shared name with :class:`~mip_contracts.roles.RoleRecordDetail` and
        :class:`~mip_contracts.financial.FinancialRecordDetail` so a consumer holding an
        :data:`~mip_contracts.evidence.EvidenceRecordDetail` union can print the subject of
        any payload without narrowing the type first.
        """
        return self.institution_name

    @property
    def has_any_year(self) -> bool:
        """Whether the record carries any year at all — attendance or graduation."""
        return any(
            value is not None
            for value in (
                self.attendance_start_year,
                self.attendance_end_year,
                self.graduation_year,
            )
        )

    @property
    def has_stated_attendance_years(self) -> bool:
        """Whether a source itself gave an attendance boundary. Never true of an estimate."""
        return self.date_basis is EducationDateBasis.stated and (
            self.attendance_start_year is not None or self.attendance_end_year is not None
        )

    @property
    def has_stated_year(self) -> bool:
        """Whether any year on this record came from the source rather than from a reader.

        Deliberately broader than :attr:`has_stated_attendance_years`, because the coverage
        report's stated/estimated split is about **where the dates came from** and not about
        which field they landed in: a bio that states only a graduation year has given a
        real, sourced date, and counting it as dateless would understate coverage in the
        exact direction #261's gate must not be misled in (spec §5.2).
        """
        return self.date_basis is EducationDateBasis.stated and self.has_any_year

    @property
    def is_estimated(self) -> bool:
        return self.date_basis is EducationDateBasis.estimated

    @property
    def is_honorary(self) -> bool:
        return self.subtype is EducationRecordSubtype.honorary_degree


def education_detail(
    *,
    subtype: EducationRecordSubtype,
    institution_name: str,
    identity_anchor: EducationIdentityAnchor,
    school_or_division: str | None = None,
    degree_or_program: str | None = None,
    degree_level: DegreeLevel = DegreeLevel.none_stated,
    attendance_start_year: int | None = None,
    attendance_end_year: int | None = None,
    graduation_year: int | None = None,
    date_basis: EducationDateBasis = EducationDateBasis.stated,
    source_kind: EducationSourceKind = EducationSourceKind.other_public_page,
) -> EducationRecordDetail:
    """Build a detail with the institution key and the date precision derived.

    Precision is derived rather than supplied because it is not a judgment: this payload
    carries years, so a payload with a year has year precision and one without has none.
    Leaving it to a caller would only create the chance to state a precision the fields
    cannot support.

    There is deliberately **no ``graduation_year=`` shortcut that fills the attendance
    years.** Projecting "attended 2004–2008" out of "graduated 2008" is the fabricated
    interval Ground Rule 4 forbids; a caller that has genuinely projected one passes the
    years *and* ``date_basis=EducationDateBasis.estimated`` explicitly, in the open.
    """
    has_year = any(
        value is not None for value in (attendance_start_year, attendance_end_year, graduation_year)
    )
    return EducationRecordDetail(
        subtype=subtype,
        institution_key=normalize_institution_key(institution_name),
        institution_name=institution_name,
        school_or_division=school_or_division,
        degree_or_program=degree_or_program,
        degree_level=degree_level,
        attendance_start_year=attendance_start_year,
        attendance_end_year=attendance_end_year,
        graduation_year=graduation_year,
        date_precision=DatePrecision.year if has_year else DatePrecision.unknown,
        date_basis=date_basis,
        source_kind=source_kind,
        identity_anchor=identity_anchor,
    )


__all__ = [
    "EARLIEST_EDUCATION_YEAR",
    "LATEST_EDUCATION_YEAR",
    "DegreeLevel",
    "EducationAnchorKind",
    "EducationDateBasis",
    "EducationIdentityAnchor",
    "EducationRecordDetail",
    "EducationRecordSubtype",
    "EducationSourceKind",
    "education_detail",
    "normalize_institution_key",
]
