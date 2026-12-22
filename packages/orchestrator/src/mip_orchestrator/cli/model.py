"""Phase 8.7 learning and autonomous adoption commands.

``mip learn`` assembles outcome batches, trains offline candidates, and runs shadow
comparison. ``mip model promote`` is a convenience wrapper around the persisted adoption
decision path. The ``mip adoption`` readers expose the candidate lifecycle and its exact
decision evidence; rollback also delegates to the same service and compare-and-set path.

The CLI never invents an acceptance result, bypasses a lifecycle record, or asks for a
human confirmation string.
"""

from __future__ import annotations

import argparse
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.adoption import CandidateSubjectKind
from mip_contracts.learning import (
    ExplorationAppearanceLink,
    ModelPromotionRefused,
    OutcomeBatchSpec,
    TrainingBatch,
    TrainingLease,
    TrainingRefusal,
    build_outcome_batch_spec,
)
from mip_contracts.source_chassis import EvidenceScope

from ..adoption_service import EvidenceUnavailable
from ..composition import build_adoption_service, build_foundation

#: The scoring engine the shadow pass compares against, resolved by the composition root.
#: ``mip_learning`` itself depends on contracts alone (Architecture E.1).
SCORING_ENGINE_ENTRYPOINT = "mip_scoring.engine:ScoringEngine"

#: How long a training claim is held before another attempt may take it.
TRAINING_LEASE_SECONDS = 900


def _json(value: object, out: TextIO) -> None:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    print(json.dumps(value, sort_keys=True, indent=2, default=str), file=out)


def load_batch_spec(path: str | Path) -> OutcomeBatchSpec:
    """Read a batch specification and derive its identity rather than trusting the file.

    ``batch_spec_id`` and ``content_checksum`` are computed here even when the file supplies
    them, so a hand-edited checksum cannot smuggle a widened window past the store.
    """
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    document.pop("batch_spec_id", None)
    document.pop("content_checksum", None)
    return build_outcome_batch_spec(**document)


def _label_candidates(store: Any, spec: OutcomeBatchSpec) -> list[Any]:
    """Join the Phase 8.5 outcome ledger to the appearances it is attributed to.

    Only the ledger and the appearance rows are read. Raw CRM state is not reachable from
    here, which is the point: an outcome the system never surfaced is not evidence about a
    ranking the system produced.
    """
    from mip_learning.batches import LabelCandidate

    candidates: list[LabelCandidate] = []
    for transition in store.behavior_transitions(evidence_scope=spec.evidence_scope):
        appearance = (
            store.outcome_appearance(transition.appearance_id) if transition.appearance_id else None
        )
        decision = (
            store.rate_decision(appearance.rate_decision_id)
            if appearance is not None and appearance.rate_decision_id
            else None
        )
        candidates.append(
            LabelCandidate(
                transition=transition,
                appearance=appearance,
                rate_decision=decision,
            )
        )
    return candidates


