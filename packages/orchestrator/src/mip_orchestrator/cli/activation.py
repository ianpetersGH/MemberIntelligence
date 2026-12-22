"""Phase 8.1 activation readiness, evidence, apply, and history operator commands."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, TextIO, TypeVar, cast

from mip_contracts.activation import (
    REQUIRED_ACTIVATION_GATES,
    ActivationTransitionRequest,
    CapabilityEffects,
    CapabilityKey,
    CapabilityReadiness,
    GateReadiness,
    ReadinessReport,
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
from mip_contracts.errors import ConfigError
from mip_contracts.store import ActivationRequirementStore, ActivationStore

from ..activation import (
    ActivationRefused,
    ActivationTransitionService,
    CapabilityDependencies,
    canonical_config_checksum,
    capability_dependencies,
    capability_fingerprint,
    evaluate_capability,
    evaluate_requirement_predicates,
    inspect_credential_presence,
    readiness_report,
    reconcile_capability,
)
from ..composition import build_foundation, runtime_capability_dependencies
from ..config_io import (
    DEFAULT_LLM_COST_PROFILE,
    parse_config_document,
    resolve_config_path,
    split_config,
)
from ..entrypoints import load_entrypoint
from ..operational import source_status_report

ACTIVATION_DSN_ENV_VAR = "MIP_ACTIVATION_PG_DSN"
RUNTIME_DSN_ENV_VAR = "MIP_PG_DSN"
T = TypeVar("T")


def _credential_presence(references: tuple[str, ...] | None) -> dict[str, bool]:
    return inspect_credential_presence(references, os.getenv)


def _foundation_dependencies(foundation: Any, capability: CapabilityKey) -> CapabilityDependencies:
    recorded = foundation.components.get("activation_dependencies", {})
    if capability in recorded:
        dependencies = recorded[capability]
    else:
        dependencies = capability_dependencies(foundation.config, foundation.store, capability)
    return runtime_capability_dependencies(foundation, capability, dependencies)


def _load_config_without_environment(
    path: str | Path | None, *, llm_cost_profile: str | None = None
) -> AppConfig:
    """Materialize checked config without consulting DSN, LLM-profile, or secret env vars."""

    resolved = resolve_config_path(path)
    if resolved is None:
        return AppConfig()
    document = parse_config_document(resolved.read_bytes(), filename=resolved.name)
    profiles = document.get("llm_profiles")
    selected = llm_cost_profile
    if isinstance(profiles, Mapping):
        configured_default = profiles.get("default")
        if selected is None:
            selected = (
                str(configured_default)
                if configured_default is not None
                else DEFAULT_LLM_COST_PROFILE
            )
    app, _, _ = split_config(document, llm_cost_profile=selected)
    return app


def _capability(args: argparse.Namespace) -> CapabilityKey:
    return CapabilityKey(kind=CapabilityKind(args.capability), instance=args.instance)


def _label(capability: CapabilityKey) -> str:
    return (
        f"{capability.kind.value}:{capability.instance}"
        if capability.instance is not None
        else capability.kind.value
    )


def _activation_store(value: Any) -> ActivationStore:
    if not isinstance(value, ActivationStore):
        raise ConfigError("configured store does not implement the Phase 8.1 activation seam")
    return cast(ActivationStore, value)


def _durable_activation_store(value: Any) -> ActivationStore:
    """Refuse operational history or mutation against a process-local conformance fake."""

    store = _activation_store(value)
    durable = getattr(store, "activation_history_durable", None)
    if not callable(durable) or durable() is not True:
        raise ConfigError(
            "activation history and mutation require durable Postgres; configure MIP_PG_DSN "
            "or use `mip readiness --config-only` for an uninspected config projection"
        )
    return store


def _activation_write_store(value: Any) -> ActivationStore:
    store = _durable_activation_store(value)
    verifier = getattr(store, "require_activation_operator", None)
    if not callable(verifier):
        raise ConfigError("durable activation store cannot verify activation_operator authority")
    verifier()
    return store


def _activation_principal_posture(value: Any) -> Any:
    """Read a non-secret database-role posture or refuse unverifiable separation."""

    verifier = getattr(value, "activation_principal_posture", None)
    if not callable(verifier):
        raise ConfigError("durable activation store cannot verify database principal separation")
    posture = verifier()
    if posture is None:
        raise ConfigError("durable activation store cannot verify database principal separation")
    return posture


def _close_store(value: Any) -> None:
    close = getattr(value, "close", None)
    if callable(close):
        close()


def _mutation_foundation(config_path: str | Path | None) -> Any:
    """Build mutation composition only after proving both DSNs target one database."""

    activation_dsn = os.getenv(ACTIVATION_DSN_ENV_VAR)
    if not activation_dsn:
        raise ConfigError(
            f"activation mutation requires {ACTIVATION_DSN_ENV_VAR}; the runtime MIP_PG_DSN "
            "principal is intentionally read-only for activation history"
        )
    runtime_dsn = os.getenv(RUNTIME_DSN_ENV_VAR)
    if not runtime_dsn:
        raise ConfigError("activation mutation requires durable MIP_PG_DSN target verification")

    open_store = load_entrypoint("mip_store:open_store")
    runtime_store: Any | None = None
    activation_store: Any | None = None
    try:
        runtime_store = open_store(runtime_dsn, migrate=False)
        runtime_reader = _durable_activation_store(runtime_store)
        runtime_foundation = build_foundation(config_path=config_path, store=runtime_reader)
        dependency_map = {
            declaration.capability: runtime_capability_dependencies(
                runtime_foundation, declaration.capability
            )
            for declaration in runtime_foundation.config.activation.capabilities
        }

        activation_store = open_store(activation_dsn, migrate=False)
        activation_reader = _durable_activation_store(activation_store)
        runtime_target = runtime_reader.activation_target_identity()
        activation_target = activation_reader.activation_target_identity()
        if (
            runtime_target is None
            or activation_target is None
            or runtime_target != activation_target
        ):
            raise ConfigError(
                "activation mutation refused: runtime and activation database targets do not match"
            )
        runtime_posture = _activation_principal_posture(runtime_reader)
        activation_posture = _activation_principal_posture(activation_reader)
        if runtime_posture.principal == activation_posture.principal:
            raise ConfigError(
                "activation mutation refused: runtime and activation DSNs must use distinct "
                "database principals"
            )
        if (
            runtime_posture.runtime_authority_allowed is not True
            or runtime_posture.activation_authority_allowed is not False
        ):
            raise ConfigError(
                "activation mutation refused: MIP_PG_DSN must use an ordinary runtime principal "
                "without activation or schema authority"
            )
        if (
            activation_posture.activation_authority_allowed is not True
            or activation_posture.runtime_authority_allowed is not False
        ):
            raise ConfigError(
                "activation mutation refused: MIP_ACTIVATION_PG_DSN must use the separate "
                "least-privilege activation_operator principal"
            )
        _activation_write_store(activation_reader)
        result = replace(
            runtime_foundation,
            store=activation_reader,
            components={
                **runtime_foundation.components,
                "activation_dependencies": dependency_map,
            },
        )
        activation_store = None  # ownership transfers to the returned foundation
        return result
    except ConfigError:
        raise
    except Exception as error:
        raise ConfigError(
            "activation mutation could not verify its durable database target"
        ) from error
    finally:
        for store in (runtime_store, activation_store):
            _close_store(store)


def _with_activation_authority_refusal(operation: Callable[[], T]) -> T:
    """Translate a revoked/racing database grant into a stable operator refusal."""

    try:
        return operation()
    except Exception as error:
        if getattr(error, "sqlstate", None) == "42501":
            raise ConfigError(
                "activation mutation refused: MIP_ACTIVATION_PG_DSN login lacks separate "
                "least-privilege activation_operator authority"
            ) from error
        raise


def _config_only_report(config: AppConfig) -> ReadinessReport:
    """Project checked intent without asserting anything about durable state or evidence."""

    rows = tuple(
        CapabilityReadiness(
            capability=declaration.capability,
            desired_state=declaration.desired_state,
            applied_state=None,
            config_applied=False,
            gate_evidence=tuple(
                GateReadiness(gate=gate, inspected=False)
                for gate in REQUIRED_ACTIVATION_GATES[declaration.capability.kind]
            ),
            missing_gates=(),
            effects=CapabilityEffects(),
            ready=False,
            reasons=(
                "durable activation history, gate evidence, and source health were not inspected "
                "(--config-only)",
            ),
        )
        for declaration in sorted(
            config.activation.capabilities,
            key=lambda row: (row.capability.kind.value, row.capability.instance or ""),
        )
    )
    return ReadinessReport(
        generated_at=datetime.now(tz=UTC),
        config_checksum=canonical_config_checksum(config),
        capabilities=rows,
    )


def _print_readiness(report: Any, out: TextIO) -> None:
    print("activation readiness", file=out)
    print(f"config checksum  {report.config_checksum}", file=out)
    for row in report.capabilities:
        applied = row.applied_state.value if row.applied_state is not None else "unapplied"
        config_status = (
            "uninspected"
            if row.applied_state is None
            else ("applied" if row.config_applied else "STALE")
        )
        print(
            f"{_label(row.capability)}  desired={row.desired_state.value} "
            f"applied={applied} config={config_status} "
            f"ready={'yes' if row.ready else 'NO'}",
            file=out,
        )
        missing = (
            "uninspected"
            if row.applied_state is None
            else ", ".join(gate.value for gate in row.missing_gates) or "none"
        )
        print(f"  missing gates  {missing}", file=out)
        for gate in row.gate_evidence:
            status = (
                "uninspected"
                if not gate.inspected
                else "satisfied"
                if gate.satisfied
                else "missing"
            )
            decision = gate.decision_ref or "-"
            evidence = gate.evidence_ref or "-"
            print(
                f"  gate {gate.gate.value:<30} {status:<9} decision={decision} evidence={evidence}",
                file=out,
            )
        if row.applied_state is None:
            print("  health         uninspected", file=out)
        else:
            last_success = row.last_success_ref or "-"
            last_at = row.last_success_at.isoformat() if row.last_success_at is not None else "-"
            print(
                f"  health         last_success={last_success} at={last_at} "
                f"staleness={row.staleness.value}",
                file=out,
            )
        effects = ", ".join(
            name
            for name in ("queue", "slot_resolution", "score", "render", "delivery")
            if getattr(row.effects, name)
        )
        print(f"  effects        {effects or 'none'}", file=out)
        for reason in row.reasons:
            print(f"  refusal        {reason}", file=out)


def cmd_readiness(args: argparse.Namespace, out: TextIO) -> int:
    """Show config-only or durable readiness without probing any external capability."""

    foundation: Any | None = None
    try:
        if args.config_only:
            config = _load_config_without_environment(args.config, llm_cost_profile=args.llm_cost)
            report = _config_only_report(config)
        else:
            foundation = build_foundation(config_path=args.config)
            config = foundation.config
            reader = _durable_activation_store(foundation.store)
            dependency_map = {
                declaration.capability: runtime_capability_dependencies(
                    foundation, declaration.capability
                )
                for declaration in config.activation.capabilities
            }
            references = {
                reference
                for dependencies in dependency_map.values()
                for reference in (dependencies.credential_references or ())
            }
            credentials = _credential_presence(tuple(sorted(references)))
            source_report = source_status_report(
                config,
                foundation.store,
                credentials=credentials,
                versions={
                    capability: dependencies.versions
                    for capability, dependencies in dependency_map.items()
                },
            )
            blockers: dict[Any, tuple[str, ...]] = {}
            for source in source_report.sources:
                firing = tuple(
                    row.alert_id.value
                    for row in source.alerts
                    if row.state.value == "firing" and row.severity.value == "blocking"
                )
                if firing:
                    blockers[source.capability] = tuple(
                        sorted(set(blockers.get(source.capability, ())) | set(firing))
                    )
            report = readiness_report(
                config,
                reader,
                blocking_alerts=blockers,
                credentials=credentials,
                versions={
                    capability: dependencies.versions
                    for capability, dependencies in dependency_map.items()
                },
            )
        if args.format == "json":
            print(report.model_dump_json(indent=2), file=out)
        else:
            _print_readiness(report, out)
        return 0 if all(row.ready for row in report.capabilities) else 1
    finally:
        if foundation is not None:
            _close_store(foundation.store)


def cmd_activation_observe(args: argparse.Namespace, out: TextIO) -> int:
    """Append a source fact observation without turning it into an approval ceremony."""

    foundation = _mutation_foundation(args.config)
    try:
        store = _activation_write_store(foundation.store)
        requirement_store = cast(ActivationRequirementStore, store)
        satisfied = {
            "satisfied": True,
            "unsatisfied": False,
            "uninspected": None,
        }[args.observation_disposition]
        row = RequirementPredicateResult(
            capability=_capability(args),
            predicate=RequirementPredicateKind(args.predicate),
            inspected=satisfied is not None,
            satisfied=satisfied,
            subject=args.subject,
            observed=args.observed,
            observed_at=datetime.now(tz=UTC),
        )
        persisted = _with_activation_authority_refusal(
            lambda: requirement_store.append_requirement_observation(row)
        )
        print(
            f"activation observation  {_label(persisted.capability)} "
            f"{persisted.predicate.value} {args.observation_disposition}",
            file=out,
        )
        return 0
    finally:
        _close_store(foundation.store)


def cmd_activation_terms(args: argparse.Namespace, out: TextIO) -> int:
    """Append the named source-use and commercial facts for one capability."""

    foundation = _mutation_foundation(args.config)
    try:
        store = _activation_write_store(foundation.store)
        requirement_store = cast(ActivationRequirementStore, store)
        terms = SourceUseTerms(
            capability=_capability(args),
            terms_ref=args.terms_ref,
            permitted_uses=tuple(args.permitted_use),
            prohibited_uses=tuple(args.prohibited_use),
            commercial_basis=CommercialBasis(args.commercial_basis),
            credential_reference=args.credential_ref,
            recorded_by=args.actor,
            recorded_at=datetime.now(tz=UTC),
        )
        persisted = _with_activation_authority_refusal(
            lambda: requirement_store.append_source_use_terms(terms)
        )
        print(
            f"activation terms  {_label(persisted.capability)} {persisted.terms_ref}",
            file=out,
        )
        return 0
    finally:
        _close_store(foundation.store)


def _capability_status(foundation: Any, capability: CapabilityKey) -> Any:
    dependencies = _foundation_dependencies(foundation, capability)
    credentials = _credential_presence(dependencies.credential_references)
    versions = {capability: dependencies.versions}
    fingerprint = capability_fingerprint(
        foundation.config,
        capability,
        credentials=credentials,
        versions=versions,
    )
    now = datetime.now(tz=UTC)
    predicates = evaluate_requirement_predicates(
        foundation.config,
        capability,
        foundation.store,
        credentials=credentials,
        credential_references=dependencies.credential_references,
        clock=lambda: now,
    )
    return evaluate_capability(
        foundation.config,
        foundation.store,
        capability,
        predicates=predicates,
        fingerprint=fingerprint,
        now=now,
    )


def cmd_activation_status(args: argparse.Namespace, out: TextIO) -> int:
    foundation = build_foundation(config_path=args.config)
    try:
        _durable_activation_store(foundation.store)
        capability = _capability(args)
        status = _capability_status(foundation, capability)
        requirement_store = cast(ActivationRequirementStore, foundation.store)
        latest_terms = requirement_store.latest_source_use_terms(capability)
        if args.format == "json":
            document = status.model_dump(mode="json")
            document["source_use_terms"] = (
                latest_terms.model_dump(mode="json") if latest_terms is not None else None
            )
            print(json.dumps(document, indent=2), file=out)
        else:
            print(
                f"activation status  {_label(status.capability)} {status.state.value}",
                file=out,
            )
            for reason in status.reasons:
                print(f"  reason  {reason}", file=out)
            print("  source use terms", file=out)
            if latest_terms is None:
                print("    — none", file=out)
            else:
                print(
                    f"    ref={latest_terms.terms_ref} "
                    f"commercial_basis={latest_terms.commercial_basis.value} "
                    f"permitted={','.join(latest_terms.permitted_uses) or '-'} "
                    f"prohibited={','.join(latest_terms.prohibited_uses) or '-'} "
                    f"credential_ref={latest_terms.credential_reference or '-'}",
                    file=out,
                )
        return 0 if status.ready else 1
    finally:
        _close_store(foundation.store)


def cmd_activation_apply(args: argparse.Namespace, out: TextIO) -> int:
    """Explicitly apply the checked desired state through compare-and-append history."""

    foundation = _mutation_foundation(args.config)
    try:
        store = _activation_write_store(foundation.store)
        capability = _capability(args)
        if args.reconcile:
            dependencies = _foundation_dependencies(foundation, capability)
            credentials = _credential_presence(dependencies.credential_references)
            status = _with_activation_authority_refusal(
                lambda: reconcile_capability(
                    foundation.config,
                    store,
                    capability,
                    credentials=credentials,
                    versions={capability: dependencies.versions},
                    credential_references=dependencies.credential_references,
                    now=datetime.now(tz=UTC),
                    actor=args.actor,
                )
            )
            latest = store.latest_activation_transition(capability)
            print(f"activation reconcile  {_label(capability)} {status.state.value}", file=out)
            if latest is not None:
                print(f"  transition-id  {latest.transition_id}", file=out)
                print(f"  fingerprint    {latest.capability_fingerprint}", file=out)
            return 0 if status.ready else 1
        desired = foundation.config.activation.desired_state_for(capability)
        checksum = canonical_config_checksum(foundation.config)
        with store.activation_operation(capability):
            latest = store.latest_activation_transition(capability)
            prior = latest.new_state if latest is not None else ActivationState.disabled
            if latest is not None and prior is desired and latest.config_checksum == checksum:
                if desired is ActivationState.active:
                    dependencies = _foundation_dependencies(foundation, capability)
                    readiness = next(
                        row
                        for row in readiness_report(
                            foundation.config,
                            store,
                            credentials=_credential_presence(dependencies.credential_references),
                            versions={capability: dependencies.versions},
                        ).capabilities
                        if row.capability == capability
                    )
                    if not readiness.ready:
                        detail = "; ".join(readiness.reasons) or "active gates are not satisfied"
                        raise ActivationRefused(
                            f"cannot keep {_label(capability)} active: {detail}"
                        )
                print(
                    f"activation apply  {_label(capability)} already applied at {desired.value}",
                    file=out,
                )
                print(f"  transition-id  {latest.transition_id}", file=out)
                return 0
        request = ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=prior,
            new_state=desired,
            actor=args.actor,
            evidence_ref=args.evidence_ref,
            config_checksum=checksum,
        )
        row = _with_activation_authority_refusal(
            lambda: ActivationTransitionService(foundation.config, store).apply(request)
        )
        print(
            f"activation apply  {_label(capability)} {row.prior_state.value} -> {row.new_state.value}",
            file=out,
        )
        print(f"  transition-id  {row.transition_id}", file=out)
        print(f"  config         {row.config_checksum}", file=out)
        return 0
    finally:
        _close_store(foundation.store)


def cmd_activation_history(args: argparse.Namespace, out: TextIO) -> int:
    """Render append-only gate and transition histories without changing either."""

    foundation = build_foundation(config_path=args.config)
    try:
        store = _durable_activation_store(foundation.store)
        requirement_store = cast(ActivationRequirementStore, store)
        capability = _capability(args)
        gates = store.activation_gate_evidence(capability)
        transitions = store.activation_transitions(capability)
        requirements = requirement_store.requirement_observations(capability)
        terms = requirement_store.source_use_terms(capability)
        if args.format == "json":
            print(
                json.dumps(
                    {
                        "capability": capability.model_dump(mode="json"),
                        "gate_evidence": [row.model_dump(mode="json") for row in gates],
                        "requirement_observations": [
                            row.model_dump(mode="json") for row in requirements
                        ],
                        "source_use_terms": [row.model_dump(mode="json") for row in terms],
                        "transitions": [row.model_dump(mode="json") for row in transitions],
                    },
                    indent=2,
                    sort_keys=True,
                ),
                file=out,
            )
            return 0
        print(f"activation history  {_label(capability)}", file=out)
        print("gate evidence", file=out)
        if not gates:
            print("  — none", file=out)
        for gate_row in gates:
            disposition = "satisfied" if gate_row.satisfied else "revoked"
            print(
                f"  {gate_row.sequence:>6} {gate_row.at.isoformat()} "
                f"{gate_row.gate.value} {disposition} actor={gate_row.actor} "
                f"decision={gate_row.decision_ref} evidence={gate_row.evidence_ref}",
                file=out,
            )
        print("requirement observations", file=out)
        if not requirements:
            print("  — none", file=out)
        for observation in requirements:
            print(
                f"  {observation.observed_at.isoformat()} {observation.predicate.value} "
                f"inspected={observation.inspected} satisfied={observation.satisfied} "
                f"subject={observation.subject} observed={observation.observed}",
                file=out,
            )
        print("source use terms", file=out)
        if not terms:
            print("  — none", file=out)
        for term in terms:
            print(
                f"  {term.recorded_at.isoformat()} {term.terms_ref} "
                f"commercial_basis={term.commercial_basis.value} actor={term.recorded_by}",
                file=out,
            )
        print("state transitions", file=out)
        if not transitions:
            print("  — none", file=out)
        for transition_row in transitions:
            print(
                f"  {transition_row.sequence:>6} {transition_row.at.isoformat()} "
                f"{transition_row.prior_state.value}->{transition_row.new_state.value} "
                f"actor={transition_row.actor} evidence={transition_row.evidence_ref} "
                f"config={transition_row.config_checksum}",
                file=out,
            )
        return 0
    finally:
        _close_store(foundation.store)


def add_activation_parsers(sub: Any) -> None:
    """Register the additive Phase 8.1 CLI without spreading parser details across modules."""

    readiness = sub.add_parser("readiness", help="show external-capability activation readiness")
    readiness.add_argument(
        "--config-only",
        action="store_true",
        help="zero-store/zero-secret desired-state view; applied state is unknown and not ready",
    )
    readiness.add_argument("--format", choices=("text", "json"), default="text")
    readiness.set_defaults(func=cmd_readiness)

    activation = sub.add_parser("activation", help="record and inspect capability activation")
    activation_sub = activation.add_subparsers(dest="activation_action", required=True)

    observe = activation_sub.add_parser("observe", help="append a requirement observation")
    _add_capability_arguments(observe)
    observe.add_argument("predicate", choices=[row.value for row in RequirementPredicateKind])
    disposition = observe.add_mutually_exclusive_group(required=True)
    disposition.add_argument(
        "--satisfied", dest="observation_disposition", action="store_const", const="satisfied"
    )
    disposition.add_argument(
        "--unsatisfied",
        dest="observation_disposition",
        action="store_const",
        const="unsatisfied",
    )
    disposition.add_argument(
        "--uninspected",
        dest="observation_disposition",
        action="store_const",
        const="uninspected",
    )
    observe.add_argument("--subject", required=True)
    observe.add_argument("--observed", required=True)
    observe.set_defaults(func=cmd_activation_observe)

    terms = activation_sub.add_parser("terms", help="append named source-use terms")
    _add_capability_arguments(terms)
    terms.add_argument("--terms-ref", required=True)
    terms.add_argument("--permitted-use", action="append", default=[])
    terms.add_argument("--prohibited-use", action="append", default=[])
    terms.add_argument(
        "--commercial-basis", choices=[row.value for row in CommercialBasis], required=True
    )
    terms.add_argument("--credential-ref")
    terms.add_argument("--actor", required=True)
    terms.set_defaults(func=cmd_activation_terms)

    apply = activation_sub.add_parser("apply", help="apply checked desired capability state")
    _add_capability_arguments(apply)
    apply.add_argument("--actor", required=True)
    apply.add_argument("--evidence-ref", required=True)
    apply.add_argument(
        "--reconcile", action="store_true", help="evaluate and append the automatic target state"
    )
    apply.set_defaults(func=cmd_activation_apply)

    status = activation_sub.add_parser("status", help="show one capability's observed state")
    _add_capability_arguments(status)
    status.add_argument("--format", choices=("text", "json"), default="text")
    status.set_defaults(func=cmd_activation_status)

    history = activation_sub.add_parser("history", help="show append-only activation history")
    _add_capability_arguments(history)
    history.add_argument("--format", choices=("text", "json"), default="text")
    history.set_defaults(func=cmd_activation_history)


def _add_capability_arguments(parser: Any) -> None:
    parser.add_argument("capability", choices=[row.value for row in CapabilityKind])
    parser.add_argument(
        "--instance",
        default=None,
        help="required for paid_vendor, watch_feed, and incident_feed; forbidden otherwise",
    )


__all__ = [
    "add_activation_parsers",
    "cmd_activation_apply",
    "cmd_activation_history",
    "cmd_activation_observe",
    "cmd_activation_status",
    "cmd_activation_terms",
    "cmd_readiness",
]
