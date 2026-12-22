"""Phase 4.2 queue cooldown semantics, mirrored by both store implementations."""

from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance.store import (
    check_a_stronger_different_entry_overrides_the_cooldown as check_stronger_override,
)
from mip_contracts.testing.conformance.store import (
    check_evidence_replay_after_cooldown_never_duplicates as check_evidence_replay,
)
from mip_contracts.testing.conformance.store import (
    check_the_same_entry_inside_its_cooldown_does_not_refire as check_same_entry_cooldown,
)
from mip_contracts.testing.conformance.store import (
    check_weaker_or_equal_different_entries_do_not_override_cooldown as check_weaker_override,
)


def test_the_same_entry_inside_its_cooldown_does_not_refire() -> None:
    check_same_entry_cooldown(InMemoryStore)


def test_a_stronger_different_entry_overrides_the_cooldown() -> None:
    check_stronger_override(InMemoryStore)


def test_weaker_and_equal_different_entries_do_not_override_the_cooldown() -> None:
    check_weaker_override(InMemoryStore)


def test_replaying_the_same_evidence_after_cooldown_does_not_duplicate() -> None:
    check_evidence_replay(InMemoryStore)
