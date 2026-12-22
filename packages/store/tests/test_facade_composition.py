"""Phase 7.12 facade composition and pre-split inventory guard."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

from mip_contracts.testing.memory_repositories.activation import (
    ActivationRepo as MemoryActivationRepo,
)
from mip_contracts.testing.memory_repositories.facts import FactsRepo as MemoryFactsRepo
from mip_contracts.testing.memory_repositories.identity import IdentityRepo as MemoryIdentityRepo
from mip_contracts.testing.memory_repositories.monitor import MonitorRepo as MemoryMonitorRepo
from mip_contracts.testing.memory_repositories.notes import NotesRepo as MemoryNotesRepo
from mip_contracts.testing.memory_repositories.profiles import ProfilesRepo as MemoryProfilesRepo
from mip_contracts.testing.memory_repositories.queue import QueueRepo as MemoryQueueRepo
from mip_contracts.testing.memory_repositories.remaps import RemapsRepo as MemoryRemapsRepo
from mip_contracts.testing.memory_repositories.renders import RendersRepo as MemoryRendersRepo
from mip_contracts.testing.memory_repositories.research import ResearchRepo as MemoryResearchRepo
from mip_contracts.testing.memory_repositories.retrieval_promotion import (
    RetrievalPromotionRepo as MemoryRetrievalPromotionRepo,
)
from mip_contracts.testing.memory_repositories.watch import WatchRepo as MemoryWatchRepo
from mip_contracts.testing.memory_store import InMemoryStore
from mip_store.postgres import PostgresStore
from mip_store.repositories._base import _PostgresBase
from mip_store.repositories.activation import ActivationRepo
from mip_store.repositories.evaluation import EvaluationRepo
from mip_store.repositories.facts import FactsRepo
from mip_store.repositories.identity import IdentityRepo
from mip_store.repositories.identity_linking import IdentityLinkingRepo
from mip_store.repositories.learning import LearningRepo
from mip_store.repositories.monitor import MonitorRepo
from mip_store.repositories.notes import NotesRepo
from mip_store.repositories.operational import OperationalRepo
from mip_store.repositories.outcomes import OutcomesRepo
from mip_store.repositories.profiles import ProfilesRepo
from mip_store.repositories.queue import QueueRepo
from mip_store.repositories.remaps import RemapsRepo
from mip_store.repositories.renders import RendersRepo
from mip_store.repositories.research import ResearchRepo
from mip_store.repositories.retrieval_promotion import RetrievalPromotionRepo
from mip_store.repositories.watch import WatchRepo

INVENTORY = json.loads(
    (
        Path(__file__).parents[1] / "src/mip_store/repositories/facade_public_method_inventory.json"
    ).read_text()
)

# These are the only public operations intentionally implemented by a facade rather than a
# domain repository. Keep this allowlist aligned with repositories/README.md.
DOCUMENTED_FACADE_LOCAL_METHODS = {
    PostgresStore: frozenset({"connect", "snapshot", "audit", "audit_for"}),
    InMemoryStore: frozenset({"seed_from_snapshot"}),
}


def _public_methods(store_type: type[object]) -> set[str]:
    return {
        name for name, value in inspect.getmembers(store_type, callable) if not name.startswith("_")
    }


def test_facade_composes_every_repository_and_no_method_was_lost() -> None:
    repository_names = {
        ActivationRepo,
        NotesRepo,
        IdentityRepo,
        IdentityLinkingRepo,
        FactsRepo,
        QueueRepo,
        RemapsRepo,
        ResearchRepo,
        RendersRepo,
        OutcomesRepo,
        OperationalRepo,
        ProfilesRepo,
        WatchRepo,
        EvaluationRepo,
        LearningRepo,
        MonitorRepo,
        MemoryProfilesRepo,
        MemoryNotesRepo,
        RetrievalPromotionRepo,
        MemoryRetrievalPromotionRepo,
        MemoryMonitorRepo,
    }
    for store_type in (PostgresStore, InMemoryStore):
        expected = set(INVENTORY[store_type.__name__]["public_methods"])
        assert _public_methods(store_type) == expected
        assert {repository.__name__ for repository in repository_names} <= {
            repository.__name__ for repository in store_type.__mro__
        }


def test_retrieval_facades_match_inventory() -> None:
    from mip_contracts.testing.retrieval_store import InMemoryRetrievalStore
    from mip_store.retrieval_postgres import PostgresRetrievalStore

    for store_type in (PostgresRetrievalStore, InMemoryRetrievalStore):
        expected = set(INVENTORY[store_type.__name__]["public_methods"])
        assert _public_methods(store_type) == expected


def test_facades_do_not_shadow_repository_methods() -> None:
    for facade, allowed in DOCUMENTED_FACADE_LOCAL_METHODS.items():
        repositories = [
            base
            for base in facade.__mro__[1:]
            if ".repositories." in base.__module__ or ".memory_repositories." in base.__module__
        ]
        shadows = {
            name
            for name in vars(facade)
            if not name.startswith("__")
            and name not in allowed
            and any(name in vars(repository) for repository in repositories)
        }
        assert not shadows, f"{facade.__name__} shadows repository methods: {sorted(shadows)}"


POSTGRES_RECONCILED_OWNERS = {
    ActivationRepo: {
        "activation_target_identity",
        "activation_principal_posture",
        "activation_history_durable",
        "activation_operation",
        "require_activation_operator",
        "activation_gate_evidence",
        "latest_activation_gate_evidence",
        "activation_transitions",
        "latest_activation_transition",
        "append_activation_gate_evidence",
        "append_activation_transition",
    },
    _PostgresBase: {
        "transaction",
        "identity_transaction",
        "_delivery_receipt_from_row",
        "_update_fastlane_health",
    },
    IdentityRepo: {
        "people_for_name_municipality",
        "record_source_ref",
        "source_refs_for",
        "person_for_source",
        "record_merge_decision",
    },
    FactsRepo: {"facts_for", "facts_for_person", "fact_history", "slots_for"},
    NotesRepo: {
        "append_note",
        "append_note_revision",
        "append_note_resolution",
        "note_history",
        "effective_note_context",
        "commit_note_import_chunk",
        "note_import_receipts",
        "note_import_checkpoint",
    },
    RemapsRepo: {
        "append_claim_remap_record",
        "claim_remap_records_for",
        "undated_confidence_policy",
    },
    QueueRepo: {"fire", "queue"},
    ResearchRepo: {"apply_research_outcome"},
    RendersRepo: {"create_draft", "claim_delivery", "transition"},
    OutcomesRepo: {"record_appearance", "record_outcome"},
    EvaluationRepo: {"compare_runs", "history", "archive_evaluation_run"},
    WatchRepo: {
        "record",
        "events_for_digest",
        "record_match",
        "record_fastlane_heartbeat",
        "possible_matches",
        "operator_bucket",
    },
}

MEMORY_RECONCILED_OWNERS = {
    MemoryActivationRepo: {
        "activation_target_identity",
        "activation_principal_posture",
        "activation_history_durable",
        "activation_operation",
        "require_activation_operator",
        "activation_gate_evidence",
        "latest_activation_gate_evidence",
        "activation_transitions",
        "latest_activation_transition",
        "append_activation_gate_evidence",
        "append_activation_transition",
    },
    MemoryIdentityRepo: {
        "record_source_ref",
        "source_refs_for",
        "person_for_source",
        "open_identity_holds",
    },
    MemoryFactsRepo: {"facts_for", "fact_history", "facts_for_person"},
    MemoryNotesRepo: {
        "append_note",
        "append_note_revision",
        "append_note_resolution",
        "note_history",
        "effective_note_context",
        "commit_note_import_chunk",
        "note_import_receipts",
        "note_import_checkpoint",
    },
    MemoryRemapsRepo: {
        "append_claim_remap_record",
        "claim_remap_records_for",
        "undated_confidence_policy",
    },
    MemoryQueueRepo: {"fire"},
    MemoryRendersRepo: {"create_draft", "transition", "claim_delivery"},
    MemoryWatchRepo: {"record", "events_for_digest", "record_match", "possible_matches"},
    MemoryResearchRepo: {"apply_research_outcome"},
}


def test_reconciled_methods_are_owned_only_by_their_repositories() -> None:
    for facade, ownership in (
        (PostgresStore, POSTGRES_RECONCILED_OWNERS),
        (InMemoryStore, MEMORY_RECONCILED_OWNERS),
    ):
        for owner, names in ownership.items():
            for name in names:
                assert name not in vars(facade), (
                    f"{facade.__name__}.{name} shadows {owner.__name__}"
                )
                assert inspect.getattr_static(facade, name) is vars(owner)[name]


def test_public_facade_dispatches_to_repository_once(monkeypatch) -> None:
    calls: list[tuple[type[object], object]] = []

    def postgres_probe(self: object, event: object) -> None:
        calls.append((type(self), event))

    postgres_event = object()
    monkeypatch.setattr(QueueRepo, "fire", postgres_probe)
    object.__new__(PostgresStore).fire(postgres_event)  # type: ignore[arg-type]
    assert calls == [(PostgresStore, postgres_event)]

    calls.clear()

    def memory_probe(self: object, event: object) -> None:
        calls.append((type(self), event))

    memory_event = object()
    monkeypatch.setattr(MemoryQueueRepo, "fire", memory_probe)
    object.__new__(InMemoryStore).fire(memory_event)  # type: ignore[arg-type]
    assert calls == [(InMemoryStore, memory_event)]
