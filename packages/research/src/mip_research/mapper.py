"""The claim→slot mapper — the quarantine rule (F3.17).

A research claim becomes scored evidence only if **all four** hold:

1. identity CONFIRMED;
2. source URL present;
3. category maps to a defined slot;
4. a source date is present **or** the claim is explicitly marked ``undated``.

(Domain-based exclusion is absent; any syntactically valid source domain flows when content
privacy, identity, and date rails pass per #465.)

Claims failing any test remain narrative the dossier may quote *with attribution*, never
evidence that moves a score. Each condition is a separately named pure function below, so
the mapper, the tests and (later) the bench all read the same four rules rather than three
paraphrases of them.

A claim that satisfies all four and still finds its canonical slot answered is **not** a
failure. Since ADR-0021 it is retained as a repeatable evidence record attached to the
household and the claim's category: it resolves no slot, moves no score, and leaves the
standing judgment untouched, but it is structured, sourced and readable rather than
quarantined narrative (#250, #258).

Two further properties this module owns:

* **Nothing here can produce ABSENT.** The only states a claim carries are CONFIRMED and
  CONTRADICTED, and the mapping is state-preserving. A claim that finds nothing does not
  exist; a category that finds nothing leaves its slot UNKNOWN and lowers completeness
  (FR8, Core rail 1).
* **Corroboration is counted, not merged** (Tech §2). A second, independent run landing the
  same claim from the same URL increments ``corroborating_runs`` on the existing fact
  rather than writing a second row.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

from mip_contracts.birth_date import BirthDatePrecision, LifeStageRecordDetail
from mip_contracts.confidence import PropositionClass, proposition_class_for
from mip_contracts.config import AppConfig
from mip_contracts.contact import ContactRecordDetail, normalize_contact
from mip_contracts.domain import Fact, FactHalf, HouseholdSnapshot, NewFact, Slot
from mip_contracts.education import EducationRecordDetail
from mip_contracts.education_projection import profile_attachment_refusal
from mip_contracts.enums import (
    NON_SLOT_CLAIM_CATEGORIES,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    ResolvedBy,
    SlotState,
    SourceKind,
)
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceSubjectAttribution,
    new_evidence_record,
)
from mip_contracts.evidence_admission import (
    ADMISSION_STANDARD_V1,
    CHECK_CLAIM_NAMES_SUBJECT,
    AdmissionStandard,
    EvidenceAdmissionRequest,
    EvidenceLayer,
)
from mip_contracts.evidence_admission import (
    decide as decide_admission,
)
from mip_contracts.first_party import AgeEligibility
from mip_contracts.ids import ClaimId, FactId, HouseholdId, PersonId, RunId
from mip_contracts.name_forms import (
    NameForm,
    attested_forms,
    candidate_forms_in_text,
    forms_identify,
    parse_name,
)
from mip_contracts.person_profile import PersonProfile, SlotRef
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipType,
    ResearchRelationshipFact,
    research_relationship_id,
)
from mip_contracts.relationships import (
    content_equal as relationship_content_equal,
)
from mip_contracts.research import MappingReport, ResearchClaim, ResearchRunRecord
from mip_contracts.seed_identity import select_research_person
from mip_contracts.slot_semantics import (
    SEMANTIC_RULE_VERSION,
    ClaimRemapRecord,
    RemapBasis,
    semantic_slot_for,
)
from mip_contracts.slots import SlotSpec

#: Why a claim did not become evidence. A stable vocabulary: the reviewer loop tunes
#: against these strings, and the dossier's "what we don't know" reads them back (F8.6).
QUARANTINE_REASONS: dict[str, str] = {
    "identity_not_confirmed": (
        "The run's identity was not CONFIRMED. Ambiguity writes nothing (FR9, F3.12)."
    ),
    "run_outcome_not_evidential": (
        "The run refused or exhausted its chain. A refusal is operational, never a "
        "finding about the person (F3.13)."
    ),
    "gate_rejected_run": "The research review gate rejected the run (F8.2a).",
    "claim_missing_source_url": "A claim you cannot source does not get recorded (`12` §2 rule 4).",
    "claim_missing_date_field": (
        "The claim carried no usable date field — distinct from an explicitly 'undated' "
        "source, which is admitted at capped confidence (F3.18)."
    ),
    "source_url_blocklisted": (
        "The source domain was on the legacy no-scrape blocklist (retired per #465). "
        "Retained for historical record readability; current execution paths cannot emit this reason."
    ),
    "category_maps_to_no_slot": (
        "The claim's category maps to no slot in the inventory; it stays narrative."
    ),
    "contact_detail_present": (
        "Retained for rows written before #616; current execution paths cannot emit this reason."
    ),
    "composite_claim_requires_multiple_sources": (
        "The claim combines propositions established by different sources, but the claim "
        "contract can bind only one URL. It stays out of evidence until each proposition "
        "has its own source-bound claim."
    ),
    "no_open_slot_for_category": (
        "Every slot this category could resolve is already resolved to a conflicting "
        "state. Retained for rows written before ADR-0021: since that decision the mapper "
        "attaches such a claim as a repeatable evidence record instead of quarantining it "
        "(#250). The canonical judgment is still never overwritten."
    ),
    "category_ambiguous_without_slot": (
        "The claim named no slot and its category maps to several, so which proposition it "
        "established is unknown. The mapper does not pick by availability — that is how a "
        "career fact once resolved 'household has children' (F3.17)."
    ),
    "named_slot_rejects_category": (
        "The claim named a slot whose declared categories do not include this claim's "
        "category. A producer that mislabelled its slot is not corrected to a sibling; the "
        "claim stays narrative."
    ),
    "named_slot_not_in_inventory": (
        "The claim named a slot that does not exist in the inventory. Slots are config; a "
        "producer may name one, never invent one."
    ),
    "named_slot_semantic_mismatch": (
        "The claim named a structurally compatible slot but did not state that slot's "
        "proposition. A producer's slot label cannot substitute for evidence."
    ),
    "education_payload_not_constructible": (
        "The claim carried a typed education payload the #256 contract refuses — an "
        "honorary degree recorded at a studied level, a year outside 1900–2100, an "
        "estimated attendance span with no graduation year to have been projected from. "
        "The mapper does not repair it: correcting a producer's payload here would make "
        "this module the author of a statement about somebody's schooling, exactly as "
        "`named_slot_rejects_category` refuses to correct a mislabelled slot to a sibling. "
        "The reason is countable, which is what keeps a typing failure distinguishable "
        "from a subject whose education the web never published (#321)."
    ),
}

_HOUSEHOLD_CHILDREN_EVIDENCE = re.compile(
    r"(?:\b(?:has|have|had|raising|raise|parent(?:s|ed|ing)?|mother|father)\b"
    r".{0,50}\b(?:child|children|son|daughter)\b)"
    r"|(?:\b(?:child|children|son|daughter)\b.{0,50}"
    r"\b(?:of|with|parent|mother|father|household|family)\b)"
    r"|(?:\b(?:is|are|was|were)\s+(?:a\s+)?parents?\b)"
    r"|(?:\byoung family\b)",
    re.IGNORECASE,
)
_SUBJECT_LINEAGE_EVIDENCE = re.compile(
    r"\b(?:identif(?:y|ies|ied)|describ(?:e|es|ed)|list(?:s|ed)|nam(?:e|es|ed))\s+"
    r"(?:him|her|them|[A-Z][\w'’.-]+"
    r"(?:\s+[A-Z][\w'’.-]+){0,3})\s+as\s+(?:an?\s+|the\s+)?"
    r"(?:child|daughter|son|stepdaughter|stepson)\s+of\b|"
    r"\b(?:the\s+subject|the\s+prospect|he|she)\s+(?:is|was)\s+"
    r"(?:an?\s+|the\s+)?(?:child|daughter|son|stepdaughter|stepson)\s+of\b",
    re.IGNORECASE,
)
_EXPLICIT_HOUSEHOLD_SUBJECT = re.compile(r"\b(?:the\s+)?(?:subject|prospect|household)\b", re.I)
_EXPLICIT_ORGANIZATION_SUBJECT = re.compile(
    r"^(?:the\s+)?(?:[A-Z][\w'’&.-]*\s+){0,5}"
    r"(?:Foundation|Partners|Capital|LLC|Inc\.?|Corp\.?|Corporation|Company|Firm)\b|"
    r"^(?:the\s+)?[^.;:]{0,80}\bfamily(?:\s+foundation)?\b",
)
_EXPLICIT_SINGLE_TOKEN_ACTOR = re.compile(
    r"^(?:the\s+)?[A-Z][\w'’&.-]*\s+"
    r"(?:announced|reported|launched|incorporated|acquired)\b"
)
_EXPLICIT_NAMED_ACTOR = re.compile(
    r"^(?:[A-Z][\w'’.-]+\s+){1,3}[A-Z][\w'’.-]+\s+"
    r"(?:founded|joined|owns?|owned|led|leads?|acquired|announced|reported|serves?|"
    r"was\s+replaced)\b|"
    r"\b(?:lists?|listed|identifies?|identified|names?|named|describes?|described)\s+"
    r"[A-Z][\w'’.-]+(?:\s+(?:and\s+)?[A-Z][\w'’.-]+){0,5}\b"
)

#: A capitalised name word. Deliberately the same shape the actor patterns above use.
_NAME_WORD = r"[A-Z][\w'’.-]*"

#: Two names joined by ``and`` — "Frederick and Nell Osgood", "Osgood Frederick and
#: Osgood Nell", "Phil Thornbury and his wife Tess". Only the two coordinated phrases are
#: captured; whether the coordination is a *joint instrument or act* is decided separately
#: by :data:`_JOINT_ACTOR_CUE`, so this pattern alone widens nothing.
_COORDINATED_NAMED_PARTIES = re.compile(
    rf"(?<![\w'’.-])((?:{_NAME_WORD}\s+){{0,3}}{_NAME_WORD})"
    rf",?\s+and\s+(?P<relational>(?:his|her|their)\s+(?:wife|husband|spouse)\s+)?"
    rf"((?:{_NAME_WORD}\s+){{0,3}}{_NAME_WORD})(?![\w'’.-])"
)

#: The co-actor cue that turns a coordination into a joint instrument or joint act
#: (ADR-0022 §3): a deed or assessment roll listing both names on one parcel, a joint gift
#: or joint honour naming both. Enumerated rather than a bare ``co-\w+`` so a new reading
#: has to be added on purpose.
_JOINT_ACTOR_CUE = re.compile(
    r"\bco[-\s]?(?:owner|owned|chair|chaired|chairmen|chairwomen|host|founder|trustee|"
    r"donor|grantor|grantee|signator(?:y|ies))s?\b|"
    r"\bjoint(?:ly)?(?:\s+(?:own(?:ed|ers?|ership)|held|holders?|tenants?))?\b|"
    r"\bowners?\s+of\b|\bhusband\s+and\s+wife\b",
    re.IGNORECASE,
)

#: How far either side of the coordination the cue may sit. A sentence is one instrument;
#: this is not a search of the whole claim.
_JOINT_CUE_WINDOW = 64

#: Claim confidence → the numeric confidence carried onto the fact. The store caps anything
#: resting on an undated source separately (F3.18), so this map stays a plain translation.
CONFIDENCE_VALUES: dict[ClaimConfidence, float] = {
    ClaimConfidence.high: 0.9,
    ClaimConfidence.medium: 0.7,
    ClaimConfidence.low: 0.5,
}

#: Slot states a research claim may resolve. ABSENT is absent, and there is no branch that
#: could reach it (FR8).
CLAIM_STATE_TO_SLOT_STATE: dict[ResearchClaimState, SlotState] = {
    ResearchClaimState.CONFIRMED: SlotState.CONFIRMED,
    ResearchClaimState.CONTRADICTED: SlotState.CONTRADICTED,
}

# --------------------------------------------------------------------------------------
# The five F3.17 conditions, one named function each
# --------------------------------------------------------------------------------------


def check_identity_confirmed(run: ResearchRunRecord) -> str | None:
    """Condition 1. Branch on ``outcome`` **before** ``identity_status``: a refused run
    carries a NOT_FOUND-shaped payload that is not a finding about anyone."""
    if run.outcome.value in {"refused", "exhausted", "error"}:
        return "run_outcome_not_evidential"
    if run.identity_status is not IdentityStatus.CONFIRMED:
        return "identity_not_confirmed"
    return None


def check_source_url_present(claim: ResearchClaim) -> str | None:
    """Condition 2."""
    return None if claim.source_url.strip() else "claim_missing_source_url"


def check_category_maps_to_slot(claim: ResearchClaim, inventory: Sequence[SlotSpec]) -> str | None:
    """Condition 3.

    A category in :data:`~mip_contracts.enums.NON_SLOT_CLAIM_CATEGORIES` is exempt, and the
    exemption is not a relaxation: issue #256's ``education`` maps to no slot **by design**,
    so "this category maps to no slot" is a true statement about the inventory and a false
    statement about the claim. Quarantining it here would discard sourced evidence for
    conforming to the design — the Issue #239 failure mode, arriving through the condition
    that exists to catch a producer's mistake. Such a claim is retained as an evidence
    record instead, under ``category_has_no_canonical_slot`` (#256 §2.1).
    """
    if claim.category in NON_SLOT_CLAIM_CATEGORIES:
        return None
    return None if candidate_slots(claim.category, inventory) else "category_maps_to_no_slot"


def check_non_slot_category_names_no_slot(claim: ResearchClaim) -> str | None:
    """A claim in a no-slot category may not name one (#256 §2.1).

    The producer prompt tells the model to omit ``slot`` when nothing matches, and the
    education target has nothing to match by construction. A claim that names one anyway
    has named a slot whose proposition education does not establish, which is precisely
    what ``named_slot_semantic_mismatch`` means — so it is refused there rather than
    silently stripped, because stripping it would hide a producer defect the reviewer loop
    is meant to see.
    """
    if claim.category in NON_SLOT_CLAIM_CATEGORIES and (claim.slot or "").strip():
        return "named_slot_semantic_mismatch"
    return None


def check_domain_not_blocklisted(claim: ResearchClaim, blocklist: Iterable[str] = ()) -> str | None:
    """Historical condition 4 retired per #465 (2026-08-29). Always returns None."""
    return None


def check_date_present_or_undated(claim: ResearchClaim) -> str | None:
    """Condition 5. ``undated`` is an admitted state; a missing date field is a broken
    run (F3.18)."""
    if claim.quarantine_reason == "claim_missing_date_field":
        return "claim_missing_date_field"
    if claim.date_status is DateStatus.dated and claim.source_date is None:
        return "claim_missing_date_field"
    return None


NameInput = str | NameForm


def _as_name_forms(names: Sequence[NameInput]) -> tuple[NameForm, ...]:
    """Normalize legacy string callers while preserving already-attested forms."""

    return tuple(
        form
        for name in names
        for form in ((name,) if isinstance(name, NameForm) else attested_forms(name, ()))
    )


def _same_name_form(left: NameForm, right: NameForm) -> bool:
    """Whether two records assert the same complete normalized identity form."""

    return (
        left.comparable,
        left.surname,
        left.initials,
        left.suffix,
    ) == (
        right.comparable,
        right.surname,
        right.initials,
        right.suffix,
    )


def _party_matches_subject(
    party: NameForm,
    subjects: Sequence[NameForm],
    *,
    namesakes: Sequence[NameForm] = (),
) -> bool:
    """Match safely, preferring a known relative's full tokens over a subject prefix."""

    if not forms_identify(party, subjects, namesakes=namesakes):
        return False

    def same_tokens(form: NameForm) -> bool:
        return party.surname == form.surname and set(party.comparable) == set(form.comparable)

    exact_subject = any(
        same_tokens(form) and forms_identify(party, (form,), namesakes=namesakes)
        for form in subjects
    )
    exact_relative = any(
        same_tokens(form) and forms_identify(party, (form,), namesakes=subjects)
        for form in namesakes
    )
    # Carl/Carla is an allowed bounded prefix only when it does not identify
    # a different known person. The same rule applies inside joint instruments.
    return exact_subject or not exact_relative


def _joint_actor_identifies_subject(
    text: str,
    subject_names: Sequence[NameInput],
    *,
    namesakes: Sequence[NameInput] = (),
) -> bool:
    """Does a joint-instrument sentence name the subject *alongside* someone else?

    ADR-0021 §7 and ADR-0022 §3. A municipal deed or assessment roll listing the subject
    and their spouse as co-owners of one parcel is evidence of *the subject's* tie to that
    place: the couple's names on the roll do not make it someone else's. The slot it
    resolves is grounded on the subject's own presence on the instrument, never on the
    spouse's — so the subject's own name must still match, under the ordinary rules, as
    one of the coordinated parties. A sentence naming only relatives never passes here.

    Span-scoped, following the ``(?![-\\s]in[-\\s]law)`` precedent: the widening applies
    only inside a coordination that carries a joint-actor cue within
    :data:`_JOINT_CUE_WINDOW` characters, and it reads nothing else in the claim.
    """
    subjects = _as_name_forms(subject_names)
    other_forms = _as_name_forms(namesakes)
    if not subjects:
        return False
    for match in _COORDINATED_NAMED_PARTIES.finditer(text):
        window = text[max(0, match.start() - _JOINT_CUE_WINDOW) : match.end() + _JOINT_CUE_WINDOW]
        if not (match.group("relational") or _JOINT_ACTOR_CUE.search(window)):
            continue
        left_text, right_text = match.group(1), match.group(3)
        parties: list[NameForm] = []
        for subject in subjects:
            parties.extend(candidate_forms_in_text(left_text, subject.surname))
            parties.extend(candidate_forms_in_text(right_text, subject.surname))
            # "Frederick and Nell Osgood" / "Nell Osgood and her husband Frederick" —
            # distribute the present surname onto a one-token partner. Parsing the
            # constructed natural-order form keeps suffixes and initials in the shared
            # contract rather than rebuilding a second tokenizer here.
            for one_token, named_party in ((left_text, right_text), (right_text, left_text)):
                if not re.fullmatch(_NAME_WORD, one_token.strip()):
                    continue
                if not tuple(candidate_forms_in_text(named_party, subject.surname)):
                    continue
                distributed = parse_name(f"{one_token.strip()} {subject.surname}")
                if distributed is not None:
                    parties.append(distributed)
        for party in parties:
            if _party_matches_subject(party, subjects, namesakes=other_forms):
                return True
    return False


def _text_names_person(
    identity_text: str,
    names: Sequence[NameInput],
    *,
    namesakes: Sequence[NameInput] = (),
) -> bool:
    """Does the claim text name one of ``names`` as itself, under the single-name rules?

    Extracted verbatim from ``identifies_subject()`` so the same walk can be run over the
    subject's own names and over a relative's names separately (issue #280). Nothing about
    how a name matches changed when it was lifted out; what changed is *which* set of names
    the caller may ask about.
    """
    normalized = identity_text.casefold()
    forms = _as_name_forms(names)
    other_forms = _as_name_forms(namesakes)
    candidates_by_surname: dict[str, tuple[NameForm, ...]] = {}

    def candidates(surname: str) -> tuple[NameForm, ...]:
        if surname not in candidates_by_surname:
            candidates_by_surname[surname] = tuple(candidate_forms_in_text(normalized, surname))
        return candidates_by_surname[surname]

    for form in forms:
        # Retain the bounded exact-phrase search as a fast path, but validate the text's
        # complete candidate window through name_forms. A raw regex hit on "John Smith"
        # inside "John Smith Sr." would otherwise bypass the Jr/Sr namesake guard, and a
        # bare attested alias must never match without its inherited surname.
        source_form = parse_name(form.source)
        normalized_name = " ".join(form.source.casefold().split()) if source_form else ""
        if (
            normalized_name
            and re.search(
                rf"(?<![\w'’.-]){re.escape(normalized_name)}" rf"(?:['’]s\b|(?![\w'’.-]))",
                normalized,
            )
            and any(
                _party_matches_subject(candidate, forms, namesakes=other_forms)
                for candidate in candidates(form.surname)
            )
        ):
            return True
    for surname in dict.fromkeys(form.surname for form in forms):
        for candidate in candidates(surname):
            if _party_matches_subject(candidate, forms, namesakes=other_forms):
                return True
    return False


#: A subject-specific slot named by a claim that identifies a *relative* — the spouse, or
#: another person on the household record — and never the subject. Not a quarantine reason:
#: :func:`plan_mapping` routes it to the ADR-0021 retention path, because the claim is real,
#: sourced evidence about someone the household contains. It simply is not the subject's,
#: and ADR-0022 §2/§7 forbid it from resolving the subject's capacity, liquidity, exec or
#: property slots (issue #280).
RELATIVE_NOT_SUBJECT = "named_slot_identifies_relative_not_subject"

#: Prompt versions whose producers are asked to name the actor a claim is about, and under
#: which :func:`check_named_slot_semantics` therefore requires a subject-specific slot to
#: identify the subject (issue #280).
#:
#: A **set, named here, rather than a literal at the call site**. The rail is version-gated,
#: so every prompt bump has to decide whether it belongs — and the failure mode of an inline
#: literal is silence: the new version simply is not in it, `require_subject_identity` goes
#: `False`, and an elliptical claim resolves a subject-specific slot with no subject under
#: exactly the newest prompt. That is the shape epic #309 found three times over: a guard
#: whose behaviour is tested and whose reachability is not. ``test_issue_256_education_prompt``
#: asserts the shipped :data:`~mip_research.prompts.PROMPT_VERSION` is a member, so a bump
#: that forgets fails rather than relaxes.
SUBJECT_IDENTITY_PROMPT_VERSIONS: frozenset[str] = frozenset(
    {
        "12-v2.1",
        "12-v2.2",
        "12-v2.3",
        "12-v2.4",
        "12-v2.5",
        "12-v2.6",
        "12-v2.7",
        "12-v2.8",
        "12-v2.9",
        "retrieval-request-v1",
        "retrieval-request-v2",
        "retrieval-request-v2.1",
        "retrieval-request-v2.2",
        "retrieval-request-v2.3",
    }
)

# Historical supporting-record readers import this; new mapping emits the actual reason.
RETRIEVAL_ATTACHMENT_REASON = "retrieval_supporting_evidence"

#: A typed education payload the #256 contract refuses to construct (#321). A quarantine
#: reason, and named as a constant because :func:`_education_payload_for` returns it through
#: the same channel as an attachment reason and the caller must tell the two apart — one
#: quarantines the claim, the other retains it.
EDUCATION_PAYLOAD_NOT_CONSTRUCTIBLE = "education_payload_not_constructible"


_RELATIONSHIP_ATTRIBUTION: dict[RelationshipType, EvidenceSubjectAttribution] = {
    RelationshipType.SPOUSE: EvidenceSubjectAttribution.spouse,
    RelationshipType.PARTNER: EvidenceSubjectAttribution.spouse,
    RelationshipType.PARENT: EvidenceSubjectAttribution.parent,
    RelationshipType.CHILD: EvidenceSubjectAttribution.adult_child,
    RelationshipType.CHILD_IN_LAW: EvidenceSubjectAttribution.adult_child,
    RelationshipType.SIBLING: EvidenceSubjectAttribution.other,
    RelationshipType.CO_OWNER: EvidenceSubjectAttribution.other,
    RelationshipType.CO_PARTY: EvidenceSubjectAttribution.other,
    RelationshipType.CO_RESIDENT: EvidenceSubjectAttribution.other,
}

_INVERSE_RELATIONSHIP: dict[RelationshipType, RelationshipType] = {
    RelationshipType.PARENT: RelationshipType.CHILD,
    RelationshipType.CHILD: RelationshipType.PARENT,
}

_SYMMETRIC_RELATIONSHIPS = frozenset(
    {
        RelationshipType.SPOUSE,
        RelationshipType.PARTNER,
        RelationshipType.SIBLING,
        RelationshipType.CO_OWNER,
        RelationshipType.CO_PARTY,
        RelationshipType.CO_RESIDENT,
    }
)

_RELATIONSHIP_CUES: dict[RelationshipType, re.Pattern[str]] = {
    RelationshipType.SPOUSE: re.compile(r"\b(?:spouse|wife|husband|married)\b", re.I),
    RelationshipType.PARTNER: re.compile(r"\bpartner\b", re.I),
    RelationshipType.PARENT: re.compile(r"\b(?:parent|mother|father)s?\b", re.I),
    RelationshipType.CHILD: re.compile(r"\b(?:child|son|daughter)s?\b", re.I),
    RelationshipType.CHILD_IN_LAW: re.compile(r"\b(?:child|son|daughter)[-\s]in[-\s]law\b", re.I),
    RelationshipType.SIBLING: re.compile(r"\b(?:sibling|brother|sister)s?\b", re.I),
    RelationshipType.CO_OWNER: re.compile(r"\b(?:co[-\s]?owners?|owners? jointly)\b", re.I),
    RelationshipType.CO_PARTY: re.compile(r"\b(?:co[-\s]?party|together|jointly)\b", re.I),
    RelationshipType.CO_RESIDENT: re.compile(
        r"\b(?:co[-\s]?residen(?:t|ce)|live[sd]? together|shared residence)\b", re.I
    ),
}


@dataclass(frozen=True)
class _RelationshipBinding:
    """One typed relationship and the exact source/name scope it may attribute."""

    claim_id: ClaimId
    related_forms: tuple[NameForm, ...]
    attribution: EvidenceSubjectAttribution
    co_actor: bool
    fact: ResearchRelationshipFact | None


def _person_key_for_name(name: str, snapshot: HouseholdSnapshot) -> str:
    """Bind one unambiguous household identity, otherwise retain a stable name key."""

    candidate = parse_name(name)
    if candidate is not None:
        people_and_forms = [
            (person, attested_forms(person.full_name, person.name_variants))
            for person in snapshot.people
        ]
        matches = [
            person
            for person, forms in people_and_forms
            if forms_identify(
                candidate,
                forms,
                namesakes=tuple(
                    form
                    for other, other_forms in people_and_forms
                    if other.person_id != person.person_id
                    for form in other_forms
                ),
            )
        ]
        if len(matches) == 1:
            return str(matches[0].person_id)
    return f"name:{' '.join(name.casefold().split())}"


def _subject_key(
    run: ResearchRunRecord,
    snapshot: HouseholdSnapshot,
    profile: PersonProfile | None,
) -> str:
    if profile is not None:
        return str(profile.person_id)
    if run.person_id is not None:
        return str(run.person_id)
    subject = select_research_person(snapshot.people)
    if subject is not None:
        return str(subject.person_id)
    # Legacy household-addressed runs may predate person rows. Their confirmed identity is
    # still the same household subject across runs, so the fallback must not include run_id.
    return f"name:household-subject:{run.household_id}"


def _observed_at(run: ResearchRunRecord, claim: ResearchClaim) -> datetime | None:
    """Use stable source-date validity when dated, otherwise the real run observation."""

    if claim.source_date is not None:
        return datetime.combine(claim.source_date, time.min, tzinfo=UTC)
    if run.completed_at is not None:
        return run.completed_at
    if run.started_at is not None:
        return run.started_at
    return None


def _age_eligibility(birth_date: date | None, *, observed_at: datetime | None) -> AgeEligibility:
    if birth_date is None or observed_at is None:
        return AgeEligibility.unknown
    on = observed_at.date()
    years = on.year - birth_date.year - ((on.month, on.day) < (birth_date.month, birth_date.day))
    return AgeEligibility.adult if years >= 18 else AgeEligibility.minor


def _relationship_binding(
    run: ResearchRunRecord,
    claim: ResearchClaim,
    *,
    snapshot: HouseholdSnapshot,
    profile: PersonProfile | None,
) -> tuple[_RelationshipBinding | None, str | None]:
    payload = claim.family
    if payload is None:
        return None, None
    assert run.household_id is not None, "a mappable run always carries a household"
    related_forms = attested_forms(payload.related_person_name, ())
    if (
        claim.state is not ResearchClaimState.CONFIRMED
        or not related_forms
        or not _text_names_person(claim.claim, related_forms)
        or not _RELATIONSHIP_CUES[payload.relationship_type].search(claim.claim)
    ):
        return None, "named_slot_semantic_mismatch"

    observed_at = _observed_at(run, claim)
    primary_key = _subject_key(run, snapshot, profile)
    related_key = _person_key_for_name(payload.related_person_name, snapshot)
    edge_type = payload.relationship_type
    related_dob = payload.related_birth_date
    if payload.relationship_type in _SYMMETRIC_RELATIONSHIPS:
        # Symmetric edge meaning does not depend on direction. Keeping the profiled subject
        # as the source also keeps the named relative's typed birth date on its true owner.
        source_key, target_key = primary_key, related_key
    elif payload.direction == "related_is" and payload.relationship_type in _INVERSE_RELATIONSHIP:
        source_key, target_key = primary_key, related_key
        edge_type = _INVERSE_RELATIONSHIP[payload.relationship_type]
    elif payload.direction == "related_is":
        source_key, target_key = related_key, primary_key
        # ``related_birth_date`` belongs to the payload's named person. When that person
        # is the source endpoint and no inverse type exists, the target-DOB field cannot
        # carry it without assigning the relative's date to the profiled subject.
        related_dob = None
    else:
        source_key, target_key = primary_key, related_key

    fact = None
    # An undated relationship still needs a real observation timestamp for validity.
    # Service-produced runs carry one; a legacy timestamp-less fixture remains attributable
    # but cannot manufacture an edge date.
    if observed_at is not None and source_key != target_key:
        fact = ResearchRelationshipFact(
            relationship_fact_id=research_relationship_id(
                run.household_id,
                source_key,
                target_key,
                edge_type,
                claim.source_url,
            ),
            household_id=run.household_id,
            subject_key=source_key,
            related_subject_key=target_key,
            relationship_type=edge_type,
            related_age_eligibility=_age_eligibility(related_dob, observed_at=observed_at),
            related_birth_date=related_dob,
            confidence=RelationshipConfidence.probable,
            source_url=claim.source_url,
            source_date=claim.source_date,
            valid_from=observed_at,
        )
    return (
        _RelationshipBinding(
            claim_id=claim.claim_id,
            related_forms=related_forms,
            attribution=(
                _RELATIONSHIP_ATTRIBUTION[payload.relationship_type]
                if payload.direction == "related_is"
                else _RELATIONSHIP_ATTRIBUTION.get(
                    _INVERSE_RELATIONSHIP.get(payload.relationship_type, payload.relationship_type),
                    EvidenceSubjectAttribution.other,
                )
            ),
            co_actor=payload.co_actor,
            fact=fact,
        ),
        None,
    )


def _claim_attribution(
    claim: ResearchClaim,
    bindings: Sequence[_RelationshipBinding],
    *,
    subject_names: Sequence[NameInput],
    contradicted_relationship_names: Sequence[Sequence[NameInput]] = (),
) -> EvidenceSubjectAttribution | None:
    """Attribute through typed context in this run and one uniquely named actor."""

    if any(
        _text_names_actor(claim.claim, forms, namesakes=subject_names)
        for forms in contradicted_relationship_names
    ):
        return None

    matches: list[tuple[_RelationshipBinding, bool]] = []
    for binding in bindings:
        related_actor = _text_names_actor(
            claim.claim, binding.related_forms, namesakes=subject_names
        )
        joint_actor = (
            binding.co_actor
            and _JOINT_ACTOR_CUE.search(claim.claim) is not None
            and _text_names_person(claim.claim, binding.related_forms, namesakes=subject_names)
            and _text_names_person(claim.claim, subject_names, namesakes=binding.related_forms)
        )
        if related_actor or joint_actor:
            matches.append((binding, joint_actor))
    if not matches:
        return None
    if any(binding.co_actor and joint_actor for binding, joint_actor in matches):
        return EvidenceSubjectAttribution.household
    attributions = {binding.attribution for binding, _joint_actor in matches}
    return next(iter(attributions)) if len(attributions) == 1 else None


def _text_names_actor(
    text: str,
    forms: Sequence[NameInput],
    *,
    namesakes: Sequence[NameInput] = (),
) -> bool:
    """Require an actor cue around the related name; a bare mention does not attribute."""

    if not _text_names_person(text, forms, namesakes=namesakes):
        return False
    normalized_forms = _as_name_forms(forms)
    for form in normalized_forms:
        name = re.escape(" ".join(form.source.split()))
        given = re.escape(form.comparable[0])
        surname = re.escape(form.surname)
        actor_patterns = (
            rf"^\s*(?:the\s+)?{name}(?:['’]s)?\b",
            rf"\b(?:lists?|identifies?|names?|describes?)\s+{name}\b",
            rf"\blists?\s+{given}\s+and\s+[A-Z][\w'’.-]+(?:\s+[A-Z]\.)?\s+{surname}\b",
            rf"\blists?\s+[A-Z][\w'’.-]+\s+and\s+{given}(?:\s+[A-Z]\.)?\s+{surname}\b",
            rf"\b(?:led|owned|founded|managed|directed|held|chaired)\s+by\s+{name}\b",
        )
        if any(re.search(pattern, text, re.I) for pattern in actor_patterns):
            return True
    return False


def _contact_detail(claim: ResearchClaim) -> ContactRecordDetail:
    payload = claim.contact
    assert payload is not None, "the ResearchClaim contract types every contact claim"
    return ContactRecordDetail(
        kind=payload.kind,
        value=payload.value,
        value_norm=normalize_contact(payload.kind, payload.value),
        label=payload.label,
    )


def _life_stage_detail(
    claim: ResearchClaim, binding: _RelationshipBinding
) -> LifeStageRecordDetail | None:
    payload = claim.family
    if payload is None or payload.related_birth_date is None:
        return None
    observed_at = binding.fact.valid_from if binding.fact is not None else None
    stated_as_of = claim.source_date or (observed_at.date() if observed_at is not None else None)
    if stated_as_of is None:
        return None
    return LifeStageRecordDetail(
        subtype="birth_date_statement",
        birth_date=payload.related_birth_date,
        stated_as_of=stated_as_of,
        precision=BirthDatePrecision.exact,
    )


def _remap_record(
    run: ResearchRunRecord,
    claim: ResearchClaim,
    *,
    slot: str,
    rule_id: str,
) -> ClaimRemapRecord:
    recorded_at = run.completed_at or run.started_at
    if recorded_at is None:
        # Timestamp-less legacy unit records predate the audit table. The fixed epoch keeps
        # pure planning deterministic; persisted production runs use their observation time.
        recorded_at = datetime(1970, 1, 1, tzinfo=UTC)
    return ClaimRemapRecord(
        run_id=run.run_id,
        claim_id=claim.claim_id,
        from_disposition="category_ambiguous_without_slot",
        to_slot=slot,
        basis=RemapBasis.semantic_rule,
        rule_id=rule_id,
        rule_version=SEMANTIC_RULE_VERSION,
        recorded_by="research_mapper",
        decision_ref=None,
        recorded_at=recorded_at,
    )


def check_named_slot_semantics(
    claim: ResearchClaim,
    *,
    subject_names: Sequence[NameInput] = (),
    relative_names: Sequence[NameInput] = (),
    namesakes: Sequence[NameInput] = (),
    require_subject_identity: bool = False,
) -> str | None:
    """Refuse a slot label that the claim text does not substantively establish.

    Issue #235's live U7 render caught a partner-identification claim labelled as
    ``household_has_children``.  Category compatibility cannot catch that error because
    both propositions live in the broad life-stage/family categories.  This narrow check
    requires actual parent/child relational language and intentionally does not accept an
    organization name such as ``Children's Lantern Guild`` on the word ``Children`` alone.

    ``subject_names`` are the **subject's own** names and nothing else. ``relative_names``
    are the spouse's and any other household person's — they identify nobody for a
    subject-specific slot, and exist only so a claim that names a relative can be told
    apart from one that names nobody recognisable: the first is retained as evidence, the
    second stays narrative (issue #280, ADR-0022 §2/§7). Before that split the mapper
    passed candidate ``full_name`` *and* ``spouse_name`` as one ``subject_names`` tuple, so
    "Fernwood lists Victor Lindahl as Co-Head" identified Marina Castellan and resolved her
    ``exec_or_founder_role``.
    """
    named = (claim.slot or "").strip()
    targets_children = named == "household_has_children" or (
        not named and claim.category is ClaimCategory.family
    )
    if targets_children and claim.category in {
        ClaimCategory.life_stage,
        ClaimCategory.family,
    }:
        if _SUBJECT_LINEAGE_EVIDENCE.search(claim.claim):
            return "named_slot_semantic_mismatch"
        return (
            None
            if _HOUSEHOLD_CHILDREN_EVIDENCE.search(claim.claim)
            else ("named_slot_semantic_mismatch")
        )

    identity_text = _EXPLICIT_ORGANIZATION_SUBJECT.sub("organization", claim.claim, count=1)
    subject_forms = _as_name_forms(subject_names)
    relative_forms = _as_name_forms(relative_names)
    supplied_namesakes = _as_name_forms(namesakes)
    subject_surnames = {form.surname for form in subject_forms}
    subject_namesakes = tuple(
        dict.fromkeys(
            (
                *supplied_namesakes,
                *(form for form in relative_forms if form.surname in subject_surnames),
            )
        )
    )
    unambiguous_subject_forms = tuple(
        form
        for form in subject_forms
        if not any(_same_name_form(form, relative) for relative in relative_forms)
    )

    def names_subject() -> bool:
        return _text_names_person(
            identity_text, unambiguous_subject_forms, namesakes=subject_namesakes
        ) or _joint_actor_identifies_subject(
            identity_text, unambiguous_subject_forms, namesakes=subject_namesakes
        )

    def names_relative() -> bool:
        return _text_names_person(
            identity_text, relative_forms, namesakes=subject_forms
        ) or _joint_actor_identifies_subject(identity_text, relative_forms, namesakes=subject_forms)

    def identifies_subject() -> bool:
        if _EXPLICIT_HOUSEHOLD_SUBJECT.search(identity_text):
            return True
        # A stored variant that also identifies a known household relative was removed
        # from ``unambiguous_subject_forms`` above. Distinct subject and relative parties
        # may both appear on a legitimate joint instrument without becoming ambiguous.
        return names_subject()

    def refusal_for_unidentified() -> str:
        """Narrative, or a relative's sourced fact? The disposition differs (issue #280)."""
        if names_relative():
            return RELATIVE_NOT_SUBJECT
        return "named_slot_semantic_mismatch"

    subject_specific = named in {
        "exec_or_founder_role",
        "recent_life_milestone",
        "philanthropic_capacity",
    } or (require_subject_identity and named == "liquidity_event")
    explicit_actor = bool(
        _EXPLICIT_ORGANIZATION_SUBJECT.search(claim.claim)
        or _EXPLICIT_SINGLE_TOKEN_ACTOR.search(claim.claim)
        or _EXPLICIT_NAMED_ACTOR.search(claim.claim)
    )
    # "Any name is known for this household" — the pre-#280 meaning of ``subject_names``
    # being non-empty, preserved exactly so a household carrying only a spouse name still
    # reaches the same branch it always did.
    known_names = bool(subject_names or relative_names)
    if (
        named == "regional_property_tie"
        and known_names
        and explicit_actor
        and not identifies_subject()
    ):
        return refusal_for_unidentified()
    if subject_specific and known_names and explicit_actor and not identifies_subject():
        return refusal_for_unidentified()
    if (
        subject_specific
        and require_subject_identity
        and not known_names
        and (
            _EXPLICIT_ORGANIZATION_SUBJECT.search(claim.claim)
            or _EXPLICIT_SINGLE_TOKEN_ACTOR.search(claim.claim)
            or _EXPLICIT_NAMED_ACTOR.search(claim.claim)
        )
    ):
        # Historical stores without people contain valid context-bound elliptical claims;
        # a research claim need not repeat the seed name in every atomic sentence. Keep
        # those readable, but never let an explicit named actor or organization/family
        # actor stand in for an absent subject under the new producer prompt.
        return "named_slot_semantic_mismatch"
    return None


#: The four conditions, in F3.17's own order, for tests and documentation to iterate.
F3_17_CONDITIONS: tuple[str, ...] = (
    "identity CONFIRMED",
    "source URL present",
    "category maps to a defined slot",
    "date present or explicitly undated",
)


def is_blocklisted(url: str, blocklist: Iterable[str] = ()) -> bool:
    """Historical helper retired per #465 (2026-08-29). Always returns False."""
    return False


def candidate_slots(category: ClaimCategory, inventory: Sequence[SlotSpec]) -> tuple[SlotSpec, ...]:
    """Slots this category may route into, most specific first (F3.17).

    Ordering is ``(how many categories the slot accepts, -value weight, name)``: a slot
    that accepts only this category is a better home for the claim than one that also
    accepts three others, and the tie-break is deterministic so the same run maps the same
    way every time.
    """
    matches = [spec for spec in inventory if category in spec.research_categories]
    return tuple(
        sorted(
            matches,
            key=lambda spec: (len(spec.research_categories), -spec.value_weight, spec.slot_name),
        )
    )


# --------------------------------------------------------------------------------------
# The plan
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AppendFact:
    """Write a fact and remember it under ``key`` so a slot can reference it."""

    key: str
    fact: NewFact
    #: Audit classification only. Store behaviour derives its cap independently.
    proposition_class: PropositionClass
    corroborations: int = 0


@dataclass(frozen=True)
class Corroborate:
    """Count a repeat, do not merge it (Tech §2)."""

    fact_id: FactId
    run_id: RunId


@dataclass(frozen=True)
class AttachEvidence:
    """Retain a claim as a repeatable evidence record (ADR-0021, issue #250).

    Deliberately not an ``AppendFact``: a fact resolves a canonical slot and is scored, and
    this operation must be structurally incapable of either. It carries no ``key``, so no
    :class:`ResolveSlot` can ever reference what it wrote.
    """

    record: EvidenceRecord


@dataclass(frozen=True)
class ResolveSlot:
    household: HouseholdId
    slot: str
    state: SlotState
    fact_key: str
    #: Present only for the #283 profile path.  Legacy household mapping stays byte-for-byte
    #: on the old Store.resolve signature.
    person_id: PersonId | None = None


@dataclass
class MappingPlan:
    """Everything the mapper intends to write, computed before anything is written.

    The plan exists so the gate → mapper sequence has a real transaction boundary even
    against a store that exposes none: nothing is applied until the verdict has passed and
    the whole plan is in hand, and a store that *does* expose ``transaction()`` wraps the
    application (Tech §2 "research writes are transactional and gated").
    """

    run_id: RunId
    household: HouseholdId
    claims_returned: int
    operations: list[AppendFact | AttachEvidence | Corroborate | ResolveSlot] = field(
        default_factory=list
    )
    quarantined: list[tuple[ClaimId, str]] = field(default_factory=list)
    mapped_claims: list[tuple[ClaimId, str]] = field(default_factory=list)
    corroborated: list[ClaimId] = field(default_factory=list)
    #: Claims retained as evidence records rather than quarantined (ADR-0021). Kept apart
    #: from ``mapped_claims`` because these resolve nothing and count toward no score.
    attached_evidence: list[tuple[ClaimId, str]] = field(default_factory=list)
    #: Source-stated relationships are committed by ``ResearchPass._apply`` after the
    #: producing run exists. They are intentionally outside slot/fact operations.
    relationships: list[ResearchRelationshipFact] = field(default_factory=list)
    #: Semantic decisions are append-only audit rows, not slot authority.
    remaps: list[ClaimRemapRecord] = field(default_factory=list)

    @property
    def slots_resolved(self) -> list[str]:
        return [op.slot for op in self.operations if isinstance(op, ResolveSlot)]

    def commit(self, store: object) -> MappingReport:
        """Apply the plan through the store's own write APIs, in order."""
        fact_ids: dict[str, FactId] = {}
        for operation in self.operations:
            if isinstance(operation, AppendFact):
                fact_id = store.append(operation.fact)  # type: ignore[attr-defined]
                fact_ids[operation.key] = fact_id
                # ASSUMPTION(Phase 4.4): ``fact.corroborating_runs`` has historically
                # counted confirmations beyond the first fact row. A synthesis claim
                # corroborated by N independent member runs therefore increments it N-1
                # times; the schema has a count but no corroboration-lineage join table.
                for _ in range(operation.corroborations):
                    store.corroborate(fact_id, self.run_id)  # type: ignore[attr-defined]
            elif isinstance(operation, AttachEvidence):
                store.append_evidence_record(operation.record)  # type: ignore[attr-defined]
            elif isinstance(operation, Corroborate):
                store.corroborate(operation.fact_id, operation.run_id)  # type: ignore[attr-defined]
            else:
                if operation.person_id is None:
                    store.resolve(  # type: ignore[attr-defined]
                        operation.household,
                        operation.slot,
                        operation.state,
                        fact_ids.get(operation.fact_key),
                        ResolvedBy.research,
                    )
                else:
                    store.resolve_profile_slot(  # type: ignore[attr-defined]
                        SlotRef(
                            household_id=operation.household,
                            person_id=operation.person_id,
                            slot_name=operation.slot,
                        ),
                        operation.state,
                        fact_ids.get(operation.fact_key),
                        ResolvedBy.research,
                    )
        return self.report()

    def report(self) -> MappingReport:
        return MappingReport(
            run_id=self.run_id,
            claims_returned=self.claims_returned,
            claims_mapped=len(self.mapped_claims) + len(self.corroborated),
            quarantined=list(self.quarantined),
            slots_resolved=self.slots_resolved,
            evidence_attached=list(self.attached_evidence),
        )


def empty_plan(run: ResearchRunRecord, reason: str) -> MappingPlan:
    """A plan that writes nothing, with every claim quarantined under one reason.

    This is the shape of AMBIGUOUS, NOT_FOUND, refused, exhausted and gate-rejected runs
    alike: zero facts, zero slots. What differs between them is what the *household* is
    flagged with afterwards, which is :mod:`mip_research.outcomes`' business, not this
    module's.
    """
    return MappingPlan(
        run_id=run.run_id,
        household=run.household_id,
        claims_returned=run.claims_returned or len(run.claims),
        quarantined=[(claim.claim_id, reason) for claim in run.claims],
    )


def subject_and_relative_names(
    snapshot: HouseholdSnapshot,
) -> tuple[tuple[NameForm, ...], tuple[NameForm, ...]]:
    """The subject's own names, and everyone else's on the household record (issue #280).

    The subject is the household's research person — the same deterministic selection the
    seed uses, so "who this run is about" has one answer in the system rather than two.
    Everybody else on the record, and every ``spouse_name`` field, is a *relative*: their
    names identify them, never the subject, for a subject-specific slot.

    Before this split the mapper projected ``spouse_name`` into the subject's names, which
    is how a spouse's role resolved the subject's ``exec_or_founder_role`` (#280).
    """
    subject = select_research_person(snapshot.people)
    subject_names = (
        attested_forms(subject.full_name, subject.name_variants) if subject is not None else ()
    )
    relative_names: list[NameForm] = []
    for person in snapshot.people:
        if subject is None or person.person_id != subject.person_id:
            relative_names.extend(attested_forms(person.full_name, person.name_variants))
        if person.spouse_name:
            # A spouse identity is a relative reference only. It is intentionally parsed
            # without this person's variants: spouse_name is never an alias source. A
            # reciprocal backlink from another adult to the subject is omitted, while an
            # actual other Person with the same name remains above as a true collision.
            spouse_forms = attested_forms(person.spouse_name, ())
            relative_names.extend(
                form
                for form in spouse_forms
                if not subject_names or not _same_name_form(form, subject_names[0])
            )
    return subject_names, tuple(dict.fromkeys(relative_names))


def subject_and_relative_names_for_profile(
    snapshot: HouseholdSnapshot, profile: PersonProfile
) -> tuple[tuple[NameForm, ...], tuple[NameForm, ...]]:
    """Return one profiled adult's names and every other household name as a relative.

    This is the #280 name split applied per permitted profile.  The profile holder is the
    sole subject even when they are listed as a spouse on an older identity row.
    """

    if snapshot.household_id != profile.household_id:
        raise ValueError("profile and household snapshot must agree")
    profile_person = next(
        (person for person in snapshot.people if person.person_id == profile.person_id), None
    )
    subject_names = attested_forms(
        profile.display_name,
        profile_person.name_variants if profile_person is not None else (),
    )
    relative_names: list[NameForm] = []
    for person in snapshot.people:
        if person.person_id != profile.person_id:
            relative_names.extend(attested_forms(person.full_name, person.name_variants))
        if person.spouse_name:
            spouse_forms = attested_forms(person.spouse_name, ())
            relative_names.extend(
                form
                for form in spouse_forms
                if not subject_names or not _same_name_form(form, subject_names[0])
            )
    return subject_names, tuple(dict.fromkeys(relative_names))


def profile_anchor_values(run: ResearchRunRecord, profile: PersonProfile) -> tuple[str, ...]:
    """What actually anchored **this** run to **this** profiled adult (#321, #256 §3.2).

    :func:`~mip_contracts.education_projection.profile_attachment_refusal` compares an
    education claim's anchor against a profile's own anchor set, and this is where that set
    comes from. Two sources and no third:

    * the profile's **display name**, because an anchor value states the evidence *and*
      names the person as the source writes them (`12` §2 rule 3), so "the firm bio carrying
      this degree lists Duncan Rutledge as a Halyard Robotics co-founder" is an anchor for Duncan's
      profile and not for his wife's; and
    * the run's own ``identity_anchors_used`` — the values that confirmed this profile's
      identity before any claim of this run was allowed to exist (F3.12). On a profile pass
      the run belongs to one profile, so these are that profile's anchors and nobody else's.

    **The claim's own ``anchors`` are deliberately excluded.** They are the producer's
    statement that *this claim* is about the subject, so testing the claim's education
    anchor against them would be asking the claim to vouch for itself — the anchoring rule
    would pass for every claim that asserted it had passed, which is the whole of what
    §3.2 exists to prevent.

    Including the display name does not reopen the bare-name-match door. A name has no
    :class:`~mip_contracts.education.EducationAnchorKind` member, so the anchor a payload
    carries is always something other than a name; matching on the person's name only
    confirms that the anchor names *this* adult, which is the question being asked.
    """
    values = [profile.display_name] if profile.display_name.strip() else []
    values.extend(value for value in run.identity_anchors_used if value and value.strip())
    return tuple(values)


def _standard_refusal(
    run: ResearchRunRecord,
    claim: ResearchClaim,
    standard: AdmissionStandard,
    *,
    attribution: EvidenceSubjectAttribution | None = None,
) -> str | None:
    decision = decide_admission(
        EvidenceAdmissionRequest(
            requested_layer=EvidenceLayer.accepted_evidence,
            identity_confirmed=check_identity_confirmed(run) is None,
            subject_attribution=attribution or EvidenceSubjectAttribution.primary_person,
            category=claim.category,
            citation_url=claim.source_url,
            source_date=claim.source_date,
            date_status=claim.date_status,
            # ResearchRunRecord requires recorded provenance on every route. Its value
            # is deliberately never passed to, or inspected by, admission.
            route_recorded=True,
        ),
        standard=standard,
    )
    if decision.layer is EvidenceLayer.accepted_evidence:
        return None
    return decision.checks_failed[0]


def plan_mapping(
    run: ResearchRunRecord,
    *,
    snapshot: HouseholdSnapshot,
    facts: Sequence[Fact],
    config: AppConfig,
    incumbent_slots: Mapping[str, str] | None = None,
    profile: PersonProfile | None = None,
    profile_slots: Sequence[Slot] | None = None,
    standard: AdmissionStandard = ADMISSION_STANDARD_V1,
    write_claim_ids: frozenset[ClaimId] | None = None,
) -> MappingPlan:
    """Compute the writes a gate-passed run earns. Pure: it reads, it never writes.

    ``incumbent_slots`` maps a slot name to the id of the claim that **already** resolves
    it and still validly does so under today's rules. It is ``remap``'s input and nothing
    else's: replaying a run after vacating its own resolutions must not let a different
    claim of the same run take the vacated slot merely because it comes earlier in claim
    order (issue #280). A claim that finds its target held by a valid incumbent is refused
    the slot exactly as it would be by an occupied one, and is retained as evidence.
    """
    incumbents = dict(incumbent_slots or {})
    if write_claim_ids is not None:
        for claim in run.claims:
            if claim.claim_id not in write_claim_ids and claim.mapped_slot:
                incumbents.setdefault(claim.mapped_slot, str(claim.claim_id))
    identity_failure = check_identity_confirmed(run)
    if identity_failure:
        return empty_plan(run, identity_failure)

    inventory = tuple(config.slot_inventory)
    plan = MappingPlan(
        run_id=run.run_id,
        household=run.household_id,
        claims_returned=(
            len(write_claim_ids)
            if write_claim_ids is not None
            else (run.claims_returned or len(run.claims))
        ),
    )
    if profile is not None:
        if profile.household_id != run.household_id:
            raise ValueError("profile mapping must use the run's household")
        if run.profile_id not in {None, profile.profile_id} or run.person_id not in {
            None,
            profile.person_id,
        }:
            raise ValueError("profile mapping may not map another profile's research run")
        if profile_slots is None:
            raise ValueError("profile mapping requires that profile's canonical slots")
    slot_states: dict[str, Slot] = {
        slot.slot_name: slot
        for slot in (profile_slots if profile_slots is not None else snapshot.slots)
    }
    subject_names, relative_names = (
        subject_and_relative_names_for_profile(snapshot, profile)
        if profile is not None
        else subject_and_relative_names(snapshot)
    )
    semantic_requires_subject_identity = run.prompt_version in SUBJECT_IDENTITY_PROMPT_VERSIONS
    relationship_bindings: list[_RelationshipBinding] = []
    contradicted_relationship_names = [
        attested_forms(claim.family.related_person_name, ())
        for claim in run.claims
        if claim.family is not None and claim.state is ResearchClaimState.CONTRADICTED
    ]
    relationship_errors: dict[ClaimId, str] = {}
    for claim in run.claims:
        if claim.family is None:
            continue
        preliminary_refusal = (
            claim.quarantine_reason
            or check_source_url_present(claim)
            or check_category_maps_to_slot(claim, inventory)
            or check_non_slot_category_names_no_slot(claim)
            or check_date_present_or_undated(claim)
            or _standard_refusal(run, claim, standard)
        )
        named = (claim.slot or "").strip()
        if named and named not in {spec.slot_name for spec in inventory}:
            preliminary_refusal = preliminary_refusal or "named_slot_not_in_inventory"
        elif named and named not in {
            spec.slot_name for spec in candidate_slots(claim.category, inventory)
        }:
            preliminary_refusal = preliminary_refusal or "named_slot_rejects_category"
        if preliminary_refusal is not None:
            relationship_errors[claim.claim_id] = preliminary_refusal
            continue
        binding, refusal = _relationship_binding(
            run,
            claim,
            snapshot=snapshot,
            profile=profile,
        )
        if binding is not None and named:
            refusal = refusal or check_named_slot_semantics(
                claim,
                subject_names=subject_names,
                relative_names=(*relative_names, *binding.related_forms),
                require_subject_identity=semantic_requires_subject_identity,
            )
        if refusal is not None:
            relationship_errors[claim.claim_id] = refusal
        elif binding is not None:
            relationship_bindings.append(binding)

    invalid_relationship_claims: set[ClaimId] = set()
    by_fact_id: dict[str, _RelationshipBinding] = {}
    by_endpoint_pair: dict[frozenset[str], list[_RelationshipBinding]] = {}
    for binding in relationship_bindings:
        fact = binding.fact
        if fact is None:
            continue
        prior = by_fact_id.get(fact.relationship_fact_id)
        if (
            prior is not None
            and prior.fact is not None
            and not relationship_content_equal(prior.fact, fact)
        ):
            invalid_relationship_claims.update((prior.claim_id, binding.claim_id))
        else:
            by_fact_id[fact.relationship_fact_id] = binding
        by_endpoint_pair.setdefault(
            frozenset((fact.subject_key, fact.related_subject_key)), []
        ).append(binding)
    for bindings in by_endpoint_pair.values():
        edge_types = {
            binding.fact.relationship_type for binding in bindings if binding.fact is not None
        }
        if {RelationshipType.PARENT, RelationshipType.CHILD}.issubset(edge_types):
            invalid_relationship_claims.update(binding.claim_id for binding in bindings)
    if invalid_relationship_claims:
        relationship_errors.update(
            {claim_id: "named_slot_semantic_mismatch" for claim_id in invalid_relationship_claims}
        )
        relationship_bindings = [
            binding
            for binding in relationship_bindings
            if binding.claim_id not in invalid_relationship_claims
        ]
    relative_names = tuple(
        dict.fromkeys(
            (
                *relative_names,
                *(form for binding in relationship_bindings for form in binding.related_forms),
            )
        )
    )
    binding_by_claim = {binding.claim_id: binding for binding in relationship_bindings}
    planned_relationship_ids: set[str] = set()
    for binding in relationship_bindings:
        if (
            binding.fact is not None
            and binding.fact.relationship_fact_id not in planned_relationship_ids
        ):
            plan.relationships.append(binding.fact)
            planned_relationship_ids.add(binding.fact.relationship_fact_id)
    claimed_this_run: set[str] = set()

    for index, claim in enumerate(run.claims, start=1):
        if write_claim_ids is not None and claim.claim_id not in write_claim_ids:
            if claim.mapped_slot:
                claimed_this_run.add(claim.mapped_slot)
            continue
        named_semantics = (
            relationship_errors.get(claim.claim_id)
            if claim.family is not None and not (claim.slot or "").strip()
            else check_named_slot_semantics(
                claim,
                subject_names=subject_names,
                relative_names=relative_names,
                require_subject_identity=run.prompt_version in SUBJECT_IDENTITY_PROMPT_VERSIONS,
            )
        )
        reason = (
            claim.quarantine_reason
            or check_source_url_present(claim)
            or check_category_maps_to_slot(claim, inventory)
            or check_non_slot_category_names_no_slot(claim)
            or check_date_present_or_undated(claim)
            or named_semantics
        )
        attribution = _claim_attribution(
            claim,
            relationship_bindings,
            subject_names=subject_names,
            contradicted_relationship_names=contradicted_relationship_names,
        )
        if (
            reason == "named_slot_semantic_mismatch"
            and relationship_bindings
            and run.prompt_version in SUBJECT_IDENTITY_PROMPT_VERSIONS
            and _EXPLICIT_ORGANIZATION_SUBJECT.search(claim.claim)
        ):
            # The organization remains sourced context. Typed family context in the run
            # is not enough to assign it to a relative, and it is never a personal fact.
            reason = RELATIVE_NOT_SUBJECT
        if (
            reason is None
            and attribution is not None
            and attribution is not EvidenceSubjectAttribution.household
            and claim.category not in NON_SLOT_CLAIM_CATEGORIES
            and claim.family is None
        ):
            # A typed relationship plus a uniquely named related actor is stronger than a
            # prose recognizer's incomplete verb list. Keep that proposition as evidence;
            # it cannot become the profiled subject's canonical fact.
            reason = RELATIVE_NOT_SUBJECT
        # The common standard admits evidence, never a score contribution. Existing
        # semantic refusals remain more specific, including relative attribution.
        admission_refusal = _standard_refusal(
            run,
            claim,
            standard,
            attribution=(
                EvidenceSubjectAttribution.other if reason == RELATIVE_NOT_SUBJECT else attribution
            ),
        )
        if (
            admission_refusal == CHECK_CLAIM_NAMES_SUBJECT
            and claim.category in NON_SLOT_CLAIM_CATEGORIES
        ):
            # A relative's typed contact/education record remains attributed context.
            # The non-slot branch below cannot grant a subject fact or resolve a slot.
            admission_refusal = None
        reason = reason or admission_refusal
        if reason == RELATIVE_NOT_SUBJECT:
            # ADR-0022 §2/§7 (issue #280). The claim is sourced, gate-passed evidence about
            # a person this household contains — it is simply not the subject's, so it
            # resolves nothing and it is not lost either. It is retained exactly as the
            # ADR-0021 no-open-slot path retains a claim, with the conservative ``other``
            # attribution: promoting it to ``spouse`` needs a named basis (#252–#254), and
            # promoting it toward the subject needs a named human.
            record = _new_evidence_record(
                run,
                claim,
                "claim_attributes_to_relative_not_subject",
                attribution=attribution,
            )
            plan.operations.append(AttachEvidence(record=record))
            plan.attached_evidence.append((claim.claim_id, record.record_id))
            continue
        if reason:
            plan.quarantined.append((claim.claim_id, reason))
            continue

        relationship_binding = binding_by_claim.get(claim.claim_id)
        if relationship_binding is not None and not (claim.slot or "").strip():
            record = _new_evidence_record(
                run,
                claim,
                "category_ambiguous_without_slot",
                profile=profile,
                attribution=(
                    EvidenceSubjectAttribution.household
                    if relationship_binding.co_actor
                    else EvidenceSubjectAttribution.primary_person
                ),
                detail=_life_stage_detail(claim, relationship_binding),
            )
            plan.operations.append(AttachEvidence(record=record))
            plan.attached_evidence.append((claim.claim_id, record.record_id))
            continue

        if claim.category in NON_SLOT_CLAIM_CATEGORIES:
            # Issue #256 §2.1. The claim passed every condition and there is no slot for it
            # to compete for, because the category was added without one on purpose:
            # education is repeatable, sourced, non-scoring evidence, and a slot would be a
            # score only #259 may grant (ADR-0022 §7). It is retained rather than mapped,
            # and — unlike the no-open-slot path below — it never had a slot to lose.
            #
            # Issue #321 supplied the missing half. The producer that read the page now
            # returns the typed schooling in ``claim.education`` (prompt 12-v2.4), so the
            # mapper has more than a category and a sentence and can write the payload
            # without judging anything: it types nothing, it parses nothing out of the claim
            # text, and it invents no institution. What it *does* decide is the one thing
            # only it can see — whether the anchor the producer named belongs to the profile
            # being mapped (§3.2).
            if claim.category is ClaimCategory.contact:
                detail, refusal = _contact_detail(claim), None
            else:
                detail, refusal = _education_payload_for(run, claim, profile)
            if refusal == EDUCATION_PAYLOAD_NOT_CONSTRUCTIBLE:
                plan.quarantined.append((claim.claim_id, refusal))
                continue
            if refusal is not None:
                # §3.2's mapper half, now with a producer. The claim is real, sourced,
                # gate-passed evidence whose schooling the sources tie to somebody who is
                # not this profiled adult — so it is retained with **no payload**, attached
                # to the household and naming no person, exactly as the attachment reason
                # describes. It is never silently accepted onto the profile, and it is never
                # discarded either. Counting it is what stops "we never looked" printing in
                # the same cell as "no refusals occurred" (#320, #321).
                record = _new_evidence_record(run, claim, refusal)
                plan.operations.append(AttachEvidence(record=record))
                plan.attached_evidence.append((claim.claim_id, record.record_id))
                continue
            record = _new_evidence_record(
                run,
                claim,
                "category_has_no_canonical_slot",
                profile=profile,
                detail=detail,
                attribution=attribution,
            )
            plan.operations.append(AttachEvidence(record=record))
            plan.attached_evidence.append((claim.claim_id, record.record_id))
            continue

        existing = _corroboration_target(claim, facts, run.run_id)
        if existing is not None:
            plan.operations.append(Corroborate(fact_id=existing.fact_id, run_id=run.run_id))
            plan.corroborated.append(claim.claim_id)
            continue

        desired = CLAIM_STATE_TO_SLOT_STATE[claim.state]
        target, refusal, semantic_rule_id = _choose_slot(
            claim,
            inventory,
            slot_states,
            claimed_this_run,
            desired,
            reserved={
                slot: holder for slot, holder in incumbents.items() if holder != str(claim.claim_id)
            },
            subject_names=subject_names,
            relative_names=relative_names,
            require_subject_identity=semantic_requires_subject_identity,
        )
        if target is None:
            refusal = refusal or "no_open_slot_for_category"
            if refusal == "no_open_slot_for_category":
                # ADR-0021 (#250). The claim passed every one of the F3.17 conditions and
                # named a real, category-compatible slot; the only thing wrong with it is
                # that the singleton slot is already answered. Quarantining it discarded
                # 47 of the 101 Issue #239 unmapped claims, 44 of them CONFIRMED. It is now
                # retained as evidence — which resolves nothing, scores nothing, and leaves
                # the standing judgment exactly where it was.
                record = _new_evidence_record(
                    run,
                    claim,
                    refusal,
                    profile=profile,
                    attribution=attribution,
                )
                plan.operations.append(AttachEvidence(record=record))
                plan.attached_evidence.append((claim.claim_id, record.record_id))
                continue
            plan.quarantined.append((claim.claim_id, refusal))
            continue

        if semantic_rule_id:
            plan.remaps.append(_remap_record(run, claim, slot=target, rule_id=semantic_rule_id))

        key = f"{run.run_id}-f{index}"
        target_slot = snapshot.slot(target)
        target_person_id = (
            profile.person_id
            if profile is not None
            else (target_slot.person_id if target_slot else None)
        )
        plan.operations.append(
            AppendFact(
                key=key,
                fact=_new_fact(
                    run,
                    claim,
                    target,
                    person_id=target_person_id,
                    snapshot=snapshot,
                ),
                proposition_class=proposition_class_for(claim.category, target),
                corroborations=max(claim.corroborating_models - 1, 0),
            )
        )
        plan.operations.append(
            ResolveSlot(
                household=run.household_id,
                slot=target,
                state=desired,
                fact_key=key,
                person_id=target_person_id,
            )
        )
        claimed_this_run.add(target)
        plan.mapped_claims.append((claim.claim_id, target))

    return plan


def plan_profile_mapping(
    run: ResearchRunRecord,
    *,
    profile: PersonProfile,
    profile_slots: Sequence[Slot],
    snapshot: HouseholdSnapshot,
    facts: Sequence[Fact],
    config: AppConfig,
    incumbent_slots: Mapping[str, str] | None = None,
    standard: AdmissionStandard = ADMISSION_STANDARD_V1,
    write_claim_ids: frozenset[ClaimId] | None = None,
) -> MappingPlan:
    """Plan one profile's mapping without opening another profile's slot surface."""

    own_facts = [
        fact
        for fact in facts
        if fact.person_id == profile.person_id
        or (
            fact.person_id is None
            and isinstance(fact.body.get("joint_instrument_person_ids"), list)
            and str(profile.person_id) in fact.body["joint_instrument_person_ids"]
        )
    ]
    return plan_mapping(
        run,
        snapshot=snapshot,
        facts=own_facts,
        config=config,
        incumbent_slots=incumbent_slots,
        profile=profile,
        profile_slots=profile_slots,
        standard=standard,
        write_claim_ids=write_claim_ids,
    )


def apply_plan_to_claims(run: ResearchRunRecord, plan: MappingPlan) -> list[ResearchClaim]:
    """Stamp ``mapped_slot`` / ``quarantine_reason`` back onto the run's claims.

    Quarantined claims are persisted with their reason rather than dropped: they remain
    narrative the dossier may quote *with attribution*, and they are the reviewer loop's
    raw material (F3.17, F8.6).
    """
    mapped = dict(plan.mapped_claims)
    quarantined = dict(plan.quarantined)
    corroborated = set(plan.corroborated)
    attached = dict(plan.attached_evidence)
    out: list[ResearchClaim] = []
    for claim in run.claims:
        update: dict[str, object] = {}
        if claim.claim_id in mapped:
            update = {"mapped_slot": mapped[claim.claim_id], "quarantine_reason": None}
        elif claim.claim_id in attached:
            # Retained, not mapped and not quarantined: `mapped_slot` stays None because
            # nothing was resolved, and the record id is the audit link (ADR-0021).
            update = {
                "mapped_slot": None,
                "quarantine_reason": None,
                "evidence_record_id": attached[claim.claim_id],
            }
        elif claim.claim_id in corroborated:
            update = {"quarantine_reason": None}
        elif claim.claim_id in quarantined:
            update = {"mapped_slot": None, "quarantine_reason": quarantined[claim.claim_id]}
        out.append(claim.model_copy(update=update) if update else claim)
    return out


# --------------------------------------------------------------------------------------
# internals
# --------------------------------------------------------------------------------------


def _corroboration_target(
    claim: ResearchClaim, facts: Sequence[Fact], run_id: RunId
) -> Fact | None:
    """The same claim, from the same URL, written by a *different* run.

    Same-run matches are excluded deliberately: corroboration means two independent runs
    landing on one source, which is the cheapest confidence signal the pass produces. A run
    agreeing with itself is not evidence of anything.
    """
    for fact in facts:
        if fact.source_kind is not SourceKind.llm_research:
            continue
        if fact.research_run_id == run_id:
            continue
        if fact.source_url != claim.source_url:
            continue
        if str(fact.body.get("claim", "")).strip() != claim.claim.strip():
            continue
        return fact
    return None


def _choose_slot(
    claim: ResearchClaim,
    inventory: Sequence[SlotSpec],
    slot_states: dict[str, Slot],
    used: set[str],
    desired: SlotState,
    reserved: Mapping[str, str] | None = None,
    subject_names: Sequence[NameInput] = (),
    relative_names: Sequence[NameInput] = (),
    require_subject_identity: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """The slot this claim resolves, or ``(None, reason)``. Never a guess.

    A claim's category names a *family* of propositions, and several slots accept the same
    category, so the category alone cannot say which proposition was established. The
    producer names the slot (``claim.slot``); this function's job is to refuse it when it
    does not hold up, and to decline entirely when there is nothing to check.

    Three ways in, in order:

    * **The producer named a slot.** It must exist in the inventory, accept this claim's
      category, and be open. A named slot that does not accept the category is a producer
      error and the claim stays narrative — the mapper does not "correct" it to a sibling,
      because a producer that mislabelled its slot has told us nothing reliable about which
      proposition it found.
    * **The producer named nothing and the category is unambiguous** — exactly one slot in
      the whole inventory accepts it. Then there is no choice to make and no guess in
      taking it. This is what keeps runs cached under prompt 12-v1 partially useful.
    * **The producer named nothing and the category is ambiguous.** Quarantined. This is the
      F3.17 defect this function was rewritten to remove: the old code took whichever
      sibling slot happened to be empty, so a claim that Phil had taken up beekeeping
      resolved ``household_has_children`` because that slot was the first ``life_stage``
      one free. Quarantine is not a lesser answer here — a claim the dossier quotes with
      attribution is worth more than a slot that asserts the wrong proposition.

    "Open" means UNKNOWN, or already in the state this claim wants: re-resolving to the
    state a slot already holds is legal and wanted, because it flips ``research_contributed``
    sticky-TRUE and keeps the research-free scoring variant honest (Tech §2, F4.9).
    """
    candidates = {spec.slot_name for spec in candidate_slots(claim.category, inventory)}
    held = reserved or {}

    def usable(name: str) -> bool:
        slot = slot_states.get(name)
        if name in held:
            # A valid incumbent holds it. Structurally the same refusal as an occupied
            # slot, and it reaches the same ADR-0021 retention path (issue #280).
            return False
        return name not in used and (_is_open(slot, SlotState.UNKNOWN) or _is_open(slot, desired))

    named = (claim.slot or "").strip()
    if named:
        if named not in {spec.slot_name for spec in inventory}:
            return None, "named_slot_not_in_inventory", None
        if named not in candidates:
            return None, "named_slot_rejects_category", None
        return (named, None, None) if usable(named) else (None, "no_open_slot_for_category", None)

    if len(candidates) == 1:
        only = next(iter(candidates))
        return (only, None, None) if usable(only) else (None, "no_open_slot_for_category", None)

    semantic_slot, rule_id = semantic_slot_for(claim.claim, sorted(candidates))
    if semantic_slot is not None:
        semantic_claim = claim.model_copy(update={"slot": semantic_slot})
        semantic_refusal = check_named_slot_semantics(
            semantic_claim,
            subject_names=subject_names,
            relative_names=relative_names,
            require_subject_identity=require_subject_identity,
        )
        if semantic_refusal is not None:
            return None, semantic_refusal, None
        if usable(semantic_slot):
            return semantic_slot, None, rule_id
        return None, "no_open_slot_for_category", None

    return None, "category_ambiguous_without_slot", None


def _is_open(slot: Slot | None, state: SlotState) -> bool:
    if slot is None:
        # The household's slot rows are created UNKNOWN at record creation (F2.6). A slot
        # the snapshot does not carry is not one this mapper invents.
        return False
    return slot.applicable and slot.state is state


def _new_fact(
    run: ResearchRunRecord,
    claim: ResearchClaim,
    slot_name: str,
    *,
    person_id: PersonId | None = None,
    snapshot: HouseholdSnapshot | None = None,
) -> NewFact:
    """The one place a research fact is constructed.

    The body is a closed shape: claim text, its `12` category, its state and its anchors.
    There is no ``recommended_action`` key and no code path that could add one (F7.5), and
    no contact detail can be here because a claim carrying one never reaches this function.
    """
    body: dict[str, Any] = {
        "claim": claim.claim,
        "claim_category": claim.category.value,
        "state": claim.state.value,
        "anchors": list(claim.anchors),
    }
    if claim.source_title:
        body["source_title"] = claim.source_title
    if snapshot and snapshot.people:
        body["joint_instrument_person_ids"] = [str(p.person_id) for p in snapshot.people]
    return NewFact(
        household_id=run.household_id,
        person_id=person_id if person_id is not None else run.person_id,
        half=FactHalf.inside,
        # The slot is the supersession key: a later run's claim on the same slot supersedes
        # rather than duplicates, and facts still accrete (Tech §2).
        category=slot_name,
        body=body,
        source_kind=SourceKind.llm_research,
        source_url=claim.source_url,
        confidence=_fact_confidence(claim),
        source_date=claim.source_date,
        date_status=claim.date_status,
        # FR7: the producing run is provenance, and the store's CHECK constraint refuses an
        # llm_research fact without it.
        research_run_id=run.run_id,
        created_by="research",
    )


def _education_payload_for(
    run: ResearchRunRecord,
    claim: ResearchClaim,
    profile: PersonProfile | None,
) -> tuple[EducationRecordDetail | None, str | None]:
    """The stored payload for one education claim, or the reason there is none (#321).

    Three outcomes, and the third is the one #256 left unbuilt:

    * ``(None, None)`` — nothing to type. Either the producer returned no ``education``
      object, which is every claim from every prompt version before ``12-v2.4`` and keeps
      their mapping byte-for-byte, or there is **no profile in play**. A household-scoped
      pass has no profiled adult for §2.3 to attach a schooling to and no anchor set for
      §3.2 to test against, so it writes the category-level record it always wrote. That is
      an absence of measurement rather than a refusal, and it is deliberately not counted as
      one: a zero meaning *we never looked* must not print where a zero meaning *no refusals
      occurred* prints.
    * ``(None, "education_payload_not_constructible")`` — the producer's payload is one the
      #256 contract refuses. Quarantined and countable, never repaired here.
    * ``(None, "education_identity_not_anchored_to_profile")`` — the payload is well formed
      and its anchor belongs to somebody who is not this profiled adult (ADR-0023 §5). The
      claim is retained without the payload; the caller attaches it to the household.

    …and ``(detail, None)`` when the schooling is this adult's and storable.
    """
    if claim.education is None or profile is None:
        return None, None
    try:
        detail = claim.education.to_detail()
    except ValueError:
        return None, EDUCATION_PAYLOAD_NOT_CONSTRUCTIBLE
    refusal = profile_attachment_refusal(
        detail, profile_anchors=profile_anchor_values(run, profile)
    )
    if refusal is not None:
        return None, refusal
    return detail, None


def _new_evidence_record(
    run: ResearchRunRecord,
    claim: ResearchClaim,
    attachment_reason: str,
    *,
    profile: PersonProfile | None = None,
    detail: EducationRecordDetail | ContactRecordDetail | LifeStageRecordDetail | None = None,
    candidate_slot: str | None = None,
    attribution: EvidenceSubjectAttribution | None = None,
) -> EvidenceRecord:
    """The one place a repeatable evidence record is constructed (ADR-0021).

    The default remains deliberately pessimistic when no typed relationship binds the
    claim to a named actor:

    * **Attribution is ``other``.** Deciding that a sentence is about the subject rather
      than his firm, his fund, his foundation or his spouse is domain work owned by
      #252–#254; guessing it here is exactly how a firm's fund size becomes personal
      wealth. ``other`` is a member of
      :data:`~mip_contracts.evidence.NON_SUBJECT_ATTRIBUTIONS`, so the default reading is
      the conservative one: this record does not assert the subject.
    * **Temporal status is derived down, never up** by
      :func:`~mip_contracts.evidence.new_evidence_record`: contradicted stays contradicted,
      undated stays undated, and a dated source becomes ``unknown`` rather than ``current``.
      A historical role that reads as current is the failure this layer exists to prevent.

    ``candidate_slot`` records the slot the producer named and the claim could not take. It
    is audit metadata: no code path leads from it to ``store.resolve``.

    ``profile`` is the one case where the conservative attribution is *wrong*. A profile
    pass has already established, through
    :func:`subject_and_relative_names_for_profile` and the named-slot semantics gate, that
    the claim identifies the profile's own holder and no one else. Attaching it to that
    profile as ``primary_person`` is therefore not attribution *promotion* — ADR-0022 §2's
    machine prohibition is untouched, because no basis is being inferred: the profile's
    subject simply *is* that person (issue #252 §2.3, ADR-0023 §5). A claim that named a
    relative never reaches this branch with a profile; it takes the
    ``claim_attributes_to_relative_not_subject`` path, which attaches to the household and
    keeps ``other`` (#252 §2.2).

    ``detail`` is always producer-typed: education, contact, or a source-stated related
    birth date. The mapper does not infer ages or relationship classes from prose.
    """
    # A non-R3 run always carries a household (ResearchRunRecord validates it), and only
    # non-R3 runs reach the mapper. The assertion states that rather than silently
    # narrowing the type.
    assert run.household_id is not None, "a mappable run always carries a household"
    return new_evidence_record(
        household_id=run.household_id,
        run_id=run.run_id,
        claim_id=claim.claim_id,
        category=claim.category,
        claim=claim.claim,
        source_url=claim.source_url,
        source_date=claim.source_date,
        date_status=claim.date_status,
        state=claim.state,
        confidence=claim.confidence,
        anchors=tuple(claim.anchors),
        candidate_slot=candidate_slot or (claim.slot or "").strip() or None,
        attachment_reason=attachment_reason,
        subject_attribution=(
            attribution
            if attribution is not None
            else (
                EvidenceSubjectAttribution.other
                if profile is None
                else EvidenceSubjectAttribution.primary_person
            )
        ),
        person_id=(
            profile.person_id
            if profile is not None
            and attribution in {None, EvidenceSubjectAttribution.primary_person}
            else None
        ),
        detail=detail,
    )


def _fact_confidence(claim: ResearchClaim) -> float:
    base = CONFIDENCE_VALUES[claim.confidence]
    if claim.corroborating_models < 2:
        return base
    # ASSUMPTION(Phase 4.4): Tech §6 requires corroborated panel claims to carry elevated
    # confidence but does not prescribe a calibration. One confidence tier (+0.20), capped
    # at the existing HIGH value, is explicit, monotone, and does not create a new scale.
    return min(round(base + 0.2, 2), CONFIDENCE_VALUES[ClaimConfidence.high])


__all__ = [
    "CLAIM_STATE_TO_SLOT_STATE",
    "CONFIDENCE_VALUES",
    "EDUCATION_PAYLOAD_NOT_CONSTRUCTIBLE",
    "F3_17_CONDITIONS",
    "QUARANTINE_REASONS",
    "RELATIVE_NOT_SUBJECT",
    "RETRIEVAL_ATTACHMENT_REASON",
    "SUBJECT_IDENTITY_PROMPT_VERSIONS",
    "AppendFact",
    "AttachEvidence",
    "Corroborate",
    "MappingPlan",
    "ResolveSlot",
    "apply_plan_to_claims",
    "candidate_slots",
    "check_category_maps_to_slot",
    "check_non_slot_category_names_no_slot",
    "check_date_present_or_undated",
    "check_domain_not_blocklisted",
    "check_identity_confirmed",
    "check_named_slot_semantics",
    "check_source_url_present",
    "empty_plan",
    "is_blocklisted",
    "plan_mapping",
    "plan_profile_mapping",
    "profile_anchor_values",
    "subject_and_relative_names",
    "subject_and_relative_names_for_profile",
]
