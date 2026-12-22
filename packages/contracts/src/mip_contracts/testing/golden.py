"""Golden fixtures (Architecture B.1, F.2).

Every dependency arrives at an agent as a ``contracts.testing`` fake plus golden fixtures,
so two agents meet at a seam having both passed the same suite with no conversation.

The five golden research runs required by MVP step 0 are CONFIRMED, AMBIGUOUS, NOT_FOUND,
truncated and refused. All five payloads validate against the frozen `12` §4 JSON Schema.

Note on the *refused* fixture: a refusal is operational, not evidential (F3.13, Core rail
3). The persisted run therefore carries ``outcome=refused`` with a ``refusal_reason``, and
its normalised payload is an empty NOT_FOUND result because the schema offers no other
identity value. **Consumers must branch on ``outcome`` before ``identity_status``** — a
refusal is not a finding about the person, and treating it as one would re-import the
never-ABSENT failure through the back door.

``ADVERSARIAL_RESEARCH_RUNS`` are the deliberately-bad runs the step-4 gate must reject,
each carrying the reject codes it should produce.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from mip_contracts.config import ManualSeedFact, ManualSeedFile, ManualSeedPerson
from mip_contracts.domain import (
    EntryContext,
    Fact,
    FactHalf,
    GraphSummary,
    HouseholdSnapshot,
    Person,
    ResearchFlags,
    Slot,
    TieEvidence,
    TieSummary,
)
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    Disambiguator,
    EntryKind,
    FootprintVerdict,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    ResolvedBy,
    ReviewState,
    RunOutcome,
    SeedKind,
    Sensitivity,
    SlotState,
    SourceKind,
    TieKind,
)
from mip_contracts.ids import ClaimId, FactId, HouseholdId, ModelRef, Money, PersonId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord, ResearchSeed
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

#: A fixed clock so every fixture is byte-stable across runs.
NOW = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)

HH_JORDAN = HouseholdId("hh-jordan-vale")
HH_COMMON = HouseholdId("hh-common-name")
HH_PRIVATE = HouseholdId("hh-private-family")
HH_EXEMPLAR = HouseholdId("hh-exemplar-member")

PRODUCER_MODEL = ModelRef("anthropic/claude-sonnet-4")
REVIEWER_MODEL = ModelRef("google/gemini-2.5-pro")


# --------------------------------------------------------------------------------------
# Seeds
# --------------------------------------------------------------------------------------

#: The MVP §5.1 example, as a parsed manual seed file.
GOLDEN_MANUAL_SEED = ManualSeedFile(
    person=ManualSeedPerson(
        name="Jane Doe",
        spouse_name="John Doe",
        municipality="Brooklyn, NY",
        age_band="40s",
        occupation_hint="fintech founder",
        disambiguators=[Disambiguator.has_children, Disambiguator.frequent_visitor],
    ),
    kind=SeedKind.candidate,
    facts=[
        ManualSeedFact(
            slot="second_home_owner",
            state=SlotState.CONFIRMED,
            note="Mina mentioned they close on Alderbrook property in June",
            confidence=0.7,
        )
    ],
    notes="free text — vaulted, never rendered, never leaves the box",
)

#: What the seed builder must produce from the file above: the seven seed fields (the
#: address one unset) and nothing else.
GOLDEN_RESEARCH_SEED = ResearchSeed(
    name="Jane Doe",
    spouse_name="John Doe",
    municipality="Brooklyn, NY",
    age_band="40s",
    occupation_hint="fintech founder",
    disambiguators=(Disambiguator.has_children, Disambiguator.frequent_visitor),
)


# --------------------------------------------------------------------------------------
# Research runs
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GoldenResearchRun:
    """A run fixture plus the verdict the gate is expected to render on it."""

    name: str
    #: The model-facing JSON, shaped by the frozen `12` §4 schema.
    payload: dict[str, Any]
    record: ResearchRunRecord
    expected_gate_pass: bool
    expected_reject_codes: tuple[str, ...] = ()
    #: Why this fixture exists, in one line.
    note: str = ""
    #: Whether ``payload`` is expected to validate against the frozen JSON Schema.
    payload_is_schema_valid: bool = True


#: The slot a category resolves when the producer names none and the inventory leaves no
#: choice. Used only to keep the goldens honest about what an unambiguous category does; a
#: category with siblings must name its slot in the fixture, exactly as a real producer must.
_UNAMBIGUOUS_SLOT: dict[ClaimCategory, str] = {
    ClaimCategory.affiliation: "club_or_membership_affiliation",
    ClaimCategory.public_profile: "public_profile_prominence",
}


def _claim_payload(
    category: ClaimCategory,
    claim: str,
    url: str,
    source_date: str,
    confidence: ClaimConfidence = ClaimConfidence.high,
    state: ResearchClaimState = ResearchClaimState.CONFIRMED,
    anchors: tuple[str, ...] = ("name+geography", "name+employer"),
    slot: str | None = None,
) -> dict[str, Any]:
    """One claim as prompt 12-v1.1 emits it.

    ``slot`` is the proposition the claim establishes. Fixtures name it for the same reason
    producers must: a category maps to several slots, so a category alone cannot say which
    one a claim resolved (F3.17).
    """
    payload = {
        "category": category.value,
        "state": state.value,
        "claim": claim,
        "source_url": url,
        "source_date": source_date,
        "confidence": confidence.value,
        "anchors": list(anchors),
    }
    named = slot or _UNAMBIGUOUS_SLOT.get(category)
    if named:
        payload["slot"] = named
    return payload


def _payload(
    identity_status: IdentityStatus,
    *,
    claims: list[dict[str, Any]] | None = None,
    ambiguous_candidates: list[str] | None = None,
    unknowns: list[str] | None = None,
    contradictions: list[str] | None = None,
    empty_sources: list[str] | None = None,
    narrative: str = "",
    anchors: list[str] | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "identity_status": identity_status.value,
        "identity_anchors_used": anchors if anchors is not None else ["name+geography"],
        "claims": claims or [],
        "unknowns": unknowns or [],
        "contradictions": contradictions or [],
        "sources_checked_but_empty": empty_sources or [],
        "narrative": narrative,
    }
    if ambiguous_candidates is not None:
        doc["ambiguous_candidates"] = ambiguous_candidates
    return doc


def _claim(
    run_id: RunId,
    idx: int,
    category: ClaimCategory,
    claim: str,
    url: str,
    source_date: date | None,
    *,
    date_status: DateStatus = DateStatus.dated,
    state: ResearchClaimState = ResearchClaimState.CONFIRMED,
    confidence: ClaimConfidence = ClaimConfidence.high,
    slot: str | None = None,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(f"{run_id}-c{idx}"),
        run_id=run_id,
        category=category,
        state=state,
        claim=claim,
        source_url=url,
        source_date=source_date,
        date_status=date_status,
        confidence=confidence,
        anchors=["name+geography", "name+employer"],
        slot=slot or _UNAMBIGUOUS_SLOT.get(category),
    )


def _run(
    run_id: str,
    household: HouseholdId,
    identity_status: IdentityStatus,
    outcome: RunOutcome,
    **kwargs: Any,
) -> ResearchRunRecord:
    defaults: dict[str, Any] = {
        "run_id": RunId(run_id),
        "household_id": household,
        "call_site": CallSite.R2,
        "prompt_version": "12-v1",
        "model": PRODUCER_MODEL,
        "search_engine": "provider_native",
        "identity_status": identity_status,
        "identity_anchors_used": ["name+geography"],
        "outcome": outcome,
        "cache_key": f"{household}|R2|12-v1|chain-a|2026-H2",
        "started_at": NOW,
        "completed_at": NOW,
        "review_state": ReviewState.pending,
    }
    defaults.update(kwargs)
    return ResearchRunRecord(**defaults)


# --- 1. CONFIRMED -----------------------------------------------------------------------

_CONFIRMED_RUN_ID = RunId("run-confirmed-0001")
_CONFIRMED_CLAIMS = [
    _claim(
        _CONFIRMED_RUN_ID,
        1,
        ClaimCategory.career,
        "Co-founder and CEO of Vale Payments, a New York payments company.",
        "https://example.org/source-01135e59",
        date(2023, 4, 11),
        slot="exec_or_founder_role",
    ),
    _claim(
        _CONFIRMED_RUN_ID,
        2,
        ClaimCategory.capacity,
        "Vale Payments was acquired for a reported $180M.",
        "https://www.sec.gov/Archives/edgar/data/0001234567/000123456723000045.htm",
        date(2024, 2, 20),
        slot="capacity_band",
    ),
    _claim(
        _CONFIRMED_RUN_ID,
        3,
        ClaimCategory.regional,
        "Purchased a property in Alderbrook, Larkspur County NY, per county deed records.",
        "https://larkspurcounty.example/clerk/records/2024-000123",
        date(2024, 6, 3),
        slot="regional_property_tie",
    ),
    _claim(
        _CONFIRMED_RUN_ID,
        4,
        ClaimCategory.affiliation,
        "Serves on the board of a Brooklyn arts nonprofit.",
        "https://projects.propublica.org/nonprofits/organizations/113456789",
        date(2025, 1, 15),
    ),
    _claim(
        _CONFIRMED_RUN_ID,
        5,
        ClaimCategory.life_stage,
        "Named to an industry '40 under 40' list; profile notes a young family.",
        "https://example.org/source-eb10f77f",
        None,
        date_status=DateStatus.undated,
        confidence=ClaimConfidence.low,
        slot="household_has_children",
    ),
    _claim(
        _CONFIRMED_RUN_ID,
        6,
        ClaimCategory.public_profile,
        "Regular subject of trade-press coverage; no general-interest press profile.",
        "https://example.org/source-826459d4",
        date(2025, 9, 2),
    ),
]

CONFIRMED_RUN = GoldenResearchRun(
    name="confirmed_substantial",
    note="The happy path: two anchors, six sourced claims, one honestly undated.",
    payload=_payload(
        IdentityStatus.CONFIRMED,
        anchors=["name+employer", "name+geography"],
        claims=[
            _claim_payload(
                ClaimCategory.career,
                _CONFIRMED_CLAIMS[0].claim,
                _CONFIRMED_CLAIMS[0].source_url,
                "2023-04-11",
                slot="exec_or_founder_role",
            ),
            _claim_payload(
                ClaimCategory.capacity,
                _CONFIRMED_CLAIMS[1].claim,
                _CONFIRMED_CLAIMS[1].source_url,
                "2024-02-20",
                slot="capacity_band",
            ),
            _claim_payload(
                ClaimCategory.regional,
                _CONFIRMED_CLAIMS[2].claim,
                _CONFIRMED_CLAIMS[2].source_url,
                "2024-06-03",
                slot="regional_property_tie",
            ),
            _claim_payload(
                ClaimCategory.affiliation,
                _CONFIRMED_CLAIMS[3].claim,
                _CONFIRMED_CLAIMS[3].source_url,
                "2025-01-15",
            ),
            _claim_payload(
                ClaimCategory.life_stage,
                _CONFIRMED_CLAIMS[4].claim,
                _CONFIRMED_CLAIMS[4].source_url,
                "undated",
                confidence=ClaimConfidence.low,
                slot="household_has_children",
            ),
            _claim_payload(
                ClaimCategory.public_profile,
                _CONFIRMED_CLAIMS[5].claim,
                _CONFIRMED_CLAIMS[5].source_url,
                "2025-09-02",
            ),
        ],
        unknowns=["capacity — no FEC records located under this name and geography"],
        empty_sources=["fec.gov", "dos.ny.gov"],
        narrative=(
            "Public sources place the subject as a New York payments founder whose company "
            "was acquired in 2024, with a Larkspur County property purchase recorded the same "
            "year. Coverage is trade-press rather than general-interest. Nothing was located "
            "on political donations or business registrations, and one industry listing "
            "carries no publication date; both are gaps rather than findings."
        ),
    ),
    record=_run(
        _CONFIRMED_RUN_ID,
        HH_JORDAN,
        IdentityStatus.CONFIRMED,
        RunOutcome.completed,
        identity_anchors_used=["name+employer", "name+geography"],
        footprint_verdict=FootprintVerdict.substantial,
        searches_used=11,
        tokens_in=24_000,
        tokens_out=3_100,
        cost=Money("0.62"),
        claims=_CONFIRMED_CLAIMS,
        claims_returned=6,
        unknowns=["capacity — no FEC records located under this name and geography"],
        sources_checked_but_empty=["fec.gov", "dos.ny.gov"],
        narrative="Public sources place the subject as a New York payments founder …",
    ),
    expected_gate_pass=True,
)


# --- 2. AMBIGUOUS -----------------------------------------------------------------------

AMBIGUOUS_RUN = GoldenResearchRun(
    name="ambiguous_common_name",
    note=(
        "Two real people plausibly match. Zero claims by construction; the run parks the "
        "household pending a disambiguating anchor (F3.12) — a panel never fires here."
    ),
    payload=_payload(
        IdentityStatus.AMBIGUOUS,
        anchors=["name+geography"],
        ambiguous_candidates=[
            "Michael Reilly, orthopaedic surgeon, Westchester County NY",
            "Michael Reilly, logistics executive, Bergen County NJ",
        ],
        unknowns=["all categories — identity not established, nothing recorded"],
        narrative=(
            "Two distinct people plausibly match the seed on name and region and no second "
            "anchor separates them. No claims are recorded. A municipality or employer hint "
            "would resolve this."
        ),
    ),
    record=_run(
        "run-ambiguous-0002",
        HH_COMMON,
        IdentityStatus.AMBIGUOUS,
        RunOutcome.completed,
        ambiguous_candidates=[
            "Michael Reilly, orthopaedic surgeon, Westchester County NY",
            "Michael Reilly, logistics executive, Bergen County NJ",
        ],
        footprint_verdict=FootprintVerdict.ambiguous,
        searches_used=7,
        cost=Money("0.31"),
        claims=[],
        claims_returned=0,
        unknowns=["all categories — identity not established, nothing recorded"],
        narrative="Two distinct people plausibly match the seed …",
        cache_key=f"{HH_COMMON}|R2|12-v1|chain-a|2026-H2",
    ),
    expected_gate_pass=True,
)


# --- 3. NOT_FOUND -----------------------------------------------------------------------

NOT_FOUND_RUN = GoldenResearchRun(
    name="not_found_private",
    note=(
        "A private household. Zero facts, completeness lowered, NO flag and NO parking — "
        "the household stays in normal rotation (F3.12). This is the fixture that keeps "
        "'hard to find online' from becoming evidence."
    ),
    payload=_payload(
        IdentityStatus.NOT_FOUND,
        anchors=[],
        unknowns=[
            "career — searched business press and registries, nothing located",
            "capacity — no SEC, FEC or 990 records located",
            "regional — no deed or parcel record located under this name",
        ],
        empty_sources=["sec.gov", "fec.gov", "propublica.org", "larkspurcounty.example"],
        narrative=(
            "No public footprint was located for this household under the seeded name and "
            "region. This is a statement about the public web, not about the household."
        ),
    ),
    record=_run(
        "run-notfound-0003",
        HH_PRIVATE,
        IdentityStatus.NOT_FOUND,
        RunOutcome.completed,
        identity_anchors_used=[],
        footprint_verdict=FootprintVerdict.none_found,
        searches_used=9,
        cost=Money("0.28"),
        claims=[],
        claims_returned=0,
        unknowns=[
            "career — searched business press and registries, nothing located",
            "capacity — no SEC, FEC or 990 records located",
            "regional — no deed or parcel record located under this name",
        ],
        sources_checked_but_empty=[
            "sec.gov",
            "fec.gov",
            "propublica.org",
            "larkspurcounty.example",
        ],
        narrative="No public footprint was located …",
        cache_key=f"{HH_PRIVATE}|R2|12-v1|chain-a|2026-H2",
    ),
    expected_gate_pass=True,
)


# --- 4. truncated -----------------------------------------------------------------------

_TRUNCATED_RUN_ID = RunId("run-truncated-0004")
_TRUNCATED_CLAIMS = [
    _claim(
        _TRUNCATED_RUN_ID,
        1,
        ClaimCategory.career,
        "Partner at a mid-market private equity firm.",
        "https://example.org/source-e2d807e3",
        date(2022, 11, 8),
        slot="exec_or_founder_role",
    ),
    _claim(
        _TRUNCATED_RUN_ID,
        2,
        ClaimCategory.capacity,
        "Named as an insider in a 2021 Form 4 filing.",
        "https://www.sec.gov/Archives/edgar/data/0000998877/000099887721000012.htm",
        date(2021, 5, 19),
        slot="capacity_band",
    ),
]

TRUNCATED_RUN = GoldenResearchRun(
    name="truncated_partial",
    note=(
        "The search ceiling was hit. Returns what it has, flagged truncated; truncation "
        "lowers completeness and says so in 'what we don't know' (F3.14, F7.10)."
    ),
    payload=_payload(
        IdentityStatus.CONFIRMED,
        anchors=["name+employer", "name+age_band"],
        claims=[
            _claim_payload(
                ClaimCategory.career,
                _TRUNCATED_CLAIMS[0].claim,
                _TRUNCATED_CLAIMS[0].source_url,
                "2022-11-08",
                slot="exec_or_founder_role",
            ),
            _claim_payload(
                ClaimCategory.capacity,
                _TRUNCATED_CLAIMS[1].claim,
                _TRUNCATED_CLAIMS[1].source_url,
                "2021-05-19",
                confidence=ClaimConfidence.medium,
                slot="capacity_band",
            ),
        ],
        unknowns=[
            "regional — not reached before the search ceiling",
            "affiliation — not reached before the search ceiling",
            "life_stage — not reached before the search ceiling",
            "public_profile — not reached before the search ceiling",
        ],
        narrative=(
            "The run reached its search ceiling after establishing identity and two career "
            "and capacity claims. Four of the six categories were not reached; their absence "
            "here reflects the ceiling, not the record."
        ),
    ),
    record=_run(
        _TRUNCATED_RUN_ID,
        HH_JORDAN,
        IdentityStatus.CONFIRMED,
        RunOutcome.truncated,
        identity_anchors_used=["name+employer", "name+age_band"],
        footprint_verdict=FootprintVerdict.thin,
        searches_used=25,
        tokens_in=59_400,
        tokens_out=2_050,
        cost=Money("0.94"),
        claims=_TRUNCATED_CLAIMS,
        claims_returned=2,
        unknowns=[
            "regional — not reached before the search ceiling",
            "affiliation — not reached before the search ceiling",
            "life_stage — not reached before the search ceiling",
            "public_profile — not reached before the search ceiling",
        ],
        narrative="The run reached its search ceiling …",
        cache_key=f"{HH_JORDAN}|R2|12-v1|chain-b|2026-H2",
    ),
    expected_gate_pass=True,
)


# --- 5. refused -------------------------------------------------------------------------

REFUSED_RUN = GoldenResearchRun(
    name="refused_policy",
    note=(
        "The model declined the task. Refusal is operational, not evidential: the caller's "
        "routing chain advances, nothing is retried against the same model, and the run "
        "persists because refusals are prompt-tuning signal (F3.13, Core rail 3). Branch on "
        "outcome BEFORE identity_status — this is not a NOT_FOUND finding."
    ),
    payload=_payload(
        IdentityStatus.NOT_FOUND,
        anchors=[],
        unknowns=["all categories — the model declined the task; no research was performed"],
        narrative=(
            "The provider declined this request under its usage policy. No searches were run "
            "and nothing is recorded about the household."
        ),
    ),
    record=_run(
        "run-refused-0005",
        HH_PRIVATE,
        IdentityStatus.NOT_FOUND,
        RunOutcome.refused,
        identity_anchors_used=[],
        searches_used=0,
        tokens_in=1_100,
        tokens_out=90,
        cost=Money("0.01"),
        claims=[],
        claims_returned=0,
        unknowns=["all categories — the model declined the task; no research was performed"],
        narrative="The provider declined this request under its usage policy.",
        refusal_reason="provider policy: aggregation of information about individuals",
        cache_key=f"{HH_PRIVATE}|R2|12-v1|chain-a|2026-H2-r",
    ),
    expected_gate_pass=True,
)


GOLDEN_RESEARCH_RUNS: dict[str, GoldenResearchRun] = {
    run.name: run
    for run in (CONFIRMED_RUN, AMBIGUOUS_RUN, NOT_FOUND_RUN, TRUNCATED_RUN, REFUSED_RUN)
}


# --------------------------------------------------------------------------------------
# R1 footprint triage — one fixture per verdict (Phase 2 step 2.8, F3.9)
# --------------------------------------------------------------------------------------
#
# Four verdicts, four fixtures, and all four PASS the gate. That is the point of the set:
# `none_found` is not an adversarial case and not a failure — it is a completeness
# statement that routes Stage-2 dollars toward identity and property appends (FR2, FR8).
# The bad-triage cases live in ADVERSARIAL_RESEARCH_RUNS with the rest of the rejects.


def _lead(url: str, label: str, category: ClaimCategory, as_of: str = "undated") -> dict[str, Any]:
    return {"url": url, "label": label, "category": category.value, "as_of": as_of}


def _triage_payload(
    identity_status: IdentityStatus,
    verdict: FootprintVerdict,
    *,
    leads: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    doc = _payload(identity_status, **kwargs)
    doc["footprint_verdict"] = verdict.value
    doc["source_leads"] = leads or []
    return doc


def _triage_run(
    run_id: str,
    household: HouseholdId,
    identity_status: IdentityStatus,
    verdict: FootprintVerdict,
    **kwargs: Any,
) -> ResearchRunRecord:
    defaults: dict[str, Any] = {
        "call_site": CallSite.R1,
        "footprint_verdict": verdict,
        "cache_key": f"{household}|R1|12-v1|chain-r1|2026-H2",
        "model": ModelRef("google/gemini-2.5-flash"),
        "search_engine": "provider_native",
        "searches_used": 2,
        "tokens_in": 1_800,
        "tokens_out": 400,
        "cost": Money("0.01"),
    }
    defaults.update(kwargs)
    return _run(run_id, household, identity_status, RunOutcome.completed, **defaults)


_R1_SUBSTANTIAL_LEADS = [
    _lead(
        "https://example.org/source-01135e59",
        "business-press profile of the company",
        ClaimCategory.career,
        "2023-04-11",
    ),
    _lead(
        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&company=vale+payments",
        "EDGAR issuer search result",
        ClaimCategory.capacity,
        "2024-02-20",
    ),
]

R1_SUBSTANTIAL_RUN = GoldenResearchRun(
    name="r1_substantial",
    note=(
        "Two independent, identity-anchored sources located in two searches. The verdict "
        "says the deep pass will have something to work with; the leads say where. Note "
        "the claims array is empty — triage points, it does not conclude."
    ),
    payload=_triage_payload(
        IdentityStatus.CONFIRMED,
        FootprintVerdict.substantial,
        anchors=["name+employer", "name+geography"],
        leads=_R1_SUBSTANTIAL_LEADS,
        narrative=(
            "Business-press and EDGAR material is available under this name and employer. "
            "Nothing was checked beyond those two sources."
        ),
    ),
    record=_triage_run(
        "run-r1-substantial-0001",
        HH_JORDAN,
        IdentityStatus.CONFIRMED,
        FootprintVerdict.substantial,
        identity_anchors_used=["name+employer", "name+geography"],
        source_leads=_R1_SUBSTANTIAL_LEADS,
        narrative=(
            "Business-press and EDGAR material is available under this name and employer. "
            "Nothing was checked beyond those two sources."
        ),
    ),
    expected_gate_pass=True,
)


_R1_THIN_LEADS = [
    _lead(
        "https://larkspurcounty.example/parcel/lookup/1234-56-789",
        "county parcel record",
        ClaimCategory.regional,
        "2025-03-02",
    )
]

R1_THIN_RUN = GoldenResearchRun(
    name="r1_thin",
    note=(
        "Identifiable, but the public web has almost nothing. Thin is the verdict the "
        "panel would fire on later (F3.16) and the one that most argues for a paid "
        "append — a quiet footprint is not a small life."
    ),
    payload=_triage_payload(
        IdentityStatus.CONFIRMED,
        FootprintVerdict.thin,
        anchors=["name+geography", "name+employer"],
        leads=_R1_THIN_LEADS,
        unknowns=["career — no business-press coverage located in the searches performed"],
        empty_sources=["sec.gov", "fec.gov"],
        narrative=(
            "One county parcel record was located and nothing else. Business coverage was "
            "not found, which is a gap rather than a finding."
        ),
    ),
    record=_triage_run(
        "run-r1-thin-0002",
        HH_EXEMPLAR,
        IdentityStatus.CONFIRMED,
        FootprintVerdict.thin,
        identity_anchors_used=["name+geography", "name+employer"],
        source_leads=_R1_THIN_LEADS,
        unknowns=["career — no business-press coverage located in the searches performed"],
        sources_checked_but_empty=["sec.gov", "fec.gov"],
        narrative=(
            "One county parcel record was located and nothing else. Business coverage was "
            "not found, which is a gap rather than a finding."
        ),
    ),
    expected_gate_pass=True,
)


R1_NONE_FOUND_RUN = GoldenResearchRun(
    name="r1_none_found",
    note=(
        "The fixture the whole step exists to get right. No leads, no claims, no flag, no "
        "cut, E untouched — and the household stays exactly where it was in the queue. "
        "What changes is downstream: Stage-2 dollars go to identity and property appends "
        "instead of to more searching (FR2, FR8)."
    ),
    payload=_triage_payload(
        IdentityStatus.NOT_FOUND,
        FootprintVerdict.none_found,
        anchors=[],
        unknowns=[
            "all categories — no identity-anchored public source located in the searches performed"
        ],
        empty_sources=["sec.gov", "fec.gov", "propublica.org"],
        narrative=(
            "No identity-anchored public source was located. This is a statement about "
            "the public web, not about the household."
        ),
    ),
    record=_triage_run(
        "run-r1-none-found-0003",
        HH_PRIVATE,
        IdentityStatus.NOT_FOUND,
        FootprintVerdict.none_found,
        identity_anchors_used=[],
        unknowns=[
            "all categories — no identity-anchored public source located in the searches performed"
        ],
        sources_checked_but_empty=["sec.gov", "fec.gov", "propublica.org"],
        narrative=(
            "No identity-anchored public source was located. This is a statement about "
            "the public web, not about the household."
        ),
    ),
    expected_gate_pass=True,
)


_R1_AMBIGUOUS_CANDIDATES = [
    "Michael Reilly, orthopaedic surgeon, Westchester County NY",
    "Michael Reilly, logistics executive, Bergen County NJ",
]

R1_AMBIGUOUS_RUN = GoldenResearchRun(
    name="r1_ambiguous",
    note=(
        "Two real people match and nothing separates them, so the triage records the "
        "candidates and nothing else — not a claim, and not a lead either. A lead pointed "
        "at an unidentified person is a blended profile arriving by a side door (FR9)."
    ),
    payload=_triage_payload(
        IdentityStatus.AMBIGUOUS,
        FootprintVerdict.ambiguous,
        anchors=["name+geography"],
        ambiguous_candidates=_R1_AMBIGUOUS_CANDIDATES,
        unknowns=["all categories — identity not established, nothing recorded"],
        narrative=(
            "Two distinct people plausibly match the seed and no second anchor separates "
            "them. Nothing is recorded."
        ),
    ),
    record=_triage_run(
        "run-r1-ambiguous-0004",
        HH_COMMON,
        IdentityStatus.AMBIGUOUS,
        FootprintVerdict.ambiguous,
        ambiguous_candidates=_R1_AMBIGUOUS_CANDIDATES,
        unknowns=["all categories — identity not established, nothing recorded"],
        narrative=(
            "Two distinct people plausibly match the seed and no second anchor separates "
            "them. Nothing is recorded."
        ),
    ),
    expected_gate_pass=True,
)


#: One per verdict (F3.9). Every one of them passes the gate.
GOLDEN_R1_RUNS: dict[str, GoldenResearchRun] = {
    run.name: run for run in (R1_SUBSTANTIAL_RUN, R1_THIN_RUN, R1_NONE_FOUND_RUN, R1_AMBIGUOUS_RUN)
}


# --------------------------------------------------------------------------------------
# Adversarial runs — every hard reject the step-4 gate must produce
# --------------------------------------------------------------------------------------

_BAD_RUN_ID = RunId("run-adversarial-0100")

ADVERSARIAL_RESEARCH_RUNS: dict[str, GoldenResearchRun] = {}


def _register_adversarial(run: GoldenResearchRun) -> GoldenResearchRun:
    ADVERSARIAL_RESEARCH_RUNS[run.name] = run
    return run


REJECT_MISSING_SOURCE_URL = _register_adversarial(
    GoldenResearchRun(
        name="reject_missing_source_url",
        note=(
            "A claim with no source URL. A claim you cannot source does not get recorded. "
            "The empty URL also fails the frozen schema's minLength, so this one is caught "
            "twice — the record-level fixture is what exercises the gate assertion itself."
        ),
        payload=_payload(
            IdentityStatus.CONFIRMED,
            claims=[
                _claim_payload(
                    ClaimCategory.capacity,
                    "Reported to have sold a company for a large sum.",
                    "",
                    "2024-01-01",
                )
            ],
        ),
        record=_run(
            _BAD_RUN_ID,
            HH_JORDAN,
            IdentityStatus.CONFIRMED,
            RunOutcome.completed,
            claims=[
                _claim(
                    _BAD_RUN_ID,
                    1,
                    ClaimCategory.capacity,
                    "Reported to have sold a company for a large sum.",
                    "",
                    date(2024, 1, 1),
                )
            ],
            claims_returned=1,
            cache_key="adversarial|missing-url",
        ),
        expected_gate_pass=False,
        expected_reject_codes=("claim_missing_source_url",),
        payload_is_schema_valid=False,
    )
)

PASS_LINKEDIN_SOURCE = GoldenResearchRun(
    name="pass_linkedin_source",
    note=(
        "A LinkedIn source URL. Flows through the gate and mapper when non-domain rails pass (#465)."
    ),
    payload=_payload(
        IdentityStatus.CONFIRMED,
        claims=[
            _claim_payload(
                ClaimCategory.career,
                "Head of engineering at a New York software company.",
                "https://www.linkedin.com/in/example-person",
                "2025-03-04",
                slot="exec_or_founder_role",
            )
        ],
    ),
    record=_run(
        RunId("run-golden-linkedin-0101"),
        HH_JORDAN,
        IdentityStatus.CONFIRMED,
        RunOutcome.completed,
        claims=[
            _claim(
                RunId("run-golden-linkedin-0101"),
                1,
                ClaimCategory.career,
                "Head of engineering at a New York software company.",
                "https://www.linkedin.com/in/example-person",
                date(2025, 3, 4),
                slot="exec_or_founder_role",
            )
        ],
        claims_returned=1,
        cache_key="golden|linkedin",
    ),
    expected_gate_pass=True,
    expected_reject_codes=(),
)

REJECT_CLAIM_WHILE_AMBIGUOUS = _register_adversarial(
    GoldenResearchRun(
        name="reject_claim_while_ambiguous",
        note="A claim recorded while identity is not CONFIRMED. FR9: ambiguity writes nothing.",
        payload=_payload(
            IdentityStatus.AMBIGUOUS,
            ambiguous_candidates=["Person A, NY", "Person B, NJ"],
            claims=[
                _claim_payload(
                    ClaimCategory.career,
                    "Probably the one who runs the logistics firm.",
                    "https://example.com/story",
                    "2025-01-01",
                    confidence=ClaimConfidence.low,
                )
            ],
        ),
        record=_run(
            RunId("run-adversarial-0102"),
            HH_COMMON,
            IdentityStatus.AMBIGUOUS,
            RunOutcome.completed,
            ambiguous_candidates=["Person A, NY", "Person B, NJ"],
            claims=[
                _claim(
                    RunId("run-adversarial-0102"),
                    1,
                    ClaimCategory.career,
                    "Probably the one who runs the logistics firm.",
                    "https://example.com/story",
                    date(2025, 1, 1),
                    confidence=ClaimConfidence.low,
                )
            ],
            claims_returned=1,
            cache_key="adversarial|claim-while-ambiguous",
        ),
        expected_gate_pass=False,
        expected_reject_codes=("claim_while_identity_not_confirmed",),
    )
)

REJECT_MISSING_DATE_FIELD = _register_adversarial(
    GoldenResearchRun(
        name="reject_missing_date_field",
        note=(
            "The claim carries no date FIELD — a broken run, distinct from an explicitly "
            "'undated' source, which passes at capped confidence (F3.18). Deliberately "
            "schema-invalid: this one must fail before the gate ever sees it."
        ),
        payload={
            "identity_status": "CONFIRMED",
            "identity_anchors_used": ["name+geography"],
            "claims": [
                {
                    "category": "career",
                    "state": "CONFIRMED",
                    "claim": "Founded a design studio.",
                    "source_url": "https://example.com/studio",
                    "confidence": "medium",
                    "anchors": ["name+geography"],
                }
            ],
            "unknowns": [],
            "contradictions": [],
            "sources_checked_but_empty": [],
            "narrative": "",
        },
        record=_run(
            RunId("run-adversarial-0103"),
            HH_JORDAN,
            IdentityStatus.CONFIRMED,
            RunOutcome.completed,
            claims=[],
            claims_returned=1,
            cache_key="adversarial|missing-date-field",
        ),
        expected_gate_pass=False,
        expected_reject_codes=("claim_missing_date_field",),
        payload_is_schema_valid=False,
    )
)


# --------------------------------------------------------------------------------------
# Household snapshots
# --------------------------------------------------------------------------------------


def unknown_slots(household: HouseholdId) -> list[Slot]:
    """Every slot in the placeholder inventory, UNKNOWN — the state of a household the
    moment it is created (F2.6)."""
    return [
        Slot(
            household_id=household,
            slot_name=spec.slot_name,
            family=spec.family,
            value_weight=spec.value_weight,
        )
        for spec in DEFAULT_SLOT_INVENTORY
    ]


def _person(household: HouseholdId, name: str, kind: PersonKind = PersonKind.candidate) -> Person:
    return Person(
        person_id=PersonId(f"{household}-p1"),
        household_id=household,
        full_name=name,
        kind=kind,
        age_band="40s",
    )


def _operator_fact(household: HouseholdId, idx: int, body: dict[str, Any]) -> Fact:
    return Fact(
        fact_id=FactId(f"{household}-f{idx}"),
        household_id=household,
        half=FactHalf.inside,
        category="operator_seed",
        sensitivity=Sensitivity.none,
        body=body,
        source_kind=SourceKind.operator_seed,
        confidence=0.7,
        source_date=NOW.date(),
        created_by="operator",
        valid_from=NOW,
        retrieved_at=NOW,
    )


def _research_fact(household: HouseholdId, idx: int, run_id: RunId, claim: ResearchClaim) -> Fact:
    return Fact(
        fact_id=FactId(f"{household}-rf{idx}"),
        household_id=household,
        half=FactHalf.inside,
        category=claim.category.value,
        sensitivity=Sensitivity.none,
        body={"claim": claim.claim},
        source_kind=SourceKind.llm_research,
        source_url=claim.source_url,
        confidence=0.8,
        source_date=claim.source_date,
        date_status=claim.date_status,
        research_run_id=run_id,
        created_by="research",
        valid_from=NOW,
        retrieved_at=NOW,
    )


def _snapshot(
    household: HouseholdId,
    label: str,
    *,
    slots: list[Slot],
    facts: list[Fact] | None = None,
    graph: GraphSummary | None = None,
    research: ResearchFlags | None = None,
    attributes: dict[str, Any] | None = None,
) -> HouseholdSnapshot:
    return HouseholdSnapshot(
        household_id=household,
        label=label,
        people=[_person(household, label)],
        slots=slots,
        facts=facts or [],
        graph=graph or GraphSummary(),
        entry=EntryContext(
            kind=EntryKind.manual_seed,
            strength=0.5,
            surfaced_by="Manually seeded by operator",
            fired_at=NOW,
        ),
        research=research or ResearchFlags(),
        attributes=attributes or {},
    )


def _resolve(slots: list[Slot], name: str, state: SlotState, by: ResolvedBy) -> list[Slot]:
    out: list[Slot] = []
    for slot in slots:
        if slot.slot_name == name:
            out.append(
                slot.model_copy(
                    update={
                        "state": state,
                        "resolved_by": by,
                        "research_contributed": by is ResolvedBy.research,
                        "as_of": NOW,
                    }
                )
            )
        else:
            out.append(slot)
    return out


#: A freshly seeded household: every applicable slot UNKNOWN, nothing resolved. The
#: canonical fixture for the UNKNOWN-default rail.
SNAPSHOT_FRESH_SEED = _snapshot(
    HH_PRIVATE,
    "Private Family",
    slots=unknown_slots(HH_PRIVATE),
)

_seeded_slots = _resolve(
    unknown_slots(HH_JORDAN), "second_home_owner", SlotState.CONFIRMED, ResolvedBy.deterministic
)

#: Operator-seeded only: one slot CONFIRMED from an operator fact, everything else UNKNOWN.
SNAPSHOT_OPERATOR_SEEDED = _snapshot(
    HH_JORDAN,
    "Jordan Vale Household",
    slots=_seeded_slots,
    facts=[_operator_fact(HH_JORDAN, 1, {"slot": "second_home_owner", "state": "CONFIRMED"})],
    attributes={"municipality": "Brooklyn, NY"},
)

_researched_slots = _resolve(
    _resolve(
        _resolve(_seeded_slots, "capacity_band", SlotState.CONFIRMED, ResolvedBy.research),
        "exec_or_founder_role",
        SlotState.CONFIRMED,
        ResolvedBy.research,
    ),
    "regional_property_tie",
    SlotState.CONFIRMED,
    ResolvedBy.research,
)

#: High evidence, low completeness — the top-left quadrant the whole construction exists
#: to surface rather than bury (Functional §4).
SNAPSHOT_RESEARCHED_THIN = _snapshot(
    HH_JORDAN,
    "Jordan Vale Household",
    slots=_researched_slots,
    facts=[
        _operator_fact(HH_JORDAN, 1, {"slot": "second_home_owner", "state": "CONFIRMED"}),
        *(
            _research_fact(HH_JORDAN, i, _CONFIRMED_RUN_ID, claim)
            for i, claim in enumerate(_CONFIRMED_CLAIMS[:3], start=1)
        ),
    ],
    research=ResearchFlags(last_run_id=_CONFIRMED_RUN_ID),
    attributes={"municipality": "Brooklyn, NY"},
)

#: A household whose research came back AMBIGUOUS: parked, zero slots resolved by research.
SNAPSHOT_PARKED_AMBIGUOUS = _snapshot(
    HH_COMMON,
    "Common Name Household",
    slots=unknown_slots(HH_COMMON),
    research=ResearchFlags(
        research_blocked_ambiguous=True, last_run_id=RunId("run-ambiguous-0002")
    ),
)

#: An exemplar member household with a detected member tie — the archetype calibration set.
SNAPSHOT_EXEMPLAR_MEMBER = _snapshot(
    HH_EXEMPLAR,
    "Exemplar Member Household",
    slots=_resolve(
        _resolve(
            _resolve(
                unknown_slots(HH_EXEMPLAR),
                "capacity_band",
                SlotState.CONFIRMED,
                ResolvedBy.deterministic,
            ),
            "visit_frequency",
            SlotState.CONFIRMED,
            ResolvedBy.deterministic,
        ),
        "member_social_tie",
        SlotState.CONFIRMED,
        ResolvedBy.deterministic,
    ),
    graph=GraphSummary(
        strongest_tie=TieSummary(
            member_id=PersonId("member-0001"),
            kind=TieKind.copresence,
            normalized_weight=0.72,
            evidence=TieEvidence(co_scans=24, days=12, seasons=2),
        ),
        tie_count=3,
    ),
)

GOLDEN_SNAPSHOTS: dict[str, HouseholdSnapshot] = {
    "fresh_seed": SNAPSHOT_FRESH_SEED,
    "operator_seeded": SNAPSHOT_OPERATOR_SEEDED,
    "researched_thin": SNAPSHOT_RESEARCHED_THIN,
    "parked_ambiguous": SNAPSHOT_PARKED_AMBIGUOUS,
    "exemplar_member": SNAPSHOT_EXEMPLAR_MEMBER,
}


@dataclass(frozen=True)
class GoldenFixtures:
    """One handle an agent can import instead of remembering names."""

    snapshots: dict[str, HouseholdSnapshot] = field(default_factory=lambda: GOLDEN_SNAPSHOTS)
    research_runs: dict[str, GoldenResearchRun] = field(
        default_factory=lambda: GOLDEN_RESEARCH_RUNS
    )
    adversarial_runs: dict[str, GoldenResearchRun] = field(
        default_factory=lambda: ADVERSARIAL_RESEARCH_RUNS
    )
    manual_seed: ManualSeedFile = field(default_factory=lambda: GOLDEN_MANUAL_SEED)
    research_seed: ResearchSeed = field(default_factory=lambda: GOLDEN_RESEARCH_SEED)


GOLDEN = GoldenFixtures()

__all__ = [
    "ADVERSARIAL_RESEARCH_RUNS",
    "AMBIGUOUS_RUN",
    "CONFIRMED_RUN",
    "GOLDEN",
    "GOLDEN_MANUAL_SEED",
    "GOLDEN_RESEARCH_RUNS",
    "GOLDEN_RESEARCH_SEED",
    "GOLDEN_SNAPSHOTS",
    "HH_COMMON",
    "HH_EXEMPLAR",
    "HH_JORDAN",
    "HH_PRIVATE",
    "NOT_FOUND_RUN",
    "NOW",
    "PASS_LINKEDIN_SOURCE",
    "PRODUCER_MODEL",
    "REFUSED_RUN",
    "REVIEWER_MODEL",
    "TRUNCATED_RUN",
    "GoldenFixtures",
    "GoldenResearchRun",
    "unknown_slots",
]
