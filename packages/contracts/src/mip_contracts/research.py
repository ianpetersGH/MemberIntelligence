"""Research-pass contracts (Architecture C.5, Tech §3, `12`).

The research pass is a capability with one contract and four call sites, not a connector
(Tech tenet 7). Three structural facts live in this module rather than in prose:

* :class:`ResearchSeed` is a frozen dataclass with a closed typed field list. There is no
  field for spend, visits, scans or a folio, so those values have nowhere to travel
  (F9.10). Identity anchors and attributed context each have their own source-preserving
  shape.
* :class:`ResearchClaim` carries :class:`~mip_contracts.enums.ResearchClaimState`, whose
  members are CONFIRMED and CONTRADICTED. ABSENT is unrepresentable (FR8).
* :class:`EntityHypothesis` has no claim, source, or state field, so an R3 hypothesis
  structurally cannot become evidence (F3.8, Core rail 3).
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .birth_date import BirthDatePrecision
from .contact import ContactAnchor, ContactKind, normalize_contact
from .education import (
    DegreeLevel,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordDetail,
    EducationRecordSubtype,
    EducationSourceKind,
    education_detail,
)
from .enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    Disambiguator,
    FootprintVerdict,
    IdentityStatus,
    ResearchClaimState,
    ReviewState,
    RunKind,
    RunOutcome,
)
from .ids import (
    ClaimId,
    DeedId,
    EvaluationRunId,
    HouseholdId,
    ModelRef,
    Money,
    PersonId,
    ProfileId,
    RunId,
)
from .privacy import validate_municipality
from .relationships import RelationshipType

#: The only value ``ResearchConnector.completeness`` may ever take (FR8, F3.11).
RESEARCH_COMPLETENESS: Literal["unestablished"] = "unestablished"

#: Why an exhausted routing chain produced no answer. ``None`` remains readable for rows
#: written before Phase 7.2 and is interpreted conservatively as refusal exhaustion.
ExhaustionCause = Literal["refused", "unavailable", "mixed"]


class AttributedContextKind(StrEnum):
    staff_note = "staff_note"
    first_party_declaration = "first_party_declaration"
    operator_statement = "operator_statement"
    prior_research = "prior_research"


class AttributedContextItem(BaseModel):
    """Short sourced context whose author remains explicit throughout research."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: AttributedContextKind
    statement: str = Field(min_length=1, max_length=280)
    attribution: str = Field(min_length=1, max_length=280)
    source_ref: str = Field(min_length=1, max_length=240)
    as_of: date | None = None

    @field_validator("statement", "attribution", "source_ref")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("attributed context fields must be non-empty")
        return normalized

    @field_validator("attribution")
    @classmethod
    def _attribution_is_not_a_model(cls, value: str) -> str:
        normalized = value.casefold().strip()
        model_markers = ("anthropic/", "openai/", "google/", "model:")
        if normalized in {"llm", "language model"} or normalized.startswith(model_markers):
            raise ValueError("attribution must name a human or source class, never a model")
        return value


class PersistedRejectReason(BaseModel):
    """A gate rejection as stored on a research run.

    The gate contract owns :class:`mip_contracts.gates.RejectReason`; this persistence
    shape mirrors it without creating a research -> gates -> research import cycle.  The
    legacy string parser is deliberately here at the contract boundary so old fixtures,
    exports, and rows remain readable while every newly validated run is structured.
    """

    model_config = ConfigDict(extra="forbid")

    code: str
    detail: str = ""
    claim_id: ClaimId | None = None
    sentence_idx: int | None = None

    @classmethod
    def from_value(cls, value: Any) -> PersistedRejectReason:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            code, separator, detail = value.partition(":")
            return cls(code=code.strip(), detail=detail.strip() if separator else "")
        if isinstance(value, BaseModel):
            value = value.model_dump()
        return cls.model_validate(value)

    def display(self) -> str:
        """Human-readable legacy form for CLI reports and evidence artifacts."""
        return f"{self.code}: {self.detail}" if self.detail else self.code


