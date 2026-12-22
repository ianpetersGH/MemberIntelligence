"""Pure requirement-predicate semantics for issue #620 S3."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
)
from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CommercialBasis,
    RequirementPredicateKind,
)
from mip_orchestrator.activation import (
    evaluate_requirement_predicate,
    evaluate_requirement_predicates,
)

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)


def _key(kind: CapabilityKind, instance: str | None = None) -> CapabilityKey:
    return CapabilityKey(kind=kind, instance=instance)


PATRON_CRM = _key(CapabilityKind.patron_crm)
RETAIL = _key(CapabilityKind.retail_ticketing)
PMS = _key(CapabilityKind.pms)
ACCESS_RFID = _key(CapabilityKind.access_rfid)
DELIVERY = _key(CapabilityKind.new_flow_delivery)
VENDOR_A = _key(CapabilityKind.paid_vendor, "vendor-a")
VENDOR_B = _key(CapabilityKind.paid_vendor, "vendor-b")
WATCH = _key(CapabilityKind.watch_feed, "club-news")
INCIDENT = _key(CapabilityKind.incident_feed, "weather-alerts")
ALL_CAPABILITIES = (
    PATRON_CRM,
    RETAIL,
    PMS,
    ACCESS_RFID,
    DELIVERY,
    VENDOR_A,
    VENDOR_B,
    WATCH,
    INCIDENT,
)


def _config(*, recipients: tuple[str, ...] = ("anyone@example.net",)) -> AppConfig:
    return AppConfig.model_validate(
        {
            "activation": {
                "capabilities": [
                    {
                        "capability": capability.model_dump(mode="json"),
                        "desired_state": "active",
                    }
                    for capability in ALL_CAPABILITIES
                ]
            },
            "watch": {"feeds": [{"feed_id": WATCH.instance, "url": "https://feeds.test/news.xml"}]},
            "fastlane": {
                "feeds": [
                    {
                        "feed_id": INCIDENT.instance,
                        "url": "https://feeds.test/weather.xml",
                    }
                ]
            },
            "operational": {
                "sources": [
                    {
                        "source_id": f"source-{index}",
                        "capability": capability.model_dump(mode="json"),
                    }
                    for index, capability in enumerate(
                        (PATRON_CRM, RETAIL, PMS, ACCESS_RFID, VENDOR_A), start=1
                    )
                ]
            },
            "delivery": {"alert_recipient_allowlist": recipients},
        }
    )


class _Reader:
    def __init__(
        self,
        *,
        observations: tuple[RequirementPredicateResult, ...] = (),
        terms: tuple[SourceUseTerms, ...] = (),
    ) -> None:
        self.observations = observations
        self.terms = terms

    def requirement_observations(
        self, capability: CapabilityKey
    ) -> tuple[RequirementPredicateResult, ...]:
        return tuple(row for row in self.observations if row.capability == capability)

    def latest_requirement_observation(
        self, capability: CapabilityKey, kind: RequirementPredicateKind
    ) -> RequirementPredicateResult | None:
        rows = [
            row
            for row in self.observations
            if row.capability == capability and row.predicate is kind
        ]
        return max(rows, key=lambda row: row.observed_at, default=None)

    def source_use_terms(self, capability: CapabilityKey) -> tuple[SourceUseTerms, ...]:
        return tuple(row for row in self.terms if row.capability == capability)

    def latest_source_use_terms(self, capability: CapabilityKey) -> SourceUseTerms | None:
        rows = [row for row in self.terms if row.capability == capability]
        return max(rows, key=lambda row: row.recorded_at, default=None)


def _observation(
    predicate: RequirementPredicateKind,
    satisfied: bool,
    *,
    capability: CapabilityKey = PATRON_CRM,
    observed_at: datetime = NOW,
) -> RequirementPredicateResult:
    return RequirementPredicateResult(
        capability=capability,
        predicate=predicate,
        satisfied=satisfied,
        subject=f"fixture:{predicate.value}",
        observed="available" if satisfied else "unavailable",
        observed_at=observed_at,
    )


def _terms(
    *,
    capability: CapabilityKey = WATCH,
    permitted_uses: tuple[str, ...] = ("member monitoring",),
    commercial_basis: CommercialBasis = CommercialBasis.none_required,
    prohibited_uses: tuple[str, ...] = (),
    recorded_at: datetime = NOW,
) -> SourceUseTerms:
    return SourceUseTerms(
        capability=capability,
        terms_ref="terms:fixture-v1",
        permitted_uses=permitted_uses,
        prohibited_uses=prohibited_uses,
        commercial_basis=commercial_basis,
        credential_reference="WATCH_TOKEN",
        recorded_by="fixture",
        recorded_at=recorded_at,
    )


def _evaluate(
    predicate: RequirementPredicateKind,
    *,
    config: AppConfig | None = None,
    capability: CapabilityKey = PATRON_CRM,
    reader: _Reader | None = None,
    credentials: dict[str, bool] | None = None,
    credential_references: tuple[str, ...] | None = ("SOURCE_TOKEN",),
    execution_receipt_max_age: timedelta | None = None,
) -> RequirementPredicateResult:
    return evaluate_requirement_predicate(
        config or _config(),
        capability,
        reader or _Reader(),
        predicate,
        credentials=credentials or {},
        credential_references=credential_references,
        execution_receipt_max_age=execution_receipt_max_age,
        clock=lambda: NOW,
    )


def test_every_requirement_predicate_has_a_satisfied_and_unsatisfied_case() -> None:
    assert _evaluate(RequirementPredicateKind.source_configured).satisfied is True
    no_sources = _config().model_copy(
        update={"operational": _config().operational.model_copy(update={"sources": ()})}
    )
    assert (
        _evaluate(RequirementPredicateKind.source_configured, config=no_sources).satisfied is False
    )

    assert (
        _evaluate(
            RequirementPredicateKind.credential_present,
            credentials={"SOURCE_TOKEN": True},
        ).satisfied
        is True
    )
    assert _evaluate(RequirementPredicateKind.credential_present).satisfied is False

    for predicate in (
        RequirementPredicateKind.source_contract_recorded,
        RequirementPredicateKind.identity_map_available,
        RequirementPredicateKind.schema_version_supported,
    ):
        assert (
            _evaluate(
                predicate, reader=_Reader(observations=(_observation(predicate, True),))
            ).satisfied
            is True
        )
        assert (
            _evaluate(
                predicate, reader=_Reader(observations=(_observation(predicate, False),))
            ).satisfied
            is False
        )

    receipt = RequirementPredicateKind.execution_receipt_recent
    assert (
        _evaluate(
            receipt,
            reader=_Reader(observations=(_observation(receipt, True),)),
            execution_receipt_max_age=timedelta(hours=1),
        ).satisfied
        is True
    )
    assert (
        _evaluate(
            receipt,
            reader=_Reader(observations=(_observation(receipt, False),)),
            execution_receipt_max_age=timedelta(hours=1),
        ).satisfied
        is False
    )

    assert (
        _evaluate(RequirementPredicateKind.recipient_allowed, capability=DELIVERY).satisfied is True
    )
    assert (
        _evaluate(
            RequirementPredicateKind.recipient_allowed,
            capability=DELIVERY,
            config=_config(recipients=()),
        ).satisfied
        is False
    )

    assert (
        _evaluate(
            RequirementPredicateKind.source_use_terms_recorded,
            capability=WATCH,
            reader=_Reader(terms=(_terms(),)),
        ).satisfied
        is True
    )
    assert (
        _evaluate(
            RequirementPredicateKind.source_use_terms_recorded,
            capability=WATCH,
            reader=_Reader(terms=(_terms(permitted_uses=()),)),
        ).satisfied
        is False
    )


def test_source_configured_uses_exact_capability_rows_without_cadence_or_scope_guessing() -> None:
    config = _config()
    configured = (PATRON_CRM, RETAIL, PMS, ACCESS_RFID, VENDOR_A, WATCH, INCIDENT, DELIVERY)
    for capability in configured:
        assert (
            _evaluate(
                RequirementPredicateKind.source_configured,
                config=config,
                capability=capability,
            ).satisfied
            is True
        )

    # The first-party source rows are enough without a cadence replay. A differently named
    # vendor in the same production scope cannot borrow vendor-a's registration.
    assert config.first_party.cadence_applies == ()
    result = _evaluate(
        RequirementPredicateKind.source_configured,
        config=config,
        capability=VENDOR_B,
    )
    assert result.satisfied is False
    assert result.subject.endswith("paid_vendor:vendor-b]")


def test_missing_recorded_facts_are_inspected_and_nonaffirmative() -> None:
    for predicate in (
        RequirementPredicateKind.source_contract_recorded,
        RequirementPredicateKind.identity_map_available,
        RequirementPredicateKind.schema_version_supported,
        RequirementPredicateKind.execution_receipt_recent,
    ):
        result = _evaluate(predicate)
        assert result.inspected is True
        assert result.satisfied is False
        assert result.observed == "not recorded"


def test_recorded_facts_and_terms_dated_after_the_clock_are_nonaffirmative() -> None:
    future = NOW + timedelta(seconds=1)
    source_contract = RequirementPredicateKind.source_contract_recorded
    fact = _evaluate(
        source_contract,
        reader=_Reader(observations=(_observation(source_contract, True, observed_at=future),)),
    )
    terms = _evaluate(
        RequirementPredicateKind.source_use_terms_recorded,
        capability=WATCH,
        reader=_Reader(terms=(_terms(recorded_at=future),)),
    )
    assert fact.satisfied is False and fact.observed_at == future
    assert terms.satisfied is False and terms.observed_at == future
    assert fact.observed == terms.observed == "recorded in the future"


def test_execution_receipt_uses_explicit_freshness_with_closed_boundaries() -> None:
    predicate = RequirementPredicateKind.execution_receipt_recent
    maximum = timedelta(hours=1)
    boundary = _observation(predicate, True, observed_at=NOW - maximum)
    expired = _observation(predicate, True, observed_at=NOW - maximum - timedelta(microseconds=1))
    future = _observation(predicate, True, observed_at=NOW + timedelta(microseconds=1))

    assert (
        _evaluate(
            predicate,
            reader=_Reader(observations=(boundary,)),
            execution_receipt_max_age=maximum,
        ).satisfied
        is True
    )
    assert (
        _evaluate(
            predicate,
            reader=_Reader(observations=(expired,)),
            execution_receipt_max_age=maximum,
        ).satisfied
        is False
    )
    future_result = _evaluate(
        predicate,
        reader=_Reader(observations=(future,)),
        execution_receipt_max_age=maximum,
    )
    assert future_result.satisfied is False
    assert future_result.observed_at == future.observed_at


def test_execution_receipt_without_a_freshness_policy_is_unknown() -> None:
    predicate = RequirementPredicateKind.execution_receipt_recent
    receipt = _observation(predicate, True, observed_at=NOW - timedelta(minutes=1))
    result = _evaluate(predicate, reader=_Reader(observations=(receipt,)))
    assert result.inspected is False
    assert result.satisfied is None
    assert result.observed == "freshness policy unavailable"
    assert result.observed_at == receipt.observed_at

    unknown_receipt = receipt.model_copy(update={"inspected": False, "satisfied": None})
    result = _evaluate(
        predicate,
        reader=_Reader(observations=(unknown_receipt,)),
        execution_receipt_max_age=timedelta(hours=1),
    )
    assert result.inspected is False
    assert result.satisfied is None
    assert result.observed_at == receipt.observed_at


def test_unknown_credential_reference_is_uninspected() -> None:
    result = _evaluate(
        RequirementPredicateKind.credential_present,
        credential_references=None,
    )
    assert result.inspected is False
    assert result.satisfied is None
    assert result.observed == "unknown"


def test_empty_credential_references_mean_an_explicit_credential_free_source() -> None:
    result = _evaluate(
        RequirementPredicateKind.credential_present,
        credential_references=(),
    )
    assert result.inspected is True
    assert result.satisfied is True
    assert result.subject == "credential requirement"
    assert result.observed == "not required"

    for credentials, expected in (
        ({}, False),
        ({"MIP_SMTP_USER": True}, False),
        ({"MIP_SMTP_PASSWORD": True}, False),
        ({"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True}, True),
    ):
        delivery = _evaluate(
            RequirementPredicateKind.credential_present,
            capability=DELIVERY,
            credentials=credentials,
            credential_references=(),
        )
        assert delivery.satisfied is expected


def test_credential_predicate_records_the_variable_name_and_never_its_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "this-is-a-secret-value"
    monkeypatch.setenv("SOURCE_TOKEN", secret)
    result = _evaluate(
        RequirementPredicateKind.credential_present,
        credentials={"SOURCE_TOKEN": True},
        credential_references=("SOURCE_TOKEN",),
    )
    assert result.subject == "SOURCE_TOKEN"
    assert result.observed == "set"
    assert secret not in result.model_dump_json()
    with pytest.raises(TypeError, match="presence values must be bool") as exc_info:
        _evaluate(
            RequirementPredicateKind.credential_present,
            credentials={"SOURCE_TOKEN": secret},  # type: ignore[dict-item]
            credential_references=("SOURCE_TOKEN",),
        )
    assert secret not in str(exc_info.value)


def test_recipient_predicate_accepts_whatever_allowlist_is_configured() -> None:
    recipient = "unexpected-but-configured@example.org"
    result = _evaluate(
        RequirementPredicateKind.recipient_allowed,
        capability=DELIVERY,
        config=_config(recipients=(recipient,)),
    )
    assert result.satisfied is True
    assert recipient not in result.model_dump_json()


def test_unknown_commercial_basis_does_not_satisfy_source_use_terms() -> None:
    result = _evaluate(
        RequirementPredicateKind.source_use_terms_recorded,
        capability=WATCH,
        reader=_Reader(terms=(_terms(commercial_basis=CommercialBasis.unknown),)),
    )
    assert result.inspected is True
    assert result.satisfied is False
    assert result.observed == "commercial_basis=unknown;permitted_uses=1"


def test_contradictory_source_use_terms_do_not_satisfy_the_predicate() -> None:
    result = _evaluate(
        RequirementPredicateKind.source_use_terms_recorded,
        capability=WATCH,
        reader=_Reader(
            terms=(
                _terms(
                    permitted_uses=(" Member Monitoring ",),
                    prohibited_uses=("member monitoring",),
                ),
            )
        ),
    )
    assert result.satisfied is False


def test_predicate_results_are_deterministic_under_dict_reordering() -> None:
    first_config = _config()
    document = first_config.model_dump(mode="json")
    reordered_document = deepcopy(document)
    reordered_document["operational"]["sources"] = list(
        reversed(reordered_document["operational"]["sources"])
    )
    second_config = AppConfig.model_validate(reordered_document)
    first_credentials = {"IRRELEVANT": False, "SOURCE_TOKEN": True}
    second_credentials = {"SOURCE_TOKEN": True, "IRRELEVANT": False}

    first = evaluate_requirement_predicates(
        first_config,
        PATRON_CRM,
        _Reader(
            observations=tuple(
                _observation(predicate, True)
                for predicate in CAPABILITY_REQUIREMENTS[CapabilityKind.patron_crm][
                    ActivationState.active
                ]
                if predicate
                not in {
                    RequirementPredicateKind.source_configured,
                    RequirementPredicateKind.credential_present,
                }
            )
        ),
        credentials=first_credentials,
        credential_references=("SOURCE_TOKEN",),
        clock=lambda: NOW,
    )
    second = evaluate_requirement_predicates(
        second_config,
        PATRON_CRM,
        _Reader(
            observations=tuple(
                _observation(predicate, True)
                for predicate in CAPABILITY_REQUIREMENTS[CapabilityKind.patron_crm][
                    ActivationState.active
                ]
                if predicate
                not in {
                    RequirementPredicateKind.source_configured,
                    RequirementPredicateKind.credential_present,
                }
            )
        ),
        credentials=second_credentials,
        credential_references=("SOURCE_TOKEN",),
        clock=lambda: NOW,
    )
    assert first == second


def test_declared_mode_matrix_reaches_the_public_dispatcher() -> None:
    config = _config()
    facts = tuple(
        _observation(predicate, True, capability=PATRON_CRM)
        for predicate in (
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.schema_version_supported,
        )
    )
    results = evaluate_requirement_predicates(
        config,
        PATRON_CRM,
        _Reader(observations=facts),
        credentials={"PATRON_CRM_TOKEN": True},
        credential_references=("PATRON_CRM_TOKEN",),
        clock=lambda: NOW,
    )
    assert (
        tuple(row.predicate for row in results)
        == CAPABILITY_REQUIREMENTS[CapabilityKind.patron_crm][ActivationState.active]
    )
    assert all(row.satisfied is True for row in results)
    assert {row.observed_at for row in results} == {NOW}
