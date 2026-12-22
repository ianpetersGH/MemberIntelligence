"""Attended CLI for resuming parked identities with hints (Issue #429)."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.bootstrap_research import RerunReason
from mip_contracts.enums import CallSite, ReviewState
from mip_contracts.errors import ConfigError
from mip_contracts.ids import ProfileId
from mip_contracts.name_forms import attested_forms
from mip_contracts.person_profile import ProfileResearchPosture
from mip_contracts.research_anchor import (
    AnchorClass,
    AnchorOrigin,
    ResearchAnchor,
    anchor_digest,
    effective_anchors,
)

from ..bootstrap_research import (
    batch_status,
    load_batch,
    plan_rerun_batch,
    run_batch,
)
from ..composition import build, build_foundation
from ..retrieval_promotion import (
    open_retrieval_reader,
    promote_retrieval_batch,
    promote_retrieval_evidence,
    promotions_report,
)


def _write_new(path: str, model: Any) -> Path:
    destination = Path(path)
    if destination.exists():
        raise ValueError(f"output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return destination.resolve()


def _require_local_subscription(args: argparse.Namespace) -> None:
    if getattr(args, "llm_execution", None) != "local":
        raise ConfigError(
            "resume run/promote requires explicit global flag --llm-execution local; "
            "remote metered execution is refused"
        )


def _redacted_anchor_validation_error(error: ValueError) -> ValueError:
    """Return a useful category without ever repeating the rejected input value."""

    detail = str(error).lower()
    # "municipality" covers the field-shape refusal of an address typed into the
    # municipality class (ADR-0029); the label names the field, never the value.
    for label in (
        "email address",
        "phone number",
        "url",
        "municipality",
        "spouse name",
    ):
        if label in detail:
            return ValueError(f"anchor input was refused: {label}")
    return ValueError("anchor input was refused because it is invalid")


def operator_anchor(store: Any, args: argparse.Namespace) -> ResearchAnchor:
    """Validate an operator hint through the resume anchor path, without writing."""
    prof_id = ProfileId(args.profile)
    profile = store.profile(prof_id)
    if profile is None:
        raise ValueError("profile does not exist")

    origin_ref = getattr(args, "decision_ref", None) or getattr(args, "origin_ref", None)
    if not origin_ref:
        raise ValueError("anchor requires --decision-ref or --origin-ref")

    label = getattr(args, "label", None)
    anchor_class = AnchorClass(args.anchor_class)
    if label is not None and anchor_class not in {AnchorClass.phone, AnchorClass.email}:
        raise ValueError("--label is available only for phone and email anchors")
    try:
        anchor = ResearchAnchor.model_validate(
            {
                "household_id": profile.household_id,
                "person_id": profile.person_id,
                "profile_id": profile.profile_id,
                "anchor_class": anchor_class,
                "anchor_value": args.value,
                "label": label,
                "origin": AnchorOrigin.operator,
                "origin_ref": origin_ref,
                "recorded_by": args.operator,
                "recorded_at": datetime.now(tz=UTC),
                "supersedes_anchor_id": getattr(args, "supersedes", None),
            }
        )
    except ValueError as exc:
        raise _redacted_anchor_validation_error(exc) from None
    return anchor


def append_operator_anchor(store: Any, anchor: ResearchAnchor) -> ResearchAnchor:
    """Append a validated operator hint, including alias mirroring when applicable."""
    profile = store.profile(anchor.profile_id)
    if profile is None:
        raise ValueError("profile does not exist")
    anchor_class = anchor.anchor_class
    person = None
    updated_variants: list[str] | None = None
    if anchor_class is AnchorClass.alias:
        person = store.person_by_id(profile.person_id)
        if person is None:
            raise ValueError("profile person does not exist")
        updated_variants = list(person.name_variants)
        if anchor.is_withdrawal:
            prior = next(
                (
                    row
                    for row in store.research_anchors_for_profile(profile.profile_id)
                    if row.anchor_id == anchor.supersedes_anchor_id
                    and row.anchor_class is AnchorClass.alias
                ),
                None,
            )
            if prior is None:
                raise ValueError("alias withdrawal must supersede an alias anchor")
            prior_key = prior.anchor_value_norm
            updated_variants = [
                value for value in updated_variants if value.strip().casefold() != prior_key
            ]
        else:
            forms = attested_forms(person.full_name, [*updated_variants, anchor.anchor_value])
            if not any(form.source == anchor.anchor_value for form in forms[1:]):
                raise ValueError("alias anchor is not a valid given-name or full-name variant")
            if anchor.anchor_value_norm not in {
                value.strip().casefold() for value in updated_variants
            }:
                updated_variants.append(anchor.anchor_value)

    with store.transaction():
        appended = store.append_research_anchor(anchor)
        if person is not None and updated_variants != person.name_variants:
            current = store.person_by_id(person.person_id)
            if current != person:
                raise ValueError("profile person changed while the alias anchor was appended")
            store.update_person_from_source(
                person.model_copy(update={"name_variants": updated_variants})
            )
    return appended


def cmd_resume(args: argparse.Namespace, out: TextIO) -> int:
    action = args.resume_action
    if action == "property-matches":
        from .property_matches import cmd_property_matches

        return cmd_property_matches(args, out)

    if action == "run":
        _require_local_subscription(args)
        batch = load_batch(Path(args.batch).read_bytes())
        composition = build(config_path=args.config)
        run_report = run_batch(
            composition,
            batch,
            retry_failed=args.retry_failed,
            max_profiles=args.max_profiles,
        )
        report = json.loads(run_report.model_dump_json())
        if getattr(args, "promote", False):
            report["evidence_promotions"] = promote_retrieval_evidence(
                store=composition.store,
                config=composition.config,
                llm=composition.llm,
                gates=composition.gates,
                rerun_batch_id=batch.batch_id,
            ).as_dict()
        print(json.dumps(report, indent=2), file=out)
        return 2 if run_report.outcomes.get("failed", 0) else 0

    if action == "from-retrieval":
        foundation = build_foundation(config_path=args.config)
        retrieval_store, retrieval_vault = open_retrieval_reader()
        try:
            promotion_result = promote_retrieval_batch(
                store=foundation.store,
                retrieval_store=retrieval_store,
                retrieval_vault=retrieval_vault,
                batch_id=args.batch_id,
                operator=args.operator,
                decision_ref=args.decision_ref,
                dry_run=args.dry_run,
            )
        finally:
            close = getattr(retrieval_store, "close", None)
            if callable(close):
                close()

        published: list[str] = []
        if not args.dry_run:
            base = Path(args.output)
            for index, batch in enumerate(promotion_result.rerun_batches, start=1):
                destination = (
                    base if index == 1 else base.with_name(f"{base.stem}-{index}{base.suffix}")
                )
                published.append(str(_write_new(str(destination), batch)))
        report = promotion_result.as_dict()
        report["outputs"] = published
        print(json.dumps(report, indent=2), file=out)
        return 0

    if action == "promote":
        _require_local_subscription(args)
        composition = build(config_path=args.config)
        rerun_batch_id = None
        if args.batch:
            batch = load_batch(Path(args.batch).read_bytes())
            rerun_batch_id = batch.batch_id
        evidence_result = promote_retrieval_evidence(
            store=composition.store,
            config=composition.config,
            llm=composition.llm,
            gates=composition.gates,
            retrieval_batch_id=args.retrieval_batch_id,
            rerun_batch_id=rerun_batch_id,
        )
        print(json.dumps(evidence_result.as_dict(), indent=2), file=out)
        return 0

    foundation = build_foundation(config_path=args.config)
    store = foundation.store

    if action == "promotions":
        print(json.dumps(promotions_report(store, args.retrieval_batch_id), indent=2), file=out)
        return 0

    if action == "list":
        postures: tuple[ProfileResearchPosture, ...]
        if args.posture:
            postures = (ProfileResearchPosture(args.posture),)
        else:
            postures = (ProfileResearchPosture.ambiguous, ProfileResearchPosture.thin)
        parked = tuple(
            p
            for post in postures
            for p in store.parked_profiles(
                posture=post,
                with_new_anchor_since_last_attempt=args.with_new_anchor,
            )
        )

        rows = []
        for p in parked:
            latest_r2 = store.latest_profile_run(p.profile_id, CallSite.R2)
            cands = len(latest_r2.ambiguous_candidates) if latest_r2 is not None else 0
            anchor_rows = store.research_anchors_for_profile(p.profile_id)
            eff = effective_anchors(anchor_rows)
            eff_classes = sorted(cls.value for cls in eff)
            rows.append(
                {
                    "profile_id": str(p.profile_id),
                    "posture": p.research_posture.value,
                    "last_attempt": (
                        p.last_research_attempt_at.isoformat()
                        if p.last_research_attempt_at is not None
                        else None
                    ),
                    "latest_r2_status": (
                        latest_r2.identity_status.value if latest_r2 is not None else None
                    ),
                    "candidate_count": cands,
                    "effective_anchor_classes": eff_classes,
                }
            )

        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2), file=out)
        else:
            for r in rows:
                print(
                    f"{r['profile_id']}  {r['posture']:<10}  "
                    f"{r['last_attempt'] or 'never':<25}  "
                    f"{r['latest_r2_status'] or 'none':<12}  "
                    f"candidates={r['candidate_count']}  "
                    f"anchors={','.join(r['effective_anchor_classes']) or 'none'}",
                    file=out,
                )
        return 0

    if action == "show":
        prof_id = ProfileId(args.profile)
        profile = store.profile(prof_id)
        if profile is None:
            raise ValueError("profile does not exist")

        show_values = getattr(args, "show_values", False)
        latest_r1 = store.latest_profile_run(prof_id, CallSite.R1)
        latest_r2 = store.latest_profile_run(prof_id, CallSite.R2)
        anchor_rows = store.research_anchors_for_profile(prof_id)
        eff = effective_anchors(anchor_rows)
        digest = anchor_digest(eff)
        superseded_by = {
            anchor.supersedes_anchor_id: anchor.anchor_id
            for anchor in anchor_rows
            if anchor.supersedes_anchor_id is not None
        }

        if show_values and latest_r2 is not None and latest_r2.review_state is ReviewState.passed:
            candidates = list(latest_r2.ambiguous_candidates) if latest_r2 is not None else []
        else:
            candidates = (
                [f"candidate-{i + 1}" for i in range(len(latest_r2.ambiguous_candidates))]
                if latest_r2 is not None
                else []
            )

        report = {
            "profile_id": str(profile.profile_id),
            "posture": profile.research_posture.value,
            "last_attempt_at": (
                profile.last_research_attempt_at.isoformat()
                if profile.last_research_attempt_at is not None
                else None
            ),
            "next_refresh_due_at": (
                profile.next_refresh_due_at.isoformat()
                if profile.next_refresh_due_at is not None
                else None
            ),
            "r1_run_id": str(latest_r1.run_id) if latest_r1 is not None else None,
            "r2_run_id": str(latest_r2.run_id) if latest_r2 is not None else None,
            "latest_r2_status": (
                latest_r2.identity_status.value if latest_r2 is not None else None
            ),
            "candidates": candidates,
            "anchor_rows": [
                {
                    "anchor_id": a.anchor_id,
                    "anchor_class": a.anchor_class.value,
                    "anchor_value": a.anchor_value if show_values else "[REDACTED]",
                    "origin": a.origin.value,
                    "origin_ref": a.origin_ref if show_values else "[REDACTED]",
                    "recorded_at": a.recorded_at.isoformat(),
                    "recorded_by": a.recorded_by if show_values else "[REDACTED]",
                    "supersedes_anchor_id": a.supersedes_anchor_id,
                    "superseded_by_anchor_id": superseded_by.get(a.anchor_id),
                }
                for a in anchor_rows
            ],
            "effective_anchors": {
                cls.value: val.anchor_value if show_values else "[REDACTED]"
                for cls, val in eff.items()
            },
            "anchor_digest": digest,
        }

        output_json = json.dumps(report, indent=2)
        if getattr(args, "output", None):
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(output_json + "\n", encoding="utf-8")
        print(output_json, file=out)
        return 0

    if action == "anchor":
        appended = append_operator_anchor(store, operator_anchor(store, args))
        show_values = getattr(args, "show_values", False)
        result = {
            "anchor_id": appended.anchor_id,
            "profile_id": str(appended.profile_id),
            "anchor_class": appended.anchor_class.value,
            "anchor_value": appended.anchor_value if show_values else "[REDACTED]",
            "origin": appended.origin.value,
            "origin_ref": appended.origin_ref if show_values else "[REDACTED]",
            "recorded_at": appended.recorded_at.isoformat(),
            "recorded_by": appended.recorded_by if show_values else "[REDACTED]",
            "supersedes_anchor_id": appended.supersedes_anchor_id,
        }
        if appended.label is not None:
            result["label"] = appended.label if show_values else "[REDACTED]"
        print(json.dumps(result, indent=2), file=out)
        return 0

    if action == "plan":
        if getattr(args, "all_with_new_anchor", False):
            if args.reason != RerunReason.new_anchor.value:
                raise ValueError("--all-with-new-anchor requires --reason new_anchor")
            parked = (
                *store.parked_profiles(
                    posture=ProfileResearchPosture.ambiguous,
                    with_new_anchor_since_last_attempt=True,
                ),
                *store.parked_profiles(
                    posture=ProfileResearchPosture.thin,
                    with_new_anchor_since_last_attempt=True,
                ),
            )
            if len(parked) > 50:
                raise ValueError(
                    f"{len(parked)} profiles are eligible; --all-with-new-anchor can seal "
                    "at most 50. Use --profiles to choose a bounded batch."
                )
            profile_ids: Sequence[ProfileId | str] = [p.profile_id for p in parked]
            if not profile_ids:
                raise ValueError("no parked profiles with new anchors found")
        elif getattr(args, "profiles", None):
            profile_ids = [p.strip() for p in args.profiles.split(",") if p.strip()]
        else:
            raise ValueError("plan requires --profiles or --all-with-new-anchor")

        batch = plan_rerun_batch(
            store,
            profile_ids,
            planned_by=args.operator,
            decision_ref=args.decision_ref,
            reason=RerunReason(args.reason),
            generation=args.generation,
        )
        dest = _write_new(args.output, batch)
        print(
            json.dumps(
                {
                    "batch_id": batch.batch_id,
                    "batch_checksum": batch.batch_checksum,
                    "profiles": len(batch.profiles),
                    "output": str(dest),
                },
                indent=2,
            ),
            file=out,
        )
        return 0

    if action == "status":
        batch = load_batch(Path(args.batch).read_bytes())
        stored = store.bootstrap_research_batch(batch.batch_id)
        if stored is None:
            raise ValueError("bootstrap research batch has not been registered")
        stat = batch_status(store, batch)
        attempts_by_profile = {}
        for attempt in store.bootstrap_research_attempts(batch.batch_id):
            attempts_by_profile[attempt.profile_id] = attempt
        transitions = []
        for p_row in batch.profiles:
            prof = store.profile(p_row.profile_id)
            after = prof.research_posture.value if prof is not None else None
            before = after
            attempt = attempts_by_profile.get(p_row.profile_id)
            if attempt is not None and attempt.result is not None and attempt.result.r2_run_id:
                rerun = store.get_run(attempt.result.r2_run_id)
                parent = (
                    store.get_run(rerun.parent_run_id)
                    if rerun is not None and rerun.parent_run_id is not None
                    else None
                )
                if parent is not None:
                    before = {
                        "CONFIRMED": ProfileResearchPosture.confirmed.value,
                        "AMBIGUOUS": ProfileResearchPosture.ambiguous.value,
                        "NOT_FOUND": ProfileResearchPosture.thin.value,
                    }[parent.identity_status.value]
            transitions.append(
                {
                    "profile_id": str(p_row.profile_id),
                    "posture_before": before,
                    "posture_after": after,
                }
            )
        stat_dict = json.loads(stat.model_dump_json())
        stat_dict["transitions"] = transitions
        print(json.dumps(stat_dict, indent=2), file=out)
        return 0

    raise ValueError(f"unknown resume action {action!r}")


def add_resume_parser(sub: Any) -> None:
    parser = sub.add_parser(
        "resume",
        help="inspect, anchor, plan, and run re-research over parked identities with hints",
    )
    actions = parser.add_subparsers(dest="resume_action", required=True)
    property_p = actions.add_parser(
        "property-matches", help="review captured property sales and apply approved mailing hints"
    )
    property_mode = property_p.add_mutually_exclusive_group(required=True)
    property_mode.add_argument("--propose", action="store_true")
    property_mode.add_argument("--apply", metavar="REVIEWED_CSV")
    property_p.add_argument("--output", help="new review CSV inside out/")
    property_p.add_argument("--operator")
    property_p.add_argument("--decision-ref")
    property_p.set_defaults(func=cmd_resume)

    # 1. list
    list_p = actions.add_parser("list", help="list parked profiles eligible for resume")
    list_p.add_argument(
        "--posture",
        choices=("ambiguous", "thin"),
        default=None,
        help="filter by research posture",
    )
    list_p.add_argument(
        "--with-new-anchor",
        action="store_true",
        default=False,
        help="only list profiles with effective anchor recorded after last attempt",
    )
    list_p.add_argument("--json", action="store_true", default=False, help="output JSON")
    list_p.set_defaults(func=cmd_resume)

    # 2. show
    show_p = actions.add_parser("show", help="show parked profile detail, candidates, and anchors")
    show_p.add_argument("--profile", required=True, help="profile ID")
    show_p.add_argument(
        "--show-values",
        action="store_true",
        default=False,
        help="show raw candidate strings and anchor values",
    )
    show_p.add_argument("--output", default=None, help="export JSON report to file")
    show_p.set_defaults(func=cmd_resume)

    # 3. anchor
    anchor_p = actions.add_parser("anchor", help="append an operator anchor for a profile")
    anchor_p.add_argument("--profile", required=True, help="profile ID")
    anchor_p.add_argument(
        "--class",
        dest="anchor_class",
        required=True,
        choices=[c.value for c in AnchorClass],
        help="typed identity anchor class",
    )
    anchor_p.add_argument("--value", required=True, help="anchor text value")
    anchor_p.add_argument(
        "--label",
        default=None,
        help="optional display label for a phone or email anchor",
    )
    anchor_p.add_argument("--operator", required=True, help="operator identity")
    anchor_p.add_argument("--decision-ref", required=True, help="decision reference / ticket")
    anchor_p.add_argument(
        "--supersedes",
        default=None,
        help="optional anchor_id of prior anchor superseded by this one",
    )
    anchor_p.add_argument(
        "--show-values",
        action="store_true",
        default=False,
        help="show raw anchor value in output",
    )
    anchor_p.set_defaults(func=cmd_resume)

    # 4. plan
    plan_p = actions.add_parser("plan", help="plan and seal a rerun batch")
    group = plan_p.add_mutually_exclusive_group(required=True)
    group.add_argument("--profiles", help="comma-separated list of profile IDs")
    group.add_argument(
        "--all-with-new-anchor",
        action="store_true",
        default=False,
        help="include all eligible profiles when there are at most 50; otherwise refuse",
    )
    plan_p.add_argument("--operator", required=True, help="operator identity")
    plan_p.add_argument("--decision-ref", required=True, help="decision reference")
    plan_p.add_argument(
        "--reason",
        choices=tuple(reason.value for reason in RerunReason),
        default=RerunReason.new_anchor.value,
        help="durable rerun reason; new_anchor requires a newer effective anchor",
    )
    plan_p.add_argument(
        "--generation",
        type=int,
        default=0,
        help="non-negative deliberate rerun generation; changing it creates a new run identity",
    )
    plan_p.add_argument("--output", required=True, help="output path for sealed batch JSON")
    plan_p.set_defaults(func=cmd_resume)

    # 5. run
    run_p = actions.add_parser("run", help="run an attended rerun batch")
    run_p.add_argument("--batch", required=True, help="path to sealed batch JSON")
    run_p.add_argument("--retry-failed", action="store_true", default=False)
    run_p.add_argument("--max-profiles", type=int, default=None)
    run_p.add_argument(
        "--promote",
        action="store_true",
        default=False,
        help="retain eligible retrieval claims after confirmed reruns",
    )
    run_p.set_defaults(func=cmd_resume)

    # 6. status
    status_p = actions.add_parser("status", help="show rerun batch status and posture transitions")
    status_p.add_argument("--batch", required=True, help="path to sealed batch JSON")
    status_p.set_defaults(func=cmd_resume)

    # 7. from-retrieval
    retrieval_p = actions.add_parser(
        "from-retrieval",
        help="promote a sealed retrieval batch into anchors and rerun batches",
    )
    retrieval_p.add_argument("--batch-id", required=True, help="sealed retrieval batch ID")
    retrieval_p.add_argument("--operator", required=True, help="operator identity")
    retrieval_p.add_argument("--decision-ref", required=True, help="decision reference")
    retrieval_p.add_argument("--output", required=True, help="first sealed rerun-batch path")
    retrieval_p.add_argument("--dry-run", action="store_true", default=False)
    retrieval_p.set_defaults(func=cmd_resume)

    # 8. promote
    promote_p = actions.add_parser(
        "promote", help="review and retain eligible retrieval claims as non-scoring evidence"
    )
    promote_source = promote_p.add_mutually_exclusive_group(required=True)
    promote_source.add_argument("--batch", help="sealed rerun batch file")
    promote_source.add_argument("--retrieval-batch-id", help="retrieval batch ID")
    promote_p.set_defaults(func=cmd_resume)

    # 9. promotions
    promotions_p = actions.add_parser(
        "promotions", help="show retrieval promotion disposition and evidence counts"
    )
    promotions_p.add_argument("--retrieval-batch-id", required=True, help="retrieval batch ID")
    promotions_p.set_defaults(func=cmd_resume)


__all__ = [
    "add_resume_parser",
    "cmd_resume",
]
