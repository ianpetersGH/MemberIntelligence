"""Phase 4 §7.2 V5: freeze the complete production environment surface."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PRODUCTION_FILES = tuple(sorted((ROOT / "packages").glob("*/src/**/*.py")))
PHASE4_ENV_ALLOWLIST = frozenset(
    {
        "MIP_LLM_GATEWAY_API_KEY",
        "MIP_LLM_LOCAL_HTTP_API_KEY",
        "MIP_LLM_COST_PROFILE",
        "MIP_LLM_EXECUTION",
        "MIP_RETRIEVAL_PARALLEL_API_KEY",
        "MIP_RETRIEVAL_VAULT_ROOT",
        "MIP_RETRIEVAL_PG_DSN",
        "MIP_RETRIEVAL_PG_MIGRATE_DSN",
        "MIP_CONFIG_PATH",
        "OPENROUTER_API_KEY",
        "MIP_SMTP_USER",
        "MIP_SMTP_PASSWORD",
        "MIP_PG_DSN",
        "MIP_STORE",
        "MIP_ACTIVATION_PG_DSN",
        "MIP_FEED_CERT_PG_DSN",
        "MIP_FEED_TIMING_PG_DSN",
        "MIP_SMTP_AUDIT_PG_DSN",
        "MIP_PG_MIGRATE_DSN",
        "MIP_VAULT_KEY",
        "MIP_VAULT_KEY_NEXT",
        "MIP_FILE_DROP_KEY",
        "MIP_FIRST_PARTY_PG_DSN",
        "MIP_MAPPING_APPROVER_PG_DSN",
        "MIP_MAPPING_TOKEN_KEY",
        "MIP_REDACTION_KEY",
        "MIP_WORKBENCH_TOKEN",
        "SSL_CERT_FILE",
        "SEC_EDGAR_USER_AGENT",
        "MIP_COUNTY_DEEDS_BASE_URL",
        # issue #261 S1: the education inventory's own live-DSN-in-environment refusal
        # (AGENT-PROTOCOL §4) reads these two legacy DSN names only to detect and refuse
        # their presence — never to open a connection with them.
        "MIP_DATABASE_URL",
        "DATABASE_URL",
    }
)


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        owner = _name(node.value)
        return f"{owner}.{node.attr}" if owner else node.attr
    return None


def _constants(tree: ast.Module) -> dict[str, set[str]]:
    values: dict[str, set[str]] = {}
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        target = node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
        value = node.value
        if not isinstance(target, ast.Name) or value is None:
            continue
        resolved = _strings(value, values)
        if resolved:
            values[target.id] = resolved
    return values


def _strings(node: ast.AST, constants: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Name):
        return constants.get(node.id, set())
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_strings(item, constants) for item in node.elts))
    if isinstance(node, ast.Call) and _name(node.func) in {"AliasChoices", "pydantic.AliasChoices"}:
        return set().union(*(_strings(item, constants) for item in node.args))
    return set()


def _environment_surface(source: str, *, filename: str) -> tuple[set[str], list[str]]:
    tree = ast.parse(source, filename=filename)
    constants = _constants(tree)
    discovered: set[str] = set()
    violations: list[str] = []
    os_modules = {"os"}
    imported_getenv: set[str] = set()
    imported_environ: set[str] = set()
    base_settings_names = {"BaseSettings", "pydantic_settings.BaseSettings"}
    for statement in tree.body:
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                if alias.name == "os":
                    os_modules.add(alias.asname or alias.name)
                if alias.name == "pydantic_settings":
                    prefix = alias.asname or alias.name
                    base_settings_names.add(f"{prefix}.BaseSettings")
        if isinstance(statement, ast.ImportFrom) and statement.module == "os":
            for alias in statement.names:
                local_name = alias.asname or alias.name
                if alias.name == "getenv":
                    imported_getenv.add(local_name)
                if alias.name == "environ":
                    imported_environ.add(local_name)
        if isinstance(statement, ast.ImportFrom) and statement.module == "pydantic_settings":
            for alias in statement.names:
                if alias.name == "BaseSettings":
                    base_settings_names.add(alias.asname or alias.name)

    environment_getters = {
        "env.get",
        "environ.get",
        *(f"{name}.getenv" for name in os_modules),
        *(f"{name}.environ.get" for name in os_modules),
        *(f"{name}.get" for name in imported_environ),
        *imported_getenv,
    }
    environment_objects = {
        *(f"{name}.environ" for name in os_modules),
        *imported_environ,
    }
    parents: dict[ast.AST, ast.AST] = {
        child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = _name(node.func)
            if called in environment_getters:
                names = _strings(node.args[0], constants) if node.args else set()
                if names:
                    discovered.update(names)
                else:
                    violations.append(f"{filename}:{node.lineno}: unresolved environment key")
            if called in {"AliasChoices", "pydantic.AliasChoices"}:
                discovered.update(set().union(*(_strings(item, constants) for item in node.args)))

        if isinstance(node, ast.Subscript) and _name(node.value) in environment_objects:
            names = _strings(node.slice, constants)
            if names:
                discovered.update(names)
            else:
                violations.append(f"{filename}:{node.lineno}: unresolved environment key")

        if isinstance(node, ast.Attribute) and _name(node) in environment_objects:
            parent = parents.get(node)
            grandparent = parents.get(parent) if parent is not None else None
            used_by_get = (
                isinstance(parent, ast.Attribute)
                and parent.attr == "get"
                and isinstance(grandparent, ast.Call)
                and grandparent.func is parent
            )
            used_by_subscript = isinstance(parent, ast.Subscript) and parent.value is node
            if not used_by_get and not used_by_subscript:
                violations.append(
                    f"{filename}:{node.lineno}: raw os.environ access hides its key set"
                )

        if isinstance(node, ast.Name) and node.id in imported_environ:
            parent = parents.get(node)
            grandparent = parents.get(parent) if parent is not None else None
            used_by_get = (
                isinstance(parent, ast.Attribute)
                and parent.attr == "get"
                and isinstance(grandparent, ast.Call)
                and grandparent.func is parent
            )
            used_by_subscript = isinstance(parent, ast.Subscript) and parent.value is node
            if not used_by_get and not used_by_subscript:
                violations.append(
                    f"{filename}:{node.lineno}: raw imported os.environ access hides its key set"
                )

    settings_classes = (
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and any(_name(base) in base_settings_names for base in node.bases)
    )
    for settings_class in settings_classes:
        populate_by_name = False
        for statement in settings_class.body:
            if not isinstance(statement, ast.Assign):
                continue
            if not any(
                isinstance(target, ast.Name) and target.id == "model_config"
                for target in statement.targets
            ):
                continue
            if not isinstance(statement.value, ast.Call):
                continue
            config_factory = _name(statement.value.func) or ""
            if not config_factory.endswith("SettingsConfigDict"):
                continue
            populate_by_name = any(
                keyword.arg == "populate_by_name"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for keyword in statement.value.keywords
            )
        for field in settings_class.body:
            if not isinstance(field, ast.AnnAssign) or not isinstance(field.target, ast.Name):
                continue
            if field.target.id == "model_config":
                continue
            if populate_by_name:
                violations.append(
                    f"{filename}:{field.lineno}: BaseSettings populate_by_name exposes "
                    f"implicit environment alias {field.target.id!r}"
                )
            aliases: set[str] = set()
            if isinstance(field.value, ast.Call) and _name(field.value.func) in {
                "Field",
                "pydantic.Field",
            }:
                for keyword in field.value.keywords:
                    if keyword.arg == "validation_alias":
                        aliases.update(_strings(keyword.value, constants))
            if aliases:
                discovered.update(aliases)
            else:
                violations.append(
                    f"{filename}:{field.lineno}: BaseSettings field "
                    f"{field.target.id!r} has an implicit environment alias"
                )

    return discovered, violations


def test_live_path_environment_reads_are_limited_to_the_phase_4_allowlist() -> None:
    """Named V5 grep: direct reads and settings aliases must stay inside one frozen set."""
    discovered: set[str] = set()
    violations: list[str] = []
    for path in PRODUCTION_FILES:
        names, problems = _environment_surface(
            path.read_text(encoding="utf-8"), filename=str(path.relative_to(ROOT))
        )
        discovered.update(names)
        violations.extend(problems)

    outside = sorted(discovered - PHASE4_ENV_ALLOWLIST)
    assert not violations, "\n".join(violations)
    assert not outside, f"production environment reads outside Phase 4 allowlist: {outside}"


def test_the_environment_audit_detects_indirect_settings_aliases() -> None:
    source = """
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings

