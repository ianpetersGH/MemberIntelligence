"""Repeatable research evidence records (ADR-0021, issues #250 and #258).

The 15-slot inventory in :mod:`mip_contracts.slots` is a **scoring projection**: one
compact, normalized judgment per dimension per household. It is deliberately singleton,
and it stays that way. This module adds the second layer the Issue #239 audit proved was
missing — a **repeatable evidence record**, attached to a household and a claim category,
that carries zero scoring weight and can exist any number of times.

Three properties are structural rather than conventional, because each one is a rail the
Issue #239 corpus showed the system needs:

* **An evidence record cannot score.** :class:`EvidenceScoringEligibility` has a
  ``scoring_candidate`` member so the vocabulary can describe the 1-in-101 claim that
  wants a canonical slot, but constructing a record with it raises: opening that door is
  issue #259's decision, not a mapper's. Nothing in ``scoring`` imports this module.
* **An evidence record cannot resolve a slot.** There is no slot-resolution field. A
  record names the slot it *would have* competed for (``candidate_slot``) purely so the
  audit trail can say why the claim landed here, and that name is inert.
* **CONTRADICTED never becomes positive.** A record carrying
  :attr:`~mip_contracts.enums.ResearchClaimState.CONTRADICTED` is forced to
  ``temporal_status='contradicted'`` and non-scoring eligibility, so an unresolved
  conflict cannot be laundered into support.

Contradiction, qualifier and supersession semantics (issue #258) are designed into the
same record rather than a parallel table: a contradiction is a set of records sharing a
:attr:`EvidenceRecord.proposition_key`, a qualifier is a record whose
:attr:`EvidenceRecord.record_kind` is ``qualifier`` and which names the record it
constrains, and supersession is a new record naming the one it replaces. The first slice
writes only ``assertion`` records through the mapper's no-open-slot path; the rest of the
vocabulary is representable and tested, and is wired to producers in later slices.

Issue #252 added the two fields a domain model needs and no more: ``person_id``, which is
the ADR-0023 attachment key (a profiled adult, or the household when it is ``None``), and
``detail``, a typed payload carrying the domain's own shape. Both are optional, both
default to the pre-#252 behaviour, and neither can reach a score.

Issues #253 and #254 added no field at all. Their financial and regional payloads join
``detail``'s union (:data:`EvidenceRecordDetail`), which is exactly what ADR-0021 follow-up
3 asks a domain issue to do: the record already owns provenance, attribution, temporal
status, conflict membership and deduplication, and a parallel table would have to
re-implement every one of them — the second copy being where they drift apart. The two
rails #253 needs from the record — a qualifier may never assert a personal bridge, and a
bridge needs a person to bridge to — are validators over fields that already existed.

Issue #256 added no field either. Its payload joins the same union, and the three rails it
needs are validators over ``effective_from``/``effective_to``, ``person_id`` and
``candidate_slot``: an education record publishes **no** effective interval (its payload
carries years and the record carries dates, so publishing one as the other would
manufacture a day no source gave), it always names the profiled adult whose schooling it is
(education is an individual fact and never a household's), and it names no candidate slot
(the education category maps to none by design). Nothing about education reaches a score:
``scoring_eligibility`` keeps its baseline CHECK and #259 is still the only gate.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .birth_date import LifeStageRecordDetail
from .contact import ContactRecordDetail
from .education import EducationRecordDetail
from .enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from .financial import BRIDGEABLE_AMOUNT_KINDS, FinancialRecordDetail
from .ids import ClaimId, EvidenceRecordId, HouseholdId, PersonId, RunId
from .regional import RegionalTieDetail
from .roles import DateBasis, RoleRecordDetail

#: The typed detail payload a record may carry (issue #252 §2.1, #253 §2.1, #254 §2.1,
#: #256 §2.2). Widening this union is how a domain issue adds its shape — not a column and
#: not a table, which is what ADR-0021 follow-up 3 means by "a discriminator plus a detail
#: payload".
#:
#: The members' ``subtype`` vocabularies are disjoint and every payload is
#: ``extra="forbid"`` over a disjoint set of required fields, so a stored document resolves
#: to exactly one member: a regional document carries ``region_key``, a financial one
#: carries ``amount_precision``, a role one carries ``organization_name``, and an education
#: one carries ``institution_key`` and ``identity_anchor``, each of which the other three
#: forbid. Nothing has to be tagged, and nothing can be validated as the wrong domain.
EvidenceRecordDetail = (
    RoleRecordDetail
    | FinancialRecordDetail
    | RegionalTieDetail
    | EducationRecordDetail
    | ContactRecordDetail
    | LifeStageRecordDetail
)

#: ``evidence-<sha256 hex>``. Deterministic in (household, run, claim) so re-mapping the
#: same run cannot produce a second row for one claim — append-only and idempotent are not
#: in tension when identity is derived from the thing being recorded.
EVIDENCE_RECORD_ID_PATTERN = r"^evidence-[0-9a-f]{64}$"


class EvidenceRecordKind(StrEnum):
    """What a record asserts about the world (issue #258 §"Required semantics").

    A ``qualifier`` is not a weaker assertion — it is a constraint that travels with the
    record it names ("financial terms were not disclosed", "beneficial ownership
    disclaimed except to the extent of pecuniary interest"). It has no independent
    proposition and must never be read as one.
    """

    assertion = "assertion"
    qualifier = "qualifier"
    correction = "correction"


class EvidenceTemporalStatus(StrEnum):
    """When the record's proposition held. ``historical`` never renders as current."""

    current = "current"
    historical = "historical"
    future_announced = "future_announced"
    undated = "undated"
    contradicted = "contradicted"
    unknown = "unknown"


class EvidenceSubjectAttribution(StrEnum):
    """Whose evidence this is (ADR-0020, issue #251 §2 rule 2).

    The members below ``household`` are the ones that must never silently become personal
    capacity. Attribution is recorded on the record so that boundary is a stored fact
    rather than an inference a later consumer has to re-derive from claim text.
    """

    primary_person = "primary_person"
    spouse = "spouse"
    parent = "parent"
    adult_child = "adult_child"
    household = "household"
    firm = "firm"
    fund = "fund"
    foundation = "foundation"
    other = "other"


#: Attributions that describe someone or something other than the subject in personal
#: capacity. Stored as data so ``scoring`` and the dossier can assert the boundary without
#: re-listing it (issue #260 "firm/fund/foundation/property/spouse/parent/child evidence
#: cannot silently become personal capacity").
NON_SUBJECT_ATTRIBUTIONS: frozenset[EvidenceSubjectAttribution] = frozenset(
    {
        EvidenceSubjectAttribution.spouse,
        EvidenceSubjectAttribution.parent,
        EvidenceSubjectAttribution.adult_child,
        EvidenceSubjectAttribution.firm,
        EvidenceSubjectAttribution.fund,
        EvidenceSubjectAttribution.foundation,
        EvidenceSubjectAttribution.other,
    }
)


class EvidenceScoringEligibility(StrEnum):
    """Whether a record may ever reach a score.

    ``scoring_candidate`` exists so the taxonomy can *name* the one Issue #239 claim of
    101 that wants a canonical slot. It is not constructible: see
    :meth:`EvidenceRecord._scoring_stays_closed`.
    """

    non_scoring = "non_scoring"
    requires_human_resolution = "requires_human_resolution"
    scoring_candidate = "scoring_candidate"


class EvidenceResolutionState(StrEnum):
    """Issue #258's resolution vocabulary.

    ``unresolved`` is the honest default and the only one a machine may assign without a
    rationale. ``human_dispositioned`` means a named human decided; a model preferring one
    source over another is not that, and cannot claim it.
    """

    unresolved = "unresolved"
    resolved_by_time = "resolved_by_time"
    corrected = "corrected"
    superseded = "superseded"
    human_dispositioned = "human_dispositioned"


#: Resolution states that assert a conflict was settled and therefore owe a rationale.
RESOLVED_STATES: frozenset[EvidenceResolutionState] = frozenset(
    {
        EvidenceResolutionState.resolved_by_time,
        EvidenceResolutionState.corrected,
        EvidenceResolutionState.superseded,
        EvidenceResolutionState.human_dispositioned,
    }
)

#: Why a claim became a record rather than a slot resolution. A closed vocabulary for the
#: same reason ``QUARANTINE_REASONS`` is one: the reviewer loop and the dossier's "what we
#: don't know" read these strings back.
EVIDENCE_ATTACHMENT_REASONS: dict[str, str] = {
    "retrieval_supporting_evidence": (
        "A confirmed retrieval claim was retained after the linked hinted research attempt "
        "confirmed the same profile. It resolves no slot and remains non-scoring (#525)."
    ),
    "no_open_slot_for_category": (
        "Every canonical slot this category could resolve was already resolved to a "
        "conflicting state. Before ADR-0021 this quarantined the claim; the judgment is "
        "still not overwritten, but the evidence is retained and attributable (#250)."
    ),
    "category_ambiguous_without_slot": (
        "The claim's category maps to more than one canonical slot and the producer named "
        "none, so there was no single slot for it to compete for. Thirty-one of the 101 "
        "Issue #239 claims failed here, and #251 dispositioned them as retainable "
        "evidence rather than as defects. **No producer writes this reason yet**: the "
        "mapper still quarantines the claim, and routing it here is the matcher slice "
        "ADR-0021 §7 left owed. It is representable so #252's domain corpus can name the "
        "real reason a claim was retained instead of borrowing a different one."
    ),
    "named_slot_semantic_mismatch": (
        "The claim named a real slot whose semantics its content does not meet — an "
        "institutional club membership against `club_or_membership_affiliation`, a joint "
        "municipal deed against a subject-specific property slot. Twenty-one of the 101 "
        "claims failed here. ADR-0021 §7 records this as a defect class distinct from the "
        "singleton-slot problem, with its own owed slice. **No producer writes this "
        "reason yet**, for the same reason as the entry above."
    ),
    "claim_attributes_to_relative_not_subject": (
        "The claim named a subject-specific slot but identified a relative — the spouse, "
        "or another person on the household record — and never the subject. ADR-0022 §2 "
        "and §7 bar such a claim from the subject's capacity, liquidity, exec and property "
        "slots, so it resolves nothing; it is real sourced evidence about someone the "
        "household contains, so it is retained rather than quarantined (#280). Its "
        "attribution stays `other` until a producer with a named basis promotes it."
    ),
    "category_has_no_canonical_slot": (
        "The claim's category maps to no canonical slot **by design**, so there was never "
        "a slot for it to compete for. Issue #256's `education` category and #616's typed "
        "contact category are repeatable, sourced, non-scoring evidence, and a slot for "
        "either would "
        "be a score only #259 may grant (ADR-0022 §7). This is deliberately distinct from "
        "`category_ambiguous_without_slot`, where a slot exists and the producer named "
        "none — there the absence is a defect, and here it is the design."
    ),
    "sourced_staff_note_context": (
        "A current-input staff note is retained with its exact owner, source, source-stated "
        "time and immutable raw reference. It resolves no canonical slot and is not scoring "
        "evidence; #598's explicit measurement/admission path is the only later promotion seam."
    ),
    "education_identity_not_anchored_to_profile": (
        "An education claim whose source does not tie the schooling to this profiled adult "
        "— via their company, spouse, locality or another confirmed anchor — and whose "
        "anchor therefore belongs to no profile on this household, or to a different one "
        "(ADR-0023 §5). A bare name match on an alumni list, a commencement program or a "
        "class-notes page is never sufficient (#256 §3.2). The claim is retained, "
        "non-scoring, attached to the household and naming no person: it is never silently "
        "accepted onto a profile, and it is never discarded either."
    ),
}


def evidence_record_id(
    household_id: HouseholdId, run_id: RunId, claim_id: ClaimId
) -> EvidenceRecordId:
    """The record identity for one claim of one run about one household.

    Derived rather than allocated so that re-running the mapper over an already-mapped run
    writes the same identity, and the store's append can be an idempotent no-op instead of
    a duplicate row. This is what lets "append-only" and "re-entrant" both hold.
    """
    digest = hashlib.sha256(
        "\x1f".join((str(household_id), str(run_id), str(claim_id))).encode("utf-8")
    ).hexdigest()
    return EvidenceRecordId(f"evidence-{digest}")


class EvidenceRecord(BaseModel):
    """One sourced observation retained under a household and a claim category.

    Frozen: a record is never edited. A later judgment appends a new record naming this
    one in ``supersedes_record_id`` (or a ``correction`` record naming the field it
    corrects), which is how the correction history stays append-only exactly as the
    outcome ledger does.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: EvidenceRecordId = Field(pattern=EVIDENCE_RECORD_ID_PATTERN)
    household_id: HouseholdId
    #: The profiled adult this record attaches to (ADR-0023; issue #252 §2.2). ``None``
    #: means the record attaches to the **household** — either because the source shows
    #: both adults as co-actors on one act, or because it describes a person with no
    #: profile at all. A role is an individual act, so a role record normally names the
    #: person who holds it, and naming them here is what makes "a role held by one adult
    #: never attaches to another adult's profile" a stored fact rather than a convention.
    person_id: PersonId | None = None
    #: The attachment key required by issue #260's thin slice: household + category. It is
    #: deliberately the *claim* category, not a slot name — a slot is a scoring judgment
    #: and this layer has none.
    category: ClaimCategory
    #: Provenance. A record with no producing run and no source URL is not representable.
    run_id: RunId
    claim_id: ClaimId
    claim: str = Field(min_length=1)
    source_url: str = Field(min_length=1)
    source_date: date | None = None
    date_status: DateStatus
    state: ResearchClaimState
    confidence: ClaimConfidence
    anchors: tuple[str, ...] = ()

    record_kind: EvidenceRecordKind = EvidenceRecordKind.assertion
    #: The domain shape of this record (issue #252 §2.1). ``None`` is the ordinary case:
    #: a claim the mapper retained with no domain payload is still a complete record, and
    #: every record written before #252 stays exactly what it was. A detail adds shape —
    #: organization, title, interval, precision — and never a score.
    detail: EvidenceRecordDetail | None = None
    temporal_status: EvidenceTemporalStatus
    #: The interval the proposition covers, when the source states one. Absent is honest;
    #: a guessed interval is how a historical role starts reading as current.
    effective_from: date | None = None
    effective_to: date | None = None
    subject_attribution: EvidenceSubjectAttribution
    scoring_eligibility: EvidenceScoringEligibility = EvidenceScoringEligibility.non_scoring

    #: The canonical slot this claim would have competed for, recorded for audit only.
    #: Naming a slot here resolves nothing — there is no code path from this field to
    #: ``store.resolve``.
    candidate_slot: str | None = None
    #: Why the claim landed here instead of in a slot. Keys of
    #: :data:`EVIDENCE_ATTACHMENT_REASONS`.
    attachment_reason: str

    #: Issue #258. Records sharing a ``proposition_key`` are competing statements about one
    #: underlying proposition; that is what makes a contradiction a set rather than a pair
    #: of unrelated rows.
    proposition_key: str | None = None
    #: Issue #250's deduplication key. Ten articles about one transaction share one event
    #: key: multiple sources strengthen provenance, they never multiply value.
    underlying_event_key: str | None = None
    #: Set on a ``qualifier`` record, and only there.
    qualifies_record_id: EvidenceRecordId | None = None
    #: The single field under dispute, when the disagreement is a value rather than the
    #: whole claim ("41 versus 43 garages"). ``None`` means whole-claim disagreement.
    disputed_field: str | None = None
    resolution_state: EvidenceResolutionState = EvidenceResolutionState.unresolved
    resolution_rationale: str = ""
    #: Bumped by each appended resolution so downstream projections bind an exact one.
    resolution_version: int = Field(default=0, ge=0)
    #: The named human who dispositioned this record. A model is never a value here.
    resolved_by_human: str | None = None
    supersedes_record_id: EvidenceRecordId | None = None

    #: Stamped by the store on append, exactly as ``NewFact`` is (Tech §2). ``None`` means
    #: "not yet persisted", which is what keeps a mapping *plan* deterministic: a plan
    #: carrying wall-clock time could never be compared against a re-planned one, and the
    #: mapper's idempotence is asserted by property test.
    recorded_at: datetime | None = None

    @model_validator(mode="after")
    def _scoring_stays_closed(self) -> EvidenceRecord:
        """Issue #259 is the only gate that may open scoring to this layer."""
        if self.scoring_eligibility is EvidenceScoringEligibility.scoring_candidate:
            raise ValueError(
                "an evidence record cannot be constructed scoring_candidate: promoting "
                "evidence into the score is issue #259's calibration decision, and no "
                "producer may take it by writing a field (ADR-0021)"
            )
        return self

    @model_validator(mode="after")
    def _contradiction_never_becomes_support(self) -> EvidenceRecord:
        if self.state is ResearchClaimState.CONTRADICTED and (
            self.temporal_status is not EvidenceTemporalStatus.contradicted
        ):
            raise ValueError(
                "a CONTRADICTED claim must carry temporal_status='contradicted'; a "
                "conflict that reads as current or historical support is how an "
                "unresolved contradiction becomes a positive fact (#258)"
            )
        return self

    @model_validator(mode="after")
    def _qualifiers_name_what_they_qualify(self) -> EvidenceRecord:
        """A qualifier with no referent is a free-floating negative claim (#258)."""
        if self.record_kind is EvidenceRecordKind.qualifier:
            if self.qualifies_record_id is None:
                raise ValueError(
                    "a qualifier record must name the record it constrains; a qualifier "
                    "that travels alone reads as an independent proposition (#258)"
                )
        elif self.qualifies_record_id is not None:
            raise ValueError("only a record_kind='qualifier' record may set qualifies_record_id")
        return self

    @model_validator(mode="after")
    def _resolution_shows_its_work(self) -> EvidenceRecord:
        if self.resolution_state in RESOLVED_STATES:
            if not self.resolution_rationale.strip():
                raise ValueError(
                    f"resolution_state={self.resolution_state.value!r} requires a "
                    "resolution_rationale; a settled conflict with no stated reason is "
                    "indistinguishable from data loss (#258)"
                )
            if self.resolution_version < 1:
                raise ValueError(
                    "a resolved record must carry resolution_version >= 1 so downstream "
                    "projections bind the exact disposition (#258)"
                )
        elif self.resolution_rationale.strip() or self.resolved_by_human:
            raise ValueError(
                "an unresolved record carries no rationale and no human disposition; "
                "recording either while claiming 'unresolved' misstates the audit trail"
            )
        if (
            self.resolution_state is EvidenceResolutionState.human_dispositioned
            and not (self.resolved_by_human or "").strip()
        ):
            raise ValueError(
                "human_dispositioned requires the named human who decided; model "
                "preference is not named-human judgment (#258)"
            )
        if (
            self.resolved_by_human
            and self.resolution_state is not EvidenceResolutionState.human_dispositioned
        ):
            raise ValueError(
                "resolved_by_human is only meaningful with resolution_state='human_dispositioned'"
            )
        return self

    @model_validator(mode="after")
    def _temporal_and_provenance_hold(self) -> EvidenceRecord:
        if self.date_status is DateStatus.dated and self.source_date is None:
            raise ValueError(
                "a record declaring date_status='dated' must carry a source_date (F3.18)"
            )
        if (
            self.effective_from is not None
            and self.effective_to is not None
            and self.effective_to < self.effective_from
        ):
            raise ValueError("effective_to precedes effective_from")
        if self.attachment_reason not in EVIDENCE_ATTACHMENT_REASONS:
            raise ValueError(
                f"unknown attachment_reason {self.attachment_reason!r}; the vocabulary is "
                f"closed: {sorted(EVIDENCE_ATTACHMENT_REASONS)}"
            )
        if self.recorded_at is not None and self.recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware")
        return self

    @model_validator(mode="after")
    def _attachment_is_one_thing(self) -> EvidenceRecord:
        """A record attaches to a profiled adult or to the household, never ambiguously.

        Issue #252 §2.2 and ADR-0023: a role is an individual act and belongs to the
        person who holds it; an act both adults are named on belongs to the household. The
        two are exclusive, and the rail that keeps them exclusive is attribution:

        * a record naming a ``person_id`` is that profile's own subject evidence, so its
          attribution is ``primary_person`` and nothing else. A spouse's role does not
          attach to the subject's profile as ``spouse`` evidence — it attaches to the
          *spouse's own* profile as their own, which is ADR-0023 §5's structural fix for
          #280. A relative with no profile attaches to the household with their own
          attribution and touches no profile at all;
        * ``household`` attribution names no person. "Both adults co-chaired one gala" is
          one household act, and pinning it to one of them would make the household a
          laundry for individual roles (ADR-0022 §3). This falls out of the rule above
          rather than needing its own.

        A record with ``primary_person`` attribution and *no* ``person_id`` stays
        representable, because every record written before #283 is household-keyed and
        re-attributing one would be a rewrite of history rather than an append.
        """
        if (
            self.person_id is not None
            and self.subject_attribution is not EvidenceSubjectAttribution.primary_person
        ):
            raise ValueError(
                "a record attached to a person profile is that person's own subject "
                f"evidence, so subject_attribution must be 'primary_person', not "
                f"{self.subject_attribution.value!r}; a relative's record attaches to "
                "the household and never to a profile (#252 §2.2, ADR-0023 §5)"
            )
        return self

    @model_validator(mode="after")
    def _detail_interval_agrees_with_the_record(self) -> EvidenceRecord:
        """One interval, in one place, with derived dates kept off the record.

        The record already has ``effective_from``/``effective_to``; a detail payload that
        carried a second, independent interval would be two answers to one question, and
        the pair would drift. So a stated interval must agree exactly, and a *derived*
        interval stays in the payload where its basis is visible — the record itself
        states nothing, which is what stops an inference from reading as a source's words
        (#252 §2.1).
        """
        detail = self.detail
        if detail is None:
            return self
        if isinstance(detail, RegionalTieDetail):
            # A regional tie has no derived-interval case: the #254 payload states what a
            # roll or an article stated and carries no basis field, so the one rule that
            # applies is the one that stops two copies of an interval from drifting.
            if (self.effective_from, self.effective_to) != (detail.start_date, detail.end_date):
                raise ValueError(
                    "a stated regional interval must match the record's effective "
                    f"interval; two copies drift: record "
                    f"{(self.effective_from, self.effective_to)!r} versus detail "
                    f"{(detail.start_date, detail.end_date)!r}"
                )
            return self
        if isinstance(detail, FinancialRecordDetail):
            return self._financial_interval_is_a_stated_period()
        if isinstance(detail, EducationRecordDetail):
            return self._education_states_years_and_never_an_interval()
        if isinstance(detail, (ContactRecordDetail, LifeStageRecordDetail)):
            if self.effective_from is not None or self.effective_to is not None:
                raise ValueError("contact and life-stage detail records do not state an interval")
            return self
        if detail.date_basis is DateBasis.derived:
            if self.effective_from is not None or self.effective_to is not None:
                raise ValueError(
                    "a derived interval may not be published as the record's effective "
                    "interval: the record states what the source stated, and a derivation "
                    "that reads as a statement is how it narrows one (#252 §2.1)"
                )
            return self
        if (self.effective_from, self.effective_to) != (detail.start_date, detail.end_date):
            raise ValueError(
                "a stated role interval must match the record's effective interval; two "
                f"copies drift: record {(self.effective_from, self.effective_to)!r} versus "
                f"detail {(detail.start_date, detail.end_date)!r}"
            )
        return self

    def _financial_interval_is_a_stated_period(self) -> EvidenceRecord:
        """A financial record's interval is the period the source stated, or nothing.

        Issue #253 §0 Ground Rule 8: **never infer an interval from a single date.** A Form
        990 states a fiscal year and the record carries it; a proxy states an as-of date and
        the record carries no interval at all, because a point is not a span. Turning an
        ``as_of_date`` into an ``effective_from`` is how a 2007 share count starts reading
        as a holding that continues.
        """
        detail = self.detail
        assert isinstance(detail, FinancialRecordDetail)  # noqa: S101 - narrowed by the caller
        if (self.effective_from, self.effective_to) != (detail.period_start, detail.period_end):
            raise ValueError(
                "a financial record's effective interval is exactly the period its source "
                f"stated: record {(self.effective_from, self.effective_to)!r} versus detail "
                f"{(detail.period_start, detail.period_end)!r}. A single as-of date is a "
                "point and never becomes a span (#253 §0 rule 8)"
            )
        return self

    def _education_states_years_and_never_an_interval(self) -> EvidenceRecord:
        """Issue #256 Ground Rule 4: a graduation year never becomes a date interval.

        :class:`~mip_contracts.education.EducationRecordDetail` carries years and has no
        field that could hold a day. The record's ``effective_from``/``effective_to`` are
        ``date``s, so publishing an education record's years there would require choosing a
        month and a day the source never gave — and "attended 2004-01-01 to 2008-01-01"
        reads as a source's words rather than as a reader's rounding.

        So an education record states **no** effective interval, ever. The years live in the
        payload where their precision and their basis are both visible, which is what makes
        explicit and estimated mechanically distinguishable instead of stylistically.
        """
        if self.effective_from is not None or self.effective_to is not None:
            raise ValueError(
                "an education record states no effective interval: its payload carries "
                "years and the record carries dates, so publishing one as the other would "
                "manufacture a day no source gave (#256 Ground Rule 4). The attendance and "
                "graduation years belong in the detail, with their basis"
            )
        return self

    @model_validator(mode="after")
    def _an_education_record_is_one_adults_own(self) -> EvidenceRecord:
        """Issue #256 §2.3: education attaches to a person-profile, never to a household.

        Education is an individual fact. There is no such thing as a household's degree,
        and a household-attached education record would be a schooling with nobody it
        belongs to — which is exactly what an unanchored alumni-list match looks like. So a
        record carrying an education payload must name the profiled adult it concerns, and
        the ADR-0023 rail above then forces its attribution to ``primary_person``.

        The mapper's unanchored path is unaffected and is the point of the split: an
        education *claim* the anchoring rule refuses is retained as an ordinary evidence
        record under ``category='education'`` with **no payload**, attached to the household
        and naming nobody. It is never lost, and it is never attached to a person the
        sources did not tie it to (spec §3.2).
        """
        if isinstance(self.detail, EducationRecordDetail) and self.person_id is None:
            raise ValueError(
                "an education record names the profiled adult whose schooling it is: "
                "education is an individual fact and never attaches to the household "
                "(#256 §2.3, ADR-0023). An education claim with no anchor for any profile "
                "is retained as an evidence record carrying no education payload"
            )
        return self

    @model_validator(mode="after")
    def _contact_category_is_typed(self) -> EvidenceRecord:
        if self.category is ClaimCategory.contact and not isinstance(
            self.detail, ContactRecordDetail
        ):
            raise ValueError("a contact-category evidence record requires ContactRecordDetail")
        if (
            isinstance(self.detail, ContactRecordDetail)
            and self.category is not ClaimCategory.contact
        ):
            raise ValueError("ContactRecordDetail belongs only to category='contact'")
        return self

    @model_validator(mode="after")
    def _an_education_record_names_no_slot(self) -> EvidenceRecord:
        """Issue #256 §2.1: an education claim never names a canonical slot.

        ``candidate_slot`` is inert everywhere — no code path runs from it to
        ``store.resolve`` — but it is read back by the reviewer loop and the dossier's "what
        we don't know", and an education record naming ``philanthropic_capacity`` would be
        an audit trail saying education competed for a capacity judgment. It competed for
        nothing: the category maps to no slot by design.
        """
        if self.category is ClaimCategory.education and self.candidate_slot is not None:
            raise ValueError(
                f"an education record names no candidate_slot (got "
                f"{self.candidate_slot!r}): the education category maps to no canonical "
                "slot by design, so there was never a slot for the claim to compete for "
                "(#256 §2.1)"
            )
        return self

    @model_validator(mode="after")
    def _staff_note_is_context_only(self) -> EvidenceRecord:
        if self.category is not ClaimCategory.sourced_staff_note:
            return self
        if self.detail is not None or self.candidate_slot is not None:
            raise ValueError("a sourced staff note has no detail payload or candidate slot")
        if self.scoring_eligibility is not EvidenceScoringEligibility.non_scoring:
            raise ValueError("a sourced staff note enters evidence as non-scoring context")
        if self.attachment_reason != "sourced_staff_note_context":
            raise ValueError("a sourced staff note requires its dedicated attachment reason")
        return self

    @model_validator(mode="after")
    def _a_qualifier_asserts_no_personal_bridge(self) -> EvidenceRecord:
        """Issue #253 §2.4: a qualifier suppresses the bridge; it never asserts one.

        A record whose whole content is "financial terms were not disclosed" or "beneficial
        ownership is disclaimed except to the extent of any pecuniary interest" is the
        strongest available statement that an amount is *not* personally held. Letting one
        carry ``personal_bridge_supported=True`` would let the disclaimer establish the
        thing it disclaims.
        """
        detail = self.detail
        if (
            self.record_kind is EvidenceRecordKind.qualifier
            and isinstance(detail, FinancialRecordDetail)
            and detail.personal_bridge_supported
        ):
            raise ValueError(
                "a qualifier record cannot assert a personal bridge: a qualifier "
                "constrains an amount and never establishes one (#253 §2.4)"
            )
        return self

    @model_validator(mode="after")
    def _a_personal_bridge_needs_a_person_to_bridge_to(self) -> EvidenceRecord:
        """The attribution half of the rail (ADR-0022 §7; #253 §0 Ground Rules 2 and 5).

        :class:`~mip_contracts.financial.FinancialRecordDetail` already refuses a bridge
        over a firm, fund, foundation or transaction *amount*. This is the other axis: a
        record whose *evidence* is an entity's, or a relative's whose substance ADR-0022 §4
        keeps with the relative, or one that established no attribution at all, has nobody
        for a stated interest to belong to.

        ``spouse`` is deliberately absent from the refusal. A spouse's own donor tier is a
        true statement about the spouse, and under #283 it attaches to the spouse's own
        profile as ``primary_person`` evidence. What a spouse-attributed record may never do
        is reach the subject's capacity — and that is
        :func:`~mip_contracts.financial_projection.may_be_considered_for_personal_capacity`'s
        job, not this validator's, because the bar is on the consumer and not on the fact.
        """
        detail = self.detail
        if not isinstance(detail, FinancialRecordDetail) or not detail.personal_bridge_supported:
            return self
        barred = {
            EvidenceSubjectAttribution.firm,
            EvidenceSubjectAttribution.fund,
            EvidenceSubjectAttribution.foundation,
            EvidenceSubjectAttribution.other,
            EvidenceSubjectAttribution.parent,
            EvidenceSubjectAttribution.adult_child,
        }
        if self.subject_attribution in barred:
            raise ValueError(
                f"a {self.subject_attribution.value!r}-attributed record cannot state a "
                "personal bridge: entity scale is never personal capacity and a relative's "
                f"asset is never the subject's (ADR-0022 §4, §7). Permitted amount kinds "
                f"for a bridge remain {sorted(kind.value for kind in BRIDGEABLE_AMOUNT_KINDS)}"
            )
        return self

    @model_validator(mode="after")
    def _no_self_reference(self) -> EvidenceRecord:
        if self.record_id in {self.supersedes_record_id, self.qualifies_record_id}:
            raise ValueError("a record cannot supersede or qualify itself")
        return self

    @property
    def is_current(self) -> bool:
        """Whether a dossier may speak of this record in the present tense."""
        return self.temporal_status is EvidenceTemporalStatus.current

    @property
    def is_subject_attributed(self) -> bool:
        """Whether the record describes the subject rather than a related party.

        A ``True`` here is still not a capacity signal — nothing in this layer scores. It
        exists so a dossier can say "his role" instead of "a relative's role" without
        re-parsing claim text.
        """
        return self.subject_attribution not in NON_SUBJECT_ATTRIBUTIONS


def new_evidence_record(
    *,
    household_id: HouseholdId,
    run_id: RunId,
    claim_id: ClaimId,
    category: ClaimCategory,
    claim: str,
    source_url: str,
    source_date: date | None,
    date_status: DateStatus,
    state: ResearchClaimState,
    confidence: ClaimConfidence,
    anchors: tuple[str, ...] = (),
    candidate_slot: str | None = None,
    attachment_reason: str,
    subject_attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.household,
    temporal_status: EvidenceTemporalStatus | None = None,
    person_id: PersonId | None = None,
    detail: EvidenceRecordDetail | None = None,
    effective_from: date | None = None,
    effective_to: date | None = None,
    recorded_at: datetime | None = None,
) -> EvidenceRecord:
    """Build a record with the derived identity and the conservative defaults.

    ``temporal_status`` defaults *down*, never up: CONTRADICTED becomes ``contradicted``,
    an undated source becomes ``undated``, and everything else becomes ``unknown`` rather
    than ``current``. Deciding that a dated source describes the present is a domain
    judgment (#252–#254), and guessing it here is precisely how a historical role starts
    reading as a current one.
    """
    if temporal_status is None:
        if state is ResearchClaimState.CONTRADICTED:
            temporal_status = EvidenceTemporalStatus.contradicted
        elif date_status is DateStatus.undated:
            temporal_status = EvidenceTemporalStatus.undated
        else:
            temporal_status = EvidenceTemporalStatus.unknown
    return EvidenceRecord(
        record_id=evidence_record_id(household_id, run_id, claim_id),
        household_id=household_id,
        person_id=person_id,
        category=category,
        run_id=run_id,
        claim_id=claim_id,
        claim=claim,
        source_url=source_url,
        source_date=source_date,
        date_status=date_status,
        state=state,
        confidence=confidence,
        anchors=anchors,
        temporal_status=temporal_status,
        effective_from=effective_from,
        effective_to=effective_to,
        subject_attribution=subject_attribution,
        detail=detail,
        candidate_slot=candidate_slot,
        attachment_reason=attachment_reason,
        recorded_at=recorded_at,
    )


def content_equal(left: EvidenceRecord, right: EvidenceRecord) -> bool:
    """Whether two records assert the same thing, ignoring the store's append stamp.

    Both stores use this to tell the idempotent re-append that re-mapping a run produces
    from the history rewrite that ADR-0021 refuses.
    """
    blank: dict[str, object] = {"recorded_at": None}
    return left.model_copy(update=blank) == right.model_copy(update=blank)


__all__ = [
    "EVIDENCE_ATTACHMENT_REASONS",
    "EVIDENCE_RECORD_ID_PATTERN",
    "NON_SUBJECT_ATTRIBUTIONS",
    "RESOLVED_STATES",
    "EvidenceRecord",
    "EvidenceRecordDetail",
    "EvidenceRecordKind",
    "EvidenceResolutionState",
    "EvidenceScoringEligibility",
    "EvidenceSubjectAttribution",
    "EvidenceTemporalStatus",
    "content_equal",
    "evidence_record_id",
    "new_evidence_record",
]
