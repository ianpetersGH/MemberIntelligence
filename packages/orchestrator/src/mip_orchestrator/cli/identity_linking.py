"""Phase 8.15 bounded identity-linking operator commands."""

from __future__ import annotations

import argparse
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, TextIO

from mip_contracts.errors import ConfigError
from mip_contracts.first_party import OriginClass
from mip_contracts.identity_linking import (
    IdentityLinkBatchKey,
    IdentityLinkEvidenceClass,
    build_identity_link_resolution,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.source_chassis import EvidenceScope

from ..composition import build_foundation
from ..entrypoints import load_entrypoint
from ..first_party import first_party_mutation_foundation
from ..name_report import NameMapper, build_name_report


@contextmanager
def _writer(args: argparse.Namespace) -> Iterator[Any]:
    foundation = build_foundation(config_path=args.config)
    with first_party_mutation_foundation(foundation) as isolated:
        yield isolated.store


def _json(value: object, out: TextIO) -> None:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    print(json.dumps(value, sort_keys=True, indent=2, default=str), file=out)


def _batch_key(args: argparse.Namespace, store: Any) -> IdentityLinkBatchKey:
    provisional = IdentityLinkBatchKey(
        left_source_id=args.left,
        right_source_id=args.right,
        evidence_scope=EvidenceScope(args.scope),
        origin_class=OriginClass(args.origin),
        cutoff=datetime.fromisoformat(args.cutoff.replace("Z", "+00:00")),
        policy_checksum=args.policy_checksum,
        input_snapshot_checksum="0" * 64,
    )
    return provisional.model_copy(
        update={"input_snapshot_checksum": store.identity_link_snapshot_checksum(provisional)}
    )


def cmd_identity_link(args: argparse.Namespace, out: TextIO) -> int:
    if args.link_action == "synthetic":
        memory = load_entrypoint("mip_contracts.testing:InMemoryStore")()
        corpus_module = load_entrypoint(
            "mip_ingest.synthetic_identity_linking:adversarial_synthetic_identity_corpus"
        )
        install = load_entrypoint(
            "mip_ingest.synthetic_identity_linking:install_adversarial_synthetic_corpus"
        )
        runner_type = load_entrypoint("mip_ingest.identity_linking:IdentityLinkBatchRunner")
        metrics_fn = load_entrypoint("mip_ingest.identity_linking:calculate_identity_link_metrics")
        corpus = corpus_module()
        install(memory, corpus)
        key_args = argparse.Namespace(
            left="synthetic-crm",
            right="synthetic-retail",
            scope="fixture",
            origin="synthetic",
            cutoff="2026-08-09T12:00:00+00:00",
            policy_checksum="b" * 64,
        )
        runner = runner_type(memory)
        receipt = runner.run(
            runner.new_receipt(
                _batch_key(key_args, memory),
                page_size=args.page_size,
                candidate_limit=args.candidate_limit,
                claim_token="8" * 64,
            )
        )
        assert receipt is not None
        metrics = metrics_fn(
            receipt,
            memory.identity_link_proposals(receipt.batch_id),
            memory.identity_link_records_for_batch(receipt.key),
            corpus.truth,
        )
        _json(
            {
                "receipt": receipt.model_dump(mode="json"),
                "metrics": metrics.model_dump(mode="json"),
                "scenarios": corpus.scenario_names,
                "fixture_only": True,
            },
            out,
        )
        return 0

    with _writer(args) as store:
        if args.link_action == "run":
            runner_type = load_entrypoint("mip_ingest.identity_linking:IdentityLinkBatchRunner")
            runner = runner_type(store)
            receipt = runner.run(
                runner.new_receipt(
                    _batch_key(args, store),
                    page_size=args.page_size,
                    candidate_limit=args.candidate_limit,
                    claim_token=args.claim_token,
                ),
                max_pages=args.max_pages,
            )
            if receipt is None:
                print("identity-link batch is owned by another live claimant", file=out)
                return 2
            _json(receipt, out)
        elif args.link_action == "status":
            receipt = store.identity_link_batch(args.batch)
            if receipt is None:
                print("unknown identity-link batch", file=out)
                return 2
            _json(receipt, out)
        elif args.link_action == "holds":
            rows = store.open_identity_link_holds(
                IdentityLinkEvidenceClass(args.evidence_class) if args.evidence_class else None,
                after=args.after,
                limit=args.limit,
            )
            _json([row.model_dump(mode="json") for row in rows], out)
        elif args.link_action == "qa":
            rows = store.sample_identity_link_holds(
                IdentityLinkEvidenceClass(args.evidence_class), seed=args.seed, limit=args.limit
            )
            _json([row.model_dump(mode="json") for row in rows], out)
        else:
            resolution = build_identity_link_resolution(
                hold_id=args.hold,
                decision=args.decision,
                decided_by=args.operator,
                reason=args.reason,
                decided_at=datetime.now(UTC),
            )
            _json(store.resolve_identity_link_hold(resolution), out)
    return 0


def cmd_identity_name_report(args: argparse.Namespace, out: TextIO) -> int:
    """Report stored name-gate candidates without constructing models or writing the store."""
    if not os.getenv("MIP_PG_DSN"):
        raise ConfigError(
            "identity name-report requires durable MIP_PG_DSN; an ephemeral store cannot "
            "answer which stored claims would change"
        )
    store = load_entrypoint("mip_store:open_store")(os.environ["MIP_PG_DSN"], migrate=False)
    try:
        foundation = build_foundation(config_path=args.config, store=store)
        mapper = NameMapper(
            check_semantics=load_entrypoint("mip_research.mapper:check_named_slot_semantics"),
            subject_names=load_entrypoint("mip_research.mapper:subject_and_relative_names"),
            profile_names=load_entrypoint(
                "mip_research.mapper:subject_and_relative_names_for_profile"
            ),
            identity_prompt_versions=load_entrypoint(
                "mip_research.mapper:SUBJECT_IDENTITY_PROMPT_VERSIONS"
            ),
        )
        report = build_name_report(
            foundation.store,
            mapper,
            household=HouseholdId(args.household) if args.household else None,
        )
    finally:
        store.close()
    rendered = json.dumps(report.as_dict(), sort_keys=True, indent=2) + "\n"
    if args.output:
        destination = Path(args.output)
        destination.write_text(rendered, encoding="utf-8")
        print(str(destination.resolve()), file=out)
    else:
        print(rendered, end="", file=out)
    return 3 if report.has_changes else 0


def add_identity_linking_parser(identity_sub: Any) -> None:
    link = identity_sub.add_parser("link", help="run or review bounded cross-source linking")
    sub = link.add_subparsers(dest="link_action", required=True)
    run = sub.add_parser("run", help="run or resume one deterministic batch")
    run.add_argument("--left", required=True)
    run.add_argument("--right", required=True)
    run.add_argument("--scope", choices=[row.value for row in EvidenceScope], required=True)
    run.add_argument("--origin", choices=[row.value for row in OriginClass], required=True)
    run.add_argument("--cutoff", required=True, help="timezone-aware ISO-8601 cutoff")
    run.add_argument("--policy-checksum", required=True)
    run.add_argument("--claim-token", required=True, help="64 lowercase hex characters")
    run.add_argument("--page-size", type=int, default=500)
    run.add_argument("--candidate-limit", type=int, default=25)
    run.add_argument("--max-pages", type=int, default=None)
    run.set_defaults(func=cmd_identity_link)
    status = sub.add_parser("status", help="show a durable batch receipt")
    status.add_argument("--batch", required=True)
    status.set_defaults(func=cmd_identity_link)
    holds = sub.add_parser("holds", help="page unresolved holds by ranked class")
    holds.add_argument("--evidence-class", choices=[row.value for row in IdentityLinkEvidenceClass])
    holds.add_argument("--after")
    holds.add_argument("--limit", type=int, default=100)
    holds.set_defaults(func=cmd_identity_link)
    qa = sub.add_parser("qa", help="sample unresolved holds deterministically")
    qa.add_argument(
        "--evidence-class", choices=[row.value for row in IdentityLinkEvidenceClass], required=True
    )
    qa.add_argument("--seed", required=True)
    qa.add_argument("--limit", type=int, default=25)
    qa.set_defaults(func=cmd_identity_link)
    resolve = sub.add_parser("resolve", help="record one reviewed same/different-person decision")
    resolve.add_argument("--hold", required=True)
    resolve.add_argument("--decision", choices=("same_person", "different_people"), required=True)
    resolve.add_argument("--operator", required=True)
    resolve.add_argument("--reason", required=True)
    resolve.set_defaults(func=cmd_identity_link)
    synthetic = sub.add_parser(
        "synthetic", help="emit the fixture-only adversarial mechanics report"
    )
    synthetic.add_argument("--page-size", type=int, default=3)
    synthetic.add_argument("--candidate-limit", type=int, default=8)
    synthetic.set_defaults(func=cmd_identity_link)


__all__ = ["add_identity_linking_parser", "cmd_identity_link", "cmd_identity_name_report"]
