"""Executable config edits used by the scoped-fingerprint fixture corpus.

Each edit is deliberately expressed against the serialized :class:`AppConfig` shape.  The
tests can therefore apply the same mutation a caller would make to a checked-in config and
then validate it through the real Pydantic model and fingerprint resolver.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from mip_contracts.config import AppConfig

ConfigDocument = dict[str, Any]
Mutation = Callable[[ConfigDocument], None]


@dataclass(frozen=True)
class ConfigPermutation:
    """One valid config edit and the capability family it is expected to affect."""

    name: str
    path: str
    mutation: Mutation
    affected_capabilities: tuple[str, ...] = ()

    def apply(self, config: AppConfig) -> AppConfig:
        """Return a validated copy after applying this fixture's edit."""

        document = deepcopy(config.model_dump(mode="json"))
        self.mutation(document)
        return AppConfig.model_validate(document)


def _reverse_digest_sections(document: ConfigDocument) -> None:
    document["digest"]["sections"].reverse()


def _change_scoring_floor(document: ConfigDocument) -> None:
    document["scoring"]["capacity_floor"] = 0.42


def _change_ladder_entrypoint(document: ConfigDocument) -> None:
    document["ladder"][0]["stage_fn_entrypoint"] = "fixture.module:assemble"


def _change_llm_profile_projection(document: ConfigDocument) -> None:
    # ``llm_profiles`` is resolved before AppConfig validation.  The routing projection is
    # the serialized, validated path that represents this unrelated profile edit.
    document["routing"]["entries"] = [{"task": "light_score", "chain": ["fixture/model"]}]


def _change_bench_sample_size(document: ConfigDocument) -> None:
    document["bench"]["citation_sample_size"] = 7


def _change_territorial_window(document: ConfigDocument) -> None:
    document["territorial"]["window_days"] = 44


def _change_cooldown_window(document: ConfigDocument) -> None:
    document["cooldowns"]["same_entry_days"] = 91


def _change_tier_bound(document: ConfigDocument) -> None:
    document["tier_bounds"]["a_min"] = 66.0


UNRELATED_CONFIG_PERMUTATIONS: tuple[ConfigPermutation, ...] = (
    ConfigPermutation("digest-sections", "digest.sections", _reverse_digest_sections),
    ConfigPermutation("scoring-floor", "scoring.capacity_floor", _change_scoring_floor),
    ConfigPermutation(
        "ladder-entrypoint", "ladder[0].stage_fn_entrypoint", _change_ladder_entrypoint
    ),
    ConfigPermutation("llm-profile-routing", "routing.entries", _change_llm_profile_projection),
    ConfigPermutation("bench-sample-size", "bench.citation_sample_size", _change_bench_sample_size),
    ConfigPermutation("territorial-window", "territorial.window_days", _change_territorial_window),
    ConfigPermutation("cooldown-window", "cooldowns.same_entry_days", _change_cooldown_window),
    ConfigPermutation("tier-a-bound", "tier_bounds.a_min", _change_tier_bound),
)


def _change_watch_url(document: ConfigDocument) -> None:
    feed = next(row for row in document["watch"]["feeds"] if row["feed_id"] == "club-news")
    feed["url"] = "https://feeds.test/club-replacement.xml"


def _change_watch_id(document: ConfigDocument) -> None:
    feed = next(row for row in document["watch"]["feeds"] if row["feed_id"] == "club-news")
    feed["feed_id"] = "club-news-replacement"


def _change_delivery_allowlist(document: ConfigDocument) -> None:
    document["delivery"]["alert_recipient_allowlist"].append("security@example.com")


def _change_watch_mode(document: ConfigDocument) -> None:
    declaration = next(
        row
        for row in document["activation"]["capabilities"]
        if row["capability"] == {"kind": "watch_feed", "instance": "club-news"}
    )
    declaration["desired_state"] = "fixture"


def _change_watch_failure_policy(document: ConfigDocument) -> None:
    declaration = next(
        row
        for row in document["activation"]["capabilities"]
        if row["capability"] == {"kind": "watch_feed", "instance": "club-news"}
    )
    declaration["failure_policy"] = {
        "consecutive_failure_threshold": 4,
        "consecutive_success_threshold": 1,
    }


def _change_incident_poll_interval(document: ConfigDocument) -> None:
    document["fastlane"]["poll_interval_seconds"] = 299


MATERIAL_CONFIG_PERMUTATIONS: tuple[ConfigPermutation, ...] = (
    ConfigPermutation(
        "watch-feed-url",
        "watch.feeds[feed_id=club-news].url",
        _change_watch_url,
        ("watch_feed:club-news",),
    ),
    ConfigPermutation(
        "watch-feed-id",
        "watch.feeds[feed_id=club-news].feed_id",
        _change_watch_id,
        ("watch_feed:club-news",),
    ),
    ConfigPermutation(
        "delivery-recipient-allowlist",
        "delivery.alert_recipient_allowlist",
        _change_delivery_allowlist,
        ("new_flow_delivery",),
    ),
    ConfigPermutation(
        "watch-declared-mode",
        "activation.capabilities[watch_feed:club-news].desired_state",
        _change_watch_mode,
        ("watch_feed:club-news",),
    ),
    ConfigPermutation(
        "watch-failure-policy",
        "activation.capabilities[watch_feed:club-news].failure_policy",
        _change_watch_failure_policy,
        ("watch_feed:club-news",),
    ),
    ConfigPermutation(
        "incident-poll-interval",
        "fastlane.poll_interval_seconds",
        _change_incident_poll_interval,
        ("incident_feed:incident-alerts",),
    ),
)


__all__ = [
    "ConfigPermutation",
    "MATERIAL_CONFIG_PERMUTATIONS",
    "UNRELATED_CONFIG_PERMUTATIONS",
]
