"""Build the #430 secret-free route inventory (no provider imports or calls)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import yaml

from mip_contracts.route_comparison import CredentialState, RouteArmSpec, RouteInventory

from .activation import canonical_config_checksum
from .config_io import load_config


def _checksum(document: Any) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def build_route_inventory(
    config_path: str | Path = "config.yaml", *, environ: dict[str, str] | None = None
) -> RouteInventory:
    document = yaml.safe_load(Path(config_path).read_text()) or {}
    profiles = document.get("llm_profiles", {}).get("profiles", {})
    arms: list[RouteArmSpec] = []
    for profile_id, profile in profiles.items():
        if "alias_of" in profile:
            continue
        entries = (profile.get("routing") or {}).get("entries", [])
        execution = "local" if profile_id == "local" else "remote"
        for entry in entries:
            task = str(entry.get("task", "unknown"))
            backend = str(entry.get("search_backend") or "unknown")
            if profile_id == "local" and backend == "codex_web_search":
                backend = "codex_web_search_live"
            gateway = (
                "codex"
                if execution == "local"
                else ("openrouter" if profile_id == "low" else "gateway")
            )
            env_var = (
                "MIP_RETRIEVAL_PARALLEL_API_KEY"
                if backend == "parallel"
                else ("OPENROUTER_API_KEY" if profile_id == "low" else None)
            )
            if env_var == "MIP_RETRIEVAL_PARALLEL_API_KEY":
                present = bool(
                    environ.get("MIP_RETRIEVAL_PARALLEL_API_KEY")
                    if environ is not None
                    else os.getenv("MIP_RETRIEVAL_PARALLEL_API_KEY")
                )
            elif env_var == "OPENROUTER_API_KEY":
                present = bool(
                    environ.get("OPENROUTER_API_KEY")
                    if environ is not None
                    else os.getenv("OPENROUTER_API_KEY")
                )
            else:
                present = False
            receipt = None
            state: CredentialState = "configured_unverified" if present else "not_configured"
            arms.append(
                RouteArmSpec(
                    profile_id=profile_id,
                    task=task,
                    chain=tuple(map(str, entry.get("chain", []))),
                    search_backend=backend,
                    execution_kind=execution,
                    gateway=gateway,
                    credential_env_var=env_var,
                    credential_present=present,
                    credential_state=state,
                    receipt_ref=receipt,
                )
            )
    retrieval = document.get("retrieval") or {}
    # Explicitly retain only configuration facts; never serialize environment values.
    retrieval = {k: v for k, v in retrieval.items() if k != "credential"}
    # The retrieval provider is a separately executable route.
    retrieval_env_var = "MIP_RETRIEVAL_PARALLEL_API_KEY"
    retrieval_present = bool(
        environ.get("MIP_RETRIEVAL_PARALLEL_API_KEY")
        if environ is not None
        else os.getenv("MIP_RETRIEVAL_PARALLEL_API_KEY")
    )
    arms.append(
        RouteArmSpec(
            profile_id="retrieval",
            task="research",
            search_backend="parallel_task",
            execution_kind="remote",
            gateway="parallel",
            credential_env_var=retrieval_env_var,
            credential_present=retrieval_present,
            credential_state="configured_unverified" if retrieval_present else "not_configured",
        )
    )
    app, _, _ = load_config(config_path)
    return RouteInventory(
        config_checksum=canonical_config_checksum(app), profiles=tuple(arms), retrieval=retrieval
    )


def write_route_inventory(
    config_path: str | Path = "config.yaml",
    output_path: str | Path = ".mip/route-inventory.json",
) -> RouteInventory:
    inventory = build_route_inventory(config_path)
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    Path(output_path).write_text(
        json.dumps(inventory.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    )
    return inventory