def cmd_learn(args: argparse.Namespace, out: TextIO) -> int:
    from mip_learning.batches import assemble
    from mip_learning.shadow import ProductionRow, compare, tier_for
    from mip_learning.training import example_score, train_candidates

    foundation = build_foundation(config_path=getattr(args, "config", None))
    store = foundation.store
    now = datetime.now(tz=UTC)

    if args.learn_action == "batch":
        spec = load_batch_spec(args.spec)
        scope = EvidenceScope(args.store_scope)
        if spec.evidence_scope is not scope:
            print(
                f"{spec.batch_spec_id} declares evidence scope {spec.evidence_scope.value}, "
                f"not {scope.value}",
                file=out,
            )
            return 2
        with store.transaction():
            store.put_outcome_batch_spec(spec)
            lease = TrainingLease(
                spec_ref=spec.content_checksum,
                claim_token=args.claim_token or secrets.token_hex(32),
                owner=args.actor,
                claimed_at=now,
                expires_at=now + timedelta(seconds=TRAINING_LEASE_SECONDS),
            )
            claimed = store.claim_training_run(lease)
            if claimed is None:
                print("another training attempt holds this batch specification", file=out)
                return 2
            terminal, report = assemble(
                spec=spec, candidates=_label_candidates(store, spec), now=now
            )
            if isinstance(terminal, TrainingRefusal):
                store.record_training_refusal(terminal, claimed.claim_token)
            else:
                store.complete_training_batch(terminal, claimed.claim_token)
            store.put_batch_assembly_report(report)
        if isinstance(terminal, TrainingRefusal):
            _json(
                {
                    "refused": True,
                    "refusal_id": terminal.refusal_id,
                    "failed_guards": [guard.value for guard in terminal.failed_guards],
                    "guards": [guard.model_dump(mode="json") for guard in terminal.guards],
                    "assembly_report": report.model_dump(mode="json"),
                },
                out,
            )
            # A refusal is a recorded outcome, not a crash: exit 0 and say so plainly.
            return 0
        _json(
            {
                "refused": False,
                "batch_id": terminal.batch_id,
                "content_checksum": terminal.content_checksum,
                "sample_size": len(terminal.examples),
                "label_counts": terminal.label_counts(),
                "assembly_report": report.model_dump(mode="json"),
            },
            out,
        )
        return 0

    batch = store.training_batch(args.batch_id)
    if batch is None or not isinstance(batch, TrainingBatch):
        print("unknown training batch", file=out)
        return 2

    if args.learn_action == "train":
        report = store.batch_assembly_report_for_batch(batch.content_checksum)
        if report is None:
            print("training batch has no immutable assembly report", file=out)
            return 2
        candidates = train_candidates(batch, seed=args.seed, now=now)
        for candidate in candidates:
            store.put_learning_candidate(candidate)
        _json(
            {
                "batch_id": batch.batch_id,
                "candidates": [
                    {
                        "candidate_version_id": row.candidate_version_id,
                        "content_checksum": row.content_checksum,
                        "kind": row.kind.value,
                        "qualification": report.qualification.value,
                        "assembly_report_id": report.report_id,
                        "promoted": row.promoted,
                        "stability": (
                            row.stability.model_dump(mode="json")
                            if row.stability is not None
                            else None
                        ),
                    }
                    for row in candidates
                ],
                "promotion_surface": "mip model promote — automatic persisted decision path",
            },
            out,
        )
        return 0

    candidate = store.learning_candidate(args.candidate_version_id)
    if candidate is None:
        print("unknown learning candidate", file=out)
        return 2
    live = store.active_model_version()
    production = [
        ProductionRow(
            household_ref=example.household_ref,
            score=example_score(live.payload, example),
            tier=tier_for(example_score(live.payload, example), live.payload.tier_thresholds),
            model_version=live.payload.label,
        )
        for example in batch.examples
    ]
    candidate_scores = {
        example.household_ref: example_score(candidate.payload, example)
        for example in batch.examples
    }
    candidate_tiers = {
        household: tier_for(score, candidate.payload.tier_thresholds)
        for household, score in candidate_scores.items()
    }
    rows = compare(
        candidate=candidate,
        cohort_ref=args.cohort_ref,
        production=production,
        candidate_scores=candidate_scores,
        candidate_tiers=candidate_tiers,
        now=now,
    )
    store.record_shadow_comparison(rows)
    _json(
        {
            "candidate_ref": candidate.content_checksum,
            "cohort_ref": args.cohort_ref,
            "rows": len(rows),
            "tier_migrations": sum(1 for row in rows if row.tier_migrated),
            "max_rank_churn": max((row.rank_churn for row in rows), default=0),
            "consumed_by_production": False,
        },
        out,
    )
    return 0


def _adoption_candidate_ref(store: Any, supplied: str) -> str:
    """Resolve an adoption candidate id while retaining its exact content reference."""
    reader = getattr(store, "adoption_candidate", None)
    candidate = reader(supplied) if callable(reader) else None
    if candidate is not None:
        return candidate.content_checksum
    return supplied