@dataclass(frozen=True)
class ResearchSeed:
    """The ONLY person-identifying structure that leaves the box (F9.10, Tech §3).

    The closed field list is a rail: the manual inlet (MVP §5.1) deliberately collects
    more than this carries, and the seed builder narrows it. Free-text bags are excluded;
    extra context travels only as short, attributed, sourced items.
    """

    name: str
    spouse_name: str | None
    #: Town/region ONLY. A street address is a different value with its own field below.
    municipality: str
    age_band: str
    occupation_hint: str | None
    disambiguators: tuple[Disambiguator, ...] = ()
    #: A known street address, as an identity anchor (ADR-0029, issue #589). Optional and
    #: ``None`` by default; the fourth disambiguating anchor class beside municipality,
    #: employer hint and spouse name. Rendered into the prompt from 12-v2.8 onward.
    street_address: str | None = None
    birth_date: date | None = None
    birth_date_precision: BirthDatePrecision | None = None
    contact_anchors: tuple[ContactAnchor, ...] = ()
    aliases: tuple[str, ...] = ()
    attributed_context: tuple[AttributedContextItem, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "municipality", validate_municipality(self.municipality))
        if self.street_address is not None:
            normalized = " ".join(self.street_address.split())
            if not normalized:
                raise ValueError("street_address must be None or a non-empty address")
            object.__setattr__(self, "street_address", normalized)
        if self.birth_date is None and self.birth_date_precision is not None:
            raise ValueError("birth_date_precision requires a birth_date")
        if self.birth_date is not None and self.birth_date_precision is None:
            object.__setattr__(self, "birth_date_precision", BirthDatePrecision.exact)
        elif self.birth_date_precision is not None:
            object.__setattr__(
                self, "birth_date_precision", BirthDatePrecision(self.birth_date_precision)
            )
        if len(set(self.disambiguators)) != len(self.disambiguators):
            raise ValueError("research disambiguators must be unique")
        for anchor in self.contact_anchors:
            normalize_contact(anchor.kind, anchor.value)
        normalized_aliases = tuple(" ".join(alias.split()) for alias in self.aliases)
        if any(not alias for alias in normalized_aliases):
            raise ValueError("research aliases must be non-empty")
        if len({alias.casefold() for alias in normalized_aliases}) != len(normalized_aliases):
            raise ValueError("research aliases must be unique")
        object.__setattr__(self, "aliases", normalized_aliases)

    @staticmethod
    def field_names() -> tuple[str, ...]:
        return tuple(f.name for f in dataclass_fields(ResearchSeed))

    def canonical_dict(self) -> dict[str, Any]:
        """The seed as the one dict every content hash is computed over.

        ``street_address`` is omitted when unset. Seed hashes are persisted — the #235
        fixture checksums, evaluation seed-revision ``content_hash`` values — and every one
        of them was computed before ADR-0029 added the field. A seed with no address must
        therefore hash exactly as it did before, or every stored revision fails to verify
        on read. A seed *with* an address hashes differently, which is correct: it is a
        different seed.
        """
        payload = {name: getattr(self, name) for name in self.field_names()}
        payload["disambiguators"] = list(self.disambiguators)
        if payload["street_address"] is None:
            del payload["street_address"]
        if payload["birth_date"] is None:
            del payload["birth_date"]
            del payload["birth_date_precision"]
        else:
            assert self.birth_date is not None
            assert self.birth_date_precision is not None
            payload["birth_date"] = self.birth_date.isoformat()
            payload["birth_date_precision"] = self.birth_date_precision.value
        if self.contact_anchors:
            payload["contact_anchors"] = [
                {"kind": anchor.kind.value, "value": anchor.value}
                for anchor in self.contact_anchors
            ]
        else:
            del payload["contact_anchors"]
        if self.aliases:
            payload["aliases"] = list(self.aliases)
        else:
            del payload["aliases"]
        if self.attributed_context:
            payload["attributed_context"] = [
                item.model_dump(mode="json") for item in self.attributed_context
            ]
        else:
            del payload["attributed_context"]
        return payload


