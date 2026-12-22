"""The adversarial narrative corpus and its production-path regression tests."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.gates import GATE_REJECT_CODES
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.testing import ADVERSARIAL_RESEARCH_RUNS, GOLDEN_RESEARCH_RUNS
from mip_gates import ReviewGates
from mip_gates.assertions import assert_narrative_backed_by_claims
from mip_gates.replay import CorpusEntry, load_corpus, scan_corpus_entry

CORPUS = Path(__file__).parent / "fixtures" / "narrative_corpus.jsonl"


def _run(narrative: str, *, source_date: date = date(2026, 7, 6)) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId("run-date-regression"),
        household_id=HouseholdId("hh-date-regression"),
        call_site="R2",
        prompt_version="12-v1.1",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key=f"date-regression:{narrative}",
        claims=[
            ResearchClaim(
                claim_id=ClaimId("claim-date-regression"),
                run_id=RunId("run-date-regression"),
                category=ClaimCategory.career,
                state=ResearchClaimState.CONFIRMED,
                claim="Acme announced the launch.",
                source_url="https://example.test/source",
                source_date=source_date,
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
            )
        ],
        claims_returned=1,
        narrative=narrative,
    )


@pytest.mark.parametrize(
    "narrative",
    [
        "Acme's July 6, 2026 launch announcement.",
        "Acme's 6 July 2026 launch announcement.",
        "Acme's Jul 6, 2026 launch announcement.",
    ],
)
def test_prose_month_name_date_is_backed_by_claim_source_date(narrative: str) -> None:
    assert assert_narrative_backed_by_claims(_run(narrative)) is None


def test_unrelated_date_still_rejects() -> None:
    reason = assert_narrative_backed_by_claims(
        _run("Acme issued a March 2, 2019 launch announcement.")
    )

    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert all(token in reason.detail.lower() for token in ("march", "2", "2019"))


def test_a_claims_decade_does_not_back_the_narratives_bare_boundary_year() -> None:
    candidate = _run("Acme was founded in 2010.").model_copy(
        update={
            "claims": [
                _run("")
                .claims[0]
                .model_copy(update={"claim": "Acme grew rapidly through the 2010s."})
            ]
        }
    )

    reason = assert_narrative_backed_by_claims(candidate)

    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "2010" in reason.detail


def test_corpus_entries_are_well_formed() -> None:
    entries = load_corpus(CORPUS)

    assert entries
    for entry in entries:
        assert entry.expected in {"accept", "reject"}
        assert entry.expected_codes == tuple(dict.fromkeys(entry.expected_codes))
        assert set(entry.expected_codes) <= set(GATE_REJECT_CODES)
        assert bool(entry.expected_codes) is (entry.expected == "reject")
        assert entry.provenance
        for claim in entry.claims:
            assert (
                {"claim", "source_date"}
                <= set(claim)
                <= {
                    "claim",
                    "source_date",
                    "source_url",
                }
            )


@pytest.mark.parametrize(
    "entry",
    load_corpus(CORPUS),
    ids=lambda entry: f"line-{entry.line_number}-{entry.provenance}",
)
def test_every_corpus_entry_scans_to_its_expected_outcome(entry: CorpusEntry) -> None:
    scan = scan_corpus_entry(entry)

    assert scan.observed == scan.entry.expected, scan.entry.provenance
    assert scan.observed_codes == scan.entry.expected_codes, scan.entry.provenance


def test_existing_goldens_unchanged() -> None:
    rows: list[dict[str, object]] = []
    for family, fixtures in (
        ("clean", GOLDEN_RESEARCH_RUNS),
        ("adversarial", ADVERSARIAL_RESEARCH_RUNS),
    ):
        for name in sorted(fixtures):
            fixture = fixtures[name]
            verdict = ReviewGates().review_research(fixture.record, fixture.record.claims)
            rows.append(
                {
                    "family": family,
                    "name": name,
                    "passed": verdict.passed,
                    "reasons": [reason.model_dump(mode="json") for reason in verdict.reasons],
                }
            )
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()

    assert len(payload) == 1321
    assert hashlib.sha256(payload).hexdigest() == (
        "c588822c707c3a66244a03997279e2a511886b737065bca25ba438d5c5941917"
    )