class HiddenSettings(BaseSettings):
    token: str = Field(validation_alias=AliasChoices("ALLOWED", "HIDDEN_PROVIDER_KEY"))
"""
    discovered, violations = _environment_surface(source, filename="synthetic.py")
    assert not violations
    assert "HIDDEN_PROVIDER_KEY" in discovered
    assert discovered - {"ALLOWED"} == {"HIDDEN_PROVIDER_KEY"}


def test_the_environment_audit_detects_from_os_getenv_aliases() -> None:
    discovered, violations = _environment_surface(
        'from os import getenv as quiet\nquiet("HIDDEN_GETENV_KEY")',
        filename="synthetic.py",
    )
    assert not violations
    assert discovered == {"HIDDEN_GETENV_KEY"}


def test_the_environment_audit_detects_from_os_environ_aliases() -> None:
    discovered, violations = _environment_surface(
        'from os import environ as quiet\nquiet.get("HIDDEN_ENVIRON_KEY")',
        filename="synthetic.py",
    )
    assert not violations
    assert discovered == {"HIDDEN_ENVIRON_KEY"}


def test_the_environment_audit_detects_import_os_aliases() -> None:
    discovered, violations = _environment_surface(
        'import os as quiet\nquiet.getenv("HIDDEN_OS_ALIAS_KEY")',
        filename="synthetic.py",
    )
    assert not violations
    assert discovered == {"HIDDEN_OS_ALIAS_KEY"}


def test_the_environment_audit_rejects_populate_by_name_implicit_aliases() -> None:
    source = """
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class HiddenSettings(BaseSettings):
    model_config = SettingsConfigDict(populate_by_name=True)
    gateway_api_key: str = Field(
        validation_alias=AliasChoices("MIP_LLM_GATEWAY_API_KEY", "OPENROUTER_API_KEY")
    )
"""
    discovered, violations = _environment_surface(source, filename="synthetic.py")
    assert discovered == {"MIP_LLM_GATEWAY_API_KEY", "OPENROUTER_API_KEY"}
    assert any("populate_by_name" in problem for problem in violations)