def _print_adoption_event(event: Any, out: TextIO) -> None:
    """Print the common event projection for either adoption ledger."""
    _json(
        {
            "event_id": event.event_id,
            "kind": event.kind.value,
            "sequence": event.sequence,
            "subject_kind": getattr(event, "subject_kind", None),
            "subject_key": getattr(event, "subject_key", None),
            "prior_version_checksum": event.prior_version_checksum,
            "new_version_checksum": event.new_version_checksum,
            "rollback_target": (
                event.new_version_checksum
                if event.kind.value == "rollback"
                else event.prior_version_checksum
            ),
        },
        out,
    )


def _rollback_subject(
    *,
    store: Any,
    subject: str,
    subject_kind: str | None,
    affected_version: str | None,
    evidence_ref: str | None,
    out: TextIO,
) -> int:
    """Run the service rollback for one exact subject and its persisted evidence."""
    service = build_adoption_service(store)
    try:
        event = service.rollback_subject(
            subject,
            subject_kind=subject_kind,
            affected_version_checksum=affected_version,
            evidence_ref=evidence_ref,
        )
    except (EvidenceUnavailable, ModelPromotionRefused, ValueError) as refused:
        print(str(refused), file=out)
        return 2
    if event is None:
        print("rollback check completed; no rollback was required", file=out)
        return 0
    _print_adoption_event(event, out)
    return 0


def cmd_adoption(args: argparse.Namespace, out: TextIO) -> int:
    """Read or change one subject through the autonomous adoption service."""
    foundation = build_foundation(config_path=getattr(args, "config", None))
    store = foundation.store

    if args.adoption_action == "status":
        raw_kind = getattr(args, "subject_kind", None)
        subject_kind = CandidateSubjectKind(raw_kind) if raw_kind else None
        reader = getattr(store, "adoption_status", None)
        if not callable(reader):
            print("configured store does not expose the adoption status reader", file=out)
            return 2
        statuses = reader(subject_kind)
        _json(
            {
                "subject_kind": raw_kind,
                "adoptions": [row.model_dump(mode="json") for row in statuses],
            },
            out,
        )
        return 0

    if args.adoption_action == "decisions":
        supplied = args.candidate
        candidate_ref = _adoption_candidate_ref(store, supplied)
        reader = getattr(store, "adoption_decisions_for_candidate", None)
        if not callable(reader):
            print("configured store does not expose the adoption decision reader", file=out)
            return 2
        decisions = reader(candidate_ref)
        _json(
            {
                "candidate_ref": candidate_ref,
                "decisions": [row.model_dump(mode="json") for row in decisions],
            },
            out,
        )
        return 0

    return _rollback_subject(
        store=store,
        subject=args.subject,
        subject_kind=getattr(args, "subject_kind", None),
        affected_version=getattr(args, "affected_version", None),
        evidence_ref=getattr(args, "evidence_ref", None),
        out=out,
    )


