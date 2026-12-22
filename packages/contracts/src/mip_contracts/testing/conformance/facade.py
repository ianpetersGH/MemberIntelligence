# ruff: noqa: F401, F403, F405, F811
"""Facade conformance checks for the split store surface."""

from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_promoted_store_protocols(factory: StoreFactory) -> None:
    """Both concrete stores expose the v1.1 capability boundaries directly.

    The runtime checks deliberately name every promoted protocol. The small read/write
    assertions below ensure these are real interfaces, not methods that merely exist on a
    fake for a shape check; Postgres and the in-memory store run this same function.
    """
    store, household = _seeded(factory)
    protocols = (
        Store,
        ActivationStore,
        ResearchRunStore,
        CallLogReader,
        EvidencePolicyStore,
        EvidenceRecordStore,
        FeatureAdmissionStore,
        FeatureMeasurementStore,
        ResearchRelationshipStore,
        RetrievalPromotionStore,
        QueueReader,
        ResearchFlagsWriter,
        RunStateReader,
        TransactionalStore,
        ScoreReader,
        IdentitySpineStore,
        DeliveryReceiptStore,
        EvaluationStore,
        WorkbenchStore,
        GraphCoreStore,
    )
    for protocol in protocols:
        assert isinstance(store, protocol), (
            f"{type(store).__name__} must implement promoted {protocol.__name__}"
        )

    assert store.queued_candidates() == []
    assert store.latest_run(household, CallSite.R2) is None
    assert store.get_run(RunId("missing-conformance-run")) is None
    assert store.evidence_records_for(household) == ()
    assert store.research_relationships_for(household) == ()
    assert store.run_state_rows() == []
    assert store.scores_for(household) == []
    flags = ResearchFlags(last_run_id=RunId("conformance-run"))
    store.set_research_flags(household, flags)
    assert store.snapshot(household).research == flags
    assert store.current_graph_edges() == []
    assert store.graph_edges_for(household) == []
    assert store.copresence_capability_active() is False
    with store.transaction() as transaction:
        assert transaction is store


__all__ = ["check_promoted_store_protocols"]
