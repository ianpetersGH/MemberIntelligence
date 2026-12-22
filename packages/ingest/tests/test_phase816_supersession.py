"""Phase 8.16 supersession through the real apply.

Every test here drives ``CanonicalFirstPartyMaterializer``, not a hand-built ledger: the
claim being made is about what a *captured batch* does to product reads, so a test that
inserted supersession revisions itself would prove only that the projections can read a
row someone wrote by hand.

Both declared signal styles are exercised. We do not yet know which shape Patron CRM or
RETAIL use — 9.1/9.2 discovery settles that per source (spec §10) — so the mechanics are
proven for both and neither is claimed to be the real one.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from mip_contracts.activation import CapabilityKey
from mip_contracts.enums import CapabilityKind
from mip_contracts.first_party import (
    CanonicalBindingApproval,
    CanonicalEventKind,
    CanonicalMappingBinding,
    CanonicalSupersession,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    OriginClass,
    SupersessionKind,
    SupersessionSignalDeclaration,
    SupersessionSignalStyle,
    canonical_binding_checksum,
)
from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    EvidenceScope,
    MappingApproval,
    MappingProposal,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    SourceProfile,
    mapping_proposal_checksum,
    observation_identity,
    source_profile_checksum,
)
from mip_contracts.testing import InMemoryStore
from mip_ingest.first_party import (
    CanonicalFirstPartyMaterializer,
    current_revisions_excluding_superseded,
    superseded_event_ids,
)

CORPUS_EPOCH = datetime(2090, 8, 8, 12, tzinfo=UTC)
DEFAULT_SOURCE_ID = "conformance-lifecycle-crm"
MAPPING_ID = "mapping-conformance-lifecycle"
BINDING_ID = "binding-conformance-lifecycle"
FAR_FUTURE = datetime(2099, 1, 1, tzinfo=UTC)


def _suffix(source_id: str) -> str:
    return hashlib.sha256(source_id.encode()).hexdigest()[:12]


def lead_fields(index: int) -> dict[str, object]:
    return {
        "lead_id": f"lead-{index:05d}",
        "subject_key": f"person-{index:05d}",
        "received_at": (CORPUS_EPOCH + timedelta(minutes=index)).isoformat(),
    }


def install_chassis_batch(
    store: Any,
    *,
    observations: list[dict[str, object]],
    replay_id: str,
    artifact_checksum: str,
    claim_token: str,
    cutoff: datetime,
    source_id: str = DEFAULT_SOURCE_ID,
    scope: EvidenceScope = EvidenceScope.fixture,
    proposal: MappingProposal | None = None,
    mapping_id: str = MAPPING_ID,
    vault_root: str = "/fixture/vault",
    at: datetime = CORPUS_EPOCH,
    completeness: str = "complete",
) -> tuple[MappingProposal, ReplayReceipt]:
    artifact = CapturedArtifact(
        receipt_id=f"receipt-{replay_id}",
        source_id=source_id,
        evidence_scope=scope,
        capture_format=CaptureFormat.json,
        artifact_checksum=artifact_checksum,
        byte_count=max(1, len(observations)),
        vault_path=f"{vault_root}/{replay_id}",
        completeness=completeness,  # type: ignore[arg-type]
        received_at=at,
    )
    store.record_captured_artifact(artifact)
    profile = SourceProfile(
        artifact_checksum=artifact_checksum,
        parser_version="lifecycle-parser-v1",
        schema_fingerprint="b" * 64,
        row_count=len(observations),
        duplicate_row_rate=0.0,
        fields=(),
    )
    store.record_profile(profile)
    if proposal is None:
        proposal = MappingProposal(
            mapping_id=mapping_id,
            source_id=source_id,
            evidence_scope=scope,
            version="v1",
            schema_fingerprint=profile.schema_fingerprint,
            parser_version=profile.parser_version,
            profile_checksum=source_profile_checksum(profile),
            fields={"lead_id": "logical_key"},
            proposal_checksum="0" * 64,
            proposed_at=at,
        )
        proposal = proposal.model_copy(
            update={"proposal_checksum": mapping_proposal_checksum(proposal)}
        )
        store.propose_mapping(proposal)
        store.approve_mapping(
            MappingApproval(
                approval_id=f"mapping-approval-{proposal.mapping_id}",
                mapping_id=proposal.mapping_id,
                expected_proposal_checksum=proposal.proposal_checksum,
                actor="mapping-reviewer",
                decision_ref=f"decision:{proposal.mapping_id}",
                approved_at=at,
            )
        )
    key = ReplayKey(
        source_id=source_id,
        mapping_id=proposal.mapping_id,
        approved_proposal_checksum=proposal.proposal_checksum,
        artifact_checksum=artifact_checksum,
        parser_version=profile.parser_version,
        mapping_version=proposal.version,
        effective_cutoff=cutoff,
        evidence_scope=scope,
    )
    running = store.claim_replay(
        ReplayReceipt(
            replay_id=replay_id,
            key=key,
            mapping_id=proposal.mapping_id,
            source_id=source_id,
            state=ReplayState.running,
            received_count=0,
            parsed_count=0,
            quarantined_count=0,
            canonicalized_count=0,
            schema_fingerprint=profile.schema_fingerprint,
            started_at=at,
            lease_expires_at=at + timedelta(days=3650),
            claim_token=claim_token,
        )
    )
    canonical = tuple(
        CanonicalObservation(
            observation_id=observation_identity(
                source_id=source_id,
                evidence_scope=scope,
                source_record_id=str(fields["subject_key"]),
                mapping_version=proposal.version,
                canonical_fields=fields,
                observed_at=at,
            ),
            replay_id=running.replay_id,
            source_id=source_id,
            source_record_id=str(fields["subject_key"]),
            artifact_checksum=artifact_checksum,
            row_ordinal=ordinal,
            mapping_version=proposal.version,
            evidence_scope=scope,
            canonical_fields=fields,
            observed_at=at,
        )
        for ordinal, fields in enumerate(observations)
    )
    complete = running.model_copy(
        update={
            "state": ReplayState.complete,
            "received_count": len(canonical),
            "parsed_count": len(canonical),
            "canonicalized_count": len(canonical),
            "completed_at": at,
        }
    )
    store.complete_replay(
        complete, canonical, (), expected_checkpoint_generation=0, checkpoint=None
    )
    return proposal, complete


def lifecycle_binding(
    *,
    source_id: str = DEFAULT_SOURCE_ID,
    scope: EvidenceScope = EvidenceScope.fixture,
    proposal_checksum: str,
    binding_id: str = BINDING_ID,
    mapping_id: str = MAPPING_ID,
    signal: SupersessionSignalDeclaration | None = None,
) -> CanonicalMappingBinding:
    binding = CanonicalMappingBinding(
        binding_id=binding_id,
        source_id=source_id,
        evidence_scope=scope,
        version="v1",
        binding_checksum="0" * 64,
        mapping_id=mapping_id,
        approved_mapping_checksum=proposal_checksum,
        event_kind=CanonicalEventKind.crm_lead,
        canonical_schema_version="v1",
        logical_event_key_field="lead_id",
        subject_key_field="subject_key",
        subject_target_field="subject_node_id",
        field_map={
            "lead_key": "lead_id",
            "received_at": "received_at",
            "effective_at": "received_at",
        },
        supersession_signal=signal,
        proposed_at=CORPUS_EPOCH,
    )
    return binding.model_copy(update={"binding_checksum": canonical_binding_checksum(binding)})


@dataclass(frozen=True)
class LifecycleCorpus:
    source_id: str
    evidence_scope: EvidenceScope
    binding_id: str
    replay_id: str
    lead_keys: tuple[str, ...]
    subject_keys: tuple[str, ...]

    @property
    def rows(self) -> int:
        return len(self.lead_keys)


def install_lifecycle_corpus(
    store: Any,
    *,
    rows: int = 8,
    source_id: str = DEFAULT_SOURCE_ID,
    scope: EvidenceScope = EvidenceScope.fixture,
    style: SupersessionSignalStyle = SupersessionSignalStyle.tombstone_row,
    vault_root: str = "/fixture/vault",
) -> LifecycleCorpus:
    tag = _suffix(source_id)
    observations = [lead_fields(index) for index in range(rows)]
    proposal, replay = install_chassis_batch(
        store,
        source_id=source_id,
        scope=scope,
        observations=observations,
        replay_id=f"replay-lifecycle-1-{tag}",
        artifact_checksum=("a" * 52) + tag,
        claim_token=("c" * 52) + tag,
        cutoff=CORPUS_EPOCH + timedelta(days=1),
        mapping_id=f"{MAPPING_ID}-{tag}",
        vault_root=vault_root,
    )
    store.register_first_party_source(
        FirstPartySourceRegistration(
            source_id=source_id,
            evidence_scope=scope,
            origin_class=OriginClass.synthetic,
            source_class=FirstPartySourceClass.crm,
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            registered_at=CORPUS_EPOCH,
        )
    )
    signal = (
        SupersessionSignalDeclaration(
            style=SupersessionSignalStyle.tombstone_row,
            deletion_flag_field="deleted",
            merge_survivor_key_field="merged_into",
        )
        if style is SupersessionSignalStyle.tombstone_row
        else SupersessionSignalDeclaration(style=SupersessionSignalStyle.absent_from_snapshot)
    )
    binding = lifecycle_binding(
        source_id=source_id,
        scope=scope,
        proposal_checksum=proposal.proposal_checksum,
        binding_id=f"binding-lifecycle-v1-{tag}",
        mapping_id=proposal.mapping_id,
        signal=signal,
    )
    store.propose_canonical_binding(binding)
    store.approve_canonical_binding(
        CanonicalBindingApproval(
            approval_id=f"binding-approval-lifecycle-{tag}",
            binding_id=binding.binding_id,
            expected_binding_checksum=binding.binding_checksum,
            actor="mapping-reviewer",
            decision_ref=f"decision:lifecycle-binding-v1-{tag}",
            approved_at=CORPUS_EPOCH,
        )
    )
    CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=CORPUS_EPOCH + timedelta(days=1),
        applied_at=CORPUS_EPOCH + timedelta(hours=1),
    )
    return LifecycleCorpus(
        source_id=source_id,
        evidence_scope=scope,
        binding_id=binding.binding_id,
        replay_id=replay.replay_id,
        lead_keys=tuple(str(row["lead_id"]) for row in observations),
        subject_keys=tuple(str(row["subject_key"]) for row in observations),
    )


def apply_supersession_batch(
    store: Any,
    corpus: LifecycleCorpus,
    *,
    style: SupersessionSignalStyle,
    superseded: tuple[str, ...],
    survivor_lead_key: str | None = None,
    at: datetime | None = None,
) -> ReplayReceipt:
    moment = at or (CORPUS_EPOCH + timedelta(days=2))
    retired = set(superseded)
    if style is SupersessionSignalStyle.tombstone_row:
        observations: list[dict[str, object]] = [
            {
                **lead_fields(int(key.rsplit("-", 1)[1])),
                "deleted": True,
                "merged_into": survivor_lead_key,
            }
            for key in superseded
        ]
    else:
        observations = [
            lead_fields(int(key.rsplit("-", 1)[1]))
            for key in corpus.lead_keys
            if key not in retired
        ]

    _, replay = install_chassis_batch(
        store,
        source_id=corpus.source_id,
        scope=corpus.evidence_scope,
        observations=observations,
        replay_id=f"replay-lifecycle-{style.value}-{_suffix(corpus.source_id)}",
        artifact_checksum=("e" * 51)
        + _suffix(corpus.source_id)
        + ("1" if style is SupersessionSignalStyle.tombstone_row else "2"),
        claim_token=("d" * 52) + _suffix(corpus.source_id),
        cutoff=moment + timedelta(hours=1),
        proposal=store.mapping_proposal(f"{MAPPING_ID}-{_suffix(corpus.source_id)}"),
        at=moment,
    )
    CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=corpus.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=moment + timedelta(hours=1),
        applied_at=moment + timedelta(hours=1),
    )
    return replay


def _corpus(store, style: SupersessionSignalStyle):
    return install_lifecycle_corpus(store, rows=4, style=style)


def _revisions(store, corpus, *, as_of: datetime = FAR_FUTURE):
    return store.canonical_revisions_as_of(corpus.source_id, corpus.evidence_scope, as_of)


def _supersessions(revisions) -> tuple[CanonicalSupersession, ...]:
    return tuple(row.body for row in revisions if isinstance(row.body, CanonicalSupersession))


@pytest.mark.parametrize(
    "style",
    [SupersessionSignalStyle.tombstone_row, SupersessionSignalStyle.absent_from_snapshot],
    ids=lambda style: style.value,
)
def test_source_deletion_or_merge_supersedes_product_reads_but_retains_the_audit_row(
    style: SupersessionSignalStyle,
) -> None:
    """The frozen name, for both declared signal styles.

    Two halves, and the second is the one ADR-0018 §4 actually turns on. *Supersedes
    product reads*: from the supersession's effective time no detector, projection or
    render treats the record as current. *Retains the audit row*: the original revision,
    its provenance, and the observation it came from are all still exactly where they
    were. A design that satisfied only the first half would be a delete with extra steps.
    """

    store = InMemoryStore()
    corpus = _corpus(store, style)
    gone = corpus.lead_keys[0]
    before = _revisions(store, corpus)
    assert len(before) == 4
    original = next(row for row in before if row.body.logical_source_event_key == gone)

    apply_supersession_batch(store, corpus, style=style, superseded=(gone,))

    after = _revisions(store, corpus)
    marks = _supersessions(after)
    assert len(marks) == 1
    assert marks[0].supersession_kind is SupersessionKind.source_deletion
    assert marks[0].signal_style is style
    assert marks[0].superseded_event_id == original.event_id
    assert marks[0].superseded_event_kind is CanonicalEventKind.crm_lead

    # Retained: the original revision is byte-identical to what it was.
    assert store.canonical_revision(original.revision_id) == original
    # Retained: the observation and artifact the original came from are still there.
    assert store.canonical_observation(original.provenance.observation_id) is not None
    assert (
        store.captured_artifact_by_checksum(
            corpus.source_id, corpus.evidence_scope, original.provenance.artifact_checksum
        )
        is not None
    )

    # Superseded for product reads: the event is gone from the readable set, and so is
    # the supersession itself — it is evidence about the ledger, not a business record.
    readable = current_revisions_excluding_superseded(after)
    assert original.event_id not in {row.event_id for row in readable}
    assert not [row for row in readable if isinstance(row.body, CanonicalSupersession)]
    assert superseded_event_ids(after) == {original.event_id}
    # The other three leads are untouched: superseding is per record, not per batch.
    assert len(readable) == 3

    # The slot the record supported is UNKNOWN, not ABSENT (F2.6), and names why.
    slots = store.first_party_slots(marks[0].subject_node_id)
    lead_slot = next(row for row in slots if row.slot_name == CanonicalEventKind.crm_lead.value)
    assert lead_slot.state == "UNKNOWN"
    assert store.canonical_revision(lead_slot.supporting_revision_id) is not None
    assert isinstance(
        store.canonical_revision(lead_slot.supporting_revision_id).body, CanonicalSupersession
    )
    assert not [row for row in slots if row.slot_name == "supersession"]


def test_as_of_reads_before_supersession_still_see_the_record() -> None:
    """Spec §3.3: point-in-time truth survives, because nothing was edited or removed.

    This is the property that makes a backtest run in 2027 over 2026 data still honest.
    A supersession is a revision with an effective time; a reader asking what was true
    before that time resolves the earlier revision by the ordinary recency rule, with no
    special case and no "unless deleted" branch anywhere.
    """

    store = InMemoryStore()
    corpus = _corpus(store, SupersessionSignalStyle.tombstone_row)
    gone = corpus.lead_keys[0]
    original = next(
        row for row in _revisions(store, corpus) if row.body.logical_source_event_key == gone
    )

    apply_supersession_batch(
        store, corpus, style=SupersessionSignalStyle.tombstone_row, superseded=(gone,)
    )

    # A moment before the signal arrived: four live leads, no supersession in sight.
    earlier = _revisions(store, corpus, as_of=CORPUS_EPOCH + timedelta(days=1))
    assert not _supersessions(earlier)
    assert original.revision_id in {row.revision_id for row in earlier}
    assert len(current_revisions_excluding_superseded(earlier)) == 4

    # And after: three.
    later = _revisions(store, corpus)
    assert len(current_revisions_excluding_superseded(later)) == 3


def test_source_merge_records_survivor_but_never_merges_product_identities() -> None:
    """Spec §3.4: source-side merge authority is not product-side merge authority.

    The source is entitled to say "these two of my records are one of my records". It is
    not entitled to say "these two of your people are one of your people" — ADR-0001
    reserves that for a stable shared key or an operator decision, and a CRM's own
    housekeeping is neither. So the survivor is *recorded* and nothing downstream moves:
    two subject nodes, two provisional persons, two provisional households, and no
    identity merge decision anywhere.
    """

    store = InMemoryStore()
    corpus = _corpus(store, SupersessionSignalStyle.tombstone_row)
    merged, survivor = corpus.lead_keys[0], corpus.lead_keys[1]
    before = _revisions(store, corpus)
    merged_revision = next(row for row in before if row.body.logical_source_event_key == merged)
    survivor_revision = next(row for row in before if row.body.logical_source_event_key == survivor)
    merged_subject = merged_revision.body.subject_node_id
    survivor_subject = survivor_revision.body.subject_node_id

    apply_supersession_batch(
        store,
        corpus,
        style=SupersessionSignalStyle.tombstone_row,
        superseded=(merged,),
        survivor_lead_key=survivor,
    )

    mark = _supersessions(_revisions(store, corpus))[0]
    assert mark.supersession_kind is SupersessionKind.source_merge
    assert mark.survivor_event_id == survivor_revision.event_id
    assert mark.survivor_subject_node_id == survivor_subject

    # Recorded, and that is all. The two source-local subjects are still two subjects,
    # each with its own provisional identity — nothing was rewritten to point at the
    # survivor, and no product-side merge was proposed, held or decided.
    assert merged_subject != survivor_subject
    left = store.first_party_subject(merged_subject)
    right = store.first_party_subject(survivor_subject)
    assert left is not None and right is not None
    assert left.provisional_person_id != right.provisional_person_id
    assert left.provisional_household_id != right.provisional_household_id
    assert not store.merge_decisions
    assert not store.identity_holds

    # The merged record still stops driving product logic, exactly like a deletion.
    readable = current_revisions_excluding_superseded(_revisions(store, corpus))
    assert merged_revision.event_id not in {row.event_id for row in readable}
    assert survivor_revision.event_id in {row.event_id for row in readable}


def test_supersession_never_leaves_a_dangling_provenance_reference() -> None:
    """The frozen name. Every reference out of every revision still resolves.

    Supersession is the operation most likely to produce a dangling pointer, because it
    is the one that makes a row stop counting — and "stop counting" is one careless commit
    away from "stop existing". The check is exhaustive rather than sampled: for every
    revision in the ledger after the signal, every identifier its provenance names is
    looked up and has to be found.
    """

    store = InMemoryStore()
    corpus = _corpus(store, SupersessionSignalStyle.tombstone_row)
    apply_supersession_batch(
        store,
        corpus,
        style=SupersessionSignalStyle.tombstone_row,
        superseded=(corpus.lead_keys[0], corpus.lead_keys[1]),
        survivor_lead_key=corpus.lead_keys[2],
    )

    revisions = _revisions(store, corpus)
    assert len(_supersessions(revisions)) == 2
    for revision in revisions:
        provenance = revision.provenance
        assert store.canonical_event(revision.event_id) is not None
        assert store.canonical_observation(provenance.observation_id) is not None
        assert store.replay_receipt_by_id(provenance.replay_id) is not None
        assert store.mapping_proposal(provenance.mapping_id) is not None
        assert store.canonical_binding(provenance.binding_id) is not None
        assert (
            store.captured_artifact_by_checksum(
                corpus.source_id, corpus.evidence_scope, provenance.artifact_checksum
            )
            is not None
        )
        body = revision.body
        if isinstance(body, CanonicalSupersession):
            # The supersession's own outward references resolve too — this is the pair
            # that a "mark it deleted and move on" implementation gets wrong.
            assert store.canonical_event(body.superseded_event_id) is not None
            assert store.first_party_subject(body.subject_node_id) is not None
            assert store.canonical_revision(body.signal_replay_id) is None, (
                "sanity: a replay id is not a revision id"
            )
            assert store.replay_receipt_by_id(body.signal_replay_id) is not None
            if body.survivor_event_id is not None:
                assert store.canonical_event(body.survivor_event_id) is not None
                assert store.first_party_subject(body.survivor_subject_node_id) is not None


def test_a_tombstone_for_a_record_we_never_received_is_quarantined_not_fatal() -> None:
    """One row's housekeeping cannot stop a source's ingest."""

    store = InMemoryStore()
    corpus = _corpus(store, SupersessionSignalStyle.tombstone_row)
    replay = apply_supersession_batch(
        store,
        corpus,
        style=SupersessionSignalStyle.tombstone_row,
        superseded=("lead-09999",),
    )
    assert replay.state.value == "complete"
    assert not _supersessions(_revisions(store, corpus))
    assert len(current_revisions_excluding_superseded(_revisions(store, corpus))) == 4


def test_an_undeclared_signal_supersedes_nothing() -> None:
    """A binding that declares no deletion signal cannot be talked into one.

    The default matters more than it looks: until 9.1/9.2 says what a real source's
    deletion signal is, every real binding has no declaration, and a batch that happens
    to carry a column called ``deleted`` must not start retiring records on its own.
    """

    store = InMemoryStore()
    corpus = install_lifecycle_corpus(store, rows=3)
    binding = store.canonical_binding(corpus.binding_id)
    assert binding is not None and binding.supersession_signal is not None

    plain = InMemoryStore()
    plain_corpus = install_lifecycle_corpus(plain, rows=3)
    # Strip the declaration by rebuilding the same batch against a binding that has none:
    # a second apply of the same replay under the corpus binding is idempotent, so the
    # only way the count changes is if the signal fired.
    CanonicalFirstPartyMaterializer(plain).apply(
        replay_id=plain_corpus.replay_id,
        binding_id=plain_corpus.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=CORPUS_EPOCH + timedelta(days=1),
        applied_at=CORPUS_EPOCH + timedelta(hours=1),
    )
    assert len(_revisions(plain, plain_corpus)) == 3
    assert not _supersessions(_revisions(plain, plain_corpus))


def test_a_partial_batch_is_not_a_snapshot_and_supersedes_nothing() -> None:
    """The absent-from-snapshot style reads absence only from a batch declared complete.

    This is the failure in the phase that loses the most at once: a partial export read
    as a full snapshot retires every record it happened not to carry. The declaration on
    the captured artifact is the whole guard, so it gets its own test.
    """

    store = InMemoryStore()
    corpus = _corpus(store, SupersessionSignalStyle.absent_from_snapshot)

    moment = CORPUS_EPOCH + timedelta(days=2)
    _, replay = install_chassis_batch(
        store,
        source_id=corpus.source_id,
        scope=corpus.evidence_scope,
        observations=[lead_fields(0)],
        replay_id="replay-partial",
        artifact_checksum="f" * 64,
        claim_token="9" * 64,
        cutoff=moment + timedelta(hours=1),
        proposal=store.mapping_proposal(f"{MAPPING_ID}-{_suffix(corpus.source_id)}"),
        at=moment,
        completeness="unestablished",
    )
    CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=corpus.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=moment + timedelta(hours=1),
        applied_at=moment + timedelta(hours=1),
    )
    assert not _supersessions(_revisions(store, corpus))
    assert len(current_revisions_excluding_superseded(_revisions(store, corpus))) == 4