def cmd_model(args: argparse.Namespace, out: TextIO) -> int:
    """Run the model convenience commands over the autonomous adoption service."""
    foundation = build_foundation(config_path=getattr(args, "config", None))
    store = foundation.store

    if args.model_action == "status":
        live = store.active_model_version()
        reader = getattr(store, "adoption_status", None)
        raw_kind = getattr(args, "subject_kind", None)
        subject_kind = CandidateSubjectKind(raw_kind) if raw_kind else None
        statuses = reader(subject_kind) if callable(reader) else ()
        _json(
            {
                "version_checksum": live.version_checksum,
                "label": live.payload.label,
                "promoted_by_event_id": live.promoted_by_event_id,
                "sequence": live.sequence,
                "promotion_events": len(store.model_promotion_events()),
                "research_refresh_days": foundation.config.research.refresh_days,
                "adoptions": [row.model_dump(mode="json") for row in statuses],
            },
            out,
        )
        return 0

    if args.model_action == "promote":
        candidate_ref = _adoption_candidate_ref(store, args.candidate_version_id)
        decisions_reader = getattr(store, "adoption_decisions_for_candidate", None)
        if not callable(decisions_reader):
            print("configured store does not expose the adoption decision reader", file=out)
            return 2
        decisions = decisions_reader(candidate_ref)
        latest = decisions[-1] if decisions else None
        if latest is None or latest.outcome.value != "promote":
            _json(
                {
                    "candidate_ref": candidate_ref,
                    "promoted": False,
                    "outcome": latest.outcome.value if latest is not None else None,
                    "unmet": (
                        [criterion.value for criterion in latest.unmet]
                        if latest is not None
                        else []
                    ),
                    "reevaluate_when": (
                        latest.reevaluate_when.model_dump(mode="json")
                        if latest is not None and latest.reevaluate_when is not None
                        else None
                    ),
                    "reason": (
                        "candidate has no persisted promote decision"
                        if latest is None
                        else "the persisted decision does not authorize promotion"
                    ),
                },
                out,
            )
            return 2
        service = build_adoption_service(store)
        try:
            event = service.promote_candidate(candidate_ref)
        except (EvidenceUnavailable, ModelPromotionRefused, ValueError) as refused:
            print(str(refused), file=out)
            return 2
        _print_adoption_event(event, out)
        return 0

    return _rollback_subject(
        store=store,
        subject=args.subject,
        subject_kind=getattr(args, "subject_kind", None),
        affected_version=getattr(args, "affected_version", None),
        evidence_ref=getattr(args, "evidence_ref", None),
        out=out,
    )


def cmd_exploration(args: argparse.Namespace, out: TextIO) -> int:
    """Read out one digest's exploration cohort, or link its delivered appearances."""
    foundation = build_foundation(config_path=getattr(args, "config", None))
    store = foundation.store
    cohort = store.exploration_cohort_for_render(args.render_id)
    if cohort is None:
        print("that render carries no exploration cohort", file=out)
        return 2
    if args.exploration_action == "link":
        links = tuple(
            ExplorationAppearanceLink(
                cohort_id=cohort.cohort_id,
                household_ref=row.household_ref,
                appearance_ref=f"{args.render_id}:{row.household_ref}",
                linked_at=datetime.now(tz=UTC),
            )
            for row in cohort.plan.selected
        )
        store.record_exploration_appearances(cohort.cohort_id, links)
    _json(
        {
            "cohort_id": cohort.cohort_id,
            "render_ref": cohort.render_ref,
            "denominator": cohort.plan.denominator,
            "exploration_capacity": cohort.plan.exploration_capacity,
            "ordinary_capacity": cohort.plan.ordinary_capacity,
            "selected": [row.household_ref for row in cohort.plan.selected],
            "appearances": [
                row.appearance_ref for row in store.exploration_appearances(cohort.cohort_id)
            ],
        },
        out,
    )
    return 0


def _add_rollback_arguments(parser: argparse.ArgumentParser) -> None:
    """Require the subject identity and accept optional exact scope assertions."""
    parser.add_argument("--subject", required=True, help="subject key from the adoption ledger")
    parser.add_argument(
        "--subject-kind",
        choices=[row.value for row in CandidateSubjectKind],
        default=None,
        help="expected subject kind; prevents a same-key cross-subject rollback",
    )
    parser.add_argument(
        "--affected-version",
        dest="affected_version",
        default=None,
        help="expected live version checksum for the affected candidate",
    )
    parser.add_argument(
        "--evidence-ref",
        dest="evidence_ref",
        default=None,
        help="expected acceptance-evidence checksum for the affected candidate",
    )