class ResearchTaskPayload(BaseModel):
    """The only payload shape ``LLMService.complete`` accepts for research task kinds.

    Enforced by type: dict payloads are rejected for ``research_*`` tasks (Architecture
    B.3 implementation notes), which is what keeps behavioural data out of a prompt.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    seed: ResearchSeed
    call_site: CallSite
    prompt_version: str
    max_searches: int = Field(ge=0)
    max_tokens: int = Field(gt=0)
    # ASSUMPTION(Phase 4.4): members and synthesis intentionally share one task kind and
    # output schema. This typed mode is the smallest additive discriminator that makes the
    # synthesis search-free without a second task or an untyped options bag.
    mode: Literal["standard", "panel_member", "panel_synthesis"] = "standard"


class SourceLead(BaseModel):
    """One R1 footprint lead: *where* a public footprint lives, not what it says (F3.9).

    Deliberately **not** a :class:`ResearchClaim`. A lead has no ``state`` and no
    ``confidence`` because it asserts nothing about the person — it names a place a later,
    deeper pass (or a paid append) could look. That absence is the rail: a lead can never
    resolve a slot, so triage cannot become evidence by accident, and ``none_found``
    remains a completeness statement rather than a finding (FR2, FR8).
    """

    model_config = ConfigDict(extra="forbid")

    #: The lead's URL. Blocklist-checked at the gate exactly like a claim's (F9.5).
    url: str = Field(min_length=1)
    #: What the source appears to be ("company leadership page"), never what it says.
    label: str = Field(min_length=1)
    category: ClaimCategory
    #: "YYYY-MM-DD" or the literal "undated" — the same vocabulary a claim's date uses.
    as_of: str = "undated"


class ResearchEducation(BaseModel):
    """The typed schooling a producer returns beside an education claim's sentence (#321).

    #256 shipped :class:`~mip_contracts.education.EducationRecordDetail`, the store column
    and the coverage report, and deliberately left the payload unwritten on the grounds
    that "typing the schooling is a producer judgment about institution, degree and dates
    that the mapper has a category and a sentence for and no more"
    (``Issue-256-Education-Capture-Spec.md`` §8.2 item 6). That reasoning is right and this
    model is its consequence: the judgment belongs to the producer that *read the source*,
    so this is the field the producer puts it in. The alternative — parsing an institution
    out of a claim sentence in the mapper — is the manufactured fact #256 exists to refuse,
    arriving through a regex.

    Every field is the producer's report of **what the source stated**. Nothing here is
    projected, and the one field that could be — an attendance span estimated from a
    graduation year — is refused by :class:`EducationRecordDetail` unless the producer says
    so explicitly and names the year it projected from (Ground Rule 4).

    ``identity_anchor`` is required and is the §3.2 rule in the transport: a claim whose
    source ties the schooling to nobody has no value to put here, and
    :class:`~mip_contracts.education.EducationAnchorKind` has no ``name`` member, so a bare
    alumni-list match cannot be recorded at all.
    """

    model_config = ConfigDict(extra="forbid")

    subtype: EducationRecordSubtype
    #: Exactly as the source writes it. The institution key is derived, never supplied — a
    #: hand-set key is how Harvard College quietly becomes Harvard University.
    institution_name: str = Field(min_length=1)
    #: What tied this schooling to the already-anchored person (`12` §2 rule 3).
    identity_anchor: EducationIdentityAnchor
    school_or_division: str | None = None
    degree_or_program: str | None = None
    degree_level: DegreeLevel = DegreeLevel.none_stated
    attendance_start_year: int | None = None
    attendance_end_year: int | None = None
    graduation_year: int | None = None
    date_basis: EducationDateBasis = EducationDateBasis.stated
    source_kind: EducationSourceKind = EducationSourceKind.other_public_page

    def to_detail(self) -> EducationRecordDetail:
        """Build the stored payload, deriving the institution key and the date precision.

        Raises :class:`ValueError` for a payload the #256 contract refuses — an honorary
        degree recorded at a studied level, a year outside 1900–2100, an estimated span
        with no graduation year to have been projected from. A producer error is surfaced
        rather than repaired: correcting one here would make the mapper the author of a
        statement about somebody's schooling, which is exactly the judgment this model
        exists to keep with the producer that read the page.
        """
        return education_detail(
            subtype=self.subtype,
            institution_name=self.institution_name,
            identity_anchor=self.identity_anchor,
            school_or_division=self.school_or_division,
            degree_or_program=self.degree_or_program,
            degree_level=self.degree_level,
            attendance_start_year=self.attendance_start_year,
            attendance_end_year=self.attendance_end_year,
            graduation_year=self.graduation_year,
            date_basis=self.date_basis,
            source_kind=self.source_kind,
        )


class ResearchContact(BaseModel):
    """A producer-typed contact point carried only by a contact claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ContactKind
    value: str = Field(min_length=1)
    label: str | None = Field(default=None, min_length=1, max_length=120)

    @model_validator(mode="after")
    def _recognized_contact(self) -> ResearchContact:
        normalize_contact(self.kind, self.value)
        return self


