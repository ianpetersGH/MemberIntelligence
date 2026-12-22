from __future__ import annotations

from pathlib import Path


def test_phase85_semantic_completion_and_delivery_guards_are_database_owned() -> None:
    sql = Path("packages/store/src/mip_store/migrations/0001_baseline.sql").read_text()
    assert "phase85_complete_sync(" in sql
    assert "SECURITY DEFINER" in sql
    assert "SET search_path TO 'pg_catalog'" in sql
    assert "Rate completion omitted or added canonical leads" in sql
    assert "outcome completion omitted or added pipeline states" in sql
    assert "TO phase85_writer" in sql
    assert "GRANT SELECT ON TABLE public.phase85_rate_decision TO operator" in sql
    assert "GRANT SELECT,INSERT ON TABLE public.phase85_rate_decision TO operator" not in sql
    assert "phase85_render_delivery_guard" in sql
    assert "phase85_receipt_delivery_guard" in sql
    assert "Phase 8.5 pre-tour request is not deliverable" in sql
    assert "public.phase85_current_pretour_request" in sql


def test_phase85_runtime_module_has_no_crm_mutation_surface() -> None:
    source = Path("packages/outcomes/src/mip_outcomes/phase85.py").read_text()
    lowered = source.casefold()
    assert "update_crm" not in lowered
    assert "write_crm" not in lowered
    assert "create_crm" not in lowered
    assert "delete_crm" not in lowered
    assert "canonicalcrmreadsource" in lowered


def test_phase85_live_effect_migration_replaces_only_the_two_blanket_refusals() -> None:
    sql = Path(
        "packages/store/src/mip_store/migrations/0023_phase85_effect_authorization.sql"
    ).read_text()
    assert "CREATE OR REPLACE FUNCTION public.phase85_complete_sync" in sql
    assert "phase85_capability_effect_authorized" in sql
    assert "activation_capability_authorized" in sql
    assert "requested_fingerprint IS NOT NULL" in sql
    assert "registration.evidence_scope" in sql
    assert "registration.origin_class" in sql
    assert "Rate completion omitted or added canonical leads" in sql
    assert "outcome completion omitted or added pipeline states" in sql
    assert "invalid Rate canonical provenance" in sql
    assert "live effects remain disabled pending Phase 9 activation" not in sql
    assert "pre-tour delivery remains disabled pending Phase 9" not in sql
