from __future__ import annotations

from packages.features.tests.fixtures.households import fixture_corpus

from mip_contracts.evidence import EvidenceSubjectAttribution, EvidenceTemporalStatus
from mip_contracts.financial import AmountKind, FinancialRecordDetail
from mip_contracts.financial_projection import may_be_considered_for_personal_capacity


def test_corpus_has_the_nine_named_households_and_synthetic_provenance() -> None:
    corpus = fixture_corpus()
    assert len(corpus) == 9
    assert {str(item.household_id) for item in corpus} == {
        "H-FIN-OKAFOR",
        "H-FIN-LINDQVIST",
        "H-FAM-THORNBURY-LIKE",
        "H-LIN-ABERNATHY-LIKE",
        "H-AGE-RUTLEDGE-LIKE",
        "H-EDU-TWO-ADULTS",
        "H-ENG-NONE",
        "H-DUP-ONE-EVENT",
        "H-IDENT-AMBIGUOUS",
    }
    assert all(
        record.source_url.startswith("https://fixture.invalid/")
        for item in corpus
        for record in item.records
    )


def test_corpus_contains_explicit_wrong_owner_and_prohibited_rows() -> None:
    records = [record for item in fixture_corpus() for record in item.records]
    assert any(record.subject_attribution is EvidenceSubjectAttribution.firm for record in records)
    assert any(
        record.subject_attribution is EvidenceSubjectAttribution.parent for record in records
    )
    assert any(
        record.subject_attribution is EvidenceSubjectAttribution.foundation for record in records
    )
    assert any(
        isinstance(record.detail, FinancialRecordDetail)
        and record.detail.amount_kind in {AmountKind.firm, AmountKind.fund, AmountKind.foundation}
        for record in records
    )


def test_corpus_contains_explicit_other_attribution_and_keeps_it_out_of_ownership_lane() -> None:
    records = [record for item in fixture_corpus() for record in item.records]
    other = next(
        record
        for record in records
        if record.subject_attribution is EvidenceSubjectAttribution.other
    )

    assert other.person_id is None
    assert isinstance(other.detail, FinancialRecordDetail)
    assert other.detail.personal_bridge_supported is False
    assert str(other.claim_id) == "claim-618-h-fin-okafor-4"
    assert other.underlying_event_key == "other-owned-account"
    assert other.source_url == "https://fixture.invalid/issue-618/h-fin-okafor/4"
    assert not may_be_considered_for_personal_capacity(other, others=records)


def test_corpus_contains_conflict_undated_duplicate_and_ambiguous_cases() -> None:
    records = [record for item in fixture_corpus() for record in item.records]
    assert any(record.temporal_status is EvidenceTemporalStatus.contradicted for record in records)
    assert any(record.temporal_status is EvidenceTemporalStatus.undated for record in records)
    events = [record.underlying_event_key for record in records if record.underlying_event_key]
    assert "one-event" in events and events.count("one-event") == 2
    assert any(
        "ambiguous_identity" in scenario for item in fixture_corpus() for scenario in item.scenarios
    )


def test_relationship_fixture_has_supersession_and_first_party_precedence_inputs() -> None:
    item = next(
        item for item in fixture_corpus() if str(item.household_id) == "H-LIN-ABERNATHY-LIKE"
    )
    assert len(item.relationships) == 3
    assert sum(edge.supersedes_fact_id is not None for edge in item.relationships) == 1
    assert any(edge.confidence.value == "confirmed" for edge in item.relationships)
