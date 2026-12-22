"""Collect the shared #598 S5 closure acceptance cases."""

from note_s5_support import (
    verify_correction_withdrawal_and_recovery_reproject_without_provider_calls,
    verify_legacy_note_cli_runs_actual_encrypted_reader_and_emits_only_aggregate,
    verify_legacy_recovery_feeds_current_research_and_keeps_unknown_source_fields,
    verify_real_ledger_qualifies_multiple_notes_then_rollback_invalidates_all,
)


def test_real_ledger_qualifies_multiple_notes_then_rollback_invalidates_all(tmp_path) -> None:
    verify_real_ledger_qualifies_multiple_notes_then_rollback_invalidates_all(tmp_path)


def test_correction_withdrawal_and_recovery_reproject_without_provider_calls() -> None:
    verify_correction_withdrawal_and_recovery_reproject_without_provider_calls()


def test_legacy_recovery_feeds_current_research_and_keeps_unknown_source_fields() -> None:
    verify_legacy_recovery_feeds_current_research_and_keeps_unknown_source_fields()


def test_legacy_note_cli_runs_actual_encrypted_reader_and_emits_only_aggregate(
    tmp_path, monkeypatch
) -> None:
    verify_legacy_note_cli_runs_actual_encrypted_reader_and_emits_only_aggregate(
        tmp_path, monkeypatch
    )