class ResearchRelationship(BaseModel):
    """A source-stated family/co-resident relationship; no prose inference is permitted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    related_person_name: str = Field(min_length=1, max_length=200)
    relationship_type: RelationshipType
    direction: Literal["subject_is", "related_is"]
    related_birth_date: date | None = None
    co_actor: bool = False


class ResearchClaim(BaseModel):
    """Mirrors ``research_claim`` (Tech §2).

    ``state`` is :class:`ResearchClaimState` — CONFIRMED or CONTRADICTED only.
    """

    model_config = ConfigDict(extra="forbid")

    claim_id: ClaimId
    run_id: RunId
    category: ClaimCategory
    state: ResearchClaimState
    claim: str
    source_url: str
    #: Optional source-supplied display title. Old runs omit it; the URL remains the source
    #: identity and audit value either way.
    source_title: str | None = Field(default=None, min_length=1, max_length=300)
    #: The source's publication date. ``None`` is legal only with ``date_status=undated``.
    source_date: date | None = None
    date_status: DateStatus
    confidence: ClaimConfidence
    anchors: list[str] = Field(default_factory=list)
    #: The signal slot the producer says this claim establishes (`12` §3, prompt 12-v1.1).
    #:
    #: A claim's ``category`` names a *family* of propositions and several slots accept the
    #: same category, so a category alone cannot say which proposition a claim established —
    #: "he was replaced as CIO in April" and "the household has children" are both
    #: life-stage. The producer knows which one it found; before this field the mapper had
    #: to guess, and guessed by whichever sibling slot happened to be empty (F3.17).
    #:
    #: Optional and defaulted so runs cached under an earlier prompt version stay readable.
    #: The mapper validates it against the inventory and never trusts it blind: a slot that
    #: does not accept the claim's category is a producer error, not a mapping instruction.
    slot: str | None = None
    #: The typed schooling this claim establishes (#321). Present only on an ``education``
    #: claim from prompt ``12-v2.4`` or later; ``None`` on every claim ever produced before
    #: it, which is what keeps a cached run readable and a remap of one byte-identical.
    #:
    #: Carried on the claim rather than resolved at parse time because the mapper — not the
    #: connector — owns whether a claim becomes a record, and because a **remap** re-reads
    #: this from the store. A payload that lived only in memory between the connector and
    #: the mapper would make the first mapping and its replay produce different records,
    #: which is the divergence class ADR-0021's idempotence property exists to exclude.
    education: ResearchEducation | None = None
    contact: ResearchContact | None = None
    family: ResearchRelationship | None = None
    #: Panel agreement. Survives quarantine so corroboration is not lost (Tech §6).
    corroborating_models: int = 0
    mapped_slot: str | None = None
    quarantine_reason: str | None = None
    #: The repeatable evidence record this claim was retained as (ADR-0021, issue #250).
    #:
    #: Mutually exclusive with ``mapped_slot`` by construction: a claim either resolved a
    #: canonical slot or was retained as evidence, never both. Optional and defaulted so
    #: every run persisted before the decision stays readable, and so a claim carrying
    #: neither remains what it always was — narrative.
    evidence_record_id: str | None = None

    @model_validator(mode="after")
    def _retained_or_mapped_never_both(self) -> ResearchClaim:
        """A record is not a second, quieter way to resolve a slot (ADR-0021)."""
        if self.evidence_record_id is not None and self.mapped_slot is not None:
            raise ValueError(
                "a claim cannot both resolve a canonical slot and be retained as a "
                "repeatable evidence record; the two layers are separate by design (#250)"
            )
        if self.evidence_record_id is not None and self.quarantine_reason is not None:
            raise ValueError(
                "a retained claim is not quarantined; carrying both states misreports the "
                "reviewer-loop ratio the quarantine reasons exist to measure"
            )
        return self

    @model_validator(mode="after")
    def _staff_notes_do_not_enter_through_research_output(self) -> ResearchClaim:
        if self.category is ClaimCategory.sourced_staff_note:
            raise ValueError("sourced staff notes enter through the attributed-note ingest path")
        return self

    @model_validator(mode="after")
    def _only_an_education_claim_types_schooling(self) -> ResearchClaim:
        """A career claim carrying an education payload is a mislabelled claim (#321).

        The payload names the institution, the degree and the anchor, and the record it
        produces attaches under ``category='education'``. A claim whose category says one
        thing and whose payload says another has no reading a consumer could trust, and the
        two would be reconciled by whichever field the reader happened to look at first.
        """
        if self.education is not None and self.category is not ClaimCategory.education:
            raise ValueError(
                f"a claim in category {self.category.value!r} carries an education payload; "
                "the typed schooling belongs to an 'education' claim and the record it "
                "produces is filed under that category (#321, #256 §2.1)"
            )
        return self

    @model_validator(mode="after")
    def _only_a_contact_claim_types_a_contact(self) -> ResearchClaim:
        if self.contact is not None and self.category is not ClaimCategory.contact:
            raise ValueError("a typed contact payload belongs only to a 'contact' claim")
        if self.category is ClaimCategory.contact and self.contact is None:
            raise ValueError("a 'contact' claim requires a typed contact payload")
        return self

    @model_validator(mode="after")
    def _only_a_family_claim_types_a_relationship(self) -> ResearchClaim:
        if self.family is not None and self.category is not ClaimCategory.family:
            raise ValueError("a typed relationship payload belongs only to a 'family' claim")
        return self

    @model_validator(mode="after")
    def _date_field_present(self) -> ResearchClaim:
        if self.source_date is None and self.date_status is DateStatus.dated:
            raise ValueError(
                "a claim declaring date_status='dated' must carry a source_date; a missing "
                "date field is a broken run and is hard-rejected at the gate (F3.18/F8.2a)"
            )
        return self


class ResearchRunRecord(BaseModel):
    """Mirrors ``research_run`` (Tech §2). Persisted for **every** run whatever its outcome:
    refusals and ambiguities are completeness information and prompt-tuning signal, not
    failures to discard.

    ``RETRIEVAL`` records are promotion artifacts produced by Parallel, not model-routed
    research calls: they carry no ``model`` and require a non-empty ``gateway`` provenance
    label. They still use the ordinary run/claim ledger so later review and evidence rails
    do not become a parallel pipeline (issue #525 §10).
    """

    model_config = ConfigDict(extra="forbid")

    run_id: RunId
    #: Evaluation ownership is optional so ordinary production research stays unchanged.
    evaluation_run_id: EvaluationRunId | None = None
    #: Person research binds to a household; entity-name R3 binds to a deed instead.
    household_id: HouseholdId | None = None
    deed_id: DeedId | None = None
    #: #283 attributes non-R3 research to the permitted profile without changing the
    #: household ownership of historical rows.  Both remain absent on R3.
    profile_id: ProfileId | None = None
    person_id: PersonId | None = None
    call_site: CallSite
    prompt_version: str
    #: The producing model is provenance, not metadata (FR7, Core rail 4).
    model: ModelRef | None = None
    gateway: str | None = None
    search_engine: str | None = None
    identity_status: IdentityStatus | None = None
    identity_anchors_used: list[str] = Field(default_factory=list)
    #: Populated only when AMBIGUOUS (F3.12).
    ambiguous_candidates: list[str] = Field(default_factory=list)
    footprint_verdict: FootprintVerdict | None = None
    #: R1's other half: where the footprint lives (F3.9). Empty for every other call site,
    #: and empty by construction on a ``none_found`` verdict.
    source_leads: list[SourceLead] = Field(default_factory=list)
    outcome: RunOutcome
    #: Populated only for newly exhausted routing chains. Legacy exhausted rows carry
    #: ``None`` and retain refusal-style cache behavior.
    exhaustion_cause: ExhaustionCause | None = None
    searches_used: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    truncation_axis: Literal["search", "token"] | None = None
    truncation_mode: Literal["truncated_at_bound", "overran_bound"] | None = None
    cost: Money = Money(0)
    claims: list[ResearchClaim] = Field(default_factory=list)
    claims_returned: int = 0
    claims_mapped: int = 0
    review_state: ReviewState = ReviewState.pending
    review_reasons: list[PersistedRejectReason] = Field(default_factory=list)
    run_kind: RunKind = RunKind.single
    parent_run_id: RunId | None = None
    #: (subject, call_site, prompt_version, chain_id, window) — household for person
    #: research and deed for R3; always the ROUTING CHAIN's identity, never the realised
    #: model (Tech §2).
    cache_key: str
    narrative: str = ""
    unknowns: list[str] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    sources_checked_but_empty: list[str] = Field(default_factory=list)
    #: Set when ``outcome`` is ``refused``; operational, never evidential (F3.13).
    refusal_reason: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @field_validator("review_reasons", mode="before")
    @classmethod
    def _structured_review_reasons(cls, value: Any) -> list[PersistedRejectReason]:
        return [PersistedRejectReason.from_value(reason) for reason in (value or [])]

    @model_validator(mode="after")
    def _identity_shape(self) -> ResearchRunRecord:
        if self.outcome is not RunOutcome.exhausted and self.exhaustion_cause is not None:
            raise ValueError("exhaustion_cause is populated only when outcome='exhausted'")
        if self.outcome is RunOutcome.truncated:
            # Both absent is a readable legacy row. Every newly produced run supplies
            # both; a half-populated explanation is never valid.
            if (self.truncation_axis is None) is not (self.truncation_mode is None):
                raise ValueError("truncation_axis and truncation_mode must be recorded together")
        elif self.truncation_axis is not None or self.truncation_mode is not None:
            raise ValueError("truncation details are populated only when outcome='truncated'")
        if self.call_site is CallSite.RETRIEVAL and (self.model is not None or not self.gateway):
            raise ValueError("RETRIEVAL runs require model=None and non-empty gateway provenance")
        if self.call_site is CallSite.R3:
            if self.deed_id is None or self.household_id is not None:
                raise ValueError("R3 runs require deed_id and must not carry household identity")
            if self.identity_status is not None:
                raise ValueError("R3 runs have no person identity_status")
            if self.identity_anchors_used or self.ambiguous_candidates:
                raise ValueError("R3 runs must not carry person identity fields")
            if self.footprint_verdict is not None or self.source_leads:
                raise ValueError("R3 runs must not carry person footprint fields")
            if self.claims or self.claims_returned or self.claims_mapped:
                raise ValueError("R3 hypotheses are zero-claim audit runs")
            if self.profile_id is not None or self.person_id is not None:
                raise ValueError("R3 runs cannot carry a person profile")
            return self
        if self.household_id is None or self.deed_id is not None:
            raise ValueError("non-R3 runs require household_id and must not carry deed_id")
        if (self.profile_id is None) is not (self.person_id is None):
            raise ValueError("profiled research runs carry both profile_id and person_id")
        if self.identity_status is None:
            raise ValueError("non-R3 runs require person identity_status")
        if self.identity_status is IdentityStatus.AMBIGUOUS and not self.ambiguous_candidates:
            raise ValueError(
                "AMBIGUOUS runs must record the candidate identities for the operator (F3.12)"
            )
        if self.identity_status is not IdentityStatus.AMBIGUOUS and self.ambiguous_candidates:
            raise ValueError("ambiguous_candidates is populated only when AMBIGUOUS (Tech §2)")
        return self

    # NOTE: "a claim recorded while identity_status != CONFIRMED" is deliberately NOT
    # validated here. It is a hard reject at the *gate* (F8.2a / `12` §4), which is where
    # the spec puts it — and the golden adversarial fixtures need to be able to express it.


class MappingReport(BaseModel):
    """Result of ``research.map_passed_run`` — exposed for backtest/audit."""

    model_config = ConfigDict(extra="forbid")

    run_id: RunId
    claims_returned: int
    claims_mapped: int
    quarantined: list[tuple[ClaimId, str]] = Field(default_factory=list)
    slots_resolved: list[str] = Field(default_factory=list)
    #: ``(claim_id, evidence_record_id)`` for claims retained rather than quarantined
    #: (ADR-0021). Reported separately from ``claims_mapped`` on purpose: these resolved
    #: nothing, and folding them into the mapped count would make the reviewer loop read a
    #: retention improvement as a mapping improvement.
    evidence_attached: list[tuple[ClaimId, str]] = Field(default_factory=list)


class EntityHypothesis(BaseModel):
    """R3 output — generate only, never confirm (F3.8, Core rail 3).

    Deliberately has **no** claim, source, state or confidence field: a hypothesis
    structurally cannot become evidence. Corroborate-or-drop lives in
    ``entity_resolution``; a hypothesis is never downgraded to Probable.
    """

    model_config = ConfigDict(extra="forbid")

    entity_name: str = Field(min_length=1)
    hypothesized_link: str = Field(min_length=1)
    rationale: str = Field(min_length=1)


class EntityHypothesisPayload(BaseModel):
    """The narrow R3 request shape.

    R3 is intentionally not a :class:`ResearchTaskPayload`: a deed grantee is an entity,
    not a person, and manufacturing a six-field person seed would weaken the type rail that
    keeps person research inputs narrow (F9.10).
    """

    model_config = ConfigDict(extra="forbid")

    entity_name: str = Field(min_length=1)
    call_site: Literal[CallSite.R3] = CallSite.R3
    prompt_version: str
    max_searches: Literal[0] = 0
    max_tokens: int = Field(gt=0)


class EntityHypothesesOutput(BaseModel):
    """The model-facing R3 envelope around a list of non-evidential hypotheses."""

    model_config = ConfigDict(extra="forbid")

    hypotheses: list[EntityHypothesis] = Field(default_factory=list)


@runtime_checkable
class ResearchConnector(Protocol):
    """Frozen verbatim from Tech §3 — deliberately **not** a ``Connector``.

    Forcing the research pass into the field-fetch interface is how the never-ABSENT rule
    gets lost: it has no ``cost_per_call`` (cost is measured after the fact), it returns
    claims rather than fields, and its ``completeness`` is a constant.
    """

    tier: Literal["research"]
    call_site: CallSite
    #: CONSTANT. Never "complete" (FR8, F3.11).
    completeness: Literal["unestablished"]
    max_searches: int
    max_tokens: int
    #: One attempt each; refusal advances the chain, never retry-hammer (F3.13).
    routing_chain: list[ModelRef]

    def research(self, seed: ResearchSeed, ttl_window: str) -> ResearchRunRecord:
        """Returns a persisted run record — never raw model text."""
        ...


@runtime_checkable
class ResearchService(Protocol):
    """The ``research`` component's public interface (Architecture B.8)."""

    def research(
        self, seed: ResearchSeed, call_site: CallSite, ttl_window: str
    ) -> ResearchRunRecord: ...

    def map_passed_run(self, run_id: RunId) -> MappingReport: ...

    def hypothesize_entities(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]: ...

    def sweep(self, folio_anchors: list[Any]) -> ResearchRunRecord: ...


# --------------------------------------------------------------------------------------
# The `12` §4 output shape, as pydantic. The authoritative artefact is the frozen JSON
# Schema in ``mip_contracts.schemas``; this mirror is what ``llm.complete`` validates into.
# --------------------------------------------------------------------------------------


class ResearchOutputClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: ClaimCategory
    state: ResearchClaimState
    claim: str
    source_url: str
    #: Optional source-supplied display title. Additive so cached outputs from older prompt
    #: versions remain valid while newer providers can preserve an authoritative page title.
    source_title: str | None = Field(default=None, min_length=1, max_length=300)
    #: "YYYY-MM-DD" or the literal "undated" (`12` §4). A *missing* field is a broken run.
    source_date: str
    confidence: ClaimConfidence
    anchors: list[str] = Field(default_factory=list)
    #: The slot this claim establishes (prompt 12-v1.1). Optional on the wire so a run
    #: cached under 12-v1 still parses; the mapper decides what an absent one means.
    slot: str | None = None
    #: The typed schooling this claim establishes (prompt 12-v2.4, issue #321). Optional on
    #: the wire for the same reason ``slot`` is: every run cached under an earlier prompt
    #: version still parses, and the mapper decides what an absent one means — which is
    #: exactly what it meant before this field existed, a category-level record and no
    #: payload.
    education: ResearchEducation | None = None
    contact: ResearchContact | None = None
    family: ResearchRelationship | None = None

    @model_validator(mode="after")
    def _staff_notes_do_not_enter_through_model_output(self) -> ResearchOutputClaim:
        if self.category is ClaimCategory.sourced_staff_note:
            raise ValueError("sourced staff notes are not research-provider output")
        return self

    @model_validator(mode="after")
    def _only_an_education_claim_types_schooling(self) -> ResearchOutputClaim:
        """The wire half of :meth:`ResearchClaim._only_an_education_claim_types_schooling`.

        Checked here as well as on the persisted claim because this is the boundary a
        provider's reply crosses, and a rail that only holds one layer in is a rail the
        transport can be trusted to have already satisfied — which is how a producer's
        mislabelling becomes the system's fact.
        """
        if self.education is not None and self.category is not ClaimCategory.education:
            raise ValueError(
                f"a claim in category {self.category.value!r} carries an education payload; "
                "the typed schooling belongs to an 'education' claim (#321, #256 §2.1)"
            )
        return self

    @model_validator(mode="after")
    def _only_a_contact_claim_types_a_contact(self) -> ResearchOutputClaim:
        if self.contact is not None and self.category is not ClaimCategory.contact:
            raise ValueError("a typed contact payload belongs only to a 'contact' claim")
        if self.category is ClaimCategory.contact and self.contact is None:
            raise ValueError("a 'contact' claim requires a typed contact payload")
        return self

    @model_validator(mode="after")
    def _only_a_family_claim_types_a_relationship(self) -> ResearchOutputClaim:
        if self.family is not None and self.category is not ClaimCategory.family:
            raise ValueError("a typed relationship payload belongs only to a 'family' claim")
        return self


class ResearchOutput(BaseModel):
    """The model-facing output contract from `12` §4."""

    model_config = ConfigDict(extra="forbid")

    identity_status: IdentityStatus
    identity_anchors_used: list[str] = Field(default_factory=list)
    ambiguous_candidates: list[str] = Field(default_factory=list)
    claims: list[ResearchOutputClaim] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    sources_checked_but_empty: list[str] = Field(default_factory=list)
    narrative: str = ""


class FootprintTriageOutput(ResearchOutput):
    """The R1 output contract (F3.9) — the `12` §4 shape plus a verdict and its leads.

    Three rails live in the validator below rather than in prose, because R1 is the cheap
    pass that runs on everything and is therefore the one most likely to be trusted
    carelessly:

    * **AMBIGUOUS identity ⇒ ``ambiguous`` verdict and nothing recorded.** Not a claim, not
      even a lead: a lead attached to an unidentified person is the blended profile
      arriving by a side door (FR9, F3.12).
    * **NOT_FOUND identity ⇒ ``none_found``, and ``none_found`` carries no leads.** It is a
      statement about the public web, and it routes Stage-2 dollars toward identity and
      property appends — never a negative signal about the household (FR2, FR8).
    * **A ``substantial`` or ``thin`` verdict must name at least one lead.** A verdict with
      nowhere to point has routed nothing, which is the whole job.
    """

    model_config = ConfigDict(extra="forbid")

    footprint_verdict: FootprintVerdict
    source_leads: list[SourceLead] = Field(default_factory=list)

    @model_validator(mode="after")
    def _verdict_agrees_with_identity(self) -> FootprintTriageOutput:
        verdict, identity = self.footprint_verdict, self.identity_status
        if identity is IdentityStatus.AMBIGUOUS or verdict is FootprintVerdict.ambiguous:
            if (
                identity is not IdentityStatus.AMBIGUOUS
                or verdict is not FootprintVerdict.ambiguous
            ):
                raise ValueError(
                    "an 'ambiguous' footprint verdict and identity_status=AMBIGUOUS are the "
                    "same statement and must arrive together (F3.12)"
                )
            if self.source_leads or self.claims:
                raise ValueError(
                    "an AMBIGUOUS triage records nothing — not a claim and not a lead; a "
                    "lead attached to an unidentified person is a blended profile (FR9)"
                )
            return self
        if identity is IdentityStatus.NOT_FOUND or verdict is FootprintVerdict.none_found:
            if (
                identity is not IdentityStatus.NOT_FOUND
                or verdict is not FootprintVerdict.none_found
            ):
                raise ValueError(
                    "identity_status=NOT_FOUND and footprint_verdict='none_found' are the "
                    "same statement about the public web and must arrive together (FR8)"
                )
            if self.source_leads:
                raise ValueError(
                    "'none_found' with source leads is a contradiction: the verdict says "
                    "there was nowhere to point"
                )
            return self
        if not self.source_leads:
            raise ValueError(
                f"a {verdict.value!r} verdict must name at least one source lead — a "
                "verdict with nowhere to point routes nothing (F3.9)"
            )
        return self


#: Prefix of the ADR-0017 standing re-sweep window token. It replaces the bare literal
#: ``"current"`` the standing R1/R2 path used to pass as its TTL window: ``current`` never
#: expired and never said what cadence it stood for, so the intended 180-day sweep was
#: invisible in both the cache key and the run evidence.
STANDING_REFRESH_WINDOW_PREFIX = "standing"


def standing_refresh_window(refresh_days: int) -> str:
    """The cache-key window token for a standing re-sweep of ``refresh_days`` days.

    Putting the policy in the token makes the cadence auditable and makes a policy change
    invalidate exactly the window it replaced — while leaving the prompt-version and
    routing-chain dimensions of the key untouched, so those still invalidate on their own.
    """
    if refresh_days <= 0:
        raise ValueError("a standing research refresh window is a positive number of days")
    return f"{STANDING_REFRESH_WINDOW_PREFIX}-{refresh_days}d"


def standing_refresh_days(window: str) -> int | None:
    """Read the window back, or ``None`` for a window that declares no refresh policy.

    R4's rolling window, evaluation replicate generations and bench fixtures all pass
    tokens that mean something else; those are left exactly as they were.
    """
    prefix = f"{STANDING_REFRESH_WINDOW_PREFIX}-"
    if not window.startswith(prefix) or not window.endswith("d"):
        return None
    digits = window[len(prefix) : -1]
    if not digits.isdigit() or int(digits) <= 0:
        return None
    return int(digits)


__all__ = [
    "AttributedContextItem",
    "AttributedContextKind",
    "ExhaustionCause",
    "RESEARCH_COMPLETENESS",
    "STANDING_REFRESH_WINDOW_PREFIX",
    "EntityHypothesis",
    "EntityHypothesesOutput",
    "EntityHypothesisPayload",
    "FootprintTriageOutput",
    "MappingReport",
    "PersistedRejectReason",
    "ResearchClaim",
    "ResearchContact",
    "ResearchConnector",
    "ResearchEducation",
    "ResearchOutput",
    "ResearchOutputClaim",
    "ResearchRelationship",
    "ResearchRunRecord",
    "ResearchSeed",
    "ResearchService",
    "ResearchTaskPayload",
    "SourceLead",
    "standing_refresh_days",
    "standing_refresh_window",
]
