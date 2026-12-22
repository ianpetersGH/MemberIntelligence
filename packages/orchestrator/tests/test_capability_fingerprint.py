"""Capability-scoped dependency identity and isolation proofs for issue #620 S2."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from packages.orchestrator.tests.fixtures.config_permutations import (
    MATERIAL_CONFIG_PERMUTATIONS,
    UNRELATED_CONFIG_PERMUTATIONS,
)

from mip_contracts.activation import ABSENT_FINGERPRINT_INPUT_DIGEST, CapabilityKey
from mip_contracts.config import AppConfig
from mip_contracts.enums import CapabilityKind, FingerprintInputKind
from mip_orchestrator.activation import (
    CapabilityFingerprintVersions,
    capability_fingerprint,
)


def _key(kind: CapabilityKind, instance: str | None = None) -> CapabilityKey:
    return CapabilityKey(kind=kind, instance=instance)


PATRON_CRM = _key(CapabilityKind.patron_crm)
RETAIL = _key(CapabilityKind.retail_ticketing)
PMS = _key(CapabilityKind.pms)
ACCESS_RFID = _key(CapabilityKind.access_rfid)
DELIVERY = _key(CapabilityKind.new_flow_delivery)
VENDOR = _key(CapabilityKind.paid_vendor, "wealth-provider")
WATCH_NEWS = _key(CapabilityKind.watch_feed, "club-news")
WATCH_WEATHER = _key(CapabilityKind.watch_feed, "weather")
INCIDENT = _key(CapabilityKind.incident_feed, "incident-alerts")

ALL_KINDS = (PATRON_CRM, RETAIL, PMS, VENDOR, ACCESS_RFID, WATCH_NEWS, INCIDENT, DELIVERY)
ALL_CAPABILITIES = (*ALL_KINDS, WATCH_WEATHER)


def _config() -> AppConfig:
    cutoff = datetime(2026, 9, 1, tzinfo=UTC)
    return AppConfig.model_validate(
        {
            "activation": {
                "capabilities": [
                    {"capability": capability.model_dump(mode="json")}
                    for capability in ALL_CAPABILITIES
                ]
            },
            "watch": {
                "feeds": [
                    {"feed_id": "club-news", "url": "https://feeds.test/club.xml"},
                    {"feed_id": "weather", "url": "https://feeds.test/weather.xml"},
                ]
            },
            "fastlane": {
                "feeds": [
                    {
                        "feed_id": "incident-alerts",
                        "url": "https://feeds.test/incidents.xml",
                    }
                ]
            },
            "delivery": {
                "alert_recipient_allowlist": [
                    "operator@example.com",
                    "manager@example.com",
                ]
            },
            "first_party": {
                "cadence_applies": [
                    {
                        "replay_id": "replay-pv",
                        "binding_id": "binding-pv",
                        "origin_class": "recorded_fixture",
                        "effective_cutoff": cutoff,
                    },
                    {
                        "replay_id": "replay-retail",
                        "binding_id": "binding-retail",
                        "origin_class": "recorded_fixture",
                        "effective_cutoff": cutoff,
                    },
                    {
                        "replay_id": "replay-pms",
                        "binding_id": "binding-pms",
                        "origin_class": "recorded_fixture",
                        "effective_cutoff": cutoff,
                    },
                ]
            },
            "operational": {
                "sources": [
                    {
                        "source_id": f"source-{index}",
                        "capability": capability.model_dump(mode="json"),
                    }
                    for index, capability in enumerate(
                        (PATRON_CRM, RETAIL, PMS, ACCESS_RFID, VENDOR), start=1
                    )
                ]
            },
        }
    )


def _versions() -> dict[CapabilityKey, CapabilityFingerprintVersions]:
    return {
        WATCH_NEWS: CapabilityFingerprintVersions(
            credential_reference="NEWS_API_KEY",
            route_policy_version="watch-routes-v1",
        ),
        WATCH_WEATHER: CapabilityFingerprintVersions(
            credential_reference="WEATHER_API_KEY",
            route_policy_version="watch-routes-v1",
        ),
        INCIDENT: CapabilityFingerprintVersions(credential_reference="INCIDENT_API_KEY"),
        PATRON_CRM: CapabilityFingerprintVersions(
            credential_reference="PATRON_CRM_API_KEY",
            identity_map_version="pv-identity-v1",
            schema_version="pv-schema-v1",
            first_party_binding_ids=("binding-pv",),
        ),
        RETAIL: CapabilityFingerprintVersions(
            credential_reference="RETAIL_API_KEY",
            identity_map_version="retail-identity-v1",
            schema_version="retail-schema-v1",
            first_party_binding_ids=("binding-retail",),
        ),
        PMS: CapabilityFingerprintVersions(
            credential_reference="PMS_API_KEY",
            identity_map_version="pms-identity-v1",
            schema_version="pms-schema-v1",
            first_party_binding_ids=("binding-pms",),
        ),
        ACCESS_RFID: CapabilityFingerprintVersions(
            credential_reference="ACCESS_RFID_API_KEY",
            identity_map_version="access-identity-v1",
            schema_version="access-schema-v1",
        ),
        VENDOR: CapabilityFingerprintVersions(
            credential_reference="VENDOR_API_KEY",
            source_contract_ref="source-contract-v1",
        ),
    }


def _credentials() -> dict[str, bool]:
    return {
        "NEWS_API_KEY": True,
        "WEATHER_API_KEY": True,
        "INCIDENT_API_KEY": True,
        "PATRON_CRM_API_KEY": True,
        "RETAIL_API_KEY": True,
        "PMS_API_KEY": True,
        "ACCESS_RFID_API_KEY": True,
        "VENDOR_API_KEY": True,
        "MIP_SMTP_USER": True,
        "MIP_SMTP_PASSWORD": True,
    }


def _activation_name(capability: CapabilityKey) -> str:
    return (
        f"activation.capabilities[capability={capability.kind.value}:{capability.instance or ''}]"
    )


EXPECTED_INPUT_NAMES: dict[CapabilityKey, set[str]] = {
    WATCH_NEWS: {
        _activation_name(WATCH_NEWS),
        "watch.feeds[feed_id=club-news]",
        "watch.anchor_reconfirm_days",
        "watch.r4_ttl_days",
        "watch.research_pass_entrypoint",
        "credential:NEWS_API_KEY",
        "route_policy_version",
        "runtime.phase85_effect_authorizer",
    },
    INCIDENT: {
        _activation_name(INCIDENT),
        "fastlane.feeds[feed_id=incident-alerts]",
        "fastlane.poll_interval_seconds",
        "fastlane.incident_location_distance_meters",
        "fastlane.recipient_allowlist_ref",
        "credential:INCIDENT_API_KEY",
    },
    DELIVERY: {
        _activation_name(DELIVERY),
        "delivery.alert_recipient_allowlist",
        "delivery.email.host",
        "delivery.email.port",
        "delivery.email.from_address",
        "delivery.email.recipient",
        "credential:MIP_SMTP_USER",
        "credential:MIP_SMTP_PASSWORD",
        "delivery.alert_recipient_allowlist.sorted",
        "runtime.phase85_delivery_authorizer",
    },
    PATRON_CRM: {
        _activation_name(PATRON_CRM),
        "first_party.cadence_applies[capability=patron_crm]",
        "operational.sources[capability=patron_crm:]",
        "credential:PATRON_CRM_API_KEY",
        "identity_map_version",
        "schema_version",
        "runtime.phase85_effect_authorizer",
    },
    RETAIL: {
        _activation_name(RETAIL),
        "first_party.cadence_applies[capability=retail_ticketing]",
        "operational.sources[capability=retail_ticketing:]",
        "credential:RETAIL_API_KEY",
        "identity_map_version",
        "schema_version",
        "runtime.phase85_effect_authorizer",
    },
    PMS: {
        _activation_name(PMS),
        "first_party.cadence_applies[capability=pms]",
        "operational.sources[capability=pms:]",
        "credential:PMS_API_KEY",
        "identity_map_version",
        "schema_version",
        "runtime.phase85_effect_authorizer",
    },
    ACCESS_RFID: {
        _activation_name(ACCESS_RFID),
        "graph.ttl_days[rfid_copresence]",
        "graph.copresence_window_seconds",
        "graph.copresence_min_distinct_days",
        "graph.copresence_min_lift",
        "graph.copresence_cross_season_multiplier",
        "graph.transferable_media_markers",
        "operational.sources[capability=access_rfid:]",
        "credential:ACCESS_RFID_API_KEY",
        "identity_map_version",
        "schema_version",
        "runtime.phase85_effect_authorizer",
    },
    VENDOR: {
        _activation_name(VENDOR),
        "operational.sources[capability=paid_vendor:wealth-provider]",
        "credential:VENDOR_API_KEY",
        "source_contract_ref",
        "runtime.phase85_effect_authorizer",
    },
}


def test_phase85_entrypoints_move_only_the_capability_that_can_use_each_effect() -> None:
    config = _config()
    baseline_versions = _versions()
    baseline = _digests(config, versions=baseline_versions)

    source_versions = {
        **baseline_versions,
        WATCH_NEWS: replace(
            baseline_versions[WATCH_NEWS], phase85_effect_authorizer="example:replacement"
        ),
    }
    source_actual = _digests(config, versions=source_versions)
    assert source_actual[WATCH_NEWS] != baseline[WATCH_NEWS]
    assert {key: value for key, value in source_actual.items() if key != WATCH_NEWS} == {
        key: value for key, value in baseline.items() if key != WATCH_NEWS
    }

    delivery_versions = {
        **baseline_versions,
        DELIVERY: CapabilityFingerprintVersions(phase85_delivery_authorizer="example:replacement"),
    }
    delivery_actual = _digests(config, versions=delivery_versions)
    assert delivery_actual[DELIVERY] != baseline[DELIVERY]
    assert {key: value for key, value in delivery_actual.items() if key != DELIVERY} == {
        key: value for key, value in baseline.items() if key != DELIVERY
    }


def _digests(
    config: AppConfig,
    *,
    credentials: Mapping[str, bool] | None = None,
    versions: Mapping[CapabilityKey, CapabilityFingerprintVersions] | None = None,
) -> dict[CapabilityKey, str]:
    presence = credentials if credentials is not None else _credentials()
    dependency_versions = versions if versions is not None else _versions()
    return {
        capability: capability_fingerprint(
            config,
            capability,
            credentials=presence,
            versions=dependency_versions,
        ).digest
        for capability in ALL_CAPABILITIES
    }


def _mutated(config: AppConfig, mutate: Callable[[dict[str, Any]], None]) -> AppConfig:
    document = deepcopy(config.model_dump(mode="json"))
    mutate(document)
    return AppConfig.model_validate(document)


def test_unrelated_config_edit_leaves_every_fingerprint_identical() -> None:
    config = _config()
    expected = _digests(config)

    def digest_sections(document: dict[str, Any]) -> None:
        document["digest"]["sections"].reverse()

    def scoring(document: dict[str, Any]) -> None:
        document["scoring"]["capacity_floor"] = 0.42

    def ladder(document: dict[str, Any]) -> None:
        document["ladder"][0]["stage_fn_entrypoint"] = "fixture.module:assemble"

    def llm_profile_projection(document: dict[str, Any]) -> None:
        # ``llm_profiles`` is resolved before AppConfig validation; routing is the actual
        # profile-owned path visible to this pure resolver.
        document["routing"]["entries"] = [{"task": "light_score", "chain": ["fixture/model"]}]

    def bench(document: dict[str, Any]) -> None:
        document["bench"]["citation_sample_size"] = 7

    def territorial(document: dict[str, Any]) -> None:
        document["territorial"]["window_days"] = 44

    for mutate in (
        digest_sections,
        scoring,
        ladder,
        llm_profile_projection,
        bench,
        territorial,
    ):
        assert _digests(_mutated(config, mutate)) == expected


def test_unrelated_config_permutation_fixture_preserves_every_fingerprint() -> None:
    config = _config()
    expected = _digests(config)

    assert len(UNRELATED_CONFIG_PERMUTATIONS) == 8
    assert {row.path for row in UNRELATED_CONFIG_PERMUTATIONS} == {
        "digest.sections",
        "scoring.capacity_floor",
        "ladder[0].stage_fn_entrypoint",
        "routing.entries",
        "bench.citation_sample_size",
        "territorial.window_days",
        "cooldowns.same_entry_days",
        "tier_bounds.a_min",
    }
    for permutation in UNRELATED_CONFIG_PERMUTATIONS:
        assert _digests(permutation.apply(config)) == expected, permutation.name


def test_material_config_permutation_fixture_changes_only_named_capability() -> None:
    config = _config()
    expected = _digests(config)
    by_name = {
        f"{key.kind.value}:{key.instance}" if key.instance else key.kind.value: key
        for key in ALL_CAPABILITIES
    }

    assert len(MATERIAL_CONFIG_PERMUTATIONS) == 6
    for permutation in MATERIAL_CONFIG_PERMUTATIONS:
        assert len(permutation.affected_capabilities) == 1
        affected = by_name[permutation.affected_capabilities[0]]
        actual = _digests(permutation.apply(config))
        assert actual[affected] != expected[affected], permutation.name
        assert {key: digest for key, digest in actual.items() if key != affected} == {
            key: digest for key, digest in expected.items() if key != affected
        }, permutation.name


def test_material_source_change_moves_only_that_capability_fingerprint() -> None:
    config = _config()
    expected = _digests(config)

    def change_one_feed(document: dict[str, Any]) -> None:
        document["watch"]["feeds"][0]["url"] = "https://feeds.test/replacement.xml"

    actual = _digests(_mutated(config, change_one_feed))
    assert actual[WATCH_NEWS] != expected[WATCH_NEWS]
    assert actual[WATCH_WEATHER] == expected[WATCH_WEATHER]
    assert {key: digest for key, digest in actual.items() if key != WATCH_NEWS} == {
        key: digest for key, digest in expected.items() if key != WATCH_NEWS
    }


def test_material_recipient_change_moves_only_delivery_fingerprint() -> None:
    config = _config()
    expected = _digests(config)

    def change_recipient(document: dict[str, Any]) -> None:
        document["delivery"]["alert_recipient_allowlist"].append("security@example.com")

    actual = _digests(_mutated(config, change_recipient))
    assert actual[DELIVERY] != expected[DELIVERY]
    assert {key: digest for key, digest in actual.items() if key != DELIVERY} == {
        key: digest for key, digest in expected.items() if key != DELIVERY
    }


def test_first_party_cadence_change_moves_only_owning_capability() -> None:
    config = _config()
    expected = _digests(config)

    def change_patron_crm_apply(document: dict[str, Any]) -> None:
        row = next(
            item
            for item in document["first_party"]["cadence_applies"]
            if item["binding_id"] == "binding-pv"
        )
        row["replay_id"] = "replay-pv-replacement"

    actual = _digests(_mutated(config, change_patron_crm_apply))
    assert actual[PATRON_CRM] != expected[PATRON_CRM]
    assert actual[PMS] == expected[PMS]
    assert actual[RETAIL] == expected[RETAIL]
    assert {key: digest for key, digest in actual.items() if key != PATRON_CRM} == {
        key: digest for key, digest in expected.items() if key != PATRON_CRM
    }


def test_activation_declaration_change_moves_only_owning_capability() -> None:
    config = _config()
    expected = _digests(config)

    def change_watch_mode(document: dict[str, Any]) -> None:
        declaration = next(
            row
            for row in document["activation"]["capabilities"]
            if row["capability"] == WATCH_NEWS.model_dump(mode="json")
        )
        declaration["desired_state"] = "fixture"

    actual = _digests(_mutated(config, change_watch_mode))
    assert actual[WATCH_NEWS] != expected[WATCH_NEWS]
    assert {key: digest for key, digest in actual.items() if key != WATCH_NEWS} == {
        key: digest for key, digest in expected.items() if key != WATCH_NEWS
    }


def test_absent_input_is_recorded_not_omitted() -> None:
    capability = _key(CapabilityKind.watch_feed, "not-configured")
    result = capability_fingerprint(AppConfig(), capability, credentials={}, versions={})
    by_name = {row.name: row for row in result.inputs}

    assert by_name["activation.capabilities[capability=watch_feed:not-configured]"].present is False
    assert by_name["watch.feeds[feed_id=not-configured]"].present is False
    assert by_name["credential:reference"].present is False
    assert by_name["route_policy_version"].present is False
    assert all(
        row.value_digest == ABSENT_FINGERPRINT_INPUT_DIGEST
        for row in by_name.values()
        if not row.present
    )

    unknown_association = CapabilityFingerprintVersions(
        credential_reference="PATRON_CRM_API_KEY",
        identity_map_version="pv-identity-v1",
        schema_version="pv-schema-v1",
    )
    first_party = capability_fingerprint(
        _config(),
        PATRON_CRM,
        credentials=_credentials(),
        versions={PATRON_CRM: unknown_association},
    )
    cadence = next(
        row
        for row in first_party.inputs
        if row.name == "first_party.cadence_applies[capability=patron_crm]"
    )
    assert cadence.present is False
    assert cadence.value_digest == ABSENT_FINGERPRINT_INPUT_DIGEST


def test_fingerprint_is_key_order_independent() -> None:
    config = _config()
    credentials = _credentials()
    versions = _versions()
    reversed_credentials = dict(reversed(tuple(credentials.items())))
    reversed_versions = dict(reversed(tuple(versions.items())))

    assert _digests(config, credentials=credentials, versions=versions) == _digests(
        config,
        credentials=reversed_credentials,
        versions=reversed_versions,
    )


def test_inventory_covers_all_kinds_and_records_no_credential_secret() -> None:
    config = _config()
    versions = _versions()
    credentials = _credentials()

    for capability in ALL_KINDS:
        result = capability_fingerprint(
            config, capability, credentials=credentials, versions=versions
        )
        assert tuple(row.name for row in result.inputs) == tuple(
            sorted(row.name for row in result.inputs)
        )
        activation_rows = [
            row for row in result.inputs if row.name.startswith("activation.capabilities[")
        ]
        assert len(activation_rows) == 1
        assert {row.name for row in result.inputs} == EXPECTED_INPUT_NAMES[capability]
        for row in result.inputs:
            if row.kind is FingerprintInputKind.credential_ref:
                assert row.present is True
                assert row.value_digest not in credentials


def test_credential_presence_rejects_secret_shaped_values() -> None:
    credentials: dict[str, Any] = _credentials()
    credentials["NEWS_API_KEY"] = "do-not-hash-or-record-this-secret"

    with pytest.raises(TypeError, match="secret values are forbidden"):
        capability_fingerprint(_config(), WATCH_NEWS, credentials=credentials, versions=_versions())


def test_recipient_set_and_cadence_order_are_canonical() -> None:
    config = _config()
    expected = _digests(config)

    def reorder_lists(document: dict[str, Any]) -> None:
        document["delivery"]["alert_recipient_allowlist"].reverse()
        document["first_party"]["cadence_applies"].reverse()
        document["operational"]["sources"].reverse()

    assert _digests(_mutated(config, reorder_lists)) == expected


def test_first_party_binding_association_is_immutable_and_order_independent() -> None:
    common = {
        "credential_reference": "PATRON_CRM_API_KEY",
        "identity_map_version": "pv-identity-v1",
        "schema_version": "pv-schema-v1",
    }
    forward = CapabilityFingerprintVersions(
        **common,
        first_party_binding_ids=("binding-pv", "binding-not-scheduled"),
    )
    reverse = CapabilityFingerprintVersions(
        **common,
        first_party_binding_ids=("binding-not-scheduled", "binding-pv"),
    )
    assert (
        capability_fingerprint(
            _config(),
            PATRON_CRM,
            credentials=_credentials(),
            versions={PATRON_CRM: forward},
        ).digest
        == capability_fingerprint(
            _config(),
            PATRON_CRM,
            credentials=_credentials(),
            versions={PATRON_CRM: reverse},
        ).digest
    )

    with pytest.raises(TypeError, match="immutable tuple"):
        CapabilityFingerprintVersions(
            **common,
            first_party_binding_ids=["binding-pv"],  # type: ignore[arg-type]
        )


def test_irrelevant_version_metadata_is_rejected() -> None:
    with pytest.raises(ValueError, match="irrelevant field.*schema_version"):
        capability_fingerprint(
            _config(),
            WATCH_NEWS,
            credentials=_credentials(),
            versions={
                WATCH_NEWS: CapabilityFingerprintVersions(schema_version="not-a-watch-input")
            },
        )