def add_learning_parsers(sub: Any) -> None:
    learn = sub.add_parser("learn", help="assemble outcome batches, train, and shadow-compare")
    learn_actions = learn.add_subparsers(dest="learn_action", required=True)

    batch = learn_actions.add_parser(
        "batch", help="assemble one outcome batch, or record why it was refused"
    )
    batch.add_argument("--spec", required=True, help="path to an outcome batch specification")
    batch.add_argument(
        "--store-scope",
        choices=[row.value for row in EvidenceScope],
        required=True,
        help="must match the specification's own declared evidence scope",
    )
    batch.add_argument("--actor", default="operator")
    batch.add_argument("--claim-token", default=None, help="64 lowercase hex characters")
    batch.set_defaults(func=cmd_learn)

    train = learn_actions.add_parser("train", help="write shadow-only candidates for a batch")
    train.add_argument("batch_id")
    train.add_argument("--seed", default="mip-learning-v1")
    train.set_defaults(func=cmd_learn)

    shadow = learn_actions.add_parser(
        "shadow", help="score a shadow copy of the cohort and persist the comparison"
    )
    shadow.add_argument("batch_id")
    shadow.add_argument("--candidate", dest="candidate_version_id", required=True)
    shadow.add_argument("--cohort-ref", required=True)
    shadow.set_defaults(func=cmd_learn)

    model = sub.add_parser("model", help="model convenience commands over autonomous adoption")
    model_actions = model.add_subparsers(dest="model_action", required=True)

    status = model_actions.add_parser(
        "status", help="which model and adopted subject versions are live"
    )
    status.add_argument(
        "--subject-kind",
        choices=[row.value for row in CandidateSubjectKind],
        default=None,
        help="limit the adoption projection to one subject kind",
    )
    status.set_defaults(func=cmd_model)

    promote_parser = model_actions.add_parser(
        "promote", help="apply the latest persisted promote decision for a candidate"
    )
    promote_parser.add_argument(
        "candidate_version_id",
        help="adoption candidate ID or exact adoption candidate content checksum",
    )
    promote_parser.set_defaults(func=cmd_model)

    rollback_parser = model_actions.add_parser(
        "rollback", help="rollback one adopted subject through its persisted canary evidence"
    )
    _add_rollback_arguments(rollback_parser)
    rollback_parser.set_defaults(func=cmd_model)

    adoption = sub.add_parser("adoption", help="inspect or rollback autonomous candidate adoption")
    adoption_actions = adoption.add_subparsers(dest="adoption_action", required=True)

    adoption_status = adoption_actions.add_parser(
        "status", help="read the current adopted version for each subject"
    )
    adoption_status.add_argument(
        "--subject-kind",
        choices=[row.value for row in CandidateSubjectKind],
        default=None,
        help="limit the read-only projection to one subject kind",
    )
    adoption_status.set_defaults(func=cmd_adoption)

    adoption_decisions = adoption_actions.add_parser(
        "decisions", help="read every persisted decision for one exact candidate"
    )
    adoption_decisions.add_argument(
        "--candidate", required=True, help="candidate id or exact candidate content checksum"
    )
    adoption_decisions.set_defaults(func=cmd_adoption)

    adoption_rollback = adoption_actions.add_parser(
        "rollback", help="rollback one exact subject through the adoption service"
    )
    _add_rollback_arguments(adoption_rollback)
    adoption_rollback.set_defaults(func=cmd_adoption)

    exploration = sub.add_parser(
        "exploration", help="read out a digest's exploration cohort and its denominator"
    )
    exploration_actions = exploration.add_subparsers(dest="exploration_action", required=True)
    show = exploration_actions.add_parser("show", help="the pool, the draw, and the denominator")
    show.add_argument("render_id")
    show.set_defaults(func=cmd_exploration)
    link = exploration_actions.add_parser(
        "link", help="link the delivered digest rows to the cohort that selected them"
    )
    link.add_argument("render_id")
    link.set_defaults(func=cmd_exploration)


__all__ = [
    "SCORING_ENGINE_ENTRYPOINT",
    "TRAINING_LEASE_SECONDS",
    "add_learning_parsers",
    "cmd_adoption",
    "cmd_exploration",
    "cmd_learn",
    "cmd_model",
    "load_batch_spec",
]
